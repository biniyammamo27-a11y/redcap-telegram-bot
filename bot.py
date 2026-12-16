import os
import json
import time
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests
from PIL import Image
from google import genai
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
REDCAP_API_TOKEN = os.environ.get("REDCAP_API_TOKEN")

REDCAP_API_URL = "https://" + "cbs.ephi.gov.et" + "/redcap/api/"

gemini_client = genai.Client(api_key=GEMINI_API_KEY)
USER_LAST_RECORD = {}
NUMERIC_FIELDS = set()
ALL_FORMS = set()

def fetch_redcap_metadata():
    global NUMERIC_FIELDS, ALL_FORMS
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

                if val_type in ["integer", "number"]:
                    NUMERIC_FIELDS.add(var_name)

                if form_name.startswith("l_") or field_type == "descriptive":
                    continue
                ALL_FORMS.add(form_name)
                label = f.get("field_label", "").replace("\n", " ").strip()
                choices = f.get("select_choices_or_calculations", "").strip()
                if choices:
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
    "You are an expert, high-precision medical data entry assistant for the Ethiopia HIV Case Reporting Surveillance form (REDCap PID 13).\n"
    "Carefully inspect EVERY line, box, handwritten entry, circled option, and ticked (✓ / X) box on the paper form image.\n\n"
    "CRITICAL EXTRACTION INSTRUCTIONS:\n"
    "1. Section A (Client Identification) - EXTRACT EVERY SINGLE FILLED FIELD:\n"
    "   - Extract HIV CS ID (`ephi_cbs_id`) as a 5-digit number.\n"
    "   - Extract Full Name completely: First Name (`first_name`), Father's Name (`father_name`), Grand Father's Name (`grandfather_name`).\n"
    "   - Extract Mother's Name completely: Mother's First Name (`mother_name`), Mother's Father's Name (`mother_father_name`).\n"
    "   - Extract Place of Birth completely: Region (`region_birth`), Zone/Sub-city (match the region-specific zone variable like `zone_birth_addisababa`), Woreda, and Kebele.\n"
    "   - Extract Date of Birth (DOB in E.C. `dd/mm/yyyy`) and Age exactly as written on the paper.\n"
    "   - Extract Medical Record Number / MRN (match the exact MRN variable name in the Data Dictionary).\n"
    "   - Extract Mobile Phone Number (digits matching the phone field validation).\n"
    "2. Exact Transcription of Written Dates & Text:\n"
    "   - Copy ALL written dates (E.C. `dd/mm/yyyy`) and handwritten text/numbers accurately as written on the paper without altering them.\n"
    "3. Ticked (✓) & Circled (O) Choices:\n"
    "   - Look closely for ANY tick mark (✓), check mark, cross (X), or circle around an option or number.\n"
    "   - For `radio`, `dropdown`, and `yesno` fields, return ONLY the exact coded numeric/string value (e.g., '1', '2', '10') from the Choices list.\n"
    "   - For `checkbox` fields (like `oi`), return `variable___code: '1'` for EVERY ticked/circled choice (e.g., `oi___5: '1'`).\n"
    "4. Formatting Rules:\n"
    "   - NEVER extract printed table headers like '≥ 15' or '< 15' as values.\n"
    "   - Do NOT include `record_id` in your JSON output (the system assigns `425-712` automatically).\n"
    "   - Omit blank/unanswered fields.\n"
    "   - Return ONLY a raw, valid JSON object without markdown formatting.\n\n"
    "REDCAP DATA DICTIONARY (SECTIONS A TO K):\n" + SCHEMA_TEXT
)

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"REDCap Full A-K Bot is Running")

def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "ሰላም! የ HIV Case Report ፎርም ገጾችን ፎቶ አንስተው ይላኩልኝ።\n"
        "📌 Serial Number ከ 425-711 ቀጥሎ (425-712...) በራሱ እየሰጠ፣ Section A ሙሉ መረጃዎችንና Tick የተደረጉትን በትክክል ሞልቶ Complete (አረንጓዴ) ያደርጋል!"
    )

def resolve_dropdown_code(field_name, raw_val):
    if not SCHEMA_TEXT:
        return raw_val
    for line in SCHEMA_TEXT.splitlines():
        if f"] {field_name} (" in line and "| Choices:" in line:
            choices_part = line.split("| Choices:")[1].strip()
            valid_keys = {}
            for item in choices_part.split("|"):
                if "," in item:
                    k, v = item.split(",", 1)
                    k, v = k.strip(), v.strip()
                    valid_keys[k] = k
                    valid_keys[v.lower()] = k
            if raw_val in valid_keys:
                return valid_keys[raw_val]
            if raw_val.lower() in valid_keys:
                return valid_keys[raw_val.lower()]
            for label_lower, k in valid_keys.items():
                if raw_val.lower() in label_lower or label_lower in raw_val.lower():
                    return k
            return None
    return raw_val

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    status_msg = await update.message.reply_text("⏳ ፎቶውን በጥልቀት እያነበብኩ ነው... እባክዎ ትንሽ ይጠብቁ።")
    photo_path = f"temp_{update.message.message_id}.jpg"

    try:
        photo_file = await update.message.photo[-1].get_file()
        await photo_file.download_to_drive(photo_path)

        response = None
        with Image.open(photo_path) as img:
            for model_name in ["gemini-2.5-flash", "gemini-3.5-flash-lite"]:
                try:
                    response = gemini_client.models.generate_content(
                        model=model_name,
                        contents=[img, BASE_PROMPT]
                    )
                    break
                except Exception:
                    time.sleep(2)

        if not response:
            await status_msg.edit_text("⚠️ የ AI ሰርቨር አሁን ተጨናንቋል። እባክዎ ከ30 ሰከንድ በኋላ ፎቶውን እንደገና ይላኩ።")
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
        else:
            record_id = get_next_serial_number()

        if not record_id.startswith("425-"):
            record_id = get_next_serial_number()

        cleaned_data["record_id"] = record_id
        USER_LAST_RECORD[user_id] = record_id

        for form_name in ALL_FORMS:
            cleaned_data[f"{form_name}_complete"] = "2"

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
            filled_fields = len(cleaned_data) - len(ALL_FORMS) - 1
            next_step = (
                f"👉 ቀጣዩን የፎርሙን ክፍል (Section E 7–K) ፎቶ አንስተው ይላኩ፤ በራሱ `{record_id}` ላይ ይጨምረዋል።"
                if is_first_part else
                f"🎉 የ `{record_id}` ሙሉ ፎርም ተጠናቋል (Complete ሆኗል)! አዲስ ታካሚ ለመጀመር ቀጣዩን Section A ፎቶ ይላኩ።"
            )

            await status_msg.edit_text(
                f"✅ መረጃው በተሳካ ሁኔታ ወደ REDCap (add11) ገብቷል!\n"
                f"📌 Serial Number: {record_id}\n"
                f"📊 የተሞሉ ፊልዶች ብዛት: {filled_fields}\n"
                f"🟢 ሁኔታ (Status): Complete\n\n"
                f"{next_step}"
            )
        else:
            await status_msg.edit_text(f"⚠️ REDCap ስህተት አሳይቷል፦\n{r.text}")

    except Exception as e:
        await status_msg.edit_text(f"❌ ስህተት ተፈጥሯል፦ {str(e)}")
    finally:
        if os.path.exists(photo_path):
            os.remove(photo_path)

threading.Thread(target=start_health_server, daemon=True).start()
app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
app.add_handler(CommandHandler("start", start))
app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
print("ቦቱ 425-712 እየሰጠ Section A-K ሙሉ መረጃ ለማስገባት ዝግጁ ነው...")
app.run_polling(drop_pending_updates=True)
