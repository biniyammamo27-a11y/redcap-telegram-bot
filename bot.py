import os
import json
import time
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests
from PIL import Image
from google import genai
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
    "You are a forensic-level medical data entry specialist for the Ethiopia HIV Case Reporting Surveillance form (REDCap PID 13).\n"
    "Examine the handwritten English text, numbers, dates, circled options, and ticked (✓ / X) checkboxes with 100% precision.\n\n"
    "STRICT RULES:\n"
    "1. HANDWRITTEN TEXT & NAMES: Read every handwritten English letter carefully (do not guess or autocorrect Ethiopian names; transcribe exact letters written in pen).\n"
    "2. DATES (CRITICAL): Copy EVERY written date EXACTLY as written on the paper (e.g., if written 12/04/2018, output '12/04/2018' or '12-04-2018' matching the field format). NEVER convert Ethiopian Calendar (E.C.) dates to Gregorian!\n"
    "3. TICKS (✓) & CIRCLES (O): Look closely at every radio/checkbox option. Only select an option if there is a clear pen tick (✓), X, dot, or circle on it. Map it to the exact numeric code from Choices.\n"
    "4. CHECKBOXES: For checkbox fields (e.g., `oi`), return `field___code: '1'` ONLY for ticked options.\n"
    "5. DO NOT HALLUCINATE: If a box or line is blank or has no pen mark, DO NOT include it in the JSON. Never extract printed headers like '≥ 15' or '< 15'.\n"
    "6. Do NOT include `record_id` in the JSON.\n"
    "7. Return ONLY raw JSON without markdown.\n\n"
    "REDCAP DATA DICTIONARY:\n" + SCHEMA_TEXT
)

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"REDCap Pro Verification Bot is Running")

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

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "ሰላም! የ HIV Case Report ፎርም ፎቶ አንስተው ይላኩልኝ።\n"
        "📌 ቦቱ ያነበበውን መረጃ መጀመሪያ ያሳይዎታል፤ እርስዎ '✅ አስገባ' ሲሉት ብቻ ወደ REDCap (add11) ያስገባል!\n"
        "💡 ጥራቱ እንዳይቀንስ በ 📎 (Clip) -> File አድርገው ይላኩ።"
    )
async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    status_msg = await update.message.reply_text("⏳ በእስክሪብቶ የተጻፈውን እያነበብኩ ነው... እባክዎ ትንሽ ይጠብቁ።")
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
                        contents=[img, BASE_PROMPT]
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

        section_a_markers = ["first_name", "father_name", "mother_name", "ephi_cbs_id", "region_birth"]
        is_first_part = any(k in cleaned_data for k in section_a_markers)

        if update.message.caption and update.message.caption.strip():
            record_id = update.message.caption.strip()
        elif not is_first_part and user_id in USER_LAST_RECORD:
            record_id = USER_LAST_RECORD[user_id]
        elif not is_first_part:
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

        # ለተጠቃሚው የሚታይ የማረጋገጫ ዝርዝር ማዘጋጀት
        preview_lines = []
        for k, v in cleaned_data.items():
            if k == "record_id" or k.endswith("_complete"):
                continue
            label = FIELD_LABELS.get(k, k)
            display_val = FIELD_CHOICES.get(k, {}).get(v, v)
            preview_lines.append(f"• {label}: {display_val}")

        preview_text = "\n".join(preview_lines[:25])
        if len(preview_lines) > 25:
            preview_text += f"\n... እና ሌሎች {len(preview_lines) - 25} ፊልዶች"

        PENDING_SUBMISSIONS[user_id] = {
            "data": cleaned_data,
            "record_id": record_id,
            "is_first_part": is_first_part
        }

        keyboard = [
            [
                InlineKeyboardButton("✅ አስገባ (Confirm)", callback_data="confirm_submit"),
                InlineKeyboardButton("❌ ሰርዝ (Cancel)", callback_data="cancel_submit")
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        await status_msg.edit_text(
            f"📋 የተነበበውን መረጃ ያረጋግጡ (Serial: {record_id})፦\n\n"
            f"{preview_text}\n\n"
            f"ትክክል ከሆነ ከታች '✅ አስገባ' የሚለውን ይጫኑ፦",
            reply_markup=reply_markup
        )

    except Exception as e:
        await status_msg.edit_text(f"❌ ስህተት ተፈጥሯል፦ {str(e)}")
    finally:
        if os.path.exists(photo_path):
            os.remove(photo_path)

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
        is_first_part = submission["is_first_part"]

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
            next_msg = (
                f"👉 አሁን ቀጣዩን ገጽ (Section E 7–K) ይላኩ፤ በራሱ `{record_id}` ላይ ይጨምረዋል።"
                if is_first_part else
                f"🎉 የ `{record_id}` ሙሉ ፎርም ተጠናቋል (Complete ሆኗል)!"
            )
            await query.edit_message_text(
                f"✅ በተሳካ ሁኔታ ወደ REDCap (add11) ገብቷል!\n"
                f"📌 Serial Number: {record_id}\n"
                f"🟢 ሁኔታ: Complete\n\n{next_msg}"
            )
        else:
            await query.edit_message_text(f"⚠️ REDCap ስህተት አሳይቷል፦\n{r.text}")

threading.Thread(target=start_health_server, daemon=True).start()
app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
app.add_handler(CommandHandler("start", start))
app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_photo))
app.add_handler(CallbackQueryHandler(button_callback))
print("ቦቱ ከማረጋገጫ ቁልፍ ጋር ዝግጁ ነው...")
app.run_polling(drop_pending_updates=True)
