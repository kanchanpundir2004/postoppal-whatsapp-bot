# # server.py
# import os
# import re
# import uuid
# import shutil
# import logging
# import sqlite3
# import datetime
# import mimetypes
# import time
# from typing import Optional
# from dotenv import load_dotenv
# from flask import Flask, request, Response
# from twilio.twiml.messaging_response import MessagingResponse
# import requests
# from requests.auth import HTTPBasicAuth
# from requests.adapters import HTTPAdapter, Retry
# from PIL import Image

# # Optional libs — imported conditionally
# try:
#     from google import genai as genai_client_lib
#     CLIENT_KIND = "genai_client"
# except Exception:
#     try:
#         import google.generativeai as genai_legacy
#         CLIENT_KIND = "generativeai"
#     except Exception:
#         CLIENT_KIND = None

# # Optional LangChain + FAISS
# try:
#     from langchain_community.document_loaders import PyPDFLoader
#     from langchain_text_splitters import CharacterTextSplitter
#     from langchain_community.vectorstores import FAISS
#     from langchain.schema import Document as LC_Document
#     LC_AVAILABLE = True
# except Exception:
#     LC_AVAILABLE = False

# # Optional Tesseract OCR
# try:
#     import pytesseract
#     TESSERACT_AVAILABLE = True
# except Exception:
#     TESSERACT_AVAILABLE = False

# # Optional Google Cloud Speech
# try:
#     from google.cloud import speech_v1p1beta1 as speech
#     GCLOUD_SPEECH_AVAILABLE = True
# except Exception:
#     GCLOUD_SPEECH_AVAILABLE = False

# # ---------------- Load .env and config ----------------
# load_dotenv()
# GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GENAI_API_KEY")
# if not GEMINI_API_KEY:
#     raise RuntimeError("❌ GEMINI_API_KEY (or GENAI_API_KEY) missing in .env")

# UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", "uploads")
# os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# INDEX_DIR = os.getenv("INDEX_DIR", "faiss_gemini_index")
# os.makedirs(INDEX_DIR, exist_ok=True)

# SESSION_DB = os.getenv("SESSION_DB", "sessions.db")

# LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
# logging.basicConfig(level=getattr(logging, LOG_LEVEL))
# logger = logging.getLogger("postoppal")

# # Twilio credentials (optional for authenticated media fetching)
# TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
# TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
# TWILIO_AUTH = HTTPBasicAuth(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN) if (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN) else None

# # ---------------- HTTP session with retries ----------------
# _requests_session = requests.Session()
# _retries = Retry(total=3, backoff_factor=0.3, status_forcelist=(500, 502, 503, 504))
# _requests_session.mount("https://", HTTPAdapter(max_retries=_retries))
# _requests_session.mount("http://", HTTPAdapter(max_retries=_retries))

# # ---------------- Utility ----------------
# def safe_reply(text):
#     try:
#         txt = str(text).strip()
#     except Exception:
#         txt = ""
#     return txt if txt else "I'm here! How can I help you today?"

# # ---------------- Gemini client setup ----------------
# if CLIENT_KIND == "genai_client":
#     client = genai_client_lib.Client(api_key=GEMINI_API_KEY)
# elif CLIENT_KIND == "generativeai":
#     genai_legacy.configure(api_key=GEMINI_API_KEY)
# else:
#     client = None

# # ---------------- Simple per-user rate limiting ----------------
# # minimum seconds between LLM calls per user
# MIN_SECONDS_BETWEEN_CALLS = float(os.getenv("MIN_SECONDS_BETWEEN_CALLS", "3"))
# _LAST_CALL = {}  # from_number -> timestamp (epoch seconds)

# def can_call_ai(user: str) -> bool:
#     now = time.time()
#     last = _LAST_CALL.get(user)
#     if last and (now - last) < MIN_SECONDS_BETWEEN_CALLS:
#         return False
#     _LAST_CALL[user] = now
#     return True

# # ---------------- Safe gemini_generate wrapper ----------------
# def gemini_generate(prompt: str, model: str = "models/gemini-1.5-flash") -> str:
#     """
#     Safe Gemini caller:
#     - Uses client.models.generate_content (new SDK) when available
#     - Uses legacy SDK path if CLIENT_KIND == "generativeai"
#     - Returns a friendly fallback message on quota/error
#     """
#     if CLIENT_KIND != "genai_client" and CLIENT_KIND != "generativeai":
#         logger.warning("No Gemini client available (CLIENT_KIND=%s)", CLIENT_KIND)
#         return "AI model is not configured on the server."

#     try:
#         # primary (new genai client) call shape
#         if CLIENT_KIND == "genai_client":
#             res = client.models.generate_content(model=model, contents=prompt)
#             # robustly extract text from known response shapes
#             text = getattr(res, "text", None) or getattr(res, "content", None)
#             if not text and hasattr(res, "candidates") and res.candidates:
#                 text = getattr(res.candidates[0], "content", None) or getattr(res.candidates[0], "text", None)
#             if text:
#                 return safe_reply(text)
#             return safe_reply(str(res))

