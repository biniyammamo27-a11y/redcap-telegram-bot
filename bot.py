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

PROMPT = """
You are a medical data entry assistant for the Ethiopia HIV Case Reporting Surveillance form (REDCap).
Extract all handwritten text and circled/ticked choices from the image and return ONLY a valid JSON object matching these exact REDCap variable names and coded values. If a field is blank or unreadable, omit it.

Key Variable Names & Codes:
- record_id: HIV Case Report Serial Number (e.g., "425-712")
- ephi_cbs_id: 5-digit integer HIV CS ID
- first_name: Client's First Name
- father_name: Father's Name
- grandfather_name: Grand Father's Name
- mother_name: Mother's First Name
- mother_father_name: Mother's Father's Name
- region_birth: 1=Tigray, 2=Afar, 3=Amhara, 4=Oromia, 5=Somali, 6=Benishangul-Gumuz, 7=SNNPR, 8=Gambella, 9=Harari, 10=Addis Ababa, 11=Diredawa, 12=Other Country, 13=Sidama, 14=Central Ethiopia, 15=South Ethiopia, 16=Southwest Ethiopia
- sex: 1=Male, 2=Female
- age: Age in years (integer)
- residence: 1=Rural, 2=Urban
- type_residence: 1=House/apartment/flat, 2=Prison, 4=Homeless, 5=Shelter, 6=Other
- occupation: 1=GO/NGO, 2=Long Distance Driver, 12=Drivers/Assistant, 3=Student, 4=Daily Laborer, 6=Farmers, 7=Housewife, 8=Female sex worker, 9=Housemaid, 10=Self-employed/private business, 13=Wait staff/bartender, 11=Unemployed/jobless, 5=Other
- marital_status: 1=Never Married, 2=Married, 3=Living Together, 4=Widow/Widower, 5=Divorced/Separated
- education: 1=No formal education, 2=Primary, 3=Secondary, 4=Higher
- sexual_intercoursewith: 1=Yes, 2=No, 3=Refuse
- number_of_sexual_contacts: 1=One, 2=Two or More, 3=Refuse
- last_condom_usage_status: 1=Yes, 2=No, 3=Refuse
- sold_sex: 1=Yes, 2=No, 3=Refuse
- paid_sex: 1=Yes, 2=No, 3=Refuse
- sex_hiv_pos_person: 1=Yes, 2=No, 3=Refuse, 4=Don't Know
- inj_drug: 1=Yes, 2=No, 3=Refuse
- receive_transfussion: 1=Yes, 2=No, 3=Don't know
- hiv_test_history: 1=Yes, 2=No
- ever_on_art: 1=Yes, 2=No, 3=Refuse, 4=Unknown
- hiv_pos_test_date_dd: HIV Positive Test Date E.C (dd/mm/yyyy)
- test1_typ: 1=Rapid, 2=PCR
- has_recencey_test_done: 1=Done, 0=Not done
- recency_test_result: 1=Recent, 2=Long-Term, 3=Inconclusive
- who_stage: 1=I, 2=II, 3=III, 4=IV, 5=Not Done
- cd4_done: 1=Yes, 0=No
- cd4_count: integer
- linked: 1=Yes, 0=No
- art_initiation: 1=Yes, 2=No
- art_initiation_no: Unique ART Number
- art_initiation_date_dd: Initiation date E.C (dd/mm/yyyy)
- art_initiation_regimen: Regimen text
- ict_pns_offered: 1=Yes, 0=No
- pns_accepted: 1=Yes, 0=No
- rep_comp_name: Name of CS FP
- name_data_clerk: Name of Data Clerk

Return ONLY raw JSON without markdown formatting.
"""

# Render Web Service እንዳይዘጋ Dummy Health Check Server
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"REDCap Bot is Running")

def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "ሰላም! የ HIV Case Report ፎርም ፎቶ አንስተው ይላኩልኝ፤ መረጃውን አንብቤ በቀጥታ ወደ REDCap (add11) አስገባለሁ።"
    )

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status_msg = await update.message.reply_text("⏳ ፎቶውን እያነበብኩ ነው... እባክዎ ትንሽ ይጠብቁ።")
    photo_path = "temp_form.jpg"
    
    try:
        photo_file = await update.message.photo[-1].get_file()
        await photo_file.download_to_drive(photo_path)
        
        img = Image.open(photo_path)
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[img, PROMPT]
        )
        
        raw_text = response.text.strip().removeprefix("```json").removesuffix("```").strip()
        extracted_data = json.loads(raw_text)
        extracted_data["redcap_data_access_group"] = DATA_ACCESS_GROUP
        
        if "record_id" not in extracted_data or not extracted_data["record_id"]:
            await status_msg.edit_text("❌ የፎርሙ መለያ ቁጥር (Serial Number / record_id) በፎቶው ላይ በግልጽ አልታየም። እባክዎ የላይኛውን ቁጥር አጥርተው እንደገና ያንሱ።")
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
            await status_msg.edit_text(
                f"✅ በተሳካ ሁኔታ ወደ REDCap (add11) ገብቷል!\n"
                f"📌 Serial Number: {extracted_data.get('record_id')}\n"
                f"📊 የተነበቡ ፊልዶች ብዛት: {len(extracted_data) - 1}"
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
    print("ቦቱ ስራ ጀምሯል...")
    app.run_polling()

if __name__ == "__main__":
    main()
