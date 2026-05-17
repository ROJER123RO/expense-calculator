import streamlit as st
import google.generativeai as genai
import os
import sys
import json
import re
from datetime import datetime, timedelta
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build  # type: ignore
from typing import Any

from config.constants import TRANSACTION_TYPES, CATEGORIES
from utils.logging_utils import setup_logging

log = setup_logging("bill_extractor")

# ── Page config ──────────────────────────────────────────────────────────────
st.set_page_config(page_title="Bill Extractor", layout="wide")

# Load env
load_dotenv()

# ── Google Sheets service ─────────────────────────────────────────────────────
@st.cache_resource
def get_sheets_service():
    creds = service_account.Credentials.from_service_account_file(
        os.getenv("GOOGLE_SHEETS_CREDENTIALS"),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    return build("sheets", "v4", credentials=creds)


try:
    _service = get_sheets_service()
    SHEET_ID: str | None = os.getenv("GOOGLE_SHEET_ID")
except Exception as e:
    st.error(f"❌ Failed to connect to Google Sheets: {e}")
    sys.exit(1)


# ── Gemini model ──────────────────────────────────────────────────────────────
@st.cache_resource
def get_gemini_model() -> Any:
    genai.configure(api_key=os.getenv("GEMINI_API_KEY"))  # type: ignore
    return genai.GenerativeModel("models/gemini-2.5-flash")  # type: ignore


try:
    _model = get_gemini_model()
except Exception as e:
    st.error(f"❌ Failed to initialise Gemini: {e}")
    sys.exit(1)


# ── Helpers ────────────────────────────────────────────────────────────────────

def extract_bill_data(file_bytes: bytes, mime_type: str) -> dict[str, str]:
    """Send bill image/PDF to Gemini Vision and parse structured attributes."""
    prompt = """You are an expert OCR and document-understanding AI specialising in
financial documents — including handwritten bills, printed receipts, utility bills,
restaurant bills, shop invoices, bank slips, rent receipts, salary slips, and any
other type of bill or financial document.

Your task:
1. READ the document carefully — even if it is handwritten, partially legible, or
   in a regional language. Do your best to interpret every visible character.
2. EXTRACT the fields listed below.
3. INFER any field that is not explicitly written but can be confidently guessed from
   context (e.g. a restaurant bill → type=Expense, category=Food).
4. If a field truly cannot be determined, leave it as an EMPTY STRING "".
   Never hallucinate or make up values you cannot reasonably infer.
5. Respond ONLY with a valid JSON object — no markdown fences, no extra text.

JSON format:
{
  "date":        "<bill/transaction date YYYY-MM-DD, or empty if unknown>",
  "amount":      "<total due/paid as plain number e.g. 450.00, or empty if unknown>",
  "type":        "<Income | Expense | To Receive | To Pay — infer from bill context>",
  "category":    "<most fitting category from the list below, or empty if unclear>",
  "description": "<concise description of what this bill is for>",
  "due_date":    "<due/payment-by date YYYY-MM-DD if present, else empty>",
  "status":      "<Pending | Received | Paid — infer: unpaid invoice=Pending, paid receipt=Paid>"
}

Category options (choose the best fit):
- For Expense: Food, Transportation, Housing, Entertainment, Shopping, Healthcare, Gift, Other
- For Income: Salary, Investment, Other
- For To Receive: Pending Income
- For To Pay: Bills, Debt

Inference rules:
- Restaurant / cafe / grocery / food delivery → Expense, Food
- Fuel / auto / ride / parking / transit → Expense, Transportation
- Electricity / water / gas / internet / phone bill → Expense, Housing  (type=To Pay if unpaid)
- Rent receipt → Expense, Housing
- Medical / hospital / pharmacy → Expense, Healthcare
- Shopping / retail / e-commerce → Expense, Shopping
- Salary / payslip → Income, Salary
- Loan / EMI / credit card → To Pay, Debt
- If 'due date' or 'pay by' present and bill unpaid → type = To Pay, status = Pending
- If receipt says 'paid' / 'amount received' / has stamp → status = Paid
- Always return valid JSON. NEVER wrap in ```json``` fences.
"""
    try:
        part = {"mime_type": mime_type, "data": file_bytes}
        response = _model.generate_content([prompt, part])
        raw = response.text.strip()
        # Strip any accidental markdown fences
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw)
        data: dict[str, str] = json.loads(raw)
        log.info(f"✅ Gemini extracted: {data}")
        return data
    except Exception as e:
        log.error(f"❌ Gemini extraction failed: {e}")
        raise RuntimeError(f"Could not extract data from the bill: {e}") from e


