import streamlit as st
import google.generativeai as genai
import os
import sys
import pandas as pd
from datetime import datetime
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build  # type: ignore
from typing import Any

from utils.logging_utils import setup_logging

log = setup_logging("finance_chat")

# ── Page config ───────────────────────────────────────────────────────────────
st.set_page_config(page_title="Finance Chat", layout="wide")

load_dotenv()

# ── Google Sheets ─────────────────────────────────────────────────────────────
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

# ── Gemini ────────────────────────────────────────────────────────────────────
@st.cache_resource
def get_gemini_model() -> Any:
    genai.configure(api_key=os.getenv("GEMINI_API_KEY"))  # type: ignore
    return genai.GenerativeModel("models/gemini-2.5-flash")  # type: ignore

try:
    _model = get_gemini_model()
except Exception as e:
    st.error(f"❌ Failed to initialise Gemini: {e}")
    sys.exit(1)

# ── Data fetching ─────────────────────────────────────────────────────────────
@st.cache_data(ttl=300)
def fetch_expenses() -> pd.DataFrame:
    try:
        result = _service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID,
            range="Expenses!A1:F",
        ).execute()
        values = result.get("values", [])
        if len(values) < 2:
            return pd.DataFrame(columns=["Date", "Amount", "Type", "Category", "Subcategory", "Description"])
        df = pd.DataFrame(values[1:], columns=["Date", "Amount", "Type", "Category", "Subcategory", "Description"])
        df["Amount"] = pd.to_numeric(df["Amount"], errors="coerce").fillna(0)
        df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
        return df
    except Exception as e:
        log.error(f"❌ Failed to fetch expenses: {e}")
        return pd.DataFrame()

@st.cache_data(ttl=300)
def fetch_pending() -> pd.DataFrame:
    try:
        result = _service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID,
            range="Pending!A1:G",
        ).execute()
        values = result.get("values", [])
        if len(values) < 2:
            return pd.DataFrame(columns=["Date", "Amount", "Type", "Category", "Description", "Due Date", "Status"])
        df = pd.DataFrame(values[1:], columns=["Date", "Amount", "Type", "Category", "Description", "Due Date", "Status"])
        df["Amount"] = pd.to_numeric(df["Amount"], errors="coerce").fillna(0)
        return df
    except Exception as e:
        log.error(f"❌ Failed to fetch pending: {e}")
        return pd.DataFrame()

# ── Context builder ───────────────────────────────────────────────────────────
def build_financial_context(exp_df: pd.DataFrame, pend_df: pd.DataFrame) -> str:
    today = datetime.now()
    lines: list[str] = [
        f"Today's date: {today.strftime('%Y-%m-%d')} ({today.strftime('%A')})",
        "",
        "=== EXPENSES & INCOME (Expenses sheet) ===",
    ]

    if exp_df.empty:
        lines.append("No expense/income records found.")
    else:
        total_income  = exp_df[exp_df["Type"] == "Income"]["Amount"].sum()
        total_expense = exp_df[exp_df["Type"] == "Expense"]["Amount"].sum()
        net = total_income - total_expense

        lines += [
            f"Total records: {len(exp_df)}",
            f"Total Income : Rs. {total_income:,.2f}",
            f"Total Expense: Rs. {total_expense:,.2f}",
            f"Net Balance  : Rs. {net:,.2f}",
            "",
        ]

        # Monthly breakdown
        if not exp_df["Date"].isna().all():
            exp_df2 = exp_df.dropna(subset=["Date"]).copy()
            exp_df2["Month"] = exp_df2["Date"].dt.to_period("M").astype(str)
            monthly = (
                exp_df2.groupby(["Month", "Type"])["Amount"]
                .sum()
                .unstack(fill_value=0)
                .reset_index()
            )
            lines.append("Monthly breakdown:")
            for _, row in monthly.iterrows():
                inc = row.get("Income", 0)
                exp = row.get("Expense", 0)
                lines.append(f"  {row['Month']}: Income Rs.{inc:,.2f} | Expense Rs.{exp:,.2f} | Net Rs.{inc-exp:,.2f}")
            lines.append("")

        # Category breakdown
        cat_summary = exp_df.groupby(["Type", "Category"])["Amount"].sum()
        lines.append("Category breakdown:")
        for (t, c), amt in cat_summary.items():
            lines.append(f"  [{t}] {c}: Rs. {amt:,.2f}")
        lines.append("")

        # Recent 10 transactions
        lines.append("Recent 10 transactions:")
        recent = exp_df.sort_values("Date", ascending=False).head(10)
        for _, r in recent.iterrows():
            date_str = r["Date"].strftime("%Y-%m-%d") if pd.notna(r["Date"]) else "N/A"
            lines.append(
                f"  {date_str} | {r['Type']:<10} | {r['Category']:<15} | Rs.{float(r['Amount']):>10,.2f} | {r.get('Description','')}"
            )

    lines += ["", "=== PENDING TRANSACTIONS (Pending sheet) ==="]

    if pend_df.empty:
        lines.append("No pending records found.")
    else:
        to_receive = pend_df[pend_df["Type"] == "To Receive"]
        to_pay     = pend_df[pend_df["Type"] == "To Pay"]
        pending_only_receive = to_receive[to_receive["Status"].str.strip().str.lower() == "pending"]
        pending_only_pay     = to_pay[to_pay["Status"].str.strip().str.lower() == "pending"]

        lines += [
            f"Total pending to receive: Rs. {pending_only_receive['Amount'].sum():,.2f} ({len(pending_only_receive)} records)",
            f"Total pending to pay    : Rs. {pending_only_pay['Amount'].sum():,.2f} ({len(pending_only_pay)} records)",
            "",
        ]

        if not pend_df.empty:
            lines.append("All pending records:")
            for _, r in pend_df.iterrows():
                lines.append(
                    f"  [{r.get('Status','?')}] {r['Type']:<12} | {r['Category']:<15} | Rs.{float(r['Amount']):>10,.2f} | Due: {r.get('Due Date','N/A')} | {r.get('Description','')}"
                )

    return "\n".join(lines)


