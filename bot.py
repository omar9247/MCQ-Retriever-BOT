import os
import time
import base64
import threading
import traceback
import warnings

# Suppress NumPy reloading warning from PyMuPDF
warnings.filterwarnings("ignore", message="The NumPy module was reloaded")

import pymupdf
import telebot
from flask import Flask, request, abort
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from openai import OpenAI

# ============================================================
# CONFIGURATION (read from environment variables — nothing
# secret is hardcoded here. Set these in the Render dashboard
# under Environment, NOT in the code or in git.)
# ============================================================

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

# Comma-separated list, e.g. "key1,key2,key3,key4"
GEMINI_API_KEYS = [
    key.strip()
    for key in os.environ.get("GEMINI_API_KEYS", "").split(",")
    if key.strip()
]

XAI_API_KEY = os.environ.get("XAI_API_KEY", "").strip()

# Render sets this automatically for every web service — no need to set it yourself.
# Locally (no Render env) it will be empty, which the webhook setup code handles.
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")

# Used as part of the webhook URL path so randoms can't POST fake updates to your bot.
# Defaults to the bot token itself (which is already secret) if you don't set one.
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", TELEGRAM_BOT_TOKEN)
WEBHOOK_PATH = f"/webhook/{WEBHOOK_SECRET}"

PORT = int(os.environ.get("PORT", 10000))

# Priority model lists
GEMINI_MODELS = [
    "gemini-3.5-flash",
    "gemini-2.5-flash",
    "gemini-1.5-flash",
]

GROK_MODELS = [
    "grok-4.5",
    "grok-beta",
]

PAGES_PER_CHUNK = 6
RENDER_DPI = 150
MAX_PROVIDER_RETRIES = 2
REQUEST_DELAY = 2
POLL_DELAY = 1.5

# ============================================================
# BOT, WEB SERVER, AND AI CLIENTS
# ============================================================

bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN, threaded=True)
app = Flask(__name__)

gemini_clients = [genai.Client(api_key=key) for key in GEMINI_API_KEYS if key.strip()]

grok_client = None
if XAI_API_KEY.strip():
    grok_client = OpenAI(
        api_key=XAI_API_KEY,
        base_url="https://api.x.ai/v1"
    )

# ============================================================
# DATA MODELS
# ============================================================

class MCQ(BaseModel):
    question_number: int = Field(description="Printed question number.")
    question: str = Field(description="Exact question text.")
    options: list[str] = Field(description="Answer options in original order.")

class AnswerKeyEntry(BaseModel):
    question_number: int = Field(description="Question number.")
    correct_index: int = Field(description="Zero-based correct option index.")

class QuizData(BaseModel):
    mcqs: list[MCQ] = Field(default_factory=list)
    answer_keys: list[AnswerKeyEntry] = Field(default_factory=list)

# ============================================================
# DYNAMIC MODEL DISCOVERY
# ============================================================

def discover_gemini_models(client):
    """Dynamically fetches all available models, prioritizing Gemini 3.5 Flash."""
    try:
        discovered = []
        for model in client.models.list():
            model_name = getattr(model, "name", str(model))
            if "/" in model_name:
                model_name = model_name.split("/")[-1]
            if "gemini" in model_name.lower():
                discovered.append(model_name)

        # Ensure gemini-3.5-flash is preferred if available
        discovered.sort(key=lambda x: ("3.5" not in x, "flash" not in x, x))
        return discovered if discovered else GEMINI_MODELS
    except Exception as e:
        print(f"Failed auto-discovering Gemini models: {e}")
        return GEMINI_MODELS

def discover_grok_models(client):
    """Dynamically fetches all models available for xAI, prioritizing Grok 4.5."""
    try:
        discovered = []
        response = client.models.list()
        for m in response.data:
            discovered.append(m.id)
        discovered.sort(key=lambda x: ("4.5" not in x, x))
        return discovered if discovered else GROK_MODELS
    except Exception as e:
        print(f"Failed auto-discovering Grok models: {e}")
        return GROK_MODELS

# ============================================================
# PROVIDERS
# ============================================================

class AIProvider:
    def __init__(self, name, client, provider_type, discovery_fn):
        self.name = name
        self.client = client
        self.provider_type = provider_type
        self.discovery_fn = discovery_fn
        self._cached_models = None
        self.available = True

    def get_models(self):
        if not self._cached_models:
            self._cached_models = self.discovery_fn(self.client)
        return self._cached_models

providers = []
for index, client in enumerate(gemini_clients, start=1):
    providers.append(
        AIProvider(
            name=f"Gemini #{index}",
            client=client,
            provider_type="gemini",
            discovery_fn=discover_gemini_models
        )
    )

if grok_client:
    providers.append(
        AIProvider(
            name="Grok",
            client=grok_client,
            provider_type="grok",
            discovery_fn=discover_grok_models
        )
    )