def save_to_expenses(date: str, amount: float, trans_type: str,
                     category: str, subcategory: str, description: str) -> bool:
    """Append a row to the Expenses sheet."""
    try:
        values = [[date, str(amount), trans_type, category, subcategory, description]]
        _service.spreadsheets().values().append(
            spreadsheetId=SHEET_ID,
            range="Expenses",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": values},
        ).execute()
        log.info("✅ Saved to Expenses sheet")
        return True
    except Exception as e:
        log.error(f"❌ Failed to save to Expenses sheet: {e}")
        return False


def save_to_pending(date: str, amount: float, trans_type: str,
                    category: str, description: str,
                    due_date: str, status: str) -> bool:
    """Append a row to the Pending sheet."""
    try:
        values = [[date, str(amount), trans_type, category, description, due_date, status]]
        _service.spreadsheets().values().append(
            spreadsheetId=SHEET_ID,
            range="Pending",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": values},
        ).execute()
        log.info("✅ Saved to Pending sheet")
        return True
    except Exception as e:
        log.error(f"❌ Failed to save to Pending sheet: {e}")
        return False


def get_subcategories_for(trans_type: str, category: str) -> list[str]:
    """Return subcategory list safely."""
    return CATEGORIES.get(trans_type, {}).get(category, ["Other"])


def get_categories_for(trans_type: str) -> list[str]:
    return list(CATEGORIES.get(trans_type, {}).keys())


# ── Session state helpers ─────────────────────────────────────────────────────