#         # legacy SDK path (keeps existing behavior if older package in use)
#         if CLIENT_KIND == "generativeai":
#             model_obj = genai_legacy.GenerativeModel(model_name=model)
#             res = model_obj.generate_content(prompt)
#             return safe_reply(getattr(res, "text", str(res)))

#     except Exception as e:
#         # Log the full exception for debugging
#         logger.exception("Gemini API call failed: %s", e)

#         # Quota-specific hint (if present)
#         err_msg = str(e)
#         if "RESOURCE_EXHAUSTED" in err_msg or "quota" in err_msg.lower() or "429" in err_msg:
#             logger.warning("Gemini quota/rate-limit detected.")

#         # Friendly fallback message sent to the user (keeps webhook alive)
#         return (
#             "⚠️ I'm temporarily unable to answer due to AI usage limits.\n"
#             "Please try again in a little while. If this keeps happening the admin should enable billing or switch models."
#         )

# # ---------------- Embeddings & RAG helpers ----------------
# def embed_text(t: str):
#     if not t:
#         return []
#     try:
#         if CLIENT_KIND == "genai_client":
#             try:
#                 res = client.models.embed_content(model="text-embedding-004", content=t)
#                 emb = getattr(res, "embedding", None)
#                 if emb:
#                     return list(emb)
#                 if hasattr(res, "data") and res.data and hasattr(res.data[0], "embedding"):
#                     return list(res.data[0].embedding)
#                 if isinstance(res, dict) and "embedding" in res:
#                     return list(res["embedding"])
#                 return list(res)
#             except Exception:
#                 res2 = client.embed(model="text-embedding-004", input=t)
#                 if isinstance(res2, dict) and "data" in res2 and res2["data"]:
#                     return list(res2["data"][0].get("embedding", []))
#                 return list(res2)
#         elif CLIENT_KIND == "generativeai":
#             try:
#                 res = genai_legacy.embed_content(model="text-embedding-004", content=t)
#                 if isinstance(res, dict) and "embedding" in res:
#                     return res["embedding"]
#                 if hasattr(res, "embedding"):
#                     return res.embedding
#                 return res
#             except Exception:
#                 logger.exception("Legacy genai embed failed")
#                 raise
#         else:
#             raise RuntimeError("Embedding client not configured")
#     except Exception as e:
#         logger.exception("Embedding failed for text (len=%d): %s", len(t), str(e))
#         raise

# def index_documents(docs):
#     if not LC_AVAILABLE:
#         logger.warning("LangChain/FAISS not available; skipping indexing")
#         return None
#     try:
#         splitter = CharacterTextSplitter(chunk_size=1500, chunk_overlap=200)
#         chunks = splitter.split_documents(docs)
#         try:
#             store = FAISS.from_documents(chunks, embedding=embed_text)
#             store.save_local(INDEX_DIR)
#             logger.info("FAISS index created at %s (from_documents)", INDEX_DIR)
#             return store
#         except Exception:
#             logger.info("FAISS.from_documents not available; trying manual embeddings")
#             embeddings = [embed_text(chunk.page_content) for chunk in chunks]
#             try:
#                 store = FAISS.from_embeddings(embeddings=embeddings, documents=chunks, embedding=embed_text)
#                 store.save_local(INDEX_DIR)
#                 logger.info("FAISS index created at %s (from_embeddings)", INDEX_DIR)
#                 return store
#             except Exception:
#                 logger.exception("FAISS indexing failed in all known patterns")
#                 return None
#     except Exception:
#         logger.exception("Failed to index documents")
#         return None

# def retrieve_context(query: str) -> str:
#     if not LC_AVAILABLE:
#         return ""
#     possible_files = ["index.faiss", "index.pkl", "faiss.index"]
#     if not any(os.path.exists(os.path.join(INDEX_DIR, f)) for f in possible_files):
#         logger.warning("No FAISS index files found in %s", INDEX_DIR)
#         return ""
#     try:
#         try:
#             store = FAISS.load_local(INDEX_DIR, embeddings=embed_text, allow_dangerous_deserialization=True)
#         except Exception:
#             store = FAISS.load_local(INDEX_DIR, allow_dangerous_deserialization=True)
#         docs = store.similarity_search(query, k=4)
#         return "\n\n---\n\n".join([d.page_content for d in docs])
#     except Exception:
#         logger.exception("Error loading FAISS index or retrieving context")
#         return ""

# # ---------------- Media download ----------------
# def download_media(url: str) -> str:
#     """
#     Download media with retries, derive extension from content-type if needed.
#     Returns local path. Raises on network error.
#     """
#     parsed_ext = os.path.splitext(url.split("?")[0])[1]  # extension if present in URL
#     try:
#         r = _requests_session.get(url, stream=True, timeout=30, auth=TWILIO_AUTH, headers={"User-Agent": "PostOpPal/1.0"})
#         r.raise_for_status()
#     except Exception:
#         logger.exception("Failed to GET media url: %s", url)
#         raise

#     content_type = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
#     ext = parsed_ext
#     if not ext:
#         if content_type:
#             try:
#                 ext = mimetypes.guess_extension(content_type) or ""
#             except Exception:
#                 ext = ""
#         if not ext:
#             ct_map = {
#                 "image/jpeg": ".jpg",
#                 "image/jpg": ".jpg",
#                 "image/png": ".png",
#                 "application/pdf": ".pdf",
#                 "audio/mpeg": ".mp3",
#                 "audio/x-wav": ".wav",
#                 "audio/wav": ".wav",
#                 "audio/mp4": ".m4a",
#             }
#             ext = ct_map.get(content_type, "")

#     name = f"{uuid.uuid4().hex}{ext}"
#     path = os.path.join(UPLOAD_FOLDER, name)
#     try:
#         with open(path, "wb") as f:
#             shutil.copyfileobj(r.raw, f)
#     except Exception:
#         logger.exception("Failed writing media to disk: %s", path)
#         raise
#     logger.info("Downloaded media to %s (content-type=%s)", path, content_type)
#     return path

# # ---------------- OCR / Transcription ----------------
# def ocr_image_to_text(path: str) -> str:
#     if not TESSERACT_AVAILABLE:
#         raise RuntimeError("Tesseract not available")
#     try:
#         text = pytesseract.image_to_string(Image.open(path))
#         return text or ""
#     except Exception:
#         logger.exception("OCR failed")
#         return ""

# def transcribe_audio_gcloud(path: str) -> str:
#     if not GCLOUD_SPEECH_AVAILABLE:
#         raise RuntimeError("Google Cloud Speech not available")
#     try:
#         client = speech.SpeechClient()
#         with open(path, "rb") as f:
#             content = f.read()
#         audio = speech.RecognitionAudio(content=content)
#         config = speech.RecognitionConfig(
#             encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
#             audio_channel_count=1,
#             language_code="en-US",
#             model="default",
#             enable_automatic_punctuation=True,
#         )
#         response = client.recognize(config=config, audio=audio)
#         transcripts = [result.alternatives[0].transcript for result in response.results if result.alternatives]
#         return " ".join(transcripts)
#     except Exception:
#         logger.exception("Audio transcription failed")
#         return ""

# # ---------------- Red-flag detection ----------------
# RED_FLAGS = ["fever", "bleeding", "pus", "severe pain", "faint", "shortness of breath"]
# RED_FLAG_REGEX = re.compile(r"\b(" + "|".join(re.escape(rf) for rf in RED_FLAGS) + r")\b", flags=re.I)

# def detect_red_flag(t: str) -> Optional[str]:
#     m = RED_FLAG_REGEX.search(t or "")
#     return m.group(0).lower() if m else None

# # ---------------- QR & Session handling (SQLite persistent) ----------------
# QR_PATIENT_PATTERN = re.compile(r"POSTOPPAL_PATIENT_(\w+)", re.I)

# def init_session_db():
#     conn = sqlite3.connect(SESSION_DB)
#     c = conn.cursor()
#     c.execute(
#         """CREATE TABLE IF NOT EXISTS sessions(
#             from_number TEXT PRIMARY KEY,
#             patient_id TEXT,
#             created_at TEXT
#         )"""
#     )
#     conn.commit()
#     conn.close()

# def save_session_db(from_number: str, patient_id: str):
#     conn = sqlite3.connect(SESSION_DB)
#     c = conn.cursor()
#     c.execute(
#         "INSERT OR REPLACE INTO sessions(from_number, patient_id, created_at) VALUES (?,?,?)",
#         (from_number, patient_id, datetime.datetime.now(datetime.timezone.utc).isoformat()),
#     )
#     conn.commit()
#     conn.close()

# def get_session_db(from_number: str) -> Optional[str]:
#     conn = sqlite3.connect(SESSION_DB)
#     c = conn.cursor()
#     c.execute("SELECT patient_id FROM sessions WHERE from_number = ?", (from_number,))
#     row = c.fetchone()
#     conn.close()
#     return row[0] if row else None

# init_session_db()

# # ---------------- Flask app & webhook ----------------
# app = Flask(__name__)

# @app.route("/", methods=["GET"])
# def home():
#     return "Post-Op Pal Bot Running"

# @app.route("/whatsapp/incoming", methods=["POST"])
# def whatsapp_incoming():
#     try:
#         from_number = (request.values.get("From") or "").strip()
#         incoming_text = (request.values.get("Body") or "").strip()
#         media_url = request.values.get("MediaUrl0")
#         num_media = int(request.values.get("NumMedia") or 0)

#         logger.info("Webhook hit. From=%s NumMedia=%d Body=%s", from_number, num_media, incoming_text[:120] if incoming_text else "")

#         resp = MessagingResponse()
#         msg = resp.message()

#         # 1) If media present — process media first (files may come with empty Body)
#         if num_media > 0 and media_url:
#             try:
#                 local_path = download_media(media_url)
#             except Exception:
#                 logger.exception("Failed to download media")
#                 msg.body("⚠️ Couldn't download the media. Please try again.")
#                 return Response(str(resp), mimetype="application/xml")

#             lower = local_path.lower()
#             # PDF
#             if lower.endswith(".pdf") and LC_AVAILABLE:
#                 try:
#                     docs = PyPDFLoader(local_path).load()
#                     index_documents(docs)
#                     msg.body("📄 PDF indexed. Ask me anything from it.")
#                 except Exception:
#                     logger.exception("PDF processing failed")
#                     msg.body("⚠️ Failed to process PDF.")
#                 return Response(str(resp), mimetype="application/xml")

#             # Image
#             if lower.endswith((".png", ".jpg", ".jpeg")):
#                 if TESSERACT_AVAILABLE and LC_AVAILABLE:
#                     try:
#                         txt = ocr_image_to_text(local_path)
#                         if txt.strip():
#                             index_documents([LC_Document(page_content=txt)])
#                             msg.body("🖼 Extracted text from image and indexed it.")
#                         else:
#                             msg.body("🖼 OCR ran but found no text.")
#                     except Exception:
#                         logger.exception("OCR indexing failed")
#                         msg.body("⚠️ OCR failed to extract text.")
#                 else:
#                     msg.body("OCR or RAG not available on server.")
#                 return Response(str(resp), mimetype="application/xml")

#             # Audio
#             if lower.endswith((".wav", ".flac", ".mp3", ".m4a")):
#                 if GCLOUD_SPEECH_AVAILABLE and LC_AVAILABLE:
#                     try:
#                         transcript = transcribe_audio_gcloud(local_path)
#                         if transcript:
#                             index_documents([LC_Document(page_content=transcript)])
#                             msg.body("🎧 Audio transcribed and indexed. Ask about it.")
#                         else:
#                             msg.body("🎧 Transcription didn't return text.")
#                     except Exception:
#                         logger.exception("Audio transcription failed")
#                         msg.body("⚠️ Audio transcription failed.")
#                 else:
#                     msg.body("Audio transcription not available on server.")
#                 return Response(str(resp), mimetype="application/xml")

#             # fallback
#             msg.body("Media received and saved. If it's a PDF/image/audio, ensure server has required libs for processing.")
#             return Response(str(resp), mimetype="application/xml")

#         # 2) If body present, check for QR token or session
#         if incoming_text:
#             # Check if this is a QR token message
#             m = QR_PATIENT_PATTERN.search(incoming_text)
#             if m:
#                 patient_id = m.group(1)
#                 save_session_db(from_number, patient_id)
#                 msg.body(
#                     f"✅ You're now connected to PostOpPal.\nPatient ID: {patient_id}\nYou can ask: 'Is my pain normal?', 'When to take meds?', etc."
#                 )
#                 return Response(str(resp), mimetype="application/xml")

#             # Not QR: retrieve session
#             patient_id = get_session_db(from_number)
#             if not patient_id:
#                 msg.body("Hello! Please scan your PostOpPal QR code first so I can identify your record. It should send a message like POSTOPPAL_PATIENT_1023.")
#                 return Response(str(resp), mimetype="application/xml")

#             # Red flag detection
#             rf = detect_red_flag(incoming_text)
#             if rf:
#                 msg.body(f"⚠️ I detected a possible emergency sign: '{rf}'. Please contact your doctor immediately or call emergency services.")
#                 # Optionally: trigger notify_doctor(patient_id, incoming_text) here
#                 return Response(str(resp), mimetype="application/xml")

#             # Rate-limit check before calling AI
#             if not can_call_ai(from_number):
#                 msg.body("⏳ Please wait a few seconds before asking again. I'm processing your last request.")
#                 return Response(str(resp), mimetype="application/xml")

#             # Retrieve RAG context if available
#             context = retrieve_context(incoming_text)

#             # Build prompt including patient id (you can enrich with DB data if available)
#             prompt = f"""
# You are a friendly post-operation assistant. Use the patient's record if relevant.

# PATIENT_ID: {patient_id}

# CONTEXT:
# {context}

# USER QUESTION:
# {incoming_text}

# Provide a simple, caring, actionable answer.
# """

#             answer = gemini_generate(prompt)
#             msg.body(safe_reply(answer))
#             return Response(str(resp), mimetype="application/xml")

#         # 3) No media and no body
#         msg.body("Hello! Send a question or upload a PDF/image/audio for me to index.")
#         return Response(str(resp), mimetype="application/xml")

#     except Exception:
#         logger.exception("Server error in whatsapp_incoming")
#         resp = MessagingResponse()
#         resp.message("⚠️ Something went wrong on the server. Please try again later.")
#         return Response(str(resp), mimetype="application/xml")


# if __name__ == "__main__":
#     # For development: python server.py
#     port = int(os.getenv("PORT", 5000))
#     debug = os.getenv("DEBUG", "False").lower() == "true"
#     logger.info("Starting PostOpPal on 0.0.0.0:%d (debug=%s)", port, debug)
#     app.run(host="0.0.0.0", port=port, debug=debug)


# server.py
import os
import re
import uuid
import shutil
import logging
import sqlite3
import datetime
import mimetypes
import time
from typing import Optional
from dotenv import load_dotenv
from flask import Flask, request, Response
from twilio.twiml.messaging_response import MessagingResponse
import requests
from requests.auth import HTTPBasicAuth
from requests.adapters import HTTPAdapter, Retry
from PIL import Image

# Optional libs — imported conditionally
try:
    from google import genai as genai_client_lib
    CLIENT_KIND = "genai_client"
except Exception:
    try:
        import google.generativeai as genai_legacy
        CLIENT_KIND = "generativeai"
    except Exception:
        CLIENT_KIND = None

# Optional LangChain + FAISS
try:
    from langchain_community.document_loaders import PyPDFLoader
    from langchain_text_splitters import CharacterTextSplitter
    from langchain_community.vectorstores import FAISS
    from langchain.schema import Document as LC_Document
    LC_AVAILABLE = True
except Exception:
    LC_AVAILABLE = False

# Optional Tesseract OCR
try:
    import pytesseract
    TESSERACT_AVAILABLE = True
except Exception:
    TESSERACT_AVAILABLE = False

# Optional Google Cloud Speech
try:
    from google.cloud import speech_v1p1beta1 as speech
    GCLOUD_SPEECH_AVAILABLE = True
except Exception:
    GCLOUD_SPEECH_AVAILABLE = False

# ---------------- Load .env and config ----------------
load_dotenv()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GENAI_API_KEY")
if not GEMINI_API_KEY:
    raise RuntimeError("❌ GEMINI_API_KEY (or GENAI_API_KEY) missing in .env")

UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

INDEX_DIR = os.getenv("INDEX_DIR", "faiss_gemini_index")
os.makedirs(INDEX_DIR, exist_ok=True)

SESSION_DB = os.getenv("SESSION_DB", "sessions.db")

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=getattr(logging, LOG_LEVEL))
logger = logging.getLogger("postoppal")

# Twilio credentials (optional for authenticated media fetching)
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_AUTH = HTTPBasicAuth(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN) if (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN) else None

# ---------------- HTTP session with retries ----------------
_requests_session = requests.Session()
_retries = Retry(total=3, backoff_factor=0.3, status_forcelist=(500, 502, 503, 504))
_requests_session.mount("https://", HTTPAdapter(max_retries=_retries))
_requests_session.mount("http://", HTTPAdapter(max_retries=_retries))

# ---------------- Utility ----------------
def safe_reply(text):
    try:
        txt = str(text).strip()
    except Exception:
        txt = ""
    return txt if txt else "I'm here! How can I help you today?"

# ---------------- Gemini client setup ----------------
if CLIENT_KIND == "genai_client":
    client = genai_client_lib.Client(api_key=GEMINI_API_KEY)
elif CLIENT_KIND == "generativeai":
    genai_legacy.configure(api_key=GEMINI_API_KEY)
else:
    client = None

# ---------------- Simple per-user rate limiting ----------------
# minimum seconds between LLM calls per user
MIN_SECONDS_BETWEEN_CALLS = float(os.getenv("MIN_SECONDS_BETWEEN_CALLS", "3"))
_LAST_CALL = {}  # from_number -> timestamp (epoch seconds)

def can_call_ai(user: str) -> bool:
    now = time.time()
    last = _LAST_CALL.get(user)
    if last and (now - last) < MIN_SECONDS_BETWEEN_CALLS:
        return False
    _LAST_CALL[user] = now
    return True