def get_available_providers():
    return [p for p in providers if p.available]

# ============================================================
# ERROR HELPERS & UTILS
# ============================================================

def error_text(error):
    return str(error).lower()

def is_quota_error(error):
    text = error_text(error)
    return any(p in text for p in ["quota", "429", "rate limit", "resource exhausted", "too many requests"])

def is_model_error(error):
    text = error_text(error)
    return any(p in text for p in ["model not found", "model unavailable", "no longer available", "invalid model", "not_found", "404"])

def is_temporary_error(error):
    text = error_text(error)
    return any(p in text for p in ["timeout", "timed out", "connection", "503", "502", "500", "server error"])

def clean_json_string(text):
    if not text:
        return ""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.replace("```json", "", 1)
        cleaned = cleaned.replace("```JSON", "", 1)
        cleaned = cleaned.replace("```", "", 1)
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
    return cleaned.strip()

def send_long_message(chat_id, text, parse_mode="HTML"):
    MAX_LEN = 3900
    for i in range(0, len(text), MAX_LEN):
        chunk = text[i:i + MAX_LEN]
        try:
            bot.send_message(chat_id, chunk, parse_mode=parse_mode)
        except Exception:
            bot.send_message(chat_id, chunk)

# ============================================================
# TELEGRAM STATUS
# ============================================================

def send_ai_status(chat_id, provider, pages, status, reason=None):
    message = (
        "🤖 <b>AI Status</b>\n\n"
        f"📄 Pages: <b>{pages}</b>\n"
        f"🧠 Provider: <b>{provider}</b>\n"
        f"📌 Status: <b>{status}</b>"
    )
    if reason:
        message += f"\n\n⚠️ Reason:\n{reason}"

    bot.send_message(chat_id, message, parse_mode="HTML")

# ============================================================
# PDF AND PROMPT FUNCTIONS
# ============================================================

def render_page_image(page):
    pixmap = page.get_pixmap(dpi=RENDER_DPI, alpha=False)
    return pixmap.tobytes("png")

def build_extraction_prompt(raw_text, page_count):
    return f"""
You are an expert PDF examination extraction system.
You are analyzing {page_count} PDF pages.
Your only task is to extract text actually present in the PDF.

Do not solve questions.
Do not guess answers.
Do not use outside knowledge.
Do not rewrite or correct the text.

Extract all multiple-choice questions.

For every question, extract:
1. The printed question number.
2. The exact question text.
3. Every answer option in its original order.

Also extract official answer keys if they appear.

Answer index rules:
A = 0, B = 1, C = 2, D = 3, E = 4, F = 5

If no answer key is present, return an empty answer_keys list.

PDF text:
-------------------------
{raw_text}
-------------------------
"""

# ============================================================
# EXTRACTION EXECUTORS
# ============================================================

def extract_with_gemini(provider, model_name, raw_text, page_images):
    contents = [build_extraction_prompt(raw_text, len(page_images))]
    for image in page_images:
        contents.append(
            types.Part.from_bytes(data=image, mime_type="image/png")
        )

    response = provider.client.models.generate_content(
        model=model_name,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=QuizData
        )
    )

    if not response.text:
        raise RuntimeError("Gemini returned empty response.")

    result = QuizData.model_validate_json(clean_json_string(response.text))
    return result

def extract_with_grok(provider, model_name, raw_text, page_images):
    if not provider.client:
        raise RuntimeError("Grok client is not configured.")

    prompt = build_extraction_prompt(raw_text, len(page_images))
    content = [{"type": "text", "text": prompt}]

    for image in page_images:
        encoded = base64.b64encode(image).decode("utf-8")
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{encoded}"}
        })

    response = provider.client.chat.completions.create(
        model=model_name,
        messages=[
            {"role": "system", "content": "Extract exam questions exactly. Return only valid JSON matching the schema."},
            {"role": "user", "content": content}
        ],
        response_format={"type": "json_object"}
    )

    if not response.choices:
        raise RuntimeError("Grok returned no choices.")

    text = response.choices[0].message.content
    if not text:
        raise RuntimeError("Grok returned empty response.")

    result = QuizData.model_validate_json(clean_json_string(text))
    return result

# ============================================================
# PROCESSING PIPELINE
# ============================================================

def validate_extraction(data):
    valid_questions = []
    for question in data.mcqs:
        question.question = (question.question or "").strip()
        question.options = [
            str(opt).strip() for opt in question.options if opt and str(opt).strip()
        ]
        if question.question and len(question.options) >= 2:
            valid_questions.append(question)

    data.mcqs = valid_questions
    return data

def process_chunk_with_ai(chat_id, raw_text, images, page_range):
    errors = []
    for provider in get_available_providers():
        available_models = provider.get_models()

        for model_name in available_models:
            send_ai_status(chat_id, f"{provider.name} [{model_name}]", page_range, "Processing")

            for attempt in range(1, MAX_PROVIDER_RETRIES + 1):
                try:
                    if provider.provider_type == "gemini":
                        data = extract_with_gemini(provider, model_name, raw_text, images)
                    else:
                        data = extract_with_grok(provider, model_name, raw_text, images)

                    data = validate_extraction(data)
                    if not data.mcqs:
                        raise RuntimeError("No questions extracted from chunk.")

                    send_ai_status(chat_id, f"{provider.name} ({model_name})", page_range, "Completed")
                    return data

                except Exception as error:
                    errors.append(f"{provider.name} ({model_name}): {error}")

                    if is_quota_error(error):
                        send_ai_status(chat_id, provider.name, page_range, "Switching", "Quota/Rate limit reached.")
                        break

                    if is_model_error(error):
                        break

                    if is_temporary_error(error) and attempt < MAX_PROVIDER_RETRIES:
                        time.sleep(attempt * 2)
                        continue

                    break

    raise RuntimeError("All auto-discovered AI providers and models failed:\n\n" + "\n".join(errors))

def extract_pdf_chunks(chat_id, downloaded_file):
    all_questions = []
    all_answer_keys = []

    with pymupdf.open(stream=downloaded_file, filetype="pdf") as document:
        total_pages = len(document)

        bot.send_message(
            chat_id,
            f"📄 PDF loaded\n\nTotal pages: <b>{total_pages}</b>\n\nStarting extraction...",
            parse_mode="HTML"
        )

        for start in range(0, total_pages, PAGES_PER_CHUNK):
            end = min(start + PAGES_PER_CHUNK, total_pages)
            page_range = f"{start + 1}-{end}"
            raw_text = ""
            page_images = []

            for page_index in range(start, end):
                page = document[page_index]
                raw_text += page.get_text() + "\n"
                page_images.append(render_page_image(page))

            bot.send_message(chat_id, f"🔎 Processing pages:\n<b>{page_range}</b>", parse_mode="HTML")

            data = process_chunk_with_ai(chat_id, raw_text, page_images, page_range)
            all_questions.extend(data.mcqs)
            all_answer_keys.extend(data.answer_keys)

            time.sleep(REQUEST_DELAY)

    return all_questions, all_answer_keys

# ============================================================
# ANSWER ORGANIZATION & VALIDATION
# ============================================================

def index_to_letter(index):
    letters = ["A", "B", "C", "D", "E", "F", "G", "H"]
    if isinstance(index, int) and 0 <= index < len(letters):
        return letters[index]
    return "Unknown"

def group_into_mini_exams(items):
    groups = []
    current = []
    last_number = None

    for item in items:
        number = item.question_number
        if current and number == 1 and last_number != 1:
            groups.append(current)
            current = []

        current.append(item)
        last_number = number

    if current:
        groups.append(current)
    return groups

def attach_official_answers(exam_groups, key_groups):
    validation = []
    for exam_index, exam in enumerate(exam_groups, start=1):
        answer_map = {}
        if exam_index <= len(key_groups):
            answer_map = {entry.question_number: entry.correct_index for entry in key_groups[exam_index - 1]}

        exam_report = []
        for question in exam:
            number = question.question_number
            exam_report.append({
                "question": question,
                "answer_found": number in answer_map,
                "official_answer": answer_map.get(number)
            })
        validation.append(exam_report)
    return validation

def create_validation_report(validation_data):
    lines = ["🔍 <b>Extraction Validation Report</b>\n"]
    for exam_number, exam in enumerate(validation_data, start=1):
        lines.append(f"\n📘 <b>Mini-Exam {exam_number}</b>\n")
        for item in exam:
            question = item["question"]
            q_status = "✅" if question.question.strip() else "❌"
            o_status = "✅" if len(question.options) >= 2 else "❌"

            lines.append(f"<b>Q{question.question_number}</b>\nQuestion: {q_status} | Options: {o_status}\n")
            if item["answer_found"]:
                letter = index_to_letter(item["official_answer"])
                lines.append(f"Answer key: ✅ (<b>{letter}</b>)\n")
            else:
                lines.append("Answer key: ⚠️ Not detected\n")

    return "\n".join(lines)

def prepare_quiz_questions(validation_data):
    exams = []
    for exam in validation_data:
        questions = []
        for item in exam:
            question = item["question"]
            questions.append({
                "number": question.question_number,
                "question": question.question,
                "options": question.options,
                "correct_index": item["official_answer"]
            })
        exams.append(questions)
    return exams