SYSTEM_PROMPT_TEMPLATE = """You are a smart and friendly personal finance assistant.
You have access to the user's complete financial data from their Google Spreadsheet.
Always answer based on the data below. Be concise, insightful, and helpful.
When showing amounts, always use Rs. currency. Format numbers with commas.
If the user asks something not covered by the data, say so politely.
Offer relevant tips or observations when appropriate.

--- FINANCIAL DATA ---
{context}
--- END OF DATA ---
"""

# ── Session state ─────────────────────────────────────────────────────────────
def init_state() -> None:
    defaults: dict[str, Any] = {
        "chat_messages": [],   # [{role, content}]
        "chat_session": None,  # Gemini chat session
        "data_loaded": False,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v

def reset_chat() -> None:
    st.session_state.chat_messages = []
    st.session_state.chat_session = None
    st.session_state.data_loaded = False
    fetch_expenses.clear()
    fetch_pending.clear()

def get_or_create_chat(context: str):
    """Return existing Gemini chat session or create a new one with context."""
    if st.session_state.chat_session is None:
        system_prompt = SYSTEM_PROMPT_TEMPLATE.format(context=context)
        st.session_state.chat_session = _model.start_chat(history=[
            {"role": "user",  "parts": [system_prompt]},
            {"role": "model", "parts": ["Got it! I've loaded your complete financial data. Ask me anything about your expenses, income, pending payments, savings, or financial health. 💬"]},
        ])
    return st.session_state.chat_session

# ── Main ──────────────────────────────────────────────────────────────────────
def main() -> None:
    init_state()

    # ── Header
    st.markdown(
        """
        <style>
        .chat-header {
            background: linear-gradient(135deg, #0f2027 0%, #203a43 50%, #2c5364 100%);
            border-radius: 16px;
            padding: 1.8rem 2.5rem;
            margin-bottom: 1rem;
        }
        .chat-header h1 { color: #e2e8f0; margin: 0; font-size: 2rem; }
        .chat-header p  { color: #94a3b8; margin: 0.25rem 0 0; font-size: 1rem; }
        </style>
        <div class="chat-header">
            <h1>💬 Finance Chat</h1>
            <p>Ask me anything about your expenses, income, savings, or pending payments.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # ── Sidebar controls
    with st.sidebar:
        st.markdown("### 💬 Chat Controls")
        if st.button("🔄 Refresh Data", use_container_width=True, help="Reload data from Google Sheets"):
            reset_chat()
            st.rerun()
        if st.button("🗑️ Clear Chat", use_container_width=True):
            st.session_state.chat_messages = []
            st.session_state.chat_session = None
            st.rerun()

        st.divider()
        st.markdown("**💡 Try asking:**")
        example_qs = [
            "How much did I spend this month?",
            "What's my biggest expense category?",
            "Do I have any pending payments?",
            "Am I saving money?",
            "Show my income vs expenses",
            "Which month had the highest spending?",
            "How much is pending to receive?",
            "Give me a financial summary",
        ]
        for q in example_qs:
            st.markdown(f"- *{q}*")

    # ── Load data & build context
    exp_df  = fetch_expenses()
    pend_df = fetch_pending()
    context = build_financial_context(exp_df, pend_df)
    st.session_state.data_loaded = True

    # ── Quick metrics strip
    if not exp_df.empty:
        total_inc = exp_df[exp_df["Type"] == "Income"]["Amount"].sum()
        total_exp = exp_df[exp_df["Type"] == "Expense"]["Amount"].sum()
        pending_pay = 0.0
        if not pend_df.empty:
            mask = (pend_df["Type"] == "To Pay") & (pend_df["Status"].str.strip().str.lower() == "pending")
            pending_pay = pend_df[mask]["Amount"].sum()

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("💰 Total Income",   f"Rs. {total_inc:,.0f}")
        c2.metric("💸 Total Expenses", f"Rs. {total_exp:,.0f}")
        c3.metric("📈 Net Balance",    f"Rs. {total_inc - total_exp:,.0f}")
        c4.metric("⏳ Pending to Pay", f"Rs. {pending_pay:,.0f}")
        st.divider()

    # ── Chat history display
    for msg in st.session_state.chat_messages:
        with st.chat_message(msg["role"], avatar="💬" if msg["role"] == "assistant" else None):
            st.markdown(msg["content"])

    # ── Chat input
    user_input = st.chat_input("Ask about your finances…")

    if user_input:
        # Show user message
        st.session_state.chat_messages.append({"role": "user", "content": user_input})
        with st.chat_message("user"):
            st.markdown(user_input)

        # Get/create chat session
        chat = get_or_create_chat(context)

        # Send to Gemini and stream the reply
        with st.chat_message("assistant", avatar="💬"):
            placeholder = st.empty()
            full_reply = ""
            try:
                response = chat.send_message(user_input, stream=True)
                for chunk in response:
                    full_reply += chunk.text
                    placeholder.markdown(full_reply + "▌")
                placeholder.markdown(full_reply)
                log.info(f"✅ Chat reply generated ({len(full_reply)} chars)")
            except Exception as e:
                full_reply = f"❌ Sorry, I couldn't process that. Error: {e}"
                placeholder.markdown(full_reply)
                log.error(f"❌ Chat error: {e}")

        st.session_state.chat_messages.append({"role": "assistant", "content": full_reply})


if __name__ == "__main__":
    main()
