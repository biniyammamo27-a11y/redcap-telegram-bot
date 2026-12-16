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

REDCAP_API_URL = "https://ephi.gov.et"
DATA_ACCESS_GROUP = "add11"

client = genai.Client(api_key=GEMINI_API_KEY)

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
                # Section L (read-only) እና descriptive ፊልዶችን ማስቀረት
                if form_name.startswith("l_") or field_type == "descriptive":
                    continue
                var_name = f.get("field_name", "")
                label = f.get("field_label", "").replace("\n", " ").strip()
                choices = f.get("select_choices_or_calculations", "").strip()
                if choices:
                    schema_lines.append(f"[{form_name}] {var_name} ({field_type}) | {label} | Choices: {choices}")
                else:
                    schema_lines.append(f"[{form_name}] {var_name} ({field_type}) | {label}")
            print(f"✅ {len(schema_lines)} የ REDCap ፊልዶች (Sections A-K) በተሳካ ሁኔታ ተጭነዋል።")
            return "\n".join(schema_lines)
    except Exception as e:
        print(f"⚠️ Metadata ማምጣት አልተቻለም፦ {e}")
    return "Use standard Ethiopia HIV Case Report Form (Sections A to K) REDCap variable names."

SCHEMA_TEXT = fetch_redcap_metadata()

BASE_PROMPT = f"""
You are an expert medical data entry assistant for the Ethiopia HIV Case Reporting Surveillance form (REDCap PID 13).
Analyze the provided paper form image carefully. Extract ALL handwritten text, dates (keep E.C. dates in dd/mm/yyyy format), numbers, and ALL circled, ticked (✓), or marked choices across Sections A through K.

RULES FOR EXTRACTION:
1. Match each answered question on the paper form to its exact REDCap `field_name` from the Data Dictionary below.
2. For `radio`, `dropdown`, and `yesno` fields, return ONLY the coded numeric/string key (e.g., "1", "2", "10").
3. For `checkbox` fields (like `oi`), return the extended REDCap format `variable___code` set to `"1"` for every checked/circled option (e.g., `"oi___5": "1"`).
4. Pay special attention to conditional fields (like Region -> Zone -> Woreda -> Town/Facility). Match the exact numeric code for the written Region, Zone, Woreda, and Health Facility.
5. Omit any field that is blank, unanswered, or not visible on this page.
6. Return ONLY a raw, valid JSON object with no markdown formatting or explanation.

REDCAP DATA DICTIONARY (SECTIONS A TO K):
{SCHEMA_TEXT}
"""

# Render Web Service እንዳይዘጋ Health Check Server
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
        "ሰላም! የ HIV Case Report ፎርም ገጾችን (ከ Section A እስከ K) ፎቶ አንስተው ይላኩልኝ።\n"
        "📌 ገጽ 2 ወይም 3 ሲልኩ ከታች (Caption ላይ) የመጀመሪያውን ገጽ Serial Number ጽፈው ይላኩ።"
    )

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status_msg = await update.message.reply_text("⏳ ፎቶውን በጥልቀት እያነበብኩ ነው (Sections A-K)... እባክዎ ትንሽ ይጠብቁ።")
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
        
        if "record_id" not in extracted_data or not extracted_data["record_id"]:
            if update.message.caption and update.message.caption.strip():
                extracted_data["record_id"] = update.message.caption.strip()
            else:
                await status_msg.edit_text(
                    "❌ በዚህ ገጽ ላይ የፎርሙ መለያ ቁጥር (Serial Number / record_id) አልተገኘም።\n"
                    "👉 ገጽ 2 ወይም 3 ከሆነ፣ ፎቶውን ሲልኩ ከታች (Caption ላይ) የመጀመሪያውን ገጽ Serial Number ጽፈው ይላኩት።"
                )
                return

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
            await status_msg.edit_text(
                f"✅ በተሳካ ሁኔታ ወደ REDCap (add11) ገብቷል!\n"
                f"📌 Serial Number: {extracted_data.get('record_id')}\n"
                f"📊 የተሞሉ ፊልዶች ብዛት: {field_count}\n"
                f"💡 ቀጣይ ገጽ ካለ ከታች (Caption ላይ) `{extracted_data.get('record_id')}` ብለው ጽፈው ፎቶውን ይላኩ።"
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
    print("ቦቱ ከ A እስከ K ያሉትን ሙሉ ፊልዶች ለማንበብ ዝግጁ ነው...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