def validate_complete_extraction(questions, answer_keys):
    question_groups = group_into_mini_exams(questions)
    key_groups = group_into_mini_exams(answer_keys)
    validation_data = attach_official_answers(question_groups, key_groups)

    quiz_data = prepare_quiz_questions(validation_data)
    report = create_validation_report(validation_data)
    return quiz_data, report

# ============================================================
# TELEGRAM POLLS
# ============================================================

def send_exam_polls(chat_id, exams):
    total_questions = sum(len(exam) for exam in exams)

    bot.send_message(
        chat_id,
        f"📘 Exam generation complete!\n\nQuestions found: <b>{total_questions}</b>\nSending quiz polls...",
        parse_mode="HTML"
    )

    for exam_number, exam in enumerate(exams, start=1):
        if len(exams) > 1:
            bot.send_message(chat_id, f"📘 <b>Mini-Exam {exam_number}</b>", parse_mode="HTML")

        for question in exam:
            question_text = f"Q{question['number']}: {question['question']}"[:300]
            options = [str(option)[:100] for option in question["options"]]

            if len(options) < 2:
                continue

            correct_idx = question.get("correct_index")
            has_valid_answer = isinstance(correct_idx, int) and 0 <= correct_idx < len(options)

            try:
                if has_valid_answer:
                    bot.send_poll(
                        chat_id=chat_id,
                        question=question_text,
                        options=options,
                        type="quiz",
                        correct_option_id=correct_idx,
                        is_anonymous=False
                    )
                else:
                    bot.send_poll(
                        chat_id=chat_id,
                        question=question_text,
                        options=options,
                        type="regular",
                        is_anonymous=False
                    )

                time.sleep(POLL_DELAY)

            except Exception as error:
                bot.send_message(chat_id, f"⚠️ Failed sending Q{question['number']}\n{error}")

# ============================================================
# ASYNCHRONOUS WORKER
# ============================================================

def process_pdf_async(chat_id, downloaded_file):
    try:
        questions, answer_keys = extract_pdf_chunks(chat_id, downloaded_file)

        if not questions:
            bot.send_message(chat_id, "❌ No MCQs detected.")
            return

        exams, report = validate_complete_extraction(questions, answer_keys)

        send_exam_polls(chat_id, exams)
        send_long_message(chat_id, report)

    except Exception as error:
        print(traceback.format_exc())
        try:
            bot.send_message(chat_id, f"❌ Processing failed.\n\nError:\n{error}")
        except Exception:
            print("Could not send Telegram error message.")

# ============================================================
# TELEGRAM HANDLERS
# ============================================================

@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    bot.reply_to(
        message,
        "👋 Welcome!\n\nSend me a PDF containing MCQs and I will convert it into interactive Telegram quiz polls."
    )

@bot.message_handler(content_types=["document"])
def handle_pdf(message):
    chat_id = message.chat.id
    filename = message.document.file_name or ""

    if not filename.lower().endswith(".pdf"):
        bot.send_message(chat_id, "❌ Please send a PDF file.")
        return

    bot.send_message(chat_id, "📄 PDF received. Processing locally...")

    try:
        file_info = bot.get_file(message.document.file_id)
        downloaded_file = bot.download_file(file_info.file_path)

        threading.Thread(
            target=process_pdf_async,
            args=(chat_id, downloaded_file),
            daemon=True
        ).start()

    except Exception as error:
        bot.send_message(chat_id, f"❌ Could not download file.\n{error}")

# ============================================================
# FLASK WEBHOOK ROUTES
# (Render is a web-service host: it expects your app to listen
# on $PORT and respond to HTTP requests. Telegram pushes updates
# to WEBHOOK_PATH instead of us polling for them.)
# ============================================================

@app.route(WEBHOOK_PATH, methods=["POST"])
def telegram_webhook():
    if request.headers.get("content-type") != "application/json":
        abort(403)

    json_data = request.get_data().decode("utf-8")
    update = telebot.types.Update.de_json(json_data)
    bot.process_new_updates([update])
    return "", 200

@app.route("/", methods=["GET", "HEAD"])
def health_check():
    # This is the route UptimeRobot (or any uptime pinger) should hit
    # every 5-10 minutes to keep the free Render service from sleeping.
    return "Bot is alive.", 200

def configure_webhook():
    bot.remove_webhook()
    time.sleep(1)

    if not RENDER_EXTERNAL_URL:
        print("⚠️ RENDER_EXTERNAL_URL not set — skipping webhook registration "
              "(expected when running locally; use polling for local testing instead).")
        return

    webhook_url = f"{RENDER_EXTERNAL_URL}{WEBHOOK_PATH}"
    bot.set_webhook(url=webhook_url)
    print(f"🚀 Webhook registered at {webhook_url}")

# Configure the webhook once at import time, so it's set whether this
# module is run directly or launched via gunicorn.
configure_webhook()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