# ---------------- Safe gemini_generate wrapper ----------------
def gemini_generate(prompt: str, model: str = "gemini-1.5-flash") -> str:
    """
    Safe Gemini caller:
    - Uses client.models.generate_content (new SDK) when available
    - Uses legacy SDK path if CLIENT_KIND == "generativeai"
    - Returns a friendly fallback message on quota/error
    """
    if CLIENT_KIND != "genai_client" and CLIENT_KIND != "generativeai":
        logger.warning("No Gemini client available (CLIENT_KIND=%s)", CLIENT_KIND)
        return "AI model is not configured on the server."

    try:
        # primary (new genai client) call shape
        if CLIENT_KIND == "genai_client":
            res = client.models.generate_content(model=model, contents=prompt)
            # robustly extract text from known response shapes
            text = getattr(res, "text", None) or getattr(res, "content", None)
            if not text and hasattr(res, "candidates") and res.candidates:
                text = getattr(res.candidates[0], "content", None) or getattr(res.candidates[0], "text", None)
            if text:
                return safe_reply(text)
            return safe_reply(str(res))

        # legacy SDK path (keeps existing behavior if older package in use)
        if CLIENT_KIND == "generativeai":
            model_obj = genai_legacy.GenerativeModel(model_name=model)
            res = model_obj.generate_content(prompt)
            return safe_reply(getattr(res, "text", str(res)))

    except Exception as e:
        # Log the full exception for debugging
        logger.exception("Gemini API call failed: %s", e)

        # Quota-specific hint (if present)
        err_msg = str(e)
        if "RESOURCE_EXHAUSTED" in err_msg or "quota" in err_msg.lower() or "429" in err_msg:
            logger.warning("Gemini quota/rate-limit detected.")

        # Friendly fallback message sent to the user (keeps webhook alive)
        return (
            "⚠️ Free Gemini limit reached.\n"
            "Please wait 1–2 minutes and try again."
        )

# ---------------- Embeddings & RAG helpers ----------------
def embed_text(t: str):
    if not t:
        return []
    try:
        if CLIENT_KIND == "genai_client":
            try:
                res = client.models.embed_content(model="text-embedding-004", content=t)
                emb = getattr(res, "embedding", None)
                if emb:
                    return list(emb)
                if hasattr(res, "data") and res.data and hasattr(res.data[0], "embedding"):
                    return list(res.data[0].embedding)
                if isinstance(res, dict) and "embedding" in res:
                    return list(res["embedding"])
                return list(res)
            except Exception:
                res2 = client.embed(model="text-embedding-004", input=t)
                if isinstance(res2, dict) and "data" in res2 and res2["data"]:
                    return list(res2["data"][0].get("embedding", []))
                return list(res2)
        elif CLIENT_KIND == "generativeai":
            try:
                res = genai_legacy.embed_content(model="text-embedding-004", content=t)
                if isinstance(res, dict) and "embedding" in res:
                    return res["embedding"]
                if hasattr(res, "embedding"):
                    return res.embedding
                return res
            except Exception:
                logger.exception("Legacy genai embed failed")
                raise
        else:
            raise RuntimeError("Embedding client not configured")
    except Exception as e:
        logger.exception("Embedding failed for text (len=%d): %s", len(t), str(e))
        raise

def index_documents(docs):
    if not LC_AVAILABLE:
        logger.warning("LangChain/FAISS not available; skipping indexing")
        return None
    try:
        splitter = CharacterTextSplitter(chunk_size=1500, chunk_overlap=200)
        chunks = splitter.split_documents(docs)
        try:
            store = FAISS.from_documents(chunks, embedding=embed_text)
            store.save_local(INDEX_DIR)
            logger.info("FAISS index created at %s (from_documents)", INDEX_DIR)
            return store
        except Exception:
            logger.info("FAISS.from_documents not available; trying manual embeddings")
            embeddings = [embed_text(chunk.page_content) for chunk in chunks]
            try:
                store = FAISS.from_embeddings(embeddings=embeddings, documents=chunks, embedding=embed_text)
                store.save_local(INDEX_DIR)
                logger.info("FAISS index created at %s (from_embeddings)", INDEX_DIR)
                return store
            except Exception:
                logger.exception("FAISS indexing failed in all known patterns")
                return None
    except Exception:
        logger.exception("Failed to index documents")
        return None

def retrieve_context(query: str) -> str:
    if not LC_AVAILABLE:
        return ""
    possible_files = ["index.faiss", "index.pkl", "faiss.index"]
    if not any(os.path.exists(os.path.join(INDEX_DIR, f)) for f in possible_files):
        logger.warning("No FAISS index files found in %s", INDEX_DIR)
        return ""
    try:
        try:
            store = FAISS.load_local(INDEX_DIR, embeddings=embed_text, allow_dangerous_deserialization=True)
        except Exception:
            store = FAISS.load_local(INDEX_DIR, allow_dangerous_deserialization=True)
        docs = store.similarity_search(query, k=4)
        return "\n\n---\n\n".join([d.page_content for d in docs])
    except Exception:
        logger.exception("Error loading FAISS index or retrieving context")
        return ""

# ---------------- Media download ----------------
def download_media(url: str) -> str:
    """
    Download media with retries, derive extension from content-type if needed.
    Returns local path. Raises on network error.
    """
    parsed_ext = os.path.splitext(url.split("?")[0])[1]  # extension if present in URL
    try:
        r = _requests_session.get(url, stream=True, timeout=30, auth=TWILIO_AUTH, headers={"User-Agent": "PostOpPal/1.0"})
        r.raise_for_status()
    except Exception:
        logger.exception("Failed to GET media url: %s", url)
        raise

    content_type = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
    ext = parsed_ext
    if not ext:
        if content_type:
            try:
                ext = mimetypes.guess_extension(content_type) or ""
            except Exception:
                ext = ""
        if not ext:
            ct_map = {
                "image/jpeg": ".jpg",
                "image/jpg": ".jpg",
                "image/png": ".png",
                "application/pdf": ".pdf",
                "audio/mpeg": ".mp3",
                "audio/x-wav": ".wav",
                "audio/wav": ".wav",
                "audio/mp4": ".m4a",
            }
            ext = ct_map.get(content_type, "")

    name = f"{uuid.uuid4().hex}{ext}"
    path = os.path.join(UPLOAD_FOLDER, name)
    try:
        with open(path, "wb") as f:
            shutil.copyfileobj(r.raw, f)
    except Exception:
        logger.exception("Failed writing media to disk: %s", path)
        raise
    logger.info("Downloaded media to %s (content-type=%s)", path, content_type)
    return path

# ---------------- OCR / Transcription ----------------
def ocr_image_to_text(path: str) -> str:
    if not TESSERACT_AVAILABLE:
        raise RuntimeError("Tesseract not available")
    try:
        text = pytesseract.image_to_string(Image.open(path))
        return text or ""
    except Exception:
        logger.exception("OCR failed")
        return ""

def transcribe_audio_gcloud(path: str) -> str:
    if not GCLOUD_SPEECH_AVAILABLE:
        raise RuntimeError("Google Cloud Speech not available")
    try:
        client = speech.SpeechClient()
        with open(path, "rb") as f:
            content = f.read()
        audio = speech.RecognitionAudio(content=content)
        config = speech.RecognitionConfig(
            encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
            audio_channel_count=1,
            language_code="en-US",
            model="default",
            enable_automatic_punctuation=True,
        )
        response = client.recognize(config=config, audio=audio)
        transcripts = [result.alternatives[0].transcript for result in response.results if result.alternatives]
        return " ".join(transcripts)
    except Exception:
        logger.exception("Audio transcription failed")
        return ""

# ---------------- Red-flag detection ----------------
RED_FLAGS = ["fever", "bleeding", "pus", "severe pain", "faint", "shortness of breath"]
RED_FLAG_REGEX = re.compile(r"\b(" + "|".join(re.escape(rf) for rf in RED_FLAGS) + r")\b", flags=re.I)

def detect_red_flag(t: str) -> Optional[str]:
    m = RED_FLAG_REGEX.search(t or "")
    return m.group(0).lower() if m else None

# ---------------- QR & Session handling (SQLite persistent) ----------------
QR_PATIENT_PATTERN = re.compile(r"POSTOPPAL_PATIENT_(\w+)", re.I)

def init_session_db():
    conn = sqlite3.connect(SESSION_DB)
    c = conn.cursor()
    c.execute(
        """CREATE TABLE IF NOT EXISTS sessions(
            from_number TEXT PRIMARY KEY,
            patient_id TEXT,
            created_at TEXT
        )"""
    )
    conn.commit()
    conn.close()

