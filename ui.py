"""
ui.py - look & feel (mobile-first CSS for the Streamlit app)
============================================================
One call to inject(), one to header(). Pure presentation: no business logic here.
Streamlit's internal DOM can change between versions; if a rule stops working it only
loses styling, never functionality.
"""
import streamlit as st

CSS = """
<style>
/* ---- layout: tight on phones, no Streamlit chrome */
#MainMenu, footer, [data-testid="stDecoration"], [data-testid="stStatusWidget"] {display:none !important}
header[data-testid="stHeader"] {background:transparent}
.block-container {padding:1rem 1rem 5rem !important; max-width:1100px}
@media (max-width:640px){ .block-container{padding:.6rem .6rem 5rem !important} h1{font-size:1.5rem !important} }

/* ---- app header */
.app-head{display:flex;align-items:center;gap:.6rem;margin:.2rem 0 .6rem}
.app-head .logo{font-size:1.8rem}
.app-head .name{font-size:1.35rem;font-weight:700;letter-spacing:-.01em}
.app-head .sub{font-size:.78rem;opacity:.6;margin-top:-.15rem}

/* ---- navigation: segmented control, sticky at the top */
div[data-testid="stRadio"] > div[role="radiogroup"]{
  display:flex;gap:.3rem;background:rgba(128,128,128,.12);padding:.25rem;border-radius:14px;
  position:sticky;top:.25rem;z-index:50;backdrop-filter:blur(8px)}
div[data-testid="stRadio"] label{flex:1;justify-content:center;padding:.55rem .4rem;border-radius:10px;cursor:pointer;margin:0 !important}
div[data-testid="stRadio"] label > div:first-child{display:none}              /* hide the round dot */
div[data-testid="stRadio"] label:has(input:checked){background:#ff6b6b;color:#fff;font-weight:600}

/* ---- cards */
[data-testid="stMetric"]{background:rgba(128,128,128,.10);border:1px solid rgba(128,128,128,.18);
  border-radius:16px;padding:.8rem 1rem}
[data-testid="stMetricValue"]{font-size:1.5rem;font-weight:700}
[data-testid="stExpander"]{border:1px solid rgba(128,128,128,.2) !important;border-radius:16px !important;
  background:rgba(128,128,128,.06);overflow:hidden}
[data-testid="stExpander"] summary{padding:.7rem 1rem;font-weight:600}
[data-testid="stProgress"] > div > div{border-radius:999px}
[data-testid="stProgress"] div[role="progressbar"] > div{background:linear-gradient(90deg,#ff6b6b,#ffb86b)}

/* ---- touch-friendly controls */
.stButton > button, .stDownloadButton > button{min-height:2.9rem;border-radius:12px;font-weight:600;width:100%}
.stButton > button[kind="primary"]{background:linear-gradient(135deg,#ff6b6b,#ff8e53);border:0;color:#fff}
.stTextInput input, .stNumberInput input, [data-baseweb="select"] > div{min-height:2.9rem;border-radius:12px}
[data-testid="stCameraInput"] video, [data-testid="stCameraInput"] img{border-radius:16px}

/* ---- bookshelf tiles: bigger covers, owned badge */
.shelf{gap:12px !important}
.vol{width:92px !important}
.frame{width:92px !important;height:138px !important;border-radius:8px;box-shadow:0 4px 12px rgba(0,0,0,.35);transition:transform .15s}
.frame:hover{transform:translateY(-3px)}
.vol.owned .frame img{outline:0 !important}
.vol.owned .frame::after{content:"✓";position:absolute;top:-6px;right:-6px;width:22px;height:22px;border-radius:50%;
  background:#2e7d32;color:#fff;font-size:.8rem;font-weight:700;display:flex;align-items:center;justify-content:center;
  box-shadow:0 2px 6px rgba(0,0,0,.4);z-index:2}
.vol.owned span{color:#7bd88f;font-weight:600}
.vol.missing .frame{filter:grayscale(1);opacity:.4 !important}
@media (max-width:640px){ .vol,.frame{width:calc((100vw - 3.6rem - 24px)/3) !important}
  .frame{height:calc((100vw - 3.6rem - 24px)/3 * 1.5) !important} }
</style>
"""


def inject() -> None:
    st.markdown(CSS, unsafe_allow_html=True)


def header(title: str = "Manga tracker", subtitle: str = "Your collection, in your pocket") -> None:
    st.markdown(
        f'<div class="app-head"><div class="logo">📚</div>'
        f'<div><div class="name">{title}</div><div class="sub">{subtitle}</div></div></div>',
        unsafe_allow_html=True,
    )