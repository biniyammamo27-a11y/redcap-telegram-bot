import os
import json
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests
from PIL import Image
from google import genai
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

# ==========================================
# 1. ቁልፎችን ከ Render Environment Variables መውሰድ
# ==========================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
REDCAP_API_TOKEN = os.environ.get("REDCAP_API_TOKEN")

REDCAP_API_URL = "https://cbs.ephi.gov.et/redcap/api/"
DATA_ACCESS_GROUP = "add11"

client = genai.Client(api_key=GEMINI_API_KEY)

# የመጨረሻውን የታካሚ Serial Number (record_id) ለማስታወስ
USER_LAST_RECORD = {}

# ==========================================
# 2. ከ REDCap API በቀጥታ Data Dictionary (Sections A-K) ማምጣት
# ==========================================
def fetch_redcap_metadata():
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
                if form_name.startswith("l_") or field_type == "descriptive":
                    continue
                var_name = f.get("field_name", "")
                label = f.get("field_label", "").replace("\n", " ").strip()
                choices = f.get("select_choices_or_calculations", "").strip()
                if choices:
                    schema_lines.append(f"[{form_name}] {var_name} ({field_type}) | {label} | Choices: {choices}")
                else:
                    schema_lines.append(f"[{form_name}] {var_name} ({field_type}) | {label}")
            print(f"✅ {len(schema_lines)} የ REDCap ፊልዶች (Sections A-K) ተጭነዋል።")
            return "\n".join(schema_lines)
    except Exception as e:
        print(f"⚠️ Metadata ማምጣት አልተቻለም፦ {e}")
    return "Use standard Ethiopia HIV Case Report Form (Sections A to K) REDCap variable names."

SCHEMA_TEXT = fetch_redcap_metadata()

def get_next_record_id():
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
            nums = []
            for rec in records:
                rid = str(rec.get("record_id", ""))
                digits = "".join(filter(str.isdigit, rid))
                if digits:
                    nums.append(int(digits))
            return str(max(nums) + 1) if nums else "1"
    except Exception:
        pass
    return "1"

BASE_PROMPT = f"""
You are an expert medical data entry assistant for the Ethiopia HIV Case Reporting Surveillance form (REDCap PID 13).
Analyze the provided paper form image carefully. This form has 2 pages:
- Page 1 contains Sections A, B, C, D, and Section E (Questions 1 to 6). Look at the top of Page 1 for "HIV Case Report Serial Number" (`record_id`) and "HIV CS ID" (`ephi_cbs_id`).
- Page 2 contains Section E (Questions 7 to 12) through Section K.

RULES FOR EXTRACTION:
1. Extract ALL handwritten text, dates (keep E.C. dates in dd/mm/yyyy format), numbers, and ALL circled, ticked (✓), or marked choices.
2. Match each answered question to its exact REDCap `field_name` from the Data Dictionary below.
3. For `radio`, `dropdown`, and `yesno` fields, return ONLY the coded numeric/string key (e.g., "1", "2", "10").
4. For `checkbox` fields (like `oi`), return the extended REDCap format `variable___code` set to `"1"` for every checked/circled option (e.g., `"oi___5": "1"`).
5. Pay special attention to conditional fields (Region -> Zone -> Woreda -> Town/Facility). Match the exact numeric code for the written Region, Zone, Woreda, and Health Facility.
6. Omit any field that is blank, unanswered, or not visible on this page.
7. Return ONLY a raw, valid JSON object with no markdown formatting or explanation.

REDCAP DATA DICTIONARY (SECTIONS A TO K):
{SCHEMA_TEXT}
"""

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
        "ሰላም! የ HIV Case Report ፎርም ገጾችን (ገጽ 1፡ A–E 1-6 እና ገጽ 2፡ E 7–K) ፎቶ አንስተው ይላኩልኝ።\n"
        "📌 መጀመሪያ ገጽ 1ን ይላኩ፣ ቀጥለው ገጽ 2ን ሲልኩ በራሱ ከገጽ 1 ጋር ያገናኘዋል!"
    )

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    status_msg = await update.message.reply_text("⏳ ፎቶውን በጥልቀት እያነበብኩ ነው... እባክዎ ትንሽ ይጠብቁ።")
    photo_path = f"temp_{update.message.message_id}.jpg"
    
    try:
        photo_file = await update.message.photo[-1].get_file()
        await photo_file.download_to_drive(photo_path)
        
        img = Image.open(photo_path)
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[img, BASE_PROMPT]
        )
        
        raw_text = response.text.strip().removeprefix("```json").removesuffix("```").strip()
        extracted_data = json.loads(raw_text)
        extracted_data["redcap_data_access_group"] = DATA_ACCESS_GROUP
        
        # ገጽ 1 መሆኑን ወይም ገጽ 2 መሆኑን መለየት
        is_page_1 = any(k in extracted_data for k in ["first_name", "father_name", "ephi_cbs_id", "region_birth", "sex"])
        
        if update.message.caption and update.message.caption.strip():
            record_id = update.message.caption.strip()
        elif "record_id" in extracted_data and extracted_data["record_id"]:
            record_id = str(extracted_data["record_id"]).strip()
        elif not is_page_1 and user_id in USER_LAST_RECORD:
            # ገጽ 2 ከሆነ የገጽ 1ን Serial Number በራሱ ይጠቀማል
            record_id = USER_LAST_RECORD[user_id]
        else:
            # ገጽ 1 ሆኖ Serial Number ካልታየ አዲስ ተከታታይ ቁጥር ይሰጠዋል
            record_id = get_next_record_id()
            
        extracted_data["record_id"] = record_id
        USER_LAST_RECORD[user_id] = record_id

        payload = {
            "token": REDCAP_API_TOKEN,
            "content": "record",
            "action": "import",
            "format": "json",
            "type": "flat",
            "overwriteBehavior": "normal",
            "forceAutoNumber": "false",
            "data": json.dumps([extracted_data]),
            "returnContent": "count",
            "returnFormat": "json"
        }
        
        r = requests.post(REDCAP_API_URL, data=payload, timeout=30)
        
        if r.status_code == 200 and "count" in r.text:
            field_count = len(extracted_data) - 2
            page_label = "ገጽ 1 (Sections A–E 1-6)" if is_page_1 else "ገጽ 2 (Sections E 7–K)"
            next_step = "👉 አሁን ገጽ 2ን (E 7–K) ፎቶ አንስተው ይላኩ፤ በራሱ ከዚህ ጋር ያገናኘዋል።" if is_page_1 else "🎉 የዚህ ታካሚ ሙሉ ፎርም ተጠናቋል! አዲስ ታካሚ ለመጀመር ቀጣዩን ገጽ 1 ይላኩ።"
            
            await status_msg.edit_text(
                f"✅ {page_label} በተሳካ ሁኔታ ወደ REDCap (add11) ገብቷል!\n"
                f"📌 Serial Number: {record_id}\n"
                f"📊 የተሞሉ ፊልዶች ብዛት: {field_count}\n\n"
                f"{next_step}"
            )
        else:
            await status_msg.edit_text(f"⚠️ REDCap ስህተት አሳይቷል፦\n{r.text}")

    except Exception as e:
        await status_msg.edit_text(f"❌ ስህተት ተፈጥሯል፦ {str(e)}")
    finally:
        if os.path.exists(photo_path):
            os.remove(photo_path)

def main():
    threading.Thread(target=start_health_server, daemon=True).start()
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    print("ቦቱ ገጽ 1 (A-E 1-6) እና ገጽ 2 (E 7-K) ለማንበብ ዝግጁ ነው...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()