def save_session_db(from_number: str, patient_id: str):
    conn = sqlite3.connect(SESSION_DB)
    c = conn.cursor()
    c.execute(
        "INSERT OR REPLACE INTO sessions(from_number, patient_id, created_at) VALUES (?,?,?)",
        (from_number, patient_id, datetime.datetime.now(datetime.timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()

def get_session_db(from_number: str) -> Optional[str]:
    conn = sqlite3.connect(SESSION_DB)
    c = conn.cursor()
    c.execute("SELECT patient_id FROM sessions WHERE from_number = ?", (from_number,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else None

init_session_db()

# ---------------- Flask app & webhook ----------------
app = Flask(__name__)

@app.route("/", methods=["GET"])
def home():
    return "Post-Op Pal Bot Running"

@app.route("/whatsapp/incoming", methods=["POST"])
def whatsapp_incoming():
    try:
        from_number = (request.values.get("From") or "").strip()
        incoming_text = (request.values.get("Body") or "").strip()
        media_url = request.values.get("MediaUrl0")
        num_media = int(request.values.get("NumMedia") or 0)

        logger.info("Webhook hit. From=%s NumMedia=%d Body=%s", from_number, num_media, incoming_text[:120] if incoming_text else "")

        resp = MessagingResponse()
        msg = resp.message()

        # 1) If media present — process media first (files may come with empty Body)
        if num_media > 0 and media_url:
            try:
                local_path = download_media(media_url)
            except Exception:
                logger.exception("Failed to download media")
                msg.body("⚠️ Couldn't download the media. Please try again.")
                return Response(str(resp), mimetype="application/xml")

            lower = local_path.lower()
            # PDF
            if lower.endswith(".pdf") and LC_AVAILABLE:
                try:
                    docs = PyPDFLoader(local_path).load()
                    index_documents(docs)
                    msg.body("📄 PDF indexed. Ask me anything from it.")
                except Exception:
                    logger.exception("PDF processing failed")
                    msg.body("⚠️ Failed to process PDF.")
                return Response(str(resp), mimetype="application/xml")

            # Image
            if lower.endswith((".png", ".jpg", ".jpeg")):
                if TESSERACT_AVAILABLE and LC_AVAILABLE:
                    try:
                        txt = ocr_image_to_text(local_path)
                        if txt.strip():
                            index_documents([LC_Document(page_content=txt)])
                            msg.body("🖼 Extracted text from image and indexed it.")
                        else:
                            msg.body("🖼 OCR ran but found no text.")
                    except Exception:
                        logger.exception("OCR indexing failed")
                        msg.body("⚠️ OCR failed to extract text.")
                else:
                    msg.body("OCR or RAG not available on server.")
                return Response(str(resp), mimetype="application/xml")

            # Audio
            if lower.endswith((".wav", ".flac", ".mp3", ".m4a")):
                if GCLOUD_SPEECH_AVAILABLE and LC_AVAILABLE:
                    try:
                        transcript = transcribe_audio_gcloud(local_path)
                        if transcript:
                            index_documents([LC_Document(page_content=transcript)])
                            msg.body("🎧 Audio transcribed and indexed. Ask about it.")
                        else:
                            msg.body("🎧 Transcription didn't return text.")
                    except Exception:
                        logger.exception("Audio transcription failed")
                        msg.body("⚠️ Audio transcription failed.")
                else:
                    msg.body("Audio transcription not available on server.")
                return Response(str(resp), mimetype="application/xml")

            # fallback
            msg.body("Media received and saved. If it's a PDF/image/audio, ensure server has required libs for processing.")
            return Response(str(resp), mimetype="application/xml")

        # 2) If body present, check for QR token or session
        if incoming_text:
            # Check if this is a QR token message
            m = QR_PATIENT_PATTERN.search(incoming_text)
            if m:
                patient_id = m.group(1)
                save_session_db(from_number, patient_id)
                msg.body(
                    f"✅ You're now connected to PostOpPal.\nPatient ID: {patient_id}\nYou can ask: 'Is my pain normal?', 'When to take meds?', etc."
                )
                return Response(str(resp), mimetype="application/xml")

            # Not QR: retrieve session
            patient_id = get_session_db(from_number)
            if not patient_id:
                msg.body("Hello! Please scan your PostOpPal QR code first so I can identify your record. It should send a message like POSTOPPAL_PATIENT_1023.")
                return Response(str(resp), mimetype="application/xml")

            # Red flag detection
            rf = detect_red_flag(incoming_text)
            if rf:
                msg.body(f"⚠️ I detected a possible emergency sign: '{rf}'. Please contact your doctor immediately or call emergency services.")
                # Optionally: trigger notify_doctor(patient_id, incoming_text) here
                return Response(str(resp), mimetype="application/xml")

            # Rate-limit check before calling AI
            if not can_call_ai(from_number):
                msg.body("⏳ Please wait a few seconds before asking again. I'm processing your last request.")
                return Response(str(resp), mimetype="application/xml")

            # Retrieve RAG context if available
            context = retrieve_context(incoming_text)

            # Build prompt including patient id (you can enrich with DB data if available)
            # Keep prompt short for free tier
            prompt = f"Patient ID: {patient_id}\nQuestion: {incoming_text}\nAnswer briefly and safely."

            answer = gemini_generate(prompt)
            msg.body(safe_reply(answer))
            return Response(str(resp), mimetype="application/xml")

        # 3) No media and no body
        msg.body("Hello! Send a question or upload a PDF/image/audio for me to index.")
        return Response(str(resp), mimetype="application/xml")

    except Exception:
        logger.exception("Server error in whatsapp_incoming")
        resp = MessagingResponse()
        resp.message("⚠️ Something went wrong on the server. Please try again later.")
        return Response(str(resp), mimetype="application/xml")


if __name__ == "__main__":
    # For development: python server.py
    port = int(os.getenv("PORT", 5000))
    debug = os.getenv("DEBUG", "False").lower() == "true"
    logger.info("Starting PostOpPal on 0.0.0.0:%d (debug=%s)", port, debug)
    app.run(host="0.0.0.0", port=port, debug=debug)
