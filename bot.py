import os
import json
import time
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests
from PIL import Image
from google import genai
from google.genai import types
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters, ContextTypes

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
REDCAP_API_TOKEN = os.environ.get("REDCAP_API_TOKEN")

REDCAP_API_URL = "https://" + "cbs.ephi.gov.et" + "/redcap/api/"

gemini_client = genai.Client(api_key=GEMINI_API_KEY)
USER_LAST_RECORD = {}
PENDING_SUBMISSIONS = {}
NUMERIC_FIELDS = set()
ALL_FORMS = set()
FIELD_LABELS = {}
FIELD_CHOICES = {}

def fetch_redcap_metadata():
    global NUMERIC_FIELDS, ALL_FORMS, FIELD_LABELS, FIELD_CHOICES
    try:
        payload = {
            "token": REDCAP_API_TOKEN,
            "content": "metadata",
            "format": "json",
            "returnFormat": "json"
        }
        r = requests.post(REDCAP_API_URL, data=payload, timeout=30)
        if r.status_code == 200:
            fields = r.json()
            schema_lines = []
            for f in fields:
                form_name = f.get("form_name", "")
                field_type = f.get("field_type", "")
                val_type = f.get("text_validation_type_or_show_slider_number", "")
                var_name = f.get("field_name", "")
                label = f.get("field_label", "").replace("\n", " ").strip()
                choices = f.get("select_choices_or_calculations", "").strip()

                FIELD_LABELS[var_name] = label[:45]
                if val_type in ["integer", "number"]:
                    NUMERIC_FIELDS.add(var_name)

                if form_name.startswith("l_") or field_type == "descriptive":
                    continue
                ALL_FORMS.add(form_name)

                if choices:
                    FIELD_CHOICES[var_name] = {}
                    for item in choices.split("|"):
                        if "," in item:
                            k, v = item.split(",", 1)
                            FIELD_CHOICES[var_name][k.strip()] = v.strip()
                    schema_lines.append(f"[{form_name}] {var_name} ({field_type}) | {label} | Choices: {choices}")
                else:
                    schema_lines.append(f"[{form_name}] {var_name} ({field_type}) | {label}")
            print(f"✅ {len(schema_lines)} የ REDCap ፊልዶች ተጭነዋል።")
            return "\n".join(schema_lines)
    except Exception as e:
        print(f"⚠️ Metadata error: {e}")
    return "Use standard Ethiopia HIV Case Report Form (Sections A to K) REDCap variable names."

SCHEMA_TEXT = fetch_redcap_metadata()
def get_next_serial_number():
    prefix = "425-"
    last_num = 711
    try:
        payload = {
            "token": REDCAP_API_TOKEN,
            "content": "record",
            "format": "json",
            "type": "flat",
            "fields": "record_id",
            "returnFormat": "json"
        }
        r = requests.post(REDCAP_API_URL, data=payload, timeout=20)
        if r.status_code == 200:
            records = r.json()
            for rec in records:
                rid = str(rec.get("record_id", "")).strip()
                if rid.startswith(prefix):
                    suffix = rid[len(prefix):]
                    if suffix.isdigit():
                        val = int(suffix)
                        if val > last_num:
                            last_num = val
    except Exception as e:
        print(f"⚠️ Record fetch error: {e}")
    return f"{prefix}{last_num + 1}"

BASE_PROMPT = (
    "You are a zero-guessing, forensic-level medical data entry assistant for the Ethiopia HIV Case Reporting Surveillance form (REDCap PID 13).\n"
    "The user is sending zoomed-in photos in 5 specific chunks: (1) Sections A-C, (2) Sections D-E1-6, (3) Sections E7-F, (4) Sections G-I, or (5) Sections J-K.\n\n"
    "STRICT ANTI-HALLUCINATION & ACCURACY RULES:\n"
    "1. ZERO GUESSING: Extract ONLY what is visibly written in pen or clearly ticked (✓ / X) / circled (O) in THIS specific cropped photo. If a field is not in this photo or is blank, DO NOT include it.\n"
    "2. EXACT PEN TRANSCRIPTION: Read every handwritten English letter and number carefully without autocorrecting Ethiopian names.\n"
    "3. EXACT DATES (E.C.): Copy written dates (e.g., 12/04/2018) verbatim as written on the paper. NEVER convert to Gregorian.\n"
    "4. TICKS & CIRCLES: Map ticked/circled options strictly to their numeric key from Choices. For checkboxes (e.g., `oi`), return `field___code: '1'` ONLY for ticked options.\n"
    "5. Do NOT include `record_id` in the JSON. Return ONLY raw valid JSON.\n\n"
    "REDCAP DATA DICTIONARY:\n" + SCHEMA_TEXT
)

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"REDCap 5-Chunk Precision Bot is Running")

def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()
def resolve_dropdown_code(field_name, raw_val):
    if field_name not in FIELD_CHOICES:
        return raw_val
    choices_dict = FIELD_CHOICES[field_name]
    if raw_val in choices_dict:
        return raw_val
    for k, v in choices_dict.items():
        if raw_val.lower() == v.lower() or raw_val.lower() in v.lower():
            return k
    return None

def build_preview_message(user_id):
    sub = PENDING_SUBMISSIONS[user_id]
    cleaned_data = sub["data"]
    record_id = sub["record_id"]
    
    keys_order = [k for k in cleaned_data.keys() if k != "record_id" and not k.endswith("_complete")]
    sub["keys_order"] = keys_order
    
    preview_lines = list()
    for idx, k in enumerate(keys_order, start=1):
        v = cleaned_data[k]
        label = FIELD_LABELS.get(k, k)
        display_val = FIELD_CHOICES.get(k, {}).get(v, v)
        preview_lines.append(f"{idx}. {label}: {display_val}")
        
    preview_text = "\n".join(preview_lines) if preview_lines else "⚠️ ምንም የተሞላ ፊልድ አልተገኘም።"
    
    keyboard = [
        [
            InlineKeyboardButton("✅ አስገባ (Confirm)", callback_data="confirm_submit"),
            InlineKeyboardButton("❌ ሰርዝ (Cancel)", callback_data="cancel_submit")
        ]
    ]
    text = (
        f"📋 የተነበበውን መረጃ ያረጋግጡ (Serial: {record_id})፦\n\n"
        f"{preview_text}\n\n"
        f"✏️ የተሳሳተ ካለ ቁጥሩን ጠቅሰው ያርሙ (ለምሳሌ፡ 2 = Abebe ብለው ይላኩ)፤\n"
        f"ትክክል ከሆነ '✅ አስገባ' የሚለውን ይጫኑ፦"
    )
    return text, InlineKeyboardMarkup(keyboard)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "ሰላም! ፎርሙን በ 5 ቅርብ ፎቶዎች ከፋፍለው ይላኩልኝ፦\n"
        "1️⃣ Sections A – C\n"
        "2️⃣ Sections D – E (1–6)\n"
        "3️⃣ Sections E (7–12) – F\n"
        "4️⃣ Sections G – I\n"
        "5️⃣ Sections J – K\n\n"
        "✏️ ቦቱ ያነበበውን ሲያሳይዎት የተሳሳተ ካለ ቁጥሩን ጠቅሰው (ለምሳሌ 1 = Abebe) ማረም ይችላሉ!"
    )

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    status_msg = await update.message.reply_text("⏳ ቅርብ ፎቶውን በጥንቃቄ እያነበብኩ ነው... እባክዎ ትንሽ ይጠብቁ።")
    photo_path = f"temp_{update.message.message_id}.jpg"

    try:
        if update.message.document:
            photo_file = await update.message.document.get_file()
        else:
            photo_file = await update.message.photo[-1].get_file()
        await photo_file.download_to_drive(photo_path)

        response = None
        last_error = ""
        with Image.open(photo_path) as img:
            for model_name in ["gemini-2.5-flash", "gemini-3.5-flash-lite"]:
                try:
                    response = gemini_client.models.generate_content(
                        model=model_name,
                        contents=[img, BASE_PROMPT],
                        config=types.GenerateContentConfig(temperature=0.0)
                    )
                    break
                except Exception as err:
                    last_error = str(err)
                    time.sleep(2)

        if not response:
            await status_msg.edit_text(f"⚠️ የ AI ስህተት፦ {last_error[:200]}")
            return

        raw_text = response.text.strip()
        if raw_text.startswith("```"):
            raw_text = raw_text.strip("`").removeprefix("json").strip()
        extracted_data = json.loads(raw_text)
        extracted_data.pop("record_id", None)

        cleaned_data = {}
        for k, v in extracted_data.items():
            val_str = str(v).strip()
            if not val_str:
                continue
            if k in NUMERIC_FIELDS:
                digits_only = "".join(filter(str.isdigit, val_str))
                if digits_only:
                    cleaned_data[k] = digits_only
            else:
                resolved = resolve_dropdown_code(k, val_str)
                if resolved is not None:
                    cleaned_data[k] = resolved

        section_ac_markers = ["first_name", "father_name", "mother_name", "ephi_cbs_id", "region_birth"]
        is_chunk_1 = any(k in cleaned_data for k in section_ac_markers)

        if update.message.caption and update.message.caption.strip():
            record_id = update.message.caption.strip()
        elif not is_chunk_1 and user_id in USER_LAST_RECORD:
            record_id = USER_LAST_RECORD[user_id]
        elif not is_chunk_1:
            last_created = get_next_serial_number()
            prefix, num = last_created.split("-")
            record_id = f"{prefix}{int(num) - 1}"
        else:
            record_id = get_next_serial_number()

        if not record_id.startswith("425-"):
            record_id = get_next_serial_number()

        cleaned_data["record_id"] = record_id
        for form_name in ALL_FORMS:
            cleaned_data[f"{form_name}_complete"] = "2"

        PENDING_SUBMISSIONS[user_id] = {
            "data": cleaned_data,
            "record_id": record_id,
            "is_chunk_1": is_chunk_1
        }

        text, reply_markup = build_preview_message(user_id)
        await status_msg.edit_text(text, reply_markup=reply_markup)

    except Exception as e:
        await status_msg.edit_text(f"❌ ስህተት ተፈጥሯል፦ {str(e)}")
    finally:
        if os.path.exists(photo_path):
            os.remove(photo_path)
async def handle_edit_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    msg_text = update.message.text.strip()
    lower_msg = msg_text.lower()

    if "edit" in lower_msg and "=" not in msg_text:
        parts = lower_msg.replace("edit", "").strip().split()
        target_id = parts[0].upper() if parts else ""
        if not target_id.startswith("425-"):
            await update.message.reply_text("ℹ️ የገባ መረጃን ለማረም Serial Number ጠቅሰው ይላኩ (ለምሳሌ፡ `425-717 edit`)።")
            return

        status = await update.message.reply_text(f"⏳ `{target_id}` ን ከ REDCap እያመጣሁ ነው...")
        payload = {
            "token": REDCAP_API_TOKEN,
            "content": "record",
            "format": "json",
            "type": "flat",
            "records[0]": target_id,
            "returnFormat": "json"
        }
        r = requests.post(REDCAP_API_URL, data=payload, timeout=30)
        if r.status_code == 200 and r.text.strip().startswith("["):
            records = r.json()
            if not records:
                await status.edit_text(f"❌ `{target_id}` በ REDCap ውስጥ አልተገኘም።")
                return
            rec_data = {k: str(v).strip() for k, v in records[0].items() if str(v).strip() != ""}
            rec_data["record_id"] = target_id
            PENDING_SUBMISSIONS[user_id] = {
                "data": rec_data,
                "record_id": target_id,
                "is_chunk_1": False
            }
            text, reply_markup = build_preview_message(user_id)
            await status.edit_text(text, reply_markup=reply_markup)
        else:
            await status.edit_text(f"⚠️ ከ REDCap ማምጣት አልተቻለም፦\n{r.text}")
        return

    if user_id not in PENDING_SUBMISSIONS or "=" not in msg_text:
        return

    sub = PENDING_SUBMISSIONS[user_id]
    keys_order = sub.get("keys_order", list())

    raw_items = [item.strip() for line in msg_text.splitlines() for item in line.split(",") if "=" in item]
    edited_nums = list()

    for item in raw_items:
        left, right = item.split("=", 1)
        idx_str = left.strip()
        new_val = right.strip()

        if not idx_str.isdigit():
            continue

        idx = int(idx_str) - 1
        if 0 <= idx < len(keys_order):
            field_key = keys_order[idx]
            if field_key == "sex":
                if new_val.upper() == "M":
                    new_val = "Male"
                elif new_val.upper() == "F":
                    new_val = "Female"

            if field_key in NUMERIC_FIELDS:
                digits = "".join(filter(str.isdigit, new_val))
                sub["data"][field_key] = digits if digits else new_val
            else:
                resolved = resolve_dropdown_code(field_key, new_val)
                sub["data"][field_key] = resolved if resolved is not None else new_val
            edited_nums.append(str(idx + 1))

    if edited_nums:
        text, reply_markup = build_preview_message(user_id)
        joined = ", ".join(edited_nums)
        await update.message.reply_text(f"✏️ ቁጥር ({joined}) በአንድ ጊዜ ታርመዋል!\n\n{text}", reply_markup=reply_markup)

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    if query.data == "cancel_submit":
        PENDING_SUBMISSIONS.pop(user_id, None)
        await query.edit_message_text("❌ ተሰርዟል፤ ወደ REDCap አልገባም። ፎቶውን አጥርተው እንደገና ይላኩ።")
        return

    if query.data == "confirm_submit":
        submission = PENDING_SUBMISSIONS.pop(user_id, None)
        if not submission:
            await query.edit_message_text("⚠️ መረጃው ጊዜው አልፎበታል። እባክዎ ፎቶውን እንደገና ይላኩ።")
            return

        cleaned_data = submission["data"]
        record_id = submission["record_id"]

        payload = {
            "token": REDCAP_API_TOKEN,
            "content": "record",
            "action": "import",
            "format": "json",
            "type": "flat",
            "overwriteBehavior": "normal",
            "forceAutoNumber": "false",
            "data": json.dumps([cleaned_data]),
            "returnContent": "ids",
            "returnFormat": "json"
        }

        r = requests.post(REDCAP_API_URL, data=payload, timeout=30)
        if r.status_code == 200 and record_id in r.text:
            USER_LAST_RECORD[user_id] = record_id
            await query.edit_message_text(
                f"✅ በተሳካ ሁኔታ ወደ `{record_id}` ገብቷል!\n"
                f"👉 ቀጣዩን ክፍል (Section) ፎቶ አንስተው ይላኩ፤ በራሱ እዚያው `{record_id}` ላይ ይጨምረዋል።"
            )
        else:
            await query.edit_message_text(f"⚠️ REDCap ስህተት አሳይቷል፦\n{r.text}")

threading.Thread(target=start_health_server, daemon=True).start()
app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
app.add_handler(CommandHandler("start", start))
app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_photo))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_edit_text))
app.add_handler(CallbackQueryHandler(button_callback))
print("ቦቱ ዝግጁ ነው...")
app.run_polling(drop_pending_updates=True)
