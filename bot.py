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

# ==========================================
# 1. ቁልፎችን ከ Render Environment Variables መውሰድ
# ==========================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
REDCAP_API_TOKEN = os.environ.get("REDCAP_API_TOKEN")

REDCAP_API_URL = "https://" + "cbs.ephi.gov.et" + "/redcap/api/"

gemini_client = genai.Client(api_key=GEMINI_API_KEY)
USER_LAST_RECORD = {}
NUMERIC_FIELDS = set()

# ==========================================
# 2. ከ REDCap API በቀጥታ Data Dictionary (Sections A-K) ማምጣት
# ==========================================
def fetch_redcap_metadata():
    global NUMERIC_FIELDS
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
                label = f.get("field_label", "").replace("\n", " ").strip()
                choices = f.get("select_choices_or_calculations", "").strip()
                if choices:
                    schema_lines.append(f"[{form_name}] {var_name} ({field_type}) | {label} | Choices: {choices}")
                else:
                    schema_lines.append(f"[{form_name}] {var_name} ({field_type}) | {label}")
            print(f"✅ {len(schema_lines)} የ REDCap ፊልዶች ተጭነዋል።")
            return "\n".join(schema_lines)
    except Exception as e:
        print(f"⚠️ Metadata ማምጣት አልተቻለም፦ {e}")
    return "Use standard Ethiopia HIV Case Report Form (Sections A to K) REDCap variable names."

SCHEMA_TEXT = fetch_redcap_metadata()

BASE_PROMPT = f"""
You are an expert medical data entry assistant for the Ethiopia HIV Case Reporting Surveillance form (REDCap PID 13).
Analyze the provided paper form image carefully. This form has 2 pages:
- Page 1 contains Sections A (Client Identification: Name, Father Name, HIV CS ID, Birth place), Section B (Facility Info), Section C (Index Testing), Section D (Demographic Info), and Section E (Questions 1 to 6).
- Page 2 contains Section E (Questions 7 to 12), Section F (HIV Testing History), Section G (HIV Diagnosed Info), Section H (RITA), Section I (Clinical Info/WHO Stage/CD4), Section J (ART Initiation/ICT), and Section K (Data Management Info).

RULES FOR EXTRACTION:
1. Extract ALL handwritten text, dates (keep E.C. dates in dd/mm/yyyy format), numbers, and ALL circled, ticked (✓), or marked choices.
2. NEVER extract printed table headers like "≥ 15" or "< 15" as field values. Only extract actual handwritten numbers or marked answers.
3. Match each answered question to its exact REDCap `field_name` from the Data Dictionary below.
4. For `radio`, `dropdown`, and `yesno` fields, return ONLY the coded numeric/string key (e.g., "1", "2", "10").
5. For `checkbox` fields (like `oi`), return the extended REDCap format `variable___code` set to `"1"` for every checked/circled option (e.g., `"oi___5": "1"`).
6. Do NOT include `record_id` in the output JSON; REDCap will auto-generate it.
7. Omit any field that is blank, unanswered, or not visible on this page.
8. Return ONLY a raw, valid JSON object with no markdown formatting or explanation.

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
        "📌 REDCap ራሱ ቁጥር እየሰጠ በቀጥታ ያስገባል!"
    )

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    status_msg = await update.message.reply_text("⏳ ፎቶውን በጥልቀት እያነበብኩ ነው... እባክዎ ትንሽ ይጠብቁ።")
    photo_path = f"temp_{update.message.message_id}.jpg"
    
    try:
        photo_file = await update.message.photo[-1].get_file()
        await photo_file.download_to_drive(photo_path)
        
        response = None
        with Image.open(photo_path) as img:
            for model_name in ["gemini-3.5-flash-lite", "gemini-2.5-flash"]:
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
            
        raw_text = response.text.strip().removeprefix("```json").removesuffix("```").strip()
        extracted_data = json.loads(raw_text)
        extracted_data.pop("record_id", None)
        
        # ቁጥር ብቻ የሚፈልጉ ፊልዶችን ማጣራት (≥ 15 ወይም ጽሁፍ ካለ ማጥፋት)
        cleaned_data = {}
        for k, v in extracted_data.items():
            val_str = str(v).strip()
            if not val_str:
                continue
            if k in NUMERIC_FIELDS:
                if val_str.isdigit():
                    cleaned_data[k] = val_str
            else:
                cleaned_data[k] = val_str
                
        is_page_1 = any(k in cleaned_data for k in ["first_name", "father_name", "ephi_cbs_id", "region_birth"])
        
        if update.message.caption and update.message.caption.strip():
            cleaned_data["record_id"] = update.message.caption.strip()
            auto_num = "false"
        elif not is_page_1 and user_id in USER_LAST_RECORD:
            cleaned_data["record_id"] = USER_LAST_RECORD[user_id]
            auto_num = "false"
        else:
            cleaned_data["record_id"] = "1"
            auto_num = "true"

        payload = {
            "token": REDCAP_API_TOKEN,
            "content": "record",
            "action": "import",
            "format": "json",
            "type": "flat",
            "overwriteBehavior": "normal",
            "forceAutoNumber": auto_num,
            "data": json.dumps([cleaned_data]),
            "returnContent": "ids",
            "returnFormat": "json"
        }
        
        r = requests.post(REDCAP_API_URL, data=payload, timeout=30)
        
        if r.status_code == 200 and r.text.strip().startswith('['):
            assigned_ids = json.loads(r.text)
            assigned_id = assigned_ids[0] if assigned_ids else cleaned_data.get("record_id")
            USER_LAST_RECORD[user_id] = assigned_id
            
            field_count = len(cleaned_data) - 1
            page_label = "ገጽ 1 (Sections A–E 1-6)" if is_page_1 else "ገጽ 2 (Sections E 7–K)"
            next_step = "👉 አሁን ገጽ 2ን (E 7–K) ፎቶ አንስተው ይላኩ፤ በራሱ እዚያው ቁጥር ላይ ይጨምረዋል።" if is_page_1 else "🎉 የዚህ ታካሚ ሙሉ ፎርም ተጠናቋል! አዲስ ታካሚ ለመጀመር ቀጣዩን ገጽ 1 ይላኩ።"
            
            await status_msg.edit_text(
                f"✅ {page_label} በተሳካ ሁኔታ ወደ REDCap (add11) ገብቷል!\n"
                f"📌 REDCap የሰጠው Serial Number: {assigned_id}\n"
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
    print("ቦቱ ዝግጁ ነው...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