def init_state() -> None:
    defaults: dict[str, Any] = {
        "extracted": None,   # dict with extracted fields
        "saved": False,
        "last_file_id": None,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


# ── Main page ─────────────────────────────────────────────────────────────────

def main() -> None:
    init_state()

    # ── Header
    st.markdown(
        """
        <style>
        .bill-header {
            background: linear-gradient(135deg, #1a1a2e 0%, #16213e 50%, #0f3460 100%);
            border-radius: 16px;
            padding: 2rem 2.5rem;
            margin-bottom: 1.5rem;
            display: flex;
            align-items: center;
            gap: 1rem;
        }
        .bill-header h1 { color: #e2e8f0; margin: 0; font-size: 2rem; }
        .bill-header p  { color: #94a3b8; margin: 0.25rem 0 0; font-size: 1rem; }
        .stButton > button {
            border-radius: 10px;
            font-weight: 600;
        }
        section[data-testid="stFileUploadDropzone"] {
            border-radius: 12px;
        }
        </style>
        <div class="bill-header">
            <div>
                <h1>📄 Bill Extractor</h1>
                <p>Upload a bill, invoice, or receipt — AI extracts the data and loads it to your Google Sheet.</p>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # ── Upload area
    col_upload, col_preview = st.columns([1, 1], gap="large")

    with col_upload:
        st.subheader("1️⃣  Upload your bill")
        uploaded = st.file_uploader(
            "Supported formats: JPG, PNG, WEBP, PDF",
            type=["jpg", "jpeg", "png", "webp", "pdf"],
            label_visibility="collapsed",
        )

    # ── Detect new upload
    if uploaded is not None:
        file_id = f"{uploaded.name}-{uploaded.size}"
        if st.session_state.last_file_id != file_id:
            st.session_state.extracted = None
            st.session_state.saved = False
            st.session_state.last_file_id = file_id

    # ── Preview
    with col_preview:
        if uploaded is not None:
            st.subheader("Preview")
            if uploaded.type in ("image/jpeg", "image/png", "image/webp"):
                st.image(uploaded, use_container_width=True)
            else:
                st.info("📄 PDF uploaded — preview not shown. AI will read it directly.")

    if uploaded is None:
        st.info("⬆️ Upload a bill above to get started.")
        return

    st.divider()

    # ── Extract button
    st.subheader("2️⃣  Extract data with AI")
    if st.button("🤖 Extract from Bill", type="primary", use_container_width=False):
        with st.spinner("Analysing your bill with Gemini AI…"):
            try:
                file_bytes = uploaded.read()
                mime = uploaded.type or "image/jpeg"
                # Normalise MIME
                if uploaded.name.lower().endswith(".pdf"):
                    mime = "application/pdf"
                extracted = extract_bill_data(file_bytes, mime)
                st.session_state.extracted = extracted
                st.session_state.saved = False
                st.success("✅ Data extracted successfully! Review below.")
            except Exception as e:
                st.error(str(e))

    # ── Review / Edit form
    if st.session_state.extracted:
        ex: dict[str, str] = st.session_state.extracted

        st.divider()
        st.subheader("3️⃣  Review & edit extracted data")
        st.caption("All fields are pre-filled from your bill. Adjust anything before saving.")

        with st.form("bill_form"):
            col1, col2 = st.columns(2)

            with col1:
                # Date — blank means today
                raw_date = ex.get("date", "").strip()
                try:
                    parsed_date = datetime.strptime(raw_date, "%Y-%m-%d").date() if raw_date else datetime.now().date()
                except ValueError:
                    parsed_date = datetime.now().date()
                date_val = st.date_input("📅 Date", value=parsed_date,
                    help="Extracted from bill. Today's date used if not found.")

                # Amount — blank allowed, user must fill
                raw_amount = ex.get("amount", "").strip()
                try:
                    amount_val = float(re.sub(r"[^\d.]", "", raw_amount)) if raw_amount else 0.0
                except ValueError:
                    amount_val = 0.0
                amount_val = st.number_input(
                    "💰 Amount (Rs.)", min_value=0.0, value=amount_val,
                    step=0.01, format="%.2f",
                    help="Enter 0 if the bill amount could not be read."
                )

                # Type
                extracted_type = ex.get("type", "Expense")
                if extracted_type not in TRANSACTION_TYPES:
                    extracted_type = "Expense"
                type_val = st.selectbox(
                    "🔖 Type", options=TRANSACTION_TYPES,
                    index=TRANSACTION_TYPES.index(extracted_type)
                )

            with col2:
                # Category (dynamic on type)
                cats = get_categories_for(type_val)
                extracted_cat = ex.get("category", "").strip()
                # If Gemini left it blank or it's not in the list, default to first
                cat_index = cats.index(extracted_cat) if extracted_cat in cats else 0
                category_val = st.selectbox(
                    "🗂️ Category", options=cats, index=cat_index,
                    help="Auto-selected based on bill content."
                )

                # Subcategory (only for Expenses/Income)
                subcats = get_subcategories_for(type_val, category_val)
                if type_val in ("Expense", "Income"):
                    subcategory_val = st.selectbox("📌 Subcategory", options=subcats)
                else:
                    subcategory_val = subcats[0] if subcats else ""
                    st.text_input("📌 Subcategory", value=subcategory_val, disabled=True)

                # Status
                status_options = ["Pending", "Received", "Paid"]
                raw_status = ex.get("status", "").strip().capitalize()
                if raw_status not in status_options:
                    # Default: Paid for Expense/Income, Pending for To Receive/To Pay
                    raw_status = "Pending" if type_val in ("To Receive", "To Pay") else "Paid"
                status_val = st.selectbox(
                    "⚡ Status", options=status_options,
                    index=status_options.index(raw_status),
                    help="Inferred from bill (e.g. paid receipt=Paid, unpaid invoice=Pending)"
                )

            # Description — full width
            description_val = st.text_area(
                "📝 Description",
                value=ex.get("description", ""),
                height=80,
            )

            # Due date (relevant for To Receive / To Pay)
            raw_due = ex.get("due_date", "")
            try:
                parsed_due = datetime.strptime(raw_due, "%Y-%m-%d").date() if raw_due else (datetime.now() + timedelta(days=7)).date()
            except ValueError:
                parsed_due = (datetime.now() + timedelta(days=7)).date()

            show_due = type_val in ("To Receive", "To Pay")
            if show_due:
                due_date_val = st.date_input("📆 Due Date", value=parsed_due)
            else:
                due_date_val = None

            st.divider()
            submitted = st.form_submit_button(
                "💾 Save to Google Sheet", type="primary", use_container_width=True
            )

        # ── Save logic (amount=0 allowed for partial bills; user may fill sheet directly)
        if submitted:
            date_str = date_val.strftime("%Y-%m-%d")
            due_str  = due_date_val.strftime("%Y-%m-%d") if due_date_val else ""
            # Warn but don't block if amount is 0
            if amount_val <= 0:
                st.warning("⚠️ Amount is 0 — the bill amount could not be read. You can still save and fill it in the sheet manually.")

            with st.spinner("Saving to Google Sheet…"):
                if type_val in ("Income", "Expense"):
                    ok = save_to_expenses(
                        date_str, amount_val, type_val,
                        category_val, subcategory_val, description_val
                    )
                else:  # To Receive / To Pay
                    ok = save_to_pending(
                        date_str, amount_val, type_val,
                        category_val, description_val, due_str, status_val
                    )

            if ok:
                st.session_state.saved = True
                st.success("✅ Record saved to Google Sheets!")
                sheet_url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}"
                st.markdown(f"[🔗 Open Google Sheet]({sheet_url})", unsafe_allow_html=False)
            else:
                st.error("❌ Failed to save. Check the logs for details.")

    elif not st.session_state.saved:
        st.info("Click **Extract from Bill** above to auto-fill the form.")


if __name__ == "__main__":
    main()
