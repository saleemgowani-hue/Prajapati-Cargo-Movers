"""SN Voice LR - bolkar Transport LR (Bilty) bharein.
Mic -> Whisper (Hindi) -> Claude (fields) -> editable form -> SQLite -> PDF."""
import io, json, re, sqlite3, difflib, functools, datetime as dt
import pandas as pd
import re
import streamlit as st
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfgen import canvas

st.set_page_config(page_title="Prajapati Cargo Movers - Voice LR", page_icon="🚚", layout="centered")
try:
    S = dict(st.secrets)
except Exception:
    S = {}
COMPANY = S.get("COMPANY_NAME", "Prajapati Cargo Movers")
ADDRESS = S.get("COMPANY_ADDRESS", "")
PREFIX = S.get("LR_PREFIX", "LR")
import os
SB_TABLE = str(S.get("SUPABASE_TABLE", "lr_prajapati")).strip() or "lr_prajapati"   # Supabase mein is customer ki apni table
ALL_COPIES = ["CONSIGNEE COPY", "CONSIGNOR COPY", "DRIVER COPY", "TRANSPORTER COPY"]   # LR PDF mein ye 4 page
PW_ROW = "__APP_PASSWORD__"   # Supabase mein password ka hash isi naam ki row mein (LR list mein nahi dikhti)
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lr.db")

# ---------- database ----------
def db():
    c = sqlite3.connect(DB)
    c.execute("create table if not exists parties(name text primary key)")
    c.execute("create table if not exists settings(k text primary key, v text)")
    c.execute("""create table if not exists lr(id integer primary key autoincrement,
        lr_no text, date text, consignor text, consignee text, frm text, to_ text,
        truck text, packages text, packing text, descr text, weight text, cweight text,
        ftype text, freight text, advance text, created text)""")
    have = [r[1] for r in c.execute("pragma table_info(lr)")]
    for col in ("rate", "stch", "gench", "value", "invoice", "items", "data", "updated"):
        if col not in have:
            c.execute(f"alter table lr add column {col} text")
    return c

def parties():
    with db() as c:
        return [r[0] for r in c.execute("select name from parties order by name")]

# Prajapati Cargo Movers ki details (sample LR se). Company Details tab se badal sakte hain.
DEF = {"COMPANY_NAME": "Prajapati Cargo Movers", "TAGLINE": "COMMISSION AGENT & LORRY SUPPLIER",
       "COMPANY_ADDRESS": "Behind Babla Petrol Pump, Parking No.-1, Transport Nagar, Rawabhata, Raipur - 493221 (C.G.)",
       "GSTIN": "22NDXPS0459E1ZY", "TRANSPORT_ID": "22NDXPS0459E1ZY", "PAN": "NDXPS0459E",
       "MOBILES": "99186-89883, 94507-82514", "JURISDICTION": "Raipur",
       "BANK_NAME": "UNION BANK", "BANK_BRANCH": "Bhanpuri, Raipur (C.G.)",
       "BANK_AC": "917801010000033", "BANK_IFSC": "UBIN0591785",
       "LR_PREFIX": "PCM", "WA_TO": "919918689883", "BILL_PREFIX": "PCM/", "BILL_START": "1"}

def cfg(key, default=""):
    """Pehle app ki Company Details (database), phir secrets.toml, phir Prajapati ki default details."""
    with db() as c:
        r = c.execute("select v from settings where k=?", (key,)).fetchone()
    return r[0] if r and r[0] not in (None, "") else str(S.get(key, DEF.get(key, default)) or default)

# ---------- LR storage (laptop: SQLite file | online: Supabase, taaki restart par LR na mitein) ----------
def _sb():
    u, k = str(S.get("SUPABASE_URL", "")).strip().rstrip("/"), str(S.get("SUPABASE_KEY", "")).strip()
    if not (u and k):
        return None
    h = {"apikey": k, "Content-Type": "application/json"}
    if not k.startswith("sb_"):   # purani (JWT) keys ko Authorization bhi chahiye; naye sb_secret_/sb_publishable_ keys ko nahi
        h["Authorization"] = "Bearer " + k
    return u, h

def storage_mode():
    return "Supabase (online, surakshit)" if _sb() else "Is computer ki file (lr.db)"

def _chk(r):
    if r.status_code >= 400:
        raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")

def lr_pack(d):
    o = {k: d.get(k, "") for k in KEYS + ["cweight", "date", "ftype", "wunit", "cunit", "consignor_gst", "consignee_gst", "gst_payer"]}
    o["copies"] = d.get("copies") or list(ALL_COPIES)
    o["sign"] = bool(d.get("sign", True)); o["items"] = d.get("items") or []
    if d.get("bill"):
        o["bill"] = d["bill"]
    if d.get("no_lr"):       # bina LR ka bill (sirf invoice)
        o["no_lr"] = True
    return o

def _from_row(r):
    if r.get("data"):
        d = json.loads(r["data"])
    else:   # purane LR (jo naye format se pehle save hue)
        d = {k: r.get(k) or "" for k in KEYS + ["date", "ftype"]}
        d["frm"], d["to"] = r.get("frm") or "", r.get("to_") or ""
        d["items"] = json.loads(r["items"]) if r.get("items") else [{"packages": r.get("packages") or "", "packing": r.get("packing") or "", "descr": r.get("descr") or ""}]
        d["sign"] = True
    d.setdefault("wunit", "KG"); d.setdefault("cunit", "KG")
    d.setdefault("gst_payer", "Transporter"); d.setdefault("copies", list(ALL_COPIES))
    if d["copies"] == ["CONSIGNEE COPY"]:   # pehle wale LR (tab default 1 copy thi) - ab chaaron copy
        d["copies"] = list(ALL_COPIES)
    for k in KEYS + ["date", "ftype"]:
        d.setdefault(k, "")
    d["packages"], d["packing"], d["descr"] = items_summary(d["items"])
    d["_updated"] = r.get("updated") or r.get("created") or ""
    return d

@st.cache_resource(show_spinner=False)
def _lr_cache():
    return {}

def _sb_rows(sb):
    """Supabase se SAARI rows. Supabase ek baar mein max 1000 row deta hai, isliye tukdon mein laate hain.
    Pehle chhota sa check (kitni row + aakhri save); kuch badla na ho to pichhli list hi use hoti hai."""
    import requests
    url = sb[0] + "/rest/v1/" + SB_TABLE
    h = dict(sb[1]); h["Prefer"] = "count=exact"
    r = requests.get(url + "?select=updated&order=updated.desc&limit=1", headers=h, timeout=20)
    _chk(r)
    total = int(r.headers["Content-Range"].split("/")[-1])
    top = r.json()
    last = str(top[0].get("updated") or "") if top else ""
    cache, key = _lr_cache(), (url, total, last)
    if cache.get("key") == key:
        return cache["rows"]
    rows, seen, off = [], set(), 0
    while True:
        r = requests.get(url + f"?select=lr_no,data,updated&order=updated.desc,lr_no.asc&limit=1000&offset={off}", headers=sb[1], timeout=30)
        _chk(r)
        part = r.json()
        for x in part:
            if x["lr_no"] not in seen:
                seen.add(x["lr_no"]); rows.append(x)
        off += len(part)
        if not part or off >= total:
            break
    try:   # abhi-abhi save hua ho to yaad mat rakho (usi second mein doosra save chhoot sakta hai)
        old = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds() > 5
    except (ValueError, TypeError):
        old = False
    if old:
        cache.update(key=key, rows=rows)
    return rows

def _lr_all_raw():
    """Saare saved LR, sabse naya pehle."""
    sb = _sb()
    if sb:
        return [_from_row({"data": x["data"], "updated": x.get("updated")}) for x in _sb_rows(sb) if not str(x.get("lr_no", "")).startswith("__")]
    with db() as c:
        c.row_factory = sqlite3.Row
        rows = [dict(x) for x in c.execute("select * from lr order by coalesce(updated, created) desc, id desc")]
    return [_from_row(x) for x in rows]

NOLR_PRE = "BINA-LR-"   # bina LR wale bill ki andar ki entry (LR list / register mein nahi dikhti)

def is_nolr(x):
    return bool((x or {}).get("no_lr")) or str((x or {}).get("lr_no", "")).startswith(NOLR_PRE)

def lr_show(no):
    """Bill / PDF par LR number; bina LR wale bill mein khaali."""
    return "" if str(no or "").startswith(NOLR_PRE) else str(no or "")

def lr_all(with_nolr=False):
    """Saare saved LR, sabse naya pehle. with_nolr=True: bina LR wale bill bhi."""
    out = _lr_all_raw()
    return out if with_nolr else [x for x in out if not is_nolr(x)]

def _norm_no(no):
    return str(no or "").strip().upper()

def lr_exists(no):
    n = _norm_no(no)
    return bool(n) and any(_norm_no(x["lr_no"]) == n for x in lr_all(True))

@st.cache_data(ttl=60, show_spinner=False)
def lr_numbers():
    """Live duplicate warning ke liye saved LR numbers (1 min cache, save par turant refresh)."""
    try:
        return {_norm_no(x["lr_no"]) for x in lr_all()}
    except Exception:
        return set()

def lr_get(no):
    """Ek saved LR (ya None)."""
    n = _norm_no(no)
    try:
        return next((x for x in lr_all(True) if _norm_no(x["lr_no"]) == n), None)
    except Exception:
        return None

def lr_save(d):
    """Naya LR jodta hai ya wahi LR number ho to usi ko update karta hai."""
    if "bill" not in d:   # LR edit karne par uska bana hua bill na mite
        old = lr_get(d.get("lr_no"))
        if old and old.get("bill"):
            d = dict(d); d["bill"] = old["bill"]
    data = json.dumps(lr_pack(d), ensure_ascii=False)
    now = dt.datetime.now().isoformat(timespec="seconds")
    with db() as c:
        for p in (d["consignor"], d["consignee"]):
            c.execute("insert or ignore into parties values(?)", (p,))
    sb = _sb()
    if sb:
        import requests
        h = dict(sb[1]); h["Prefer"] = "resolution=merge-duplicates"
        r = requests.post(sb[0] + "/rest/v1/" + SB_TABLE + "?on_conflict=lr_no", headers=h, timeout=20,
                          json={"lr_no": d["lr_no"], "data": data, "updated": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z"})
        _chk(r)
        lr_numbers.clear()
        remember_gst(d)
        return
    cols = ["lr_no", "date", "consignor", "consignee", "frm", "to_", "truck", "packages", "packing", "descr",
            "weight", "cweight", "ftype", "freight", "advance", "value", "invoice"]
    vals = [wtxt(d, "weight") if c_ == "weight" else wtxt(d, "cweight") if c_ == "cweight" else d.get("to" if c_ == "to_" else c_, "") for c_ in cols]
    vals += [json.dumps(d.get("items") or [], ensure_ascii=False), data, now]
    with db() as c:
        row = c.execute("select id from lr where lr_no=?", (d["lr_no"],)).fetchone()
        if row:
            c.execute("update lr set " + ",".join(f"{x}=?" for x in cols + ["items", "data", "updated"]) + " where id=?", vals + [row[0]])
        else:
            c.execute(f"insert into lr({','.join(cols)},items,data,updated,created) values({','.join('?' * (len(cols) + 4))})", vals + [now])
    lr_numbers.clear()
    remember_gst(d)

def next_lr_no():
    pre = cfg("LR_PREFIX", "LR")
    try:
        nums = [int(m.group(1)) for x in lr_all() if x["lr_no"].startswith(pre) and (m := re.search(r"(\d+)$", x["lr_no"]))]
    except Exception:
        nums = []
    return f"{pre}{max(nums + [1000]) + 1}"

def match_party(name):
    if not name:
        return name
    p = parties()
    low = {x.lower(): x for x in p}
    m = difflib.get_close_matches(name.lower(), list(low), n=1, cutoff=0.75)
    return low[m[0]] if m else name

# ---------- voice + AI ----------
# Model band ho jaaye (404) to agle model par apne aap chala jaata hai
GEM_MODELS = [m for m in [S.get("GEMINI_MODEL"), "gemini-3.5-flash-lite", "gemini-flash-latest"] if m]

@st.cache_resource
def _gem():
    # client ko cache mein sambhal ke rakhte hain, warna request ke beech band ho jaata hai
    from google import genai
    return genai.Client(api_key=S["GEMINI_API_KEY"])

def _gen(**kw):
    last = None
    for m in GEM_MODELS:
        try:
            return _gem().models.generate_content(model=m, **kw)
        except Exception as e:
            last = e
            if "404" in str(e) or "NOT_FOUND" in str(e):
                continue
            raise
    raise last

def hindi_mode():
    return str(st.session_state.get("f_lang", "")).startswith("हि")

def transcribe(audio_bytes, mime="audio/wav", name="voice.wav"):
    if S.get("GEMINI_API_KEY"):
        from google.genai import types
        script = ("Write names and places in Hindi Devanagari script" if hindi_mode() else "Write names in English letters")
        r = _gen(contents=[
            "Transcribe this Hindi/Hinglish/Marathi transport LR dictation exactly. "
            + script + ", numbers as digits. Return only the text.",
            types.Part.from_bytes(data=audio_bytes, mime_type=mime)])
        return r.text.strip()
    from openai import OpenAI
    cl = OpenAI(api_key=S["OPENAI_API_KEY"])
    r = cl.audio.transcriptions.create(
        model="whisper-1", file=(name, audio_bytes), language="hi",
        prompt="Transport LR bilty: from, to, consignor, consignee, packages, bags, "
               "weight kg, freight, rate, hamali, risk charge, TBB, To Pay, Paid, lorry number, owner, e-way bill, advance")
    return r.text

PROMPT = """Extract transport LR (consignment note) fields from the spoken text (Hindi/Hinglish/Marathi/English).
Return ONLY a JSON object with these keys; use "" if not said, never guess:
lr_no (S. No. / LR / bilty number), date (YYYY-MM-DD or ""), consignor, consignee, frm, to, truck (lorry/truck number, uppercase, no spaces, e.g. CG04AB1234),
driver_mobile (mobile number of the lorry driver, digits only), owner (lorry owner name), ewaybill (E-Way Bill number, digits as said),
items (LIST, one entry per different goods/item mentioned; each entry is an object with: packages (number), packing (e.g. wooden box, bori, drum), descr (goods name); example: "2 wooden box copper rod aur 5 bori chawal" gives two entries), weight (actual weight, number exactly as said, do NOT convert), wunit (unit of actual weight: "KG", "MT" (ton/tonne/metric ton) or "Fixed" if the weight is said to be fixed; "" if not said), cweight (charged weight, number exactly as said), cunit (unit of charged weight: "KG", "MT" or "Fixed"; "" if not said),
ftype (one of TBB, To Pay, Paid, or ""), rate (freight rate exactly as said, e.g. "1200 per MT" or "1200/MT"), freight (freight amount, rupees number), hamali (hamali / loading-unloading charge, rupees number), gstch (GST / GSTIN tax charge, rupees number), riskch (risk charge, rupees number), advance (rupees number), quantity (total quantity as said, e.g. "20 MT" or "500 bags", text),
gst_payer (who pays the GST tax: "Consignor", "Consignee" or "Transporter"; "" if not said), value (declared value of goods as said, text, e.g. "As per challan" or an amount), invoice (INVOICE NUMBER(S) / bill number as text, exactly as said, e.g. INV-2456; several invoices separated by comma).
Charged weight is not needed: put the weight in weight and leave cweight empty. If a weight has no unit said, leave its unit "". Write names in English letters. Text: """
PROMPT_HI = PROMPT.replace("Write names in English letters. Text: ",
    "Write consignor, consignee, frm, to, owner, descr, packing, value and quantity in HINDI DEVANAGARI script "
    "(transliterate English or Hinglish words, e.g. Raipur -> रायपुर, Shree Balaji Steel -> श्री बालाजी स्टील, bori -> बोरी). "
    "Keep truck, lr_no, invoice, ewaybill, driver_mobile, rate, all numbers and the values of ftype, wunit, cunit, gst_payer in English letters/digits. Text: ")

def extract(text):
    if S.get("GEMINI_API_KEY"):
        from google.genai import types
        r = _gen(contents=(PROMPT_HI if hindi_mode() else PROMPT) + text,
            config=types.GenerateContentConfig(response_mime_type="application/json"))
        raw = r.text
    else:
        import anthropic
        cl = anthropic.Anthropic(api_key=S["ANTHROPIC_API_KEY"])
        m = cl.messages.create(model=S.get("CLAUDE_MODEL", "claude-haiku-5-5"), max_tokens=500,
                               messages=[{"role": "user", "content": (PROMPT_HI if hindi_mode() else PROMPT) + text}])
        raw = m.content[0].text
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    return json.loads(raw)

# ---------- Party GST (ek baar daala to yaad rehta hai) ----------
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

def _pkey(name):
    return re.sub(r"\s+", " ", str(name or "")).strip().upper()

def _pnorm(name):
    """Naam milane ke liye: M/S, . , - jaise chinh hatao, SHREE = SHRI, PVT/LTD ek jaisa."""
    t = re.sub(r"\s+", " ", str(name or "")).strip().upper()
    t = re.sub(r"^M\s*/\s*S\.?\s*", "", t)
    t = re.sub(r"[^\w\u0900-\u097F ]", " ", t)
    t = re.sub(r"\bSHREE\b", "SHRI", t)
    t = re.sub(r"\bPRIVATE\b", "PVT", t); t = re.sub(r"\bLIMITED\b", "LTD", t)
    return re.sub(r"\s+", " ", t).strip()

def gst_book():
    """{normalized naam: (party ka naam, GSTIN)} - purane saved LR + party list (naya wala jeetega)."""
    book = {}
    try:
        for r in reversed(lr_all()):   # purane pehle, naye baad mein (naye GSTIN se overwrite)
            for who in ("consignor", "consignee"):
                nm, g = str(r.get(who, "") or "").strip(), str(r.get(who + "_gst", "") or "").strip().upper()
                if nm and g:
                    book[_pnorm(nm)] = (nm, g)
    except Exception:
        pass
    try:
        for v in bill_parties().values():
            if v.get("gstin") and v.get("name"):
                book[_pnorm(v["name"])] = (v["name"], str(v["gstin"]).upper())
    except Exception:
        pass
    return book

def gst_master():
    """{PARTY NAAM: GSTIN} (purane code ke liye)."""
    return {_pkey(nm): g for nm, g in gst_book().values()}

def gst_lookup(name, book=None):
    """Party ke naam se uska saved GSTIN (thoda alag likha ho tab bhi, jaise Shree/Shri, M/S, Pvt Ltd)."""
    k = _pnorm(name)
    if not k:
        return ""
    book = gst_book() if book is None else book
    if k in book:
        return book[k][1]
    m = difflib.get_close_matches(k, list(book), n=1, cutoff=0.9)
    return book[m[0]][1] if m else ""

def remember_gst(d):
    """LR save hone par Consignor/Consignee ka GSTIN party list mein yaad rakho (address/GST type wahi rehte hain)."""
    try:
        p = bill_parties(); changed = False
        for who in ("consignor", "consignee"):
            nm, g = str(d.get(who, "") or "").strip(), str(d.get(who + "_gst", "") or "").strip().upper()
            if not nm or not g:
                continue
            rec = p.get(_pkey(nm), {"name": nm, "addr": "", "tax": "NONE"})
            if rec.get("gstin") != g:
                rec["gstin"] = g
                code = state_of(g)[0]
                if code in GST_STATES:
                    rec["state"] = code
                p[_pkey(nm)] = rec; changed = True
        if changed:
            kv_set(PARTY_KEY, json.dumps(p, ensure_ascii=False))
    except Exception:
        pass   # GST yaad na rahe to bhi LR save ho jaana chahiye

def party_book():
    """Saari saved party (GSTIN ho ya na ho): {normalized naam: (naam, GSTIN ya '')} - LR, party list se."""
    book = {}
    try:
        for r in reversed(lr_all()):
            for who in ("consignor", "consignee"):
                nm = str(r.get(who, "") or "").strip()
                if nm:
                    book[_pnorm(nm)] = (nm, "")
    except Exception:
        pass
    try:
        for nm in parties():
            if str(nm).strip() and _pnorm(nm) not in book:
                book[_pnorm(nm)] = (str(nm).strip(), "")
    except Exception:
        pass
    for k, (nm, g) in gst_book().items():   # jinka GSTIN pata hai
        book[k] = (book.get(k, (nm, ""))[0], g)
    return book

def _party_label(nm, g):
    return f"{nm}  |  {g}" if g else nm

def _pick_party_cb(who):
    """'Saved party' list se chuna to naam + GSTIN dono bhar do."""
    ss = st.session_state
    v = ss.get("pick_" + who)
    if v:
        nm, g = v.rsplit("  |  ", 1) if "  |  " in v else (v, "")
        ss["f_" + who] = nm
        ss["f_cnor_gst" if who == "consignor" else "f_cnee_gst"] = g or gst_lookup(nm)

def _party_gst_cb(who):
    """Consignor/Consignee ka naam badla to uska saved GSTIN bhar do (na mile to khaali)."""
    ss = st.session_state
    k = "f_cnor_gst" if who == "consignor" else "f_cnee_gst"
    book = gst_book()
    g = gst_lookup(ss.get("f_" + who), book)
    cur = str(ss.get(k, "")).strip().upper()
    if g:
        ss[k] = g
    elif cur and cur in {v[1] for v in book.values()}:   # pichhli (doosri) party ka GSTIN tha - hatao; haath se daala naya GSTIN rehne do
        ss[k] = ""

def _gst_upper_cb(k):
    st.session_state[k] = re.sub(r"\s+", "", str(st.session_state.get(k, ""))).upper()

# ---------- form state ----------
MAXI = 8   # ek LR mein max item lines
KEYS = ["lr_no", "consignor", "consignee", "frm", "to", "truck", "driver_mobile", "owner", "ewaybill",
        "weight", "rate", "freight", "hamali", "gstch", "riskch", "advance", "value", "quantity", "invoice"]
GST_PAYERS = ["Transporter", "Consignor", "Consignee"]
COPY_LIST = ["CONSIGNEE COPY", "CONSIGNOR COPY", "DRIVER COPY", "TRANSPORTER COPY"]
def init():
    for k in KEYS:
        st.session_state.setdefault("f_" + k, "")
    st.session_state.setdefault("n_items", 1)
    for i in range(MAXI):
        for p in ("ipk", "ipack", "idesc"):
            st.session_state.setdefault(f"f_{p}_{i}", "")
    st.session_state.setdefault("f_ftype", "TBB")
    st.session_state.setdefault("f_gst_payer", "Transporter")
    st.session_state.setdefault("f_copies", list(ALL_COPIES))
    st.session_state.setdefault("f_date", dt.date.today())
    st.session_state.setdefault("f_cnor_gst", ""); st.session_state.setdefault("f_cnee_gst", "")
    if not st.session_state["f_lr_no"]:
        st.session_state["f_lr_no"] = next_lr_no()

LABEL = {"lr_no": "LR No.", "consignor": "Consignor", "consignee": "Consignee", "frm": "From", "to": "To",
         "truck": "Lorry No.", "driver_mobile": "Mobile", "owner": "Owner", "ewaybill": "E-Way Bill No.",
         "rate": "Rate", "hamali": "Hamali", "gstch": "GSTIN Tax Ch.", "riskch": "Risk Ch.", "quantity": "Quantity",
         "weight": "Weight Actual", "cweight": "Weight Charged", "freight": "Freight Rs.", "advance": "Less Advance",
         "value": "Value", "invoice": "Invoice No."}

def apply(d):
    """Sirf wahi fields bharta hai jo bole gaye; baaki jaise hain waise rehte hain."""
    filled = []
    for k in KEYS:
        v = str(d.get(k, "") or "").strip()
        if k in ("consignor", "consignee"):
            v = match_party(v)
        if v:
            st.session_state["f_" + k] = v
            filled.append(LABEL[k])
    items = d.get("items")
    if not isinstance(items, list):
        items = []
    if not items and any(d.get(x) for x in ("packages", "packing", "descr")):
        items = [{"packages": d.get("packages", ""), "packing": d.get("packing", ""), "descr": d.get("descr", "")}]
    items = [it for it in items if isinstance(it, dict) and any(str(it.get(x, "") or "").strip() for x in ("packages", "packing", "descr"))][:MAXI]
    if items:
        st.session_state["n_items"] = len(items)
        for i in range(MAXI):
            it = items[i] if i < len(items) else {}
            st.session_state[f"f_ipk_{i}"] = str(it.get("packages", "") or "").strip()
            st.session_state[f"f_ipack_{i}"] = str(it.get("packing", "") or "").strip()
            st.session_state[f"f_idesc_{i}"] = str(it.get("descr", "") or "").strip()
        filled.append(f"Items ({len(items)})")
    w = str(d.get("weight", "") or "").strip() or str(d.get("cweight", "") or "").strip()
    u = str(d.get("wunit", "") or "").strip() or str(d.get("cunit", "") or "").strip()
    if w or u:
        st.session_state["f_weight"] = parse_wt(f"{w} {u}")[0]
        if "Weight Actual" not in filled:
            filled.append("Weight Actual")
    if d.get("ftype") in ("TBB", "To Pay", "Paid"):
        st.session_state["f_ftype"] = d["ftype"]
        filled.append("Freight type")
    gp = str(d.get("gst_payer", "") or "").strip().capitalize()
    if gp in GST_PAYERS:
        st.session_state["f_gst_payer"] = gp
        filled.append("GST kaun dega")
    try:
        if d.get("date"):
            st.session_state["f_date"] = dt.date.fromisoformat(d["date"])
    except ValueError:
        pass
    for who in ("consignor", "consignee"):
        if str(d.get(who, "") or "").strip():
            _party_gst_cb(who)
    return filled

def num(x):
    try:
        return float(str(x).replace(",", "") or 0)
    except ValueError:
        return 0.0

def get_items(ss):
    out = []
    for i in range(int(ss.get("n_items", 1))):
        it = {"packages": str(ss.get(f"f_ipk_{i}", "")).strip(), "packing": str(ss.get(f"f_ipack_{i}", "")).strip(),
              "descr": str(ss.get(f"f_idesc_{i}", "")).strip()}
        if any(it.values()):
            out.append(it)
    return out

def parse_wt(text):
    """Actual Wt box ka text ('2 MT', '500 kg', '2.5 ton', 'Fixed', '5 MT fixed') ->
    (chhapne wala text, unit 'KG'/'MT'/'Fixed'). Unit na likha ho to KG."""
    t = str(text or "").strip()
    if not t:
        return "", "KG"
    low = t.lower()
    m = re.search(r"\d[\d,]*(?:\.\d+)?", t)
    n = m.group(0).replace(",", "") if m else ""
    fixed = "fix" in low
    low = re.sub(r"fix(ed)?", " ", low)   # '3mtfixed' jaisa likha ho to bhi MT pakde
    # number se chipka unit bhi chalega: 3MT, 3mt, 2.5ton, 500kg
    if re.search(r"(?<![a-z])(mt|m\.\s*t\.?|tons?|tonnes?|tn)(?![a-z])|टन", low):
        base = "MT"
    elif re.search(r"(kg|kgs|kilo|किलो)", low):
        base = "KG"
    else:
        base = "KG" if n else ""
    if fixed:
        return (f"{n} {base} FIXED".replace("  ", " ") if n else "FIXED"), "Fixed"
    return (f"{n} {base}" if n else t), (base or "KG")

def wtxt(d, which="weight"):
    """Chhapa jaane wala text. Actual: '2 MT', '500 KG', 'Fixed'. Charged: sirf unit - 'MT', 'KG' ya 'FIXED'."""
    wunit = d.get("wunit") or "KG"
    v = str(d.get("weight", "") or "").strip()
    if which == "weight":
        if wunit == "Fixed" and not v:
            return "FIXED"
        if v and not re.search(r"[A-Za-z\u0900-\u097F]", v):   # purane LR: sirf number + alag unit
            return f"{v} {wunit}"
        return v
    unit = d.get("cunit") or wunit
    if not v and unit != "Fixed":
        return ""
    return {"Fixed": "FIXED"}.get(unit, unit)

def items_summary(items):
    """DB / list / WhatsApp ke liye chhota saar."""
    pk = [it["packages"] for it in items if it["packages"]]
    try:
        total = f"{sum(float(x) for x in pk):g}" if pk else ""
    except ValueError:
        total = " + ".join(pk)
    packing = ", ".join(dict.fromkeys(it["packing"] for it in items if it["packing"]))
    descr = "; ".join(it["descr"] for it in items if it["descr"])
    return total, packing, descr

# ---------- QR code ----------
def lr_qr_text(d):
    """QR mein LR ki zaroori details (scan karne par text dikhta hai)."""
    try:
        dd = dt.date.fromisoformat(d["date"]).strftime("%d-%m-%Y")
    except ValueError:
        dd = d["date"]
    goods = "; ".join(" ".join(x for x in (it["packages"], it["packing"], it["descr"]) if x) for it in (d.get("items") or []))
    rows = [("LR No", d["lr_no"]), ("Date", dd), ("From", d["frm"]), ("To", d["to"]), ("Consignor", d["consignor"]),
            ("Consignee", d["consignee"]), ("Truck", d["truck"]), ("Goods", goods[:70]),
            ("Wt", wtxt(d)), ("Freight", (d["ftype"] + " " + d["freight"]).strip()), ("E-Way", d.get("ewaybill", "")),
            ("Inv", d.get("invoice", "")[:40])]
    return "\n".join(f"{k}: {v}" for k, v in rows if v)

import re, base64, hmac, hashlib, zlib

_F = ["lr_no", "date", "frm", "to", "consignor", "consignee", "truck", "weight", "cweight", "ftype",
      "freight", "advance", "rate", "hamali", "gstch", "riskch", "value", "invoice",
      "driver_mobile", "owner", "ewaybill", "quantity", "gst_payer"]

def _qr_secret():
    return str(S.get("QR_SECRET") or "sn-voice-lr").encode()

def _clean(x):
    return str(x or "").replace("\x1f", " ").replace("\x1e", " ").replace("\x1d", " ")

def lr_token(d, descr_max=None):
    """LR ki saari details ek chhote, signed token mein (database ke bina link se LR wapas ban jaata hai)."""
    items = d.get("items") or []
    rows = []
    for it in items:
        ds = _clean(it["descr"])
        rows.append("\x1f".join([_clean(it["packages"]), _clean(it["packing"]), ds[:descr_max] if descr_max else ds]))
    head = "\x1f".join(_clean(d.get(k, "")) for k in _F) + "\x1f" + ("1" if d.get("sign", True) else "0") + "\x1f" + _clean(d.get("wunit") or "KG") + "\x1f" + _clean(d.get("cunit") or "KG")
    head += "\x1f" + _clean(d.get("consignor_gst", "")) + "\x1f" + _clean(d.get("consignee_gst", ""))   # purane QR mein ye nahi the - koi dikkat nahi
    raw = (head + "\x1d" + "\x1e".join(rows)).encode("utf-8")
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    comp = co.compress(raw) + co.flush()
    sig = hmac.new(_qr_secret(), comp, hashlib.sha256).digest()[:6]
    return base64.urlsafe_b64encode(sig + comp).decode().rstrip("=")

def lr_from_token(tok):
    b = base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4))
    sig, comp = b[:6], b[6:]
    if not hmac.compare_digest(sig, hmac.new(_qr_secret(), comp, hashlib.sha256).digest()[:6]):
        raise ValueError("signature galat")
    do = zlib.decompressobj(-15)
    raw = do.decompress(comp, 20000).decode("utf-8")
    head, _, rest = raw.partition("\x1d")
    p = head.split("\x1f")
    d = {k: p[i] if i < len(p) else "" for i, k in enumerate(_F)}
    d["sign"] = (p[len(_F)] != "0") if len(p) > len(_F) else True
    d["wunit"] = p[len(_F) + 1] if len(p) > len(_F) + 1 and p[len(_F) + 1] else "KG"
    d["cunit"] = p[len(_F) + 2] if len(p) > len(_F) + 2 and p[len(_F) + 2] else "KG"
    d["consignor_gst"] = p[len(_F) + 3] if len(p) > len(_F) + 3 else ""
    d["consignee_gst"] = p[len(_F) + 4] if len(p) > len(_F) + 4 else ""
    d["gst_payer"] = d.get("gst_payer") or "Transporter"; d["copies"] = list(ALL_COPIES)
    items = []
    for r in rest.split("\x1e") if rest else []:
        q = (r.split("\x1f") + ["", "", ""])[:3]
        items.append({"packages": q[0], "packing": q[1], "descr": q[2]})
    d["items"] = items
    d["packages"], d["packing"], d["descr"] = items_summary(items)
    return d

def lr_qr_payload(d):
    """APP_URL ho to QR mein LR kholne ka link, warna LR ki details ka text."""
    base = str(cfg("APP_URL")).strip().rstrip("/")
    if base:
        if not base.startswith("http"):
            base = "https://" + base
        url = base + "/?lr=" + lr_token(d)
        if len(url) > 520:
            url = base + "/?lr=" + lr_token(d, descr_max=40)
        return url
    return lr_qr_text(d)

def pdf_name(d):
    """PDF ki file ka naam = Consignor + LR number + date (search karna aasaan)."""
    import unicodedata
    def clean(x, n):
        t = "".join(ch if (unicodedata.category(ch)[0] in "LMN" or ch in " .-_") else " " for ch in str(x or ""))
        return re.sub(r"\s+", " ", t).strip(" .")[:n]
    try:
        ds = dt.date.fromisoformat(str(d.get("date"))).strftime("%d-%m-%Y")
    except Exception:
        ds = ""
    return " ".join(x for x in (clean(d.get("consignor"), 50), clean(d.get("lr_no"), 20), ds) if x) + ".pdf"

def _auto_dl(data, fname, mime="application/pdf"):
    """Save ke baad PDF apne aap download (browser mein)."""
    import streamlit.components.v1 as components, time as _t
    b64 = base64.b64encode(data).decode()
    components.html(f"""<!-- {_t.time()} --><script>
(function(){{ const s = atob("{b64}"); const a = new Uint8Array(s.length); for (let i = 0; i < s.length; i++) a[i] = s.charCodeAt(i);
let W = window; try {{ if (window.parent && window.parent.document) W = window.parent; }} catch (e) {{}}
const l = W.document.createElement("a"); l.href = W.URL.createObjectURL(new W.Blob([a], {{type: "{mime}"}})); l.download = {json.dumps(fname)};
l.style.display = "none"; W.document.body.appendChild(l); l.click(); setTimeout(() => l.remove(), 2000); }})();
</script>""", height=0)

def _defer_cb(key):
    """Button ka kaam agle run mein (taaza details ke saath) - taaki aakhri bhara box bhi save/PDF mein aaye."""
    st.session_state["_defer"] = key

def _run_defer(key, cb, args=(), dl=None):
    ss = st.session_state
    if dl is not None and ss.get("_autodl") == key:
        ss.pop("_autodl", None)
        _auto_dl(dl[0], dl[1])
        st.download_button("⬇️ PDF download na hui ho to yahan dabayein", dl[0], file_name=dl[1], mime="application/pdf",
                           use_container_width=True, key="again_" + key)
    if ss.get("_defer") != key:
        return
    ss.pop("_defer", None)
    for m in ("msg2", "bmsg"):
        ss.pop(m, None)
    _before = {k: ss[k] for k in list(ss.keys()) if str(k).startswith(("msg", "bmsg"))}
    g = globals()
    _ob = g.get("open_bill_cb")
    if _ob:   # bill page kholna agle run ki shuruaat mein (menu ban chuka hai)
        g["open_bill_cb"] = lambda no, *a, **k: ss.__setitem__("_open_bill_next", no)
    try:
        r = cb(*args)
    finally:
        if _ob:
            g["open_bill_cb"] = _ob
    ok = r is True or (r is None and any(str(k).startswith(("msg", "bmsg")) and isinstance(v, (tuple, list)) and v and v[0] == "success"
                                         and _before.get(k) is not v for k, v in ss.items()))
    if dl is not None and ok:
        ss["_autodl"] = key
    st.rerun()

def print_button(pdf_bytes, label="🖨️ Print", key="p"):
    """Button dabate hi browser ka Print dialog khulta hai (PDF chhupi frame mein load hoti hai).
    Mobile par PDF naye tab mein khulti hai, wahan se Share > Print karein."""
    import streamlit.components.v1 as components
    b64 = base64.b64encode(pdf_bytes).decode()
    components.html(f"""
<style>
 body{{margin:0;font-family:"Source Sans Pro",sans-serif}}
 button{{width:100%;height:40px;border-radius:8px;border:1px solid rgba(49,51,63,.25);background:#fff;
   font-size:15px;cursor:pointer;color:#31333F}}
 button:hover{{border-color:#ff4b4b;color:#ff4b4b}}
</style>
<button id="b">{label}</button>
<script>
const b64 = "{b64}";
function blobUrl(){{
  const bin = atob(b64); const arr = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
  return URL.createObjectURL(new Blob([arr], {{type: "application/pdf"}}));
}}
document.getElementById("b").onclick = function(){{
  const url = blobUrl();
  if (/Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent)) {{ window.open(url, "_blank"); return; }}
  let f = document.getElementById("pf");
  if (f) f.remove();
  f = document.createElement("iframe");
  f.id = "pf"; f.style.position = "fixed"; f.style.width = "1px"; f.style.height = "1px";
  f.style.border = "0"; f.style.opacity = "0"; f.src = url;
  f.onload = function(){{
    setTimeout(function(){{
      try {{ f.contentWindow.focus(); f.contentWindow.print(); }}
      catch (e) {{ window.open(url, "_blank"); }}
    }}, 300);
  }};
  document.body.appendChild(f);
}};
</script>""", height=44)

def pdf_to_png(pdf_bytes):
    try:
        try:
            import pymupdf as fz
        except ImportError:
            import fitz as fz
        doc = fz.open(stream=pdf_bytes, filetype="pdf")
        return doc[0].get_pixmap(dpi=140).tobytes("png")
    except Exception:
        return None

def _qr(text):
    """QR banata hai reportlab ke apne encoder se (koi extra library nahi chahiye)."""
    from reportlab.graphics.barcode import qrencoder
    q = qrencoder.QRCode(None, qrencoder.QRErrorCorrectLevel.L)
    q.addData(text)
    q.make()
    return q

def qr_matrix(text):
    q = _qr(text)
    n = q.getModuleCount()
    return [[bool(q.isDark(r, c)) for c in range(n)] for r in range(n)]

def qr_png(text, box=12, border=4):
    from PIL import Image
    m = qr_matrix(text)
    n = len(m)
    im = Image.new("1", ((n + 2 * border) * box,) * 2, 1)
    px = im.load()
    for r, row in enumerate(m):
        for c, v in enumerate(row):
            if v:
                for y in range((r + border) * box, (r + border + 1) * box):
                    for x in range((c + border) * box, (c + border + 1) * box):
                        px[x, y] = 0
    buf = io.BytesIO()
    im.convert("L").save(buf, "PNG")
    return buf.getvalue()

# ---------- PDF (white LR, original format) ----------
# Code string mein hai taaki Streamlit ka 'magic' har draw call ka None screen par na chhape.

# ---------- Hindi (Devanagari) PDF mein ----------
# Reportlab Hindi ke aadhe akshar/matra theek nahi jodta, isliye Hindi wala text Pillow (raqm) se
# sahi shape karke chhoti tasveer banakar PDF mein lagaya jaata hai. English text pehle jaisa hi.
DEVA = re.compile("[ऀ-ॿ]")
_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
_HS = 8   # 1 pt = 8 pixel (saaf print ke liye)

@functools.lru_cache(maxsize=64)
def _hfont(bold, px):
    from PIL import ImageFont
    path = os.path.join(_FONT_DIR, "Hind-Bold.ttf" if bold else "Hind-Regular.ttf")
    try:
        return ImageFont.truetype(path, px, layout_engine=ImageFont.Layout.RAQM)
    except Exception:
        return ImageFont.truetype(path, px)

def has_hindi(s):
    return bool(DEVA.search(str(s or "")))

def hwidth(s, f, sz):
    """Text ki chaudai (points) - Hindi ho to Hind font se, warna reportlab se."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    s = str(s or "")
    if has_hindi(s):
        return _hfont("Bold" in f, int(sz * _HS)).getlength(s) / _HS
    return stringWidth(s, f, sz)

def hsplit(s, f, sz, w):
    """Shabd tod kar lines banao (Hindi + English dono ke liye)."""
    lines, cur = [], ""
    for word in str(s or "").split(" "):
        t = (cur + " " + word).strip()
        if cur and hwidth(t, f, sz) > w:
            lines.append(cur); cur = word
        else:
            cur = t
    if cur:
        lines.append(cur)
    return lines

def hdraw(c, x, y, s, f, sz, rgb, al="l"):
    """Hindi text ko sahi jod-tod ke saath (x, y baseline) par chhapo."""
    from PIL import Image, ImageDraw
    from reportlab.lib.utils import ImageReader
    fnt = _hfont("Bold" in f, int(sz * _HS))
    w = fnt.getlength(s); asc, desc = fnt.getmetrics()
    im = Image.new("RGBA", (int(w) + 4, asc + desc), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((0, 0), s, font=fnt, fill=tuple(int(v * 255) for v in rgb) + (255,))
    wp = w / _HS
    x0 = x - (wp / 2 if al == "c" else wp if al == "r" else 0)
    c.drawImage(ImageReader(im), x0, y - desc / _HS, im.width / _HS, im.height / _HS, mask="auto")

_PDF_SRC = r'''
from reportlab.lib.utils import simpleSplit, ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
LOGO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.png")
SIGN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "signature.png")
SEAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seal.png")   # mohar + sign (For, ... / Proprietor)
has_sign = lambda: os.path.exists(SEAL) or os.path.exists(SIGN)
# Prajapati Cargo Movers ka LR: A4 landscape. Design grid 1600 x 1290 (sample LR jaisa), page par fit.
PW, PH = 842.0, 595.0
KX, KY = PW / 1600.0, PH / 1290.0
K = KX
NAVY = (0.04, 0.17, 0.47); INK = (0, 0, 0); HRED = (0.80, 0.05, 0.09); RED = HRED   # NAVY = dark blue (matter), HRED = heading
LIGHT = (0.90, 0.94, 1.0); PINKT = (1.0, 0.92, 0.92)
COPY_OPTS = ["CONSIGNEE COPY", "CONSIGNOR COPY", "DRIVER COPY", "TRANSPORTER COPY"]

def _rs_ps(x):
    """Amount ko Rs aur P mein baanto: 12500.5 -> ('12,500', '50'). Khaali/0 -> ('', '')."""
    v = num(x)
    if not v:
        return "", ""
    rs, ps = inr(v).split(".")
    return rs, ps

def lr_total(d):
    """Freight + Hamali + GSTIN Tax Ch. + Risk Ch. (Advance ghatane se pehle)."""
    return sum(num(d.get(k)) for k in ("freight", "hamali", "gstch", "riskch"))

def make_pdf(d):
    COMPANY = cfg("COMPANY_NAME")
    ADDRESS = cfg("COMPANY_ADDRESS")
    MOBILES = [m.strip() for m in cfg("MOBILES").split(",") if m.strip()]
    TAGLINE = cfg("TAGLINE")
    JURIS = cfg("JURISDICTION")
    PAN, TID = cfg("PAN"), cfg("TRANSPORT_ID") or cfg("GSTIN")
    BANK, BRANCH, ACNO, IFSC = cfg("BANK_NAME"), cfg("BANK_BRANCH"), cfg("BANK_AC"), cfg("BANK_IFSC")
    copies = [x for x in (d.get("copies") or []) if x] or list(ALL_COPIES)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(PW, PH))
    c.setTitle(f"LR {d.get('lr_no', '')}")
    X = lambda x: x * KX
    Y = lambda y: PH - y * KY
    def T(x, y, s, sz=8, f="Helvetica", rgb=INK, al="l", maxw=None):
        s = str(s or "")
        if not s:
            return
        while maxw and hwidth(s, f, sz) > maxw * KX and sz > 4:
            sz -= 0.5
        if has_hindi(s):
            hdraw(c, X(x), Y(y), s, f, sz, rgb, al); return
        c.setFillColorRGB(*rgb); c.setFont(f, sz)
        {"l": c.drawString, "c": c.drawCentredString, "r": c.drawRightString}[al](X(x), Y(y), s)
    def L(x1, y1, x2, y2, w=0.8, dash=None, rgb=NAVY):
        c.setStrokeColorRGB(*rgb); c.setLineWidth(w)
        c.setDash(*dash) if dash else c.setDash()
        c.line(X(x1), Y(y1), X(x2), Y(y2)); c.setDash()
    def R(x1, y1, x2, y2, w=0.8, rgb=NAVY, fill=None, rad=0):
        c.setStrokeColorRGB(*rgb); c.setLineWidth(w)
        if fill:
            c.setFillColorRGB(*fill)
        if rad:
            c.roundRect(X(x1), Y(y2), (x2 - x1) * KX, (y2 - y1) * KY, rad, stroke=1, fill=1 if fill else 0)
        else:
            c.rect(X(x1), Y(y2), (x2 - x1) * KX, (y2 - y1) * KY, stroke=1, fill=1 if fill else 0)
    def dots(x1, x2, y):
        L(x1, y, x2, y, 0.6, [0.6, 2.2], (0.25, 0.25, 0.35))
    def field(lab, x, y, x2, val, vsz=12.5, gst="", wrap=False):
        T(x, y, lab, 11, "Helvetica", NAVY)
        x1 = x + stringWidth(lab, "Helvetica", 11) / KX + 8
        dots(x1, x2, y + 4)
        val = str(val or "").strip()
        gs = ("GSTIN: " + gst) if gst else ""
        gw = min(stringWidth(gs, "Helvetica-Bold", 9) / KX, (x2 - x1) * 0.45) + 14 if gs else 0
        mw = x2 - x1 - 6 - gw
        if wrap and val and hwidth(val, "Helvetica-Bold", 11) > mw * KX:
            # naam lamba hai (ek se zyada party) - doosri line mein le jao
            W1, W2 = x2 - x1 - 6, x2 - x - 12 - gw
            fs = 12
            while True:     # dono line mein poora naam aa jaye, us hisaab se font
                first = (hsplit(val, "Helvetica-Bold", fs, W1 * KX) or [val])[0]
                rest = val[len(first):].strip(" ,")
                if hwidth(rest, "Helvetica-Bold", fs) <= W2 * KX or fs <= 8.5:
                    break
                fs -= 0.5
            T(x1 + 6, y - 2, first, fs, "Helvetica-Bold", INK, maxw=W1)
            y2 = y + 32
            dots(x, x2, y2 + 4)
            if gs:
                T(x2, y2 - 2, gs, 9, "Helvetica-Bold", INK, "r", maxw=(x2 - x1) * 0.45)
            T(x + 6, y2 - 2, rest, fs, "Helvetica-Bold", INK, maxw=x2 - x - 12 - gw)
            return
        if gs:
            T(x2, y - 2, gs, 9, "Helvetica-Bold", INK, "r", maxw=(x2 - x1) * 0.45)
        T(x1 + 6, y - 2, val, vsz, "Helvetica-Bold", INK, maxw=mw)

    try:
        dd = dt.date.fromisoformat(d["date"]).strftime("%d-%m-%Y")
    except ValueError:
        dd = d["date"]
    items = d.get("items")
    if items is None:
        items = [{"packages": d.get("packages", ""), "packing": d.get("packing", ""), "descr": d.get("descr", "")}]
    adv = num(d.get("advance")); total = lr_total(d)
    payer = d.get("gst_payer") or "Transporter"

    for copy_title in copies:
        hide_amt = copy_title == "CONSIGNOR COPY"   # Consignor copy: hamesha TO PAY, koi rakam nahi
        c.setFillColorRGB(1, 1, 1); c.rect(0, 0, PW, PH, fill=1, stroke=0)   # safed LR
        R(28, 18, 1572, 1272, 2.0, rad=6)
        # ---- header ----
        if PAN:
            T(62, 58, "PAN No. : " + PAN, 10.5, "Helvetica-Bold", NAVY)
        if TID:
            T(62, 90, "TRANSPORT ID : " + TID, 10.5, "Helvetica-Bold", NAVY)
        cw = stringWidth(copy_title, "Helvetica-Bold", 14) / KX + 50
        R(805 - cw / 2, 36, 805 + cw / 2, 82, 1.2, HRED, fill=PINKT, rad=8)
        T(805, 70, copy_title, 14, "Helvetica-Bold", HRED, "c")
        for i, m in enumerate(MOBILES[:3]):
            T(1540, 60 + i * 34, ("Mobile : " if i == 0 else "") + m, 11.5, "Helvetica", NAVY, "r")
        if os.path.exists(LOGO):
            c.drawImage(ImageReader(LOGO), X(58), Y(262), 168 * KX, 164 * KY, preserveAspectRatio=True, anchor="c", mask="auto")
        T(880, 205, COMPANY.upper(), 50, "Times-Bold", HRED, "c", maxw=1270)
        if TAGLINE:
            tw = stringWidth(TAGLINE.upper(), "Helvetica-Bold", 14) / KX + 40
            R(805 - tw / 2, 222, 805 + tw / 2, 268, 0.8, NAVY, fill=NAVY, rad=4)
            T(805, 256, TAGLINE.upper(), 14, "Helvetica-Bold", (1, 1, 1), "c", maxw=900)
        T(805, 305, ADDRESS, 12, "Helvetica", NAVY, "c", maxw=1450)
        L(28, 322, 1572, 322, 2.2, rgb=HRED); L(28, 328, 1572, 328, 0.7)
        # ---- details ----
        T(62, 368, "S. No. :", 11, "Helvetica", NAVY)
        T(160, 366, d["lr_no"], 15, "Helvetica-Bold", INK, maxw=420)
        field("Date :", 1240, 368, 1540, dd, 13)
        field("Consignor's Name", 62, 418, 775, d["consignor"], 12.5, str(d.get("consignor_gst") or "").strip().upper(), wrap=True)
        field("Consignee", 820, 418, 1540, d["consignee"], 12.5, str(d.get("consignee_gst") or "").strip().upper(), wrap=True)
        field("From", 62, 495, 775, d["frm"], 13)
        field("To", 820, 495, 1540, d["to"], 13)
        field("Lorry No.", 62, 555, 410, d["truck"], 12.5)
        field("Mobile", 420, 555, 775, d.get("driver_mobile", ""), 12)
        field("Owner", 820, 555, 1540, d.get("owner", ""), 12.5)
        field("Invoice No.", 62, 615, 775, d.get("invoice", ""), 12)
        field("E-Way Bill No.", 820, 615, 1540, d.get("ewaybill", ""), 12)
        # ---- table ----
        TT, TH, TB, BOT = 635, 705, 1045, 1125   # table top, header bottom, body bottom (left), table bottom (right)
        XP, XD, XA, XC, XR, XRS, XPS, XE = 46, 178, 735, 892, 1050, 1207, 1495, 1552
        R(XP, TT, XE, TH, 1.0, fill=LIGHT)
        R(XR, 1074, XE, BOT, 1.0, fill=PINKT)
        L(XP, TH, XP, TB, 1.0); L(XE, TH, XE, BOT, 1.0)
        for x in (XD, XA):
            L(x, TT, x, TB, 1.0)
        L(XC, 672, XC, TB, 1.0)
        L(XR, TT, XR, BOT, 1.0); L(XRS, TT, XRS, BOT, 1.0); L(XPS, 672, XPS, BOT, 1.0)
        L(XA, 672, XR, 672, 1.0); L(XRS, 672, XE, 672, 1.0)
        T((XP + XD) / 2, 676, "Packages", 11, "Helvetica-Bold", NAVY, "c")
        T((XD + XA) / 2, 676, "Description (Said to Contain)", 11.5, "Helvetica-Bold", NAVY, "c")
        T((XA + XR) / 2, 658, "Weight", 11.5, "Helvetica-Bold", NAVY, "c")
        T((XA + XC) / 2, 694, "Actual", 11, "Helvetica-Bold", NAVY, "c"); T((XC + XR) / 2, 694, "Charged", 11, "Helvetica-Bold", NAVY, "c")
        T((XR + XRS) / 2, 678, "Rate", 11.5, "Helvetica-Bold", NAVY, "c")
        T((XRS + XE) / 2, 658, "Amount to Pay / Paid", 10, "Helvetica-Bold", NAVY, "c")
        T((XRS + XPS) / 2, 694, "Rs.", 11, "Helvetica-Bold", NAVY, "c"); T((XPS + XE) / 2, 694, "P.", 11, "Helvetica-Bold", NAVY, "c")
        # charges (right side)
        rows = [(TH, 870, "", d["freight"]), (870, 921, "Hamali", d.get("hamali")), (921, 972, "GSTIN Tax Ch.", d.get("gstch")),
                (972, 1023, "Risk Ch.", d.get("riskch")), (1023, 1074, "Less Advance", d.get("advance")),
                (1074, BOT, "TOTAL", f"{total - adv:g}" if (total or adv) else "")]
        for y1, y2, lab, val in rows:
            if y1 > TH:
                L(XRS, y1, XE, y1, 1.0)
            if lab:
                T((XR + XRS) / 2, (y1 + y2) / 2 + (6 if lab != "TOTAL" else 8), lab, 11 if lab != "TOTAL" else 19,
                  "Helvetica-Bold" if lab == "TOTAL" else "Helvetica", HRED if lab == "TOTAL" else NAVY, "c", maxw=150)
            rs, ps = ("", "") if hide_amt else _rs_ps(val)
            ym = (y1 + y2) / 2 + 6 if y1 > TH else TH + 45
            T(XPS - 10, ym + (2 if lab == "TOTAL" else 0), rs, 13 if lab != "TOTAL" else 21, "Helvetica-Bold", INK, "r", maxw=270)
            T((XPS + XE) / 2, ym, ps, 11, "Helvetica-Bold", INK, "c")
        if d.get("freight") and not hide_amt:
            T(XRS + 12, TH + 18, "Freight", 9, "Helvetica", NAVY)
        L(XP, BOT, XE, BOT, 1.0)
        # rate + freight type
        T((XR + XRS) / 2, TH + 45, "" if hide_amt else d.get("rate", ""), 12.5, "Helvetica-Bold", INK, "c", maxw=148)
        T((XR + XRS) / 2, TH + 120, "TO PAY" if hide_amt else (d.get("ftype") or "").upper(), 17, "Helvetica-Bold", INK, "c", maxw=148)
        # weight
        T((XA + XC) / 2, TH + 22, "As Declared by", 9, "Helvetica", NAVY, "c"); T((XA + XC) / 2, TH + 42, "Consignor", 9, "Helvetica", NAVY, "c")
        T((XA + XC) / 2, TH + 90, wtxt(d, "weight"), 13, "Helvetica-Bold", INK, "c", maxw=150)
        T((XC + XR) / 2, TH + 90, wtxt(d, "cweight"), 13, "Helvetica-Bold", INK, "c", maxw=150)
        # description: Value, items, Quantity
        T(XD + 22, TH + 40, "Value :", 13, "Helvetica-Bold", NAVY)
        T(XD + 125, TH + 40, d.get("value", ""), 13, "Helvetica-Bold", INK, maxw=XA - XD - 140)
        n = max(len(items), 1)
        y0, y1 = TH + 92, TB - 92
        step = min(44, (y1 - y0) / n)
        fs = 13 if n <= 4 else 11.5 if n <= 6 else 10
        y = y0
        for it in items:
            lines = hsplit(it["descr"], "Helvetica-Bold", fs, (XA - XD - 40) * KX)[:2] if n <= 3 else [it["descr"]]
            _pk = re.sub(r"(\d)([A-Za-z])", r"\1 \2", re.sub(r"\s+", " ", str(it["packing"] or "")).strip())
            _grp = [g_.strip(" ,") for g_ in re.split(r"\s*,\s*|\s+(?=\d)", _pk) if g_.strip(" ,")]
            if it["packages"] and _grp:
                _grp[0] = f"{it['packages']} {_grp[0]}"
            elif it["packages"]:
                _grp = [str(it["packages"])]
            pls = [ln_ for g_ in _grp for ln_ in (hsplit(g_, "Helvetica-Bold", fs, (XD - XP - 10) * KX) or [g_])][:3] or [""]   # packing 2-3 line
            for k_, ln in enumerate(pls):
                T((XP + XD) / 2, y + k_ * 22, ln, fs, "Helvetica-Bold", INK, "c", maxw=XD - XP - 10)
            for k_, ln in enumerate(lines or [""]):
                T(XD + 22, y + k_ * 22, ln, fs, "Helvetica-Bold", INK, maxw=XA - XD - 40)
            y += max(step, 22 * max(len(lines or [""]), len(pls)) + 14)
        T(XD + 22, TB - 40, "Quantity :", 13, "Helvetica-Bold", NAVY)
        T(XD + 155, TB - 40, d.get("quantity", ""), 13, "Helvetica-Bold", INK, maxw=XA - XD - 170)
        # bank + carriers note row
        L(XP, TB, XR, TB, 1.0); L(XP, TB, XP, BOT, 1.0); L(XA, TB, XA, BOT, 1.0)
        bl = "Bank Details : " + ", ".join(x for x in (BANK, BRANCH) if x) if (BANK or BRANCH) else ""
        T(XP + 10, TB + 33, bl, 11, "Helvetica-Bold", NAVY, maxw=XA - XP - 20)
        ac = " ".join(x for x in ((f"A/c. No.: {ACNO}" if ACNO else ""), (f"IFSC Code : {IFSC}" if IFSC else "")) if x)
        T(XP + 10, TB + 70, ac, 11, "Helvetica-Bold", NAVY, maxw=XA - XP - 20)
        T((XA + XR) / 2, TB + 33, "Carriers is not responsible for", 10, "Helvetica-Bold", NAVY, "c", maxw=XR - XA - 10)
        T((XA + XR) / 2, TB + 70, "Leakage, Breakage & Damage.", 10, "Helvetica-Bold", NAVY, "c", maxw=XR - XA - 10)
        # ---- footer ----
        if JURIS:
            T(50, 1180, f"SUBJECT TO {JURIS.upper()} JURISDICTION", 10.5, "Helvetica-Bold", NAVY)
        x = 50
        T(x, 1240, "GSTIN TAX TO BE PAID BY", 10, "Helvetica-Bold", NAVY); x += stringWidth("GSTIN TAX TO BE PAID BY", "Helvetica-Bold", 10) / KX + 14
        for lab in ("Consignor", "Consignee", "Transporter"):
            R(x, 1208, x + 46, 1250, 1.0)
            if payer == lab:
                # bada ✔ tick (photo jaisa), box ke upar tak
                p_ = c.beginPath(); p_.moveTo(X(x + 4), Y(1222)); p_.lineTo(X(x + 18), Y(1248)); p_.lineTo(X(x + 56), Y(1168))
                c.setStrokeColorRGB(0.96, 0.42, 0.08); c.setLineWidth(3.4); c.setLineCap(1); c.setLineJoin(1)
                c.drawPath(p_, stroke=1, fill=0); c.setLineCap(0); c.setLineJoin(0)
            x += 56
            T(x, 1240, lab.upper(), 10, "Helvetica-Bold", NAVY); x += stringWidth(lab.upper(), "Helvetica-Bold", 10) / KX + 18
        try:    # QR code (scan karne par LR khulta hai)
            mat = qr_matrix(lr_qr_payload(d)); nq = len(mat); qs = 90.0; cq = qs / nq; qx, qy = 935, 1166
            c.setFillColorRGB(0, 0, 0)
            for r_, row_ in enumerate(mat):
                for k_, v_ in enumerate(row_):
                    if v_:
                        c.rect(X(qx + k_ * cq), Y(qy + (r_ + 1) * cq * KX / KY), cq * KX + 0.15, cq * KX + 0.15, stroke=0, fill=1)
            T(qx + qs + 10, 1212, "Scan to", 7.5, "Helvetica-Bold", NAVY); T(qx + qs + 10, 1230, "open LR", 7.5, "Helvetica-Bold", NAVY)
        except Exception:
            pass
        if d.get("sign", True) and os.path.exists(SEAL):     # seal mein hi "For, ..." aur "Proprietor" hai
            c.drawImage(ImageReader(SEAL), X(1150), Y(1266), (1560 - 1150) * KX, (1266 - 1138) * KY,
                        preserveAspectRatio=True, anchor="e", mask="auto")
            c.showPage(); continue
        T(1555, 1188, "For, " + COMPANY.upper(), 12.5, "Times-Bold", HRED, "r", maxw=420)
        if d.get("sign", True) and os.path.exists(SIGN):
            c.drawImage(ImageReader(SIGN), X(1300), Y(1252), 230 * KX, 58 * KY, preserveAspectRatio=True, anchor="c", mask="auto")
        T(1555, 1262, "Authorised Signatory", 9, "Helvetica", NAVY, "r")
        c.showPage()
    c.save()
    return buf.getvalue()
'''
exec(compile(_PDF_SRC, 'pdf_code', 'exec'), globals())

def prep_png(data, ink=None, max_w=700):
    """Logo/signature ki photo ko transparent PNG banata hai (light ya kaale background se)."""
    from PIL import Image, ImageFilter, ImageDraw
    im = Image.open(io.BytesIO(data))
    im.load()
    if im.width > 1100:
        im = im.resize((1100, int(im.height * 1100 / im.width)), Image.LANCZOS)
    if im.mode in ("RGBA", "LA") and im.getchannel("A").getextrema()[0] < 250:
        out = im.convert("RGBA")
    else:
        g = im.convert("L")
        mean = g.resize((1, 1), Image.BOX).getpixel((0, 0))
        if mean > 100:      # halka background (safed/copy ka kaagaz), gehri lakeer
            import numpy as np
            a = np.asarray(im.convert("RGB")).astype(np.float32)
            gg = a.mean(axis=2)
            gi = Image.fromarray(gg.astype(np.uint8))
            bg = np.asarray(gi.filter(ImageFilter.MaxFilter(23)).filter(ImageFilter.GaussianBlur(18))).astype(np.float32)
            al = np.clip((np.clip(bg - gg, 0, 255) - 38) / 45.0, 0, 1)
            al = al ** 0.7                               # halki lakeer thodi gehri
            strong = al > 0.8
            if ink:
                col = tuple(ink)                         # signature: tay kiya hua ink rang
            else:                                        # logo: photo ka apna rang (aam taur par kaala)
                col = tuple(int(x) for x in (np.median(a[strong], axis=0) if strong.sum() > 50 else (0, 0, 0)))
            out = Image.new("RGBA", im.size, col + (0,))
            out.putalpha(Image.fromarray((al * 255).astype(np.uint8)))
        else:               # kaala background, patli outline wali lakeer
            mask = g.point(lambda v: 255 if v > 8 else 0).filter(ImageFilter.MaxFilter(3))
            fl = mask.copy()
            ImageDraw.floodfill(fl, (0, 0), 128)
            filled = fl.point(lambda v: 0 if v == 128 else 255).filter(ImageFilter.MinFilter(3))
            alpha = filled.filter(ImageFilter.GaussianBlur(1.2))
            out = Image.new("RGBA", im.size, tuple(ink or (10, 25, 140)) + (0,))
            out.putalpha(alpha)
    box = out.getchannel("A").point(lambda v: 255 if v > 20 else 0).getbbox()
    if box:
        m = 6
        out = out.crop((max(0, box[0] - m), max(0, box[1] - m), min(out.width, box[2] + m), min(out.height, box[3] + m)))
    if out.width > max_w:
        out = out.resize((max_w, int(out.height * max_w / out.width)), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()

# ---------- WhatsApp par PDF bhejna (Meta WhatsApp Cloud API) ----------
def wa_ready():
    return bool(S.get("WA_TOKEN") and S.get("WA_PHONE_ID"))

def wa_number(raw):
    n = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return "91" + n if len(n) == 10 else n

def send_wa(pdf_bytes, fname, to, caption, summary):
    """PDF ko WhatsApp par bhejta hai. WA_TEMPLATE ho to approved template (kabhi bhi chalta hai),
    warna seedha document (sirf tab jab samne wale ne pichhle 24 ghante mein business number ko message kiya ho)."""
    import requests
    ver = S.get("WA_API_VERSION", "v25.0")
    base = f"https://graph.facebook.com/{ver}/{S['WA_PHONE_ID']}"
    head = {"Authorization": "Bearer " + str(S["WA_TOKEN"])}
    r = requests.post(base + "/media", headers=head, timeout=60,
                      data={"messaging_product": "whatsapp", "type": "application/pdf"},
                      files={"file": (fname, pdf_bytes, "application/pdf")})
    if r.status_code >= 300:
        raise RuntimeError("PDF upload fail: " + r.text[:300])
    media_id = r.json()["id"]
    to = wa_number(to)
    if S.get("WA_TEMPLATE"):
        msg = {"messaging_product": "whatsapp", "to": to, "type": "template",
               "template": {"name": S["WA_TEMPLATE"], "language": {"code": S.get("WA_LANG", "en")},
                            "components": [
                                {"type": "header", "parameters": [{"type": "document", "document": {"id": media_id, "filename": fname}}]},
                                {"type": "body", "parameters": [{"type": "text", "text": summary}]}]}}
    else:
        msg = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "document",
               "document": {"id": media_id, "filename": fname, "caption": caption}}
    r = requests.post(base + "/messages", headers=head, json=msg, timeout=60)
    if r.status_code >= 300:
        raise RuntimeError(r.text[:400])
    return r.json()

def wa_after_download(pdf_bytes, fname, to, caption, summary):
    try:
        send_wa(pdf_bytes, fname, to, caption, summary)
        st.session_state["msg2"] = ("success", f"PDF WhatsApp par {wa_number(to)} ko bhej diya gaya.")
    except Exception as e:
        st.session_state["msg2"] = ("error", f"WhatsApp par nahi gaya: {e}")

MIME = {"wav": "audio/wav", "mp3": "audio/mp3", "m4a": "audio/aac", "aac": "audio/aac",
        "ogg": "audio/ogg", "opus": "audio/ogg", "oga": "audio/ogg", "flac": "audio/flac"}

def do_fill():
    ss = st.session_state
    text = ss.get("spoken", "").strip()
    g = ss.get("audio_gen", 0)
    up, mic = ss.get(f"upl_{g}"), ss.get(f"mic_{g}")
    src = up or mic
    try:
        if not (S.get("GEMINI_API_KEY") or S.get("ANTHROPIC_API_KEY")):
            ss["msg"] = ("error", "API key nahi mili. .streamlit/secrets.toml mein GEMINI_API_KEY daalein, phir app dobara chalayein. Tab tak form haath se bhar sakte hain.")
            return
        if src is not None:
            data = src.getvalue()
            h = hash(data)
            if ss.get("last_audio") != h or not text:
                ext = (src.name.rsplit(".", 1)[-1].lower() if up else "wav")
                mime = MIME.get(ext, "audio/wav")
                fname = "voice." + ("ogg" if ext in ("opus", "oga") else ext)
                ss["spoken"] = text = transcribe(data, mime, fname)
                ss["last_audio"] = h
        if not text:
            ss["msg"] = ("warning", "Pehle bolein, audio file upload karein ya likhein.")
            return
        filled = apply(extract(text))
        empty = [LABEL[k] for k in KEYS if not ss["f_" + k] and k != "lr_no"]
        if not get_items(ss):
            empty.insert(0, "Items")
        if filled:
            m = f"{len(filled)} field bhare: " + ", ".join(filled) + "."
            if empty:
                m += " Baaki haath se bharein: " + ", ".join(empty) + "."
            ss["msg"] = ("success", m + " Check karke theek karein.")
        else:
            ss["msg"] = ("warning", "Awaaz/text mein koi field nahi mila. Form haath se bhar sakte hain, ya dobara bolkar dekhein.")
    except Exception as e:
        ss["msg"] = ("error", f"Error: {e}")

def add_item():
    if st.session_state["n_items"] < MAXI:
        st.session_state["n_items"] += 1

def del_item():
    n = st.session_state["n_items"]
    if n > 1:
        for p in ("ipk", "ipack", "idesc"):
            st.session_state[f"f_{p}_{n - 1}"] = ""
        st.session_state["n_items"] = n - 1

def _lr_key_del(key):
    """Edit mein LR ka number badla (ya purane number mein space tha) to purani entry hatao."""
    sb = _sb()
    if sb:
        import requests
        _chk(requests.delete(sb[0] + "/rest/v1/" + SB_TABLE, headers=sb[1], params={"lr_no": "eq." + str(key)}, timeout=20))
    else:
        with db() as c:
            c.execute("delete from lr where lr_no=?", (str(key),))
    st.cache_data.clear()


def save_current(d, auto=False):
    """LR ko save/update karta hai. auto=True: PDF download par apne aap."""
    ss = st.session_state
    no = str(d.get("lr_no", "")).strip()
    d = dict(d, lr_no=no)   # LR number ke aage-peeche ka space hata do
    _old_edit = ss.get("edit_lr")
    if not no or not d["consignor"] or not d["consignee"]:
        ss["msg2"] = ("warning" if auto else "error", "LR No, Consignor aur Consignee zaroori hain" + (" - isliye LR save nahi hua." if auto else "."))
        return False
    try:
        if lr_exists(no) and _norm_no(_old_edit) != _norm_no(no):
            ss["msg2"] = ("error", f"LR {no} pehle se saved hai, naya save nahi hua. LR number badlein, ya 'Saved LR' se use edit karein.")
            return False
        was = _norm_no(_old_edit) == _norm_no(no)
        lr_save(d)
        if str(_old_edit or "").strip() and str(_old_edit) != no:   # number badla / purane mein space tha
            try:
                _lr_key_del(_old_edit)
            except Exception:
                pass
        ss["edit_lr"] = no
        ss["msg2"] = ("success", f"LR {no} " + ("update ho gaya." if was else "save ho gaya."))
        return True
    except Exception as e:
        ss["msg2"] = ("error", f"LR save nahi hua: {e}")
        return False

def save_pdf_cb(d, *wa):
    """Ek button: pehle LR save, phir PDF apne aap download (aur WhatsApp, agar chalu ho)."""
    if save_current(d):
        st.session_state["auto_dl"] = _norm_no(d.get("lr_no"))
        if wa:
            wa_after_download(*wa)

def auto_download(pdf_bytes, fname):
    """Save ke turant baad PDF apne aap download karwao."""
    import streamlit.components.v1 as components
    b64 = base64.b64encode(pdf_bytes).decode()
    components.html(f"""<script>
const bin = atob("{b64}"); const arr = new Uint8Array(bin.length);
for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([arr], {{type: "application/pdf"}}));
a.download = {json.dumps(fname)};
let doc = document;
try {{ if (window.parent && window.parent.document) doc = window.parent.document; }} catch (e) {{}}
const a2 = doc.createElement("a"); a2.href = a.href; a2.download = a.download; a2.style.display = "none";
doc.body.appendChild(a2); a2.click(); setTimeout(() => a2.remove(), 4000);
</script>""", height=0)

def dl_cb(d, *wa):
    save_current(d, auto=True)
    if wa:
        wa_after_download(*wa)

def edit_lr_cb(d):
    for _pick_clear_ in ("consignor", "consignee", "frm", "to"):
        st.session_state["pick_" + _pick_clear_] = None
    ss = st.session_state
    for k in KEYS:
        ss["f_" + k] = str(d.get(k, "") or "")
    items = d.get("items") or []
    ss["n_items"] = max(1, min(len(items), MAXI))
    for i in range(MAXI):
        it = items[i] if i < len(items) else {}
        ss[f"f_ipk_{i}"] = str(it.get("packages", "") or "")
        ss[f"f_ipack_{i}"] = str(it.get("packing", "") or "")
        ss[f"f_idesc_{i}"] = str(it.get("descr", "") or "")
    ss["f_ftype"] = d.get("ftype") if d.get("ftype") in ("TBB", "To Pay", "Paid") else "TBB"
    ss["f_gst_payer"] = d.get("gst_payer") if d.get("gst_payer") in GST_PAYERS else "Transporter"
    ss["f_copies"] = [x for x in (d.get("copies") or []) if x in COPY_LIST] or list(ALL_COPIES)
    ss["f_weight"] = wtxt(d, "weight")
    ss["f_sign"] = bool(d.get("sign", True))
    book = gst_book()
    ss["f_cnor_gst"] = d.get("consignor_gst") or gst_lookup(d.get("consignor"), book)
    ss["f_cnee_gst"] = d.get("consignee_gst") or gst_lookup(d.get("consignee"), book)
    try:
        ss["f_date"] = dt.date.fromisoformat(str(d.get("date")))
    except ValueError:
        ss["f_date"] = dt.date.today()
    ss["edit_lr"] = d["lr_no"]
    ss["page"] = "Naya LR"

@st.fragment
def _party_block():
    """Consignor/Consignee aur From/To: dropdown chunne par sirf ye hissa dobara chalta hai - jaldi select hota hai."""
    for who, gk in (("consignor", "f_cnor_gst"), ("consignee", "f_cnee_gst")):
        if _opts:
            st.selectbox(f"📒 {who.capitalize()} - saved party mein se chunein ({len(_opts)} party)", _opts, index=None,
                         key="pick_" + who, placeholder="▼ Click karein ya naam ke 2-3 akshar type karein...",
                         on_change=_pick_party_cb, args=(who,))
        n1, n2 = st.columns([2, 1])
        n1.text_input(who.capitalize(), key="f_" + who, on_change=_party_gst_cb, args=(who,))
        n2.text_input(f"{who.capitalize()} GSTIN", key=gk, on_change=_gst_upper_cb, args=(gk,),
                      placeholder="ek baar daalne par yaad rahega")
        g = str(st.session_state.get(gk, "")).strip()
        if g and not GSTIN_RE.match(g):
            n2.caption("⚠️ GSTIN sahi nahi lag raha (15 akshar, jaise 22AAACJ7097D1ZQ)")
    _okp = all(str(st.session_state.get("f_" + _w) or "").strip() for _w in ("consignor", "consignee"))
    if not st.session_state.get("_pb_full") and st.session_state.get("_pb_okp") != _okp:
        st.session_state["_pb_okp"] = _okp
        st.rerun()   # dono party bhar gaye/khaali hue: poora page taaza (Save button chalu/band)
    st.session_state["_pb_okp"] = _okp

def reset_form():
    for _pick_clear_ in ("consignor", "consignee", "frm", "to"):
        st.session_state["pick_" + _pick_clear_] = None
    st.session_state["edit_lr"] = None
    st.session_state["n_items"] = 1
    for i in range(MAXI):
        for p in ("ipk", "ipack", "idesc"):
            st.session_state[f"f_{p}_{i}"] = ""
    for k in KEYS:
        st.session_state["f_" + k] = ""
    st.session_state["f_ftype"] = "TBB"
    st.session_state["f_gst_payer"] = "Transporter"
    st.session_state["f_cnor_gst"] = ""; st.session_state["f_cnee_gst"] = ""
    st.session_state["spoken"] = ""
    st.session_state["last_audio"] = None
    # mic recording aur upload ki hui file bhi hatao: naya key = naya khaali widget
    _g = st.session_state.get("audio_gen", 0)
    for _k in (f"mic_{_g}", f"upl_{_g}"):
        st.session_state.pop(_k, None)
    st.session_state["audio_gen"] = _g + 1

# ---------- QR viewer: QR scan karne par LR khulta hai ----------
if "lr" in st.query_params:
    try:
        _d = lr_from_token(str(st.query_params["lr"]))
        st.title("🚚 " + (cfg("COMPANY_NAME") or "LR"))
        st.subheader(f"LR No: {_d['lr_no']}")
        _pdf = make_pdf(_d)
        _png = pdf_to_png(_pdf)
        if _png:
            st.image(_png, use_container_width=True)
        else:
            st.info(f"{_d['frm']} se {_d['to']} | {_d['consignor']} -> {_d['consignee']} | Truck {_d['truck']}")
        st.download_button("📄 LR PDF download karein", _pdf, file_name=pdf_name(_d), mime="application/pdf",
                           use_container_width=True, type="primary")
    except Exception:
        st.error("Ye LR link sahi nahi hai ya badal diya gaya hai. Nayi QR scan karein.")
    st.stop()


# ---------- BILL / INVOICE (har LR ka ek bill, GST invoice format) ----------
GST_STATES = {"01": "Jammu & Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh", "05": "Uttarakhand",
    "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh", "10": "Bihar", "11": "Sikkim",
    "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur", "15": "Mizoram", "16": "Tripura", "17": "Meghalaya",
    "18": "Assam", "19": "West Bengal", "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh",
    "24": "Gujarat", "26": "Dadra & Nagar Haveli and Daman & Diu", "27": "Maharashtra", "29": "Karnataka", "30": "Goa",
    "31": "Lakshadweep", "32": "Kerala", "33": "Tamil Nadu", "34": "Puducherry", "35": "Andaman & Nicobar Islands",
    "36": "Telangana", "37": "Andhra Pradesh", "38": "Ladakh", "97": "Other Territory"}
TAX_OPTS = {   # GST: RCM 5% ki table dikhe (total mein nahi judta) | Non GST: tax ka kuch nahi chhapta
    "RCM5": "GST (RCM 5%)",
    "NONE": "Non GST",
}

def tax_mode(v):
    """Purane bill/party mein 5%/12%/18% wala option tha - ab GST matlab RCM 5%."""
    v = str(v or "")
    return "RCM5" if v.startswith(("RCM", "FCM")) else "NONE"
TAX_RATE = {"NONE": 0, "RCM5": 5, "FCM5": 5, "FCM12": 12, "FCM18": 18}

def state_of(gstin, fallback=""):
    """GSTIN ke pehle 2 ank se state code. Na ho to fallback code."""
    g = str(gstin or "").strip()
    code = g[:2] if len(g) >= 2 and g[:2].isdigit() else str(fallback or "")
    return code, GST_STATES.get(code, "")

def inr(x):
    """Indian style: 1,23,456.00"""
    v = round(float(x or 0) + 1e-9, 2)
    neg = v < 0; v = abs(v)
    whole, dec = f"{v:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1])
        whole = head + "," + tail
    return ("-" if neg else "") + whole + "." + dec

_ONES = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve",
         "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen"]
_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]
def _w99(n):
    return _ONES[n] if n < 20 else (_TENS[n // 10] + (" " + _ONES[n % 10] if n % 10 else ""))
def _w999(n):
    h, r = divmod(n, 100)
    return ((_ONES[h] + " Hundred" + (" " if r else "")) if h else "") + (_w99(r) if r else "")
def words_in(n):
    n = int(n)
    if n == 0:
        return "Zero"
    out = []
    for div, name in ((10 ** 7, "Crore"), (10 ** 5, "Lakh"), (1000, "Thousand")):
        q, n = divmod(n, div)
        if q:
            out.append((words_in(q) if q > 99 else _w99(q)) + " " + name)
    if n:
        out.append(_w999(n))
    return " ".join(out)
def amount_words(x):
    v = round(float(x or 0) + 1e-9, 2)
    r, p = int(v), int(round((v - int(v)) * 100))
    return "INR " + words_in(r) + (f" and {words_in(p)} paise" if p else "") + " Only"

def tax_calc(b):
    """(rate, igst?, taxable, half/igst amount, total tax, grand total)"""
    mode = tax_mode(b.get("tax")); rate = TAX_RATE.get(mode, 0)
    taxable = num(b.get("amount"))
    comp = state_of(cfg("GSTIN"), "22")[0] or "22"
    buyer = b.get("buyer_state") or comp
    igst = buyer != comp
    tax = round(taxable * rate / 100, 2)
    grand = taxable + (tax if mode.startswith("FCM") else 0)
    return rate, igst, taxable, tax, grand

def fmt_d(x):
    try:
        return dt.date.fromisoformat(str(x)).strftime("%d-%b-%y")
    except ValueError:
        return str(x or "")

# ---- chhoti key-value jagah (online: Supabase special row, laptop: settings) ----
def kv_get(key):
    sb = _sb()
    if sb:
        import requests
        r = requests.get(sb[0] + "/rest/v1/" + SB_TABLE + f"?select=data&lr_no=eq.{key}", headers=sb[1], timeout=20)
        _chk(r)
        rows = r.json()
        return rows[0]["data"] if rows else ""
    with db() as c:
        r = c.execute("select v from settings where k=?", (key,)).fetchone()
    return r[0] if r and r[0] else ""

def kv_set(key, val):
    sb = _sb()
    if sb:
        import requests
        h = dict(sb[1]); h["Prefer"] = "resolution=merge-duplicates"
        r = requests.post(sb[0] + "/rest/v1/" + SB_TABLE + "?on_conflict=lr_no", headers=h, timeout=20,
                          json={"lr_no": key, "data": val, "updated": "2000-01-01T00:00:00Z"})
        _chk(r)
        return
    with db() as c:
        c.execute("insert or replace into settings values(?,?)", (key, val))

PARTY_KEY = "__BILL_PARTIES__"
def bill_parties():
    try:
        return json.loads(kv_get(PARTY_KEY) or "{}")
    except Exception:
        return {}

def bill_party_save(name, addr, gstin, state, tax):
    if not str(name).strip():
        return
    p = bill_parties()
    p[_pkey(name)] = {"name": str(name).strip(), "addr": addr, "gstin": str(gstin).strip().upper(), "state": state, "tax": tax}
    kv_set(PARTY_KEY, json.dumps(p, ensure_ascii=False))

def bill_numbers(skip_lr=None, rows=None):
    out = {}
    try:
        for x in (rows if rows is not None else lr_all(True)):
            b = x.get("bill") or {}
            if b.get("inv_no") and _norm_no(x["lr_no"]) != _norm_no(skip_lr):
                out[_norm_no(b["inv_no"])] = x["lr_no"]
    except Exception:
        pass
    return out

def next_bill_no():
    pre = cfg("BILL_PREFIX", "INV/")
    try:
        start = int(cfg("BILL_START", "1") or 1)
    except ValueError:
        start = 1
    nums = []
    for k in bill_numbers():
        if k.startswith(pre.upper()) and (m := re.search(r"(\d+)$", k)):
            nums.append(int(m.group(1)))
    return f"{pre}{max(nums + [start - 1]) + 1}"

def _bill_defaults_lr(d):
    """LR se bill ke shuru ke details."""
    qty = "1 Fixed"
    if d.get("wunit") in ("MT", "KG"):
        m = re.search(r"\d[\d,]*(?:\.\d+)?", str(d.get("weight") or ""))
        if m:
            qty = f"{m.group(0)} {d['wunit']}"
    descr = f"{d.get('consignor', '')} {d.get('frm', '')} TO {d.get('consignee', '')} {d.get('to', '')}"
    return {"inv_no": next_bill_no(), "inv_date": str(dt.date.today()), "bill_to": "Consignor",
            "buyer": d.get("consignor", ""), "ship_same": True, "shipto": d.get("consignee", ""),
            "dn": d.get("lr_no", ""), "dn_date": str(d.get("date", "")), "disp_doc": d.get("lr_no", ""),
            "through": "BY TRUCK", "dest": d.get("to", ""), "vehicle": d.get("truck", ""),
            "ref": "", "order": "", "other": "", "lading": "",
            "descr": re.sub(r"\s+", " ", descr).strip().upper(), "hsn": "996791", "qty": qty,
            "amount": (f"{num(d.get('freight')) + num(d.get('hamali')) + num(d.get('riskch')):g}"
                       if any(num(d.get(k)) for k in ("freight", "hamali", "riskch")) else ""), "sign": has_sign()}

def bill_defaults(d, *a, **k):
    """LR se bill ke shuru ke details (bina LR ho to sab khaali)."""
    b = _bill_defaults_lr(d, *a, **k)
    if is_nolr(d):
        if str(b.get("inv_no", "")).startswith(NOLR_PRE):   # bill no. LR no. se banta tha - bina LR mein naya number
            try:
                _u = {str((x.get("bill") or {}).get("inv_no", "")).strip().upper() for x in lr_all(True)}
            except Exception:
                _u = set()
            _n = 1
            while f"B-{_n}" in _u:
                _n += 1
            b["inv_no"] = f"B-{_n}"
        for k_ in ("buyer", "shipto", "dn", "disp_doc", "through", "dest", "vehicle", "descr", "qty", "amount", "rate", "lading"):
            if k_ in b:
                b[k_] = ""
        if "bill_to" in b:
            b["bill_to"] = "Doosri party"
        b["lines"] = [{"lr_no": d["lr_no"], "descr": "", "qty": "", "rate": "", "runit": "FIXED", "amount": ""}]
        b["lrs"] = [d["lr_no"]]
    return b

def _rupee(c, x, y, sz):
    """Rupee ka nishaan (Helvetica mein nahi hota), x,y = baseline ka baayan kona."""
    w = sz * 0.55; t = y + sz * 0.70
    c.setLineWidth(sz * 0.07); c.setStrokeColorRGB(0, 0, 0)
    c.line(x, t, x + w, t); c.line(x, t - sz * 0.22, x + w, t - sz * 0.22)
    p = c.beginPath(); p.moveTo(x, t); p.curveTo(x + w * 0.95, t, x + w * 0.95, t - sz * 0.42, x, t - sz * 0.42)
    c.drawPath(p, stroke=1, fill=0)
    c.line(x, t - sz * 0.42, x + w * 0.8, y)
    return w + sz * 0.25

def make_bill_pdf(d, b):
    from reportlab.lib.utils import simpleSplit, ImageReader
    from reportlab.pdfbase.pdfmetrics import stringWidth
    W, H = 595.0, 841.0
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W, H))
    c.setTitle(f"Invoice {b.get('inv_no', '')}")
    # safed kaagaz | company naam orange | borders laal | headings/labels purple | details kaale
    ORANGE, RED, RED_D, PURPLE, HEAD = (0.90, 0.32, 0.0), (0.86, 0.16, 0.16), (0.70, 0.0, 0.0), (0.42, 0.13, 0.58), (0.96, 0.93, 0.99)
    LABELS = {"INVOICE", "Consignee (Ship to)", "Buyer (Bill to)", "GSTIN/UIN", "State Name", "Invoice No.", "Dated",
              "Delivery Note", "Reference No. & Date.", "Other References", "Buyer's Order No.", "Dispatch Doc No.",
              "Delivery Note Date", "Dispatched through", "Destination", "Bill of Lading/LR-RR No.", "Motor Vehicle No.",
              "Bill QR", "Sl", "No.", "Bilty No..", "Description of", "Services", "HSN/SAC", "Quantity", "Amount", "Total",
              "Amount Chargeable (in words)", "E. & O.E", "Taxable", "Value", "CGST", "SGST/UTGST", "Integrated Tax", "Rate",
              "Tax Amount", "Tax Amount (in words) :", "Amount of tax subject to Reverse Charge", "Declaration",
              "Customer's Seal and Signature", "Authorised Signatory"}
    Y = lambda y: H - y
    def T(x, y, s, sz=7, f="Helvetica", al="l", maxw=None, col=None):
        s = str(s or "")
        if not s:
            return
        while maxw and hwidth(s, f, sz) > maxw and sz > 4:
            sz -= 0.25
        if has_hindi(s):
            hdraw(c, x, Y(y), s, f, sz, col or (0, 0, 0), al); return
        c.setFillColorRGB(*(col or (PURPLE if s in LABELS else (0, 0, 0)))); c.setFont(f, sz)
        {"l": c.drawString, "c": c.drawCentredString, "r": c.drawRightString}[al](x, Y(y), s)
    def L(x1, y1, x2, y2, w=0.5):
        rc_ = RED if w < 0.6 else RED_D   # (if/else ek line mein likhne par Streamlit screen par "None" chhapta tha)
        c.setStrokeColorRGB(*rc_)
        c.setLineWidth(w); c.line(x1, Y(y1), x2, Y(y2))
    def wrap(s, f, sz, w):
        out = []
        for part in str(s or "").split("\n"):
            out += hsplit(part, f, sz, w) or [""]
        return out

    COMPANY = cfg("COMPANY_NAME", "Your Transport Company")
    ccode, cstate = state_of(cfg("GSTIN"), "22")
    T(W / 2, 23, "INVOICE", 13, "Helvetica-Bold", "c")
    X0, X1, XM, XC = 7, 561, 376, 465
    TOP, BOT = 31, (812 if os.path.exists(SEAL) else 778)   # seal ke liye sign wala box bada
    c.setStrokeColorRGB(*RED_D); c.setLineWidth(1.1); c.rect(X0, Y(BOT), X1 - X0, BOT - TOP)

    # --- company ---
    tx = 12
    if os.path.exists(LOGO):
        try:
            c.drawImage(ImageReader(LOGO), 9, Y(74), 46, 40, preserveAspectRatio=True, anchor="c", mask="auto")
            tx = 61
        except Exception:
            pass
    T(tx, 43, COMPANY.upper(), 11, "Helvetica-Bold", maxw=XM - tx - 6, col=ORANGE)
    yy = 52
    for ln in wrap(cfg("COMPANY_ADDRESS").upper(), "Helvetica", 7, XM - tx - 8)[:3]:
        T(tx, yy, ln, 7); yy += 9.5
    mob = ",".join(m.strip().replace("-", "") for m in cfg("MOBILES").split(",") if m.strip())
    if mob:
        T(tx, yy, f"Contact : {mob}", 7); yy += 9.5
    if cfg("GSTIN"):
        T(tx, yy, f"GSTIN/UIN: {cfg('GSTIN')}", 7); yy += 9.5
    if cstate:
        T(tx, yy, f"State Name :  {cstate}, Code : {ccode}", 6.3)
    L(X0, 105, XM, 105)

    # --- consignee / buyer ---
    def party(y0, label, name, addr, gstin, scode):
        T(12, y0, label, 7.5)
        T(12, y0 + 12, name or "", 7.5, "Helvetica-Bold", maxw=XM - 18)
        yv = y0 + 22
        for ln in wrap(addr, "Helvetica", 7, XM - 20)[:5]:
            T(12, yv, ln, 7); yv += 9
        sname = GST_STATES.get(scode, "")
        if gstin:
            T(12, yv + 2, "GSTIN/UIN", 7.5); T(55, yv + 2, f":  {gstin}", 7.5); yv += 10
        if sname:
            T(12, yv + 2, "State Name", 7.5); T(55, yv + 2, f":  {sname}, Code : {scode}", 7.5)
    if b.get("ship_same", True):
        sname, saddr, sg, sst = b.get("buyer"), b.get("buyer_addr"), b.get("buyer_gstin"), b.get("buyer_state")
    else:
        sname, saddr, sg, sst = b.get("shipto"), b.get("ship_addr"), b.get("ship_gstin"), b.get("ship_state")
    party(113, "Consignee (Ship to)", sname, saddr, sg, sst)
    L(X0, 201, XM, 201)
    party(209, "Buyer (Bill to)", b.get("buyer"), b.get("buyer_addr"), b.get("buyer_gstin"), b.get("buyer_state"))

    # --- right grid ---
    L(XM, TOP, XM, 301)   # QR wala khana item table tak
    rows = [("Invoice No.", b.get("inv_no"), "Dated", fmt_d(b.get("inv_date"))),
            ("Delivery Note", b.get("dn"), "", ""),
            ("Reference No. & Date.", b.get("ref"), "Other References", b.get("other")),
            ("Buyer's Order No.", b.get("order"), "Dated", ""),
            ("Dispatch Doc No.", b.get("disp_doc"), "Delivery Note Date", fmt_d(b.get("dn_date"))),
            ("Dispatched through", b.get("through"), "Destination", b.get("dest")),
            ("Bill of Lading/LR-RR No.", b.get("lading"), "Motor Vehicle No.", b.get("vehicle"))]
    y0 = TOP
    for i, (l1, v1, l2, v2) in enumerate(rows):
        h = 22.5 if i != 2 else 21
        T(XM + 2, y0 + 9, l1, 7 if len(l1) < 20 else 6.2); T(XM + 2, y0 + 18.5, v1, 7.5, "Helvetica-Bold", maxw=XC - XM - 4)
        T(XC + 2, y0 + 9, l2, 7); T(XC + 2, y0 + 18.5, v2, 7.5, "Helvetica-Bold", maxw=X1 - XC - 10)
        L(XM, y0 + h, XC - 2, y0 + h); L(XC, y0 + h, X1 - 6, y0 + h)
        y0 += h
    L(XC, TOP, XC, y0)
    rate, igst, taxable, tax, grand = tax_calc(b)
    QS = 84.0   # Motor Vehicle No. ke neeche wale khane mein sirf Bill ka QR
    try:
        bx = XM + (X1 - XM - QS) / 2
        T(bx + QS / 2, 195, "Bill QR", 7, "Helvetica-Bold", "c")
        _draw_qr(c, bill_qr_payload(d, b), bx, 199, QS, H)
    except Exception:
        pass

    # --- items table ---
    CX = [X0, 16, 43, 421, 461, 501, X1]
    HT, HB = 301, 328
    c.setFillColorRGB(*HEAD); c.rect(X0, Y(HB), X1 - X0, HB - HT, stroke=0, fill=1)   # heading ki halki patti
    c.setStrokeColorRGB(*RED_D); c.setLineWidth(0.9); c.line(X0, Y(HT), X1, Y(HT))
    TOT_T, TOT_B = 505, 520
    for xv in CX[1:-1]:
        L(xv, HT, xv, TOT_B)
    L(X0, HB, X1, HB)
    T(9, 310, "Sl", 6.5); T(8, 324, "No.", 5.5); T(18, 310, "Bilty No..", 5.3)
    T((CX[2] + CX[3]) / 2, 310, "Description of", 7, al="c"); T((CX[2] + CX[3]) / 2, 324, "Services", 7, al="c")
    T((CX[3] + CX[4]) / 2, 310, "HSN/SAC", 7, al="c"); T((CX[4] + CX[5]) / 2, 310, "Quantity", 7, al="c")
    T((CX[5] + CX[6]) / 2, 310, "Amount", 7, al="c")
    T(9, 349, "1", 8.5, "Helvetica-Bold"); T(18, 349, d.get("lr_no"), 8, "Helvetica-Bold", maxw=24)
    lines = wrap(str(b.get("descr", "")).upper(), "Helvetica-Bold", 8.5, CX[3] - CX[2] - 8)[:6]
    ly = 349
    for ln in lines:
        T((CX[2] + CX[3]) / 2, ly, ln, 8.5, "Helvetica-Bold", "c"); ly += 11
    T(CX[3] + 3, 349, b.get("hsn"), 8, "Helvetica-Bold", maxw=37)
    T(CX[4] + 3, 349, b.get("qty"), 8, "Helvetica-Bold", maxw=37)
    T(X1 - 4, 349, inr(taxable), 8.5, "Helvetica-Bold", "r")
    L(CX[2], ly - 4, X1, ly - 4)
    mode = tax_mode(b.get("tax"))
    if mode.startswith("FCM"):
        ty = max(ly + 12, 380)
        parts = [(f"IGST @ {rate:g}%", tax)] if igst else [(f"CGST @ {rate / 2:g}%", round(tax / 2, 2)), (f"SGST @ {rate / 2:g}%", round(tax - round(tax / 2, 2), 2))]
        for lab, amt in parts:
            T(CX[3] - 6, ty, lab, 8, "Helvetica-Bold", "r"); T(X1 - 4, ty, inr(amt), 8.5, "Helvetica-Bold", "r"); ty += 12
    L(X0, TOT_T, X1, TOT_T); L(X0, TOT_B, X1, TOT_B)
    T(CX[3] - 6, 517, "TOTAL", 11, "Helvetica-Bold", "r")
    T(CX[4] + 3, 517, b.get("qty"), 9.5, "Helvetica-Bold", maxw=37)
    gs = inr(grand); gsz = 12.5
    while stringWidth(gs, "Helvetica-Bold", gsz) + gsz + 6 > X1 - CX[5] - 4 and gsz > 8:
        gsz -= 0.5
    gw = stringWidth(gs, "Helvetica-Bold", gsz)
    T(X1 - 4, 517, gs, gsz, "Helvetica-Bold", "r")
    _rupee(c, X1 - 4 - gw - gsz + 0.5, Y(517), gsz - 1)
    T(9, 528, "Amount Chargeable (in words)", 5.8); T(X1 - 8, 528, "E. & O.E", 7, "Helvetica-Oblique", "r")
    T(9, 540, amount_words(grand), 8.5, "Helvetica-Bold", maxw=X1 - 20)

    # --- tax table ---
    if mode != "NONE":
        L(X0, 547, X1, 547)
        if igst:
            cols = [7, 330, 400, 445, 500, X1]
            T((cols[0] + cols[1]) / 2, 556, "HSN/SAC", 7, al="c"); T(cols[2] - 3, 556, "Taxable", 7, al="r"); T(cols[2] - 3, 565, "Value", 7, al="r")
            T((cols[2] + cols[4]) / 2, 556, "Integrated Tax", 7, al="c"); T((cols[2] + cols[3]) / 2, 565, "Rate", 6.5, al="c"); T((cols[3] + cols[4]) / 2, 565, "Amount", 6.5, al="c")
            T(X1 - 3, 556, "Total", 7, al="r"); T(X1 - 3, 565, "Tax Amount", 6, al="r")
            for i_, xv in enumerate(cols[1:-1], 1):
                L(xv, 559 if i_ == 3 else 547, xv, 593)
            L(cols[2], 559, cols[4], 559); L(X0, 568, X1, 568); L(X0, 581, X1, 581)
            T(9, 577, b.get("hsn"), 7); T(cols[2] - 3, 577, inr(taxable), 7, al="r"); T(cols[3] - 3, 577, f"{rate:g}%", 7, al="r")
            T(cols[4] - 3, 577, inr(tax), 7, al="r"); T(X1 - 3, 577, inr(tax), 7, al="r")
            T(cols[1] - 3, 590, "Total", 7, "Helvetica-Bold", "r"); T(cols[2] - 3, 590, inr(taxable), 7, "Helvetica-Bold", "r")
            T(cols[4] - 3, 590, inr(tax), 7, "Helvetica-Bold", "r"); T(X1 - 3, 590, inr(tax), 7, "Helvetica-Bold", "r")
        else:
            cols = [7, 325, 369, 398, 437, 472, 511, X1]
            half = round(tax / 2, 2); other = round(tax - half, 2)
            T((cols[0] + cols[1]) / 2, 556, "HSN/SAC", 7, al="c"); T(cols[2] - 3, 556, "Taxable", 7, al="r"); T(cols[2] - 3, 565, "Value", 7, al="r")
            T((cols[2] + cols[4]) / 2, 556, "CGST", 7, al="c"); T((cols[4] + cols[6]) / 2, 556, "SGST/UTGST", 7, al="c")
            for a_, b_ in ((2, 3), (4, 5)):
                T((cols[a_] + cols[b_]) / 2, 565, "Rate", 6.5, al="c"); T((cols[b_] + cols[b_ + 1]) / 2, 565, "Amount", 6.5, al="c")
            T(X1 - 3, 556, "Total", 7, al="r"); T(X1 - 3, 565, "Tax Amount", 6, al="r")
            for i_, xv in enumerate(cols[1:-1], 1):
                L(xv, 559 if i_ in (3, 5) else 547, xv, 593)
            L(cols[2], 559, cols[6], 559); L(X0, 568, X1, 568); L(X0, 581, X1, 581)
            T(9, 577, b.get("hsn"), 7); T(cols[2] - 3, 577, inr(taxable), 7, al="r")
            T(cols[3] - 2, 577, f"{rate / 2:g}%", 7, al="r"); T(cols[4] - 3, 577, inr(half), 7, al="r")
            T(cols[5] - 2, 577, f"{rate / 2:g}%", 7, al="r"); T(cols[6] - 3, 577, inr(other), 7, al="r"); T(X1 - 3, 577, inr(tax), 7, al="r")
            T(cols[1] - 3, 590, "Total", 7, "Helvetica-Bold", "r"); T(cols[2] - 3, 590, inr(taxable), 7, "Helvetica-Bold", "r")
            T(cols[4] - 3, 590, inr(half), 7, "Helvetica-Bold", "r"); T(cols[6] - 3, 590, inr(other), 7, "Helvetica-Bold", "r"); T(X1 - 3, 590, inr(tax), 7, "Helvetica-Bold", "r")
        L(X0, 593, X1, 593)
        T(9, 607, "Tax Amount (in words) :", 5.8); T(80, 607, amount_words(tax), 8.5, "Helvetica-Bold", maxw=X1 - 90)
        if mode.startswith("RCM"):
            T(9, 618, "Amount of tax subject to Reverse Charge", 7.5)

    # --- PAN + bank (Tally jaisa) ---
    if cfg("PAN"):
        T(9, 706, "Company's PAN", 7); T(80, 706, ":  " + cfg("PAN"), 7.5, "Helvetica-Bold")
    if cfg("BANK_NAME") or cfg("BANK_AC"):
        bx_ = 300
        T(bx_, 662, "Company's Bank Details", 7)
        for i_, (lab_, val_) in enumerate((("Bank Name", cfg("BANK_NAME")), ("A/c No.", cfg("BANK_AC")),
                                           ("Branch & IFS Code", " & ".join(x for x in (cfg("BANK_BRANCH"), cfg("BANK_IFSC")) if x)))):
            T(bx_, 674 + i_ * 11, lab_, 7); T(bx_ + 75, 674 + i_ * 11, ":  " + val_, 7.5, "Helvetica-Bold", maxw=X1 - bx_ - 85)
    # --- declaration + sign ---
    T(9, 724, "Declaration", 5.8); L(9, 726, 39, 726, 0.4)
    T(9, 734, "We declare that this invoice shows the actual price of the goods described and that all particulars are true and correct.", 7, maxw=X1 - 16)
    L(X0, 738, X1, 738); L(285, 738, 285, BOT)
    T(12, 748, "Customer's Seal and Signature", 7.5)
    if b.get("sign", True) and os.path.exists(SEAL):
        c.drawImage(ImageReader(SEAL), 300, Y(BOT - 3), X1 - 6 - 300, BOT - 3 - 741, preserveAspectRatio=True, anchor="e", mask="auto")
        c.save()
        return buf.getvalue()
    T(X1 - 18, 749, f"For {COMPANY.upper()}", 7, "Helvetica-Bold", "r", maxw=X1 - 300, col=ORANGE)
    if b.get("sign", True) and os.path.exists(SIGN):
        try:
            c.drawImage(ImageReader(SIGN), X1 - 130, Y(771), 110, 20, preserveAspectRatio=True, anchor="c", mask="auto")
        except Exception:
            pass
    T(X1 - 24, 775, "Authorised Signatory", 7, al="r")
    c.save()
    return buf.getvalue()

# ---- Bill ka QR: scan karne par yahi bill khulta hai (LR wale QR jaisa) ----
_BF = ["inv_no", "inv_date", "buyer", "buyer_addr", "buyer_gstin", "buyer_state", "ship_same", "shipto", "ship_addr",
       "ship_gstin", "ship_state", "dn", "dn_date", "disp_doc", "through", "dest", "vehicle", "ref", "order", "other",
       "lading", "descr", "hsn", "qty", "amount", "tax", "sign"]

def bill_token(d, b, addr_max=None):
    vals = []
    for k in _BF:
        v = b.get(k, "")
        if k in ("ship_same", "sign"):
            v = "1" if v in (True, "1", None) or (k == "ship_same" and v == "") else "0"
        v = _clean(v)
        if addr_max and k in ("buyer_addr", "ship_addr"):
            v = v[:addr_max]
        vals.append(v)
    raw = ("\x1f".join([_clean(d.get("lr_no", ""))] + vals)).encode("utf-8")
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    comp = co.compress(raw) + co.flush()
    sig = hmac.new(_qr_secret() + b"/bill", comp, hashlib.sha256).digest()[:6]
    return base64.urlsafe_b64encode(sig + comp).decode().rstrip("=")

def bill_from_token(tok):
    raw = base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4))
    sig, comp = raw[:6], raw[6:]
    if not hmac.compare_digest(sig, hmac.new(_qr_secret() + b"/bill", comp, hashlib.sha256).digest()[:6]):
        raise ValueError("signature galat")
    p = zlib.decompressobj(-15).decompress(comp, 20000).decode("utf-8").split("\x1f")
    d = {"lr_no": p[0]}
    b = {k: (p[i + 1] if i + 1 < len(p) else "") for i, k in enumerate(_BF)}
    b["ship_same"] = b["ship_same"] != "0"; b["sign"] = b["sign"] != "0"
    return d, b

def bill_qr_payload(d, b):
    """APP_URL ho to bill kholne ka link, warna bill ki details ka text."""
    base = str(cfg("APP_URL")).strip().rstrip("/")
    if base:
        if not base.startswith("http"):
            base = "https://" + base
        url = base + "/?bill=" + bill_token(d, b)
        if len(url) > 420:   # QR chhota aur aasaani se scan hone layak rahe
            url = base + "/?bill=" + bill_token(d, b, addr_max=60)
        return url
    rate, igst, taxable, tax, grand = tax_calc(b)
    rows = [("Invoice", b.get("inv_no")), ("Date", fmt_d(b.get("inv_date"))), ("Party", b.get("buyer")),
            ("GSTIN", b.get("buyer_gstin")), ("LR", d.get("lr_no")), ("Truck", b.get("vehicle")),
            ("Amount", "Rs " + inr(grand)), ("From", cfg("COMPANY_NAME"))]
    return "\n".join(f"{k}: {v}" for k, v in rows if v)

def _draw_qr(c, text, x, ytop, size, H):
    mat = qr_matrix(text); n = len(mat); cq = size / n
    c.setFillColorRGB(1, 1, 1); c.rect(x - 2, H - ytop - size - 2, size + 4, size + 4, stroke=0, fill=1)   # safed patti taaki scan ho
    c.setFillColorRGB(0, 0, 0)
    for r_, row_ in enumerate(mat):
        for k_, v_ in enumerate(row_):
            if v_:
                c.rect(x + k_ * cq, H - (ytop + (r_ + 1) * cq), cq + 0.1, cq + 0.1, stroke=0, fill=1)

def bill_pdf_name(d, b):
    s = re.sub(r"[^A-Za-z0-9 ._-]+", " ", f"Bill {b.get('inv_no', '')} {b.get('buyer', '')}" + (f" LR {d.get('lr_no', '')}" if lr_show(d.get("lr_no")) else ""))
    return re.sub(r"\s+", "_", s.strip())[:120] + ".pdf"

def save_bill(d, b, auto=False):
    """Bill ko usi LR ke saath save karta hai, aur party ke details yaad rakhta hai."""
    ss = st.session_state
    if not str(b.get("inv_no", "")).strip():
        ss["bmsg"] = ("error", "Invoice No zaroori hai."); return False
    if not str(b.get("buyer", "")).strip():
        ss["bmsg"] = ("error", "Buyer (Bill to) ka naam zaroori hai."); return False
    used = bill_numbers(skip_lr=d["lr_no"])
    if _norm_no(b["inv_no"]) in used:
        ss["bmsg"] = ("error", f"Invoice No {b['inv_no']} pehle se LR {used[_norm_no(b['inv_no'])]} ke bill mein hai. Bill save nahi hua.")
        return False
    try:
        nd = dict(d); nd["bill"] = b
        lr_save(nd)
        bill_party_save(b["buyer"], b.get("buyer_addr", ""), b.get("buyer_gstin", ""), b.get("buyer_state", ""), b.get("tax", "NONE"))
        if not b.get("ship_same", True):
            old = bill_parties().get(_pkey(b.get("shipto", "")), {})
            bill_party_save(b.get("shipto", ""), b.get("ship_addr", ""), b.get("ship_gstin", ""), b.get("ship_state", ""), old.get("tax", "NONE"))
        ss["bmsg"] = ("success", f"Bill {b['inv_no']} " + ("(bina LR)" if is_nolr(d) else f"(LR {d['lr_no']})") + " save ho gaya.")
        if is_nolr(d):
            ss["_nolr_next"] = d["lr_no"]; ss.pop("b_nolr_new", None)   # agli baar yahi bill chuna rahe
        return True
    except Exception as e:
        ss["bmsg"] = ("error", f"Bill save nahi hua: {e}")
        return False

def open_bill_cb(lr_no):
    st.session_state["bill_lr"] = lr_no
    st.session_state["b_for"] = None
    st.session_state["page"] = "🧾 Bill"

def bill_from_form_cb(d):
    """Naya LR page se: LR save karke uska bill kholo."""
    ss = st.session_state
    if not (_norm_no(d.get("lr_no")) in lr_numbers() and _norm_no(ss.get("edit_lr")) == _norm_no(d.get("lr_no"))):
        if not save_current(d):
            return
    open_bill_cb(d["lr_no"])

def _fill_party(prefix):
    """Party ka naam badla to uske yaad rakhe hue address/GSTIN/tax bhar do."""
    ss = st.session_state
    nm = _pkey(ss.get(f"b_{prefix}", ""))
    p = bill_parties().get(nm)
    if p:
        ss[f"b_{prefix}_addr"] = p.get("addr", ""); ss[f"b_{prefix}_gstin"] = p.get("gstin", "")
        if p.get("state") in GST_STATES:
            ss[f"b_{prefix}_state"] = p["state"]
        if prefix == "buyer" and p.get("tax"):
            ss["b_tax"] = tax_mode(p["tax"])

def _lr_gst_into(prefix, gstin):
    """LR mein bhara GSTIN bill mein lagao (state bhi usi se)."""
    g = str(gstin or "").strip().upper()
    if g:
        ss = st.session_state
        ss[f"b_{prefix}_gstin"] = g
        code = state_of(g)[0]
        if code in GST_STATES:
            ss[f"b_{prefix}_state"] = code

def _bill_to_cb(d):
    ss = st.session_state
    ch = ss.get("b_bill_to")
    if ch == "Consignor":
        ss["b_buyer"] = d.get("consignor", "")
    elif ch == "Consignee":
        ss["b_buyer"] = d.get("consignee", "")
    if ch not in ("Consignor", "Consignee"):   # teesri party: naam khud likhein (ya saved party chunein)
        for k_ in ("b_buyer", "b_buyer_addr", "b_buyer_gstin"):
            ss[k_] = ""
        ss["b_tp_pick"] = None
    _fill_party("buyer")
    if ch in ("Consignor", "Consignee"):
        _lr_gst_into("buyer", d.get(ch.lower() + "_gst"))

def _load_bill_state(d):
    ss = st.session_state
    b = dict(bill_defaults(d)); b.update(d.get("bill") or {})
    comp = state_of(cfg("GSTIN"), "22")[0] or "22"
    for k in ("inv_no", "bill_to", "buyer", "shipto", "dn", "disp_doc", "through", "dest", "vehicle",
              "ref", "order", "other", "lading", "descr", "hsn", "qty", "amount"):
        ss["b_" + k] = str(b.get(k, "") or "")
    for k, dflt in (("inv_date", dt.date.today()), ("dn_date", None)):
        try:
            ss["b_" + k] = dt.date.fromisoformat(str(b.get(k)))
        except ValueError:
            ss["b_" + k] = dflt or dt.date.today()
    ss["b_ship_same"] = bool(b.get("ship_same", True)); ss["b_sign"] = bool(b.get("sign", True))
    if ss["b_bill_to"] not in ("Consignor", "Consignee", "Doosri party"):
        ss["b_bill_to"] = "Consignor"
    for pre in ("buyer", "ship"):
        src = "buyer" if pre == "buyer" else "ship"
        ss[f"b_{pre}_addr"] = str(b.get(f"{src}_addr", "") or "")
        ss[f"b_{pre}_gstin"] = str(b.get(f"{src}_gstin", "") or "")
        ss[f"b_{pre}_state"] = b.get(f"{src}_state") if b.get(f"{src}_state") in GST_STATES else comp
    ss["b_tax"] = tax_mode(b.get("tax"))
    if not d.get("bill"):   # naya bill: party master se details, GSTIN LR se
        _fill_party("buyer")
        if ss["b_bill_to"] in ("Consignor", "Consignee"):
            _lr_gst_into("buyer", d.get(ss["b_bill_to"].lower() + "_gst"))
        p = bill_parties().get(_pkey(ss["b_shipto"]))
        if p:
            ss["b_ship_addr"] = p.get("addr", ""); ss["b_ship_gstin"] = p.get("gstin", "")
            if p.get("state") in GST_STATES:
                ss["b_ship_state"] = p["state"]
        _lr_gst_into("ship", d.get("consignee_gst"))
    ss["b_for"] = d["lr_no"]

def _gst_state_cb(prefix):
    ss = st.session_state
    g = str(ss.get(f"b_{prefix}_gstin", "")).strip().upper()
    ss[f"b_{prefix}_gstin"] = g
    code = state_of(g)[0]
    if code in GST_STATES:
        ss[f"b_{prefix}_state"] = code

def _tp_pick_cb():
    """Teesri party: saved party chuni to naam/address/GSTIN bhar do."""
    ss = st.session_state
    if ss.get("b_tp_pick"):
        ss["b_buyer"] = ss["b_tp_pick"]; _fill_party("buyer")

def _pn_list():
    try:
        return sorted({(p.get("name") or "").strip() for p in bill_parties().values() if (p.get("name") or "").strip()}, key=str.upper)
    except Exception:
        return []

B_MODE_LR, B_MODE_NOLR = "🚚 LR se bill", "📝 Bina LR ka bill (sirf Invoice)"

def _nolr_new_cb():
    st.session_state["b_nolr_new"] = NOLR_PRE + dt.datetime.now().strftime("%Y%m%d%H%M%S%f")
    st.session_state["b_nolr_pick"] = "__new__"; st.session_state["b_for"] = None

def bill_page():
    ss = st.session_state
    try:
        rows_all = lr_all(True)
    except Exception as e:
        st.error(f"Saved LR nahi mil paye: {e}"); return
    nl = {r["lr_no"]: r for r in rows_all if is_nolr(r)}
    if ss.get("bill_lr") in nl:   # Saved Bills se bina LR wala bill khola
        ss["b_mode"] = B_MODE_NOLR; ss["b_nolr_pick"] = ss["bill_lr"]; ss["bill_lr"] = None; ss["b_for"] = None
    st.radio("Bill kaise banayein?", [B_MODE_LR, B_MODE_NOLR], key="b_mode", horizontal=True,
             help="Kuch party ko LR nahi chahiye, sirf invoice - unke liye 'Bina LR ka bill' chunein.")
    if ss.get("b_mode") == B_MODE_NOLR:
        return _nolr_bill_page(nl)
    rows = [r for r in rows_all if not is_nolr(r)]
    if not rows:
        st.info("Pehle LR save karein, phir uska bill yahan banega. Bina LR ka bill banana ho to upar '📝 Bina LR ka bill' chunein."); return
    nos = [r["lr_no"] for r in rows]
    want = ss.get("bill_lr")
    if want in nos:
        ss["b_pick"] = want; ss["bill_lr"] = None
    if ss.get("b_pick") not in nos:
        ss["b_pick"] = nos[0]
    byno = {r["lr_no"]: r for r in rows}
    st.selectbox("Kis LR ka bill?", nos, key="b_pick",
                 format_func=lambda n: f"{n} | {byno[n]['consignor']} → {byno[n]['consignee']} | Rs {byno[n]['freight']}"
                                       + ("  ✅ Bill: " + str(byno[n]['bill'].get('inv_no')) if byno[n].get('bill') else ""))
    d = byno[ss["b_pick"]]
    _bill_body(d, rows, byno)

def _nolr_bill_page(nl):
    """Bina LR ka bill: party aur lines khud bharein."""
    ss = st.session_state
    opts = ["__new__"] + sorted(nl, key=lambda k: str((nl[k].get("bill") or {}).get("inv_date", "")), reverse=True)
    if ss.get("_nolr_next") in opts:   # abhi save hua bill hi chuna rahe
        ss["b_nolr_pick"] = ss.pop("_nolr_next")
    if ss.get("b_nolr_pick") not in opts:
        ss["b_nolr_pick"] = "__new__"
    if ss["b_nolr_pick"] == "__new__" and not ss.get("b_nolr_new"):
        ss["b_nolr_new"] = NOLR_PRE + dt.datetime.now().strftime("%Y%m%d%H%M%S%f")
    def _lab(k):
        if k == "__new__":
            return "➕ Naya bill (bina LR)"
        b_ = nl[k].get("bill") or {}
        return f"{b_.get('inv_no', '')} | {b_.get('buyer', '')} | {b_.get('inv_date', '')}"
    c1, c2 = st.columns([3, 1])
    c1.selectbox("Kaunsa bill?", opts, key="b_nolr_pick", format_func=_lab)
    c2.button("➕ Naya", use_container_width=True, on_click=_nolr_new_cb, key="b_nolr_newbtn")
    k = ss["b_nolr_pick"]
    if k == "__new__":
        d = {kk: "" for kk in KEYS}
        d.update({"lr_no": ss["b_nolr_new"], "no_lr": True, "items": [], "date": str(dt.date.today()), "sign": True})
    else:
        d = nl[k]
    _bill_body(d, [], {d["lr_no"]: d})

def _bill_body(d, rows, byno):
    ss = st.session_state
    nolr = is_nolr(d)
    if ss.get("b_for") != d["lr_no"] or "b_inv_no" not in ss:   # doosre page se laute to bhi bill dobara bharo
        _load_bill_state(d)
    if d.get("bill"):
        st.caption(f"Is LR ka bill {d['bill'].get('inv_no')} pehle se bana hai - badlaav karke dobara save/download kar sakte hain.")

    c1, c2 = st.columns(2)
    c1.text_input("Invoice No.", key="b_inv_no")
    c2.date_input("Bill Date", key="b_inv_date", format="DD-MM-YYYY")
    used = bill_numbers(skip_lr=d["lr_no"], rows=rows)
    if _norm_no(ss["b_inv_no"]) in used:
        st.warning(f"⚠️ Invoice No {ss['b_inv_no']} pehle se LR {used[_norm_no(ss['b_inv_no'])]} ke bill mein hai! Doosra number daalein.")

    st.markdown("**Buyer (Bill to)**")
    if nolr:
        ss["b_bill_to"] = 'Doosri party'
    else:
        st.radio("Bill kiske naam?", ["Consignor", "Consignee", "Doosri party"], key="b_bill_to", format_func=lambda o: "Teesri party (naam likhein)" if o in ("Doosri party", "Third Party") else o, horizontal=True,
                 on_change=_bill_to_cb, args=(d,))
    if st.session_state.get("b_bill_to") in ("Doosri party", "Third Party") and _pn_list():
        st.selectbox("📋 Saved party chunein (ya neeche naya naam likhein)", _pn_list(), index=None, key="b_tp_pick",
                     placeholder="Naam type karke dhoondhein", on_change=_tp_pick_cb)
    st.text_input("Party ka naam", key="b_buyer", on_change=_fill_party, args=("buyer",))
    st.text_area("Address", key="b_buyer_addr", height=80, placeholder="Address (har line alag)")
    g1, g2 = st.columns(2)
    g1.text_input("GSTIN", key="b_buyer_gstin", on_change=_gst_state_cb, args=("buyer",))
    g2.selectbox("State", list(GST_STATES), key="b_buyer_state", format_func=lambda k: f"{GST_STATES[k]} ({k})")

    st.checkbox("Consignee (Ship to) bhi yahi party hai", key="b_ship_same")
    if not ss["b_ship_same"]:
        st.markdown("**Consignee (Ship to)**")
        st.text_input("Ship to - naam", key="b_shipto", on_change=_fill_party, args=("ship",))
        st.text_area("Ship to - address", key="b_ship_addr", height=80)
        s1, s2 = st.columns(2)
        s1.text_input("Ship to - GSTIN", key="b_ship_gstin", on_change=_gst_state_cb, args=("ship",))
        s2.selectbox("Ship to - State", list(GST_STATES), key="b_ship_state", format_func=lambda k: f"{GST_STATES[k]} ({k})")

    st.markdown("**Bill ki line**")
    st.text_area("Description", key="b_descr", height=68)
    h1, h2, h3 = st.columns(3)
    h1.text_input("HSN/SAC", key="b_hsn"); h2.text_input("Quantity", key="b_qty"); h3.text_input("Amount Rs.", key="b_amount")
    st.radio("GST", list(TAX_OPTS), key="b_tax", format_func=lambda k: TAX_OPTS[k], horizontal=True,
             help="GST: bill par RCM 5% ki tax table chhapegi (total mein nahi judta). Non GST: tax ka kuch nahi chhapega.")

    with st.expander("Dispatch details (LR se apne aap bhare hain)"):
        e1, e2 = st.columns(2)
        e1.text_input("Delivery Note", key="b_dn"); e2.date_input("Delivery Note Date", key="b_dn_date", format="DD-MM-YYYY")
        e1.text_input("Dispatch Doc No.", key="b_disp_doc"); e2.text_input("Dispatched through", key="b_through")
        e1.text_input("Destination", key="b_dest"); e2.text_input("Motor Vehicle No.", key="b_vehicle")
        e1.text_input("Reference No. & Date", key="b_ref"); e2.text_input("Other References", key="b_other")
        e1.text_input("Buyer's Order No.", key="b_order"); e2.text_input("Bill of Lading/LR-RR No.", key="b_lading")
    st.checkbox("✍️ Seal + signature lagayein", key="b_sign")

    b = {k: ss["b_" + k] for k in ("inv_no", "bill_to", "buyer", "buyer_addr", "buyer_gstin", "buyer_state", "ship_same",
                                    "shipto", "ship_addr", "ship_gstin", "ship_state", "dn", "disp_doc", "through", "dest",
                                    "vehicle", "ref", "order", "other", "lading", "descr", "hsn", "qty", "amount", "tax", "sign")}
    b["inv_no"] = str(b["inv_no"]).strip()
    b["inv_date"] = str(ss["b_inv_date"]); b["dn_date"] = str(ss["b_dn_date"])
    rate, igst, taxable, tax, grand = tax_calc(b)
    msg = f"**Taxable: Rs {inr(taxable)}**"
    if b["tax"] != "NONE":
        msg += f"  |  {'IGST' if igst else 'CGST+SGST'} {rate:g}%: Rs {inr(tax)}" + ("  (RCM - total mein nahi juda)" if b["tax"].startswith("RCM") else "")
    st.write(msg + f"  |  **Bill Total: Rs {inr(grand)}**")

    pdf = make_bill_pdf(d, b)
    k1, k2 = st.columns(2)
    k1.button("💾 Bill save karein", use_container_width=True, key='dfr1891', on_click=_defer_cb, args=('dfr1891',))
    _run_defer('dfr1891', save_bill, (d, b))
    k2.button("🧾 Bill PDF (save bhi hoga)", use_container_width=True, type="primary", key='dfr1892', on_click=_defer_cb, args=('dfr1892',))
    _run_defer('dfr1892', save_bill, (d, b, True), dl=(pdf, bill_pdf_name(d, b)))
    print_button(pdf, "🖨️ Bill Print karein", "pbill")
    if not (d.get("bill") or {}).get("inv_no"):
        st.caption("Dhyan dein: Print karne se bill save nahi hota. '💾 Bill save karein' bhi dabayein.")
    if "bmsg" in ss:
        kind, txt = ss.pop("bmsg")
        getattr(st, kind)(txt)
    with st.expander("👁️ Bill ka preview"):
        try:
            st.image(pdf_to_png(pdf), use_container_width=True)
        except Exception as e:
            st.caption(f"Preview nahi bana: {e}")



# ---------- LR REGISTER (form se entry + software ki LR -> professional Excel) ----------
REG_KEY = "__LR_REGISTER__"

def reg_manual():
    try:
        return json.loads(kv_get(REG_KEY) or "[]")
    except Exception:
        return []

def reg_manual_save(rows):
    kv_set(REG_KEY, json.dumps(rows, ensure_ascii=False))

def reg_rows(include_saved=True):
    """Register ki saari lines: haath se jodi hui + software mein bani LR (ek LR do baar nahi)."""
    out, seen = [], set()
    if include_saved:
        try:
            for x in lr_all():
                out.append({"date": str(x.get("date", "")), "lr_no": x["lr_no"], "consignor": x.get("consignor", ""),
                            "consignee": x.get("consignee", ""), "frm": x.get("frm", ""), "to": x.get("to", ""),
                            "truck": x.get("truck", ""), "src": "Software"})
                seen.add(_norm_no(x["lr_no"]))
        except Exception:
            pass
    for i, m in enumerate(reg_manual()):
        if _norm_no(m.get("lr_no")) in seen:
            continue
        out.append(dict(m, src="Form", idx=i)); seen.add(_norm_no(m.get("lr_no")))
    def k(r):
        try:
            return (dt.date.fromisoformat(r["date"]), r["lr_no"])
        except ValueError:
            return (dt.date.max, r["lr_no"])
    return sorted(out, key=k)

def _xl_wrap_row(ws, r, cols_widths, base=18):
    """Lambe naam (jaise ek se zyada Consignor) agli line mein aa jaayein: wrap + row ki oonchai badhao."""
    import textwrap
    from openpyxl.styles import Alignment
    lines = 1
    for col, w in cols_widths:
        c = ws.cell(r, col)
        txt = str(c.value or "")
        if not txt:
            continue
        c.alignment = Alignment(horizontal=c.alignment.horizontal, vertical="center", wrap_text=True, indent=c.alignment.indent)
        cpl = max(4, int(w * 1.05) - 2)   # Arial 10 mein lagbhag itne akshar ek line mein
        n = sum(max(1, len(textwrap.wrap(part, cpl))) for part in txt.split("\n"))
        lines = max(lines, n)
    ws.row_dimensions[r].height = max(base, 13.5 * lines + 4)

def reg_xlsx(rows, period=""):
    """LR Register ki professional Excel (company naam, address, GSTIN ke saath)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    from openpyxl.worksheet.datavalidation import DataValidation
    ORANGE, BLUE, BAND = "E65100", "0D47A1", "F7F9FC"
    thin = Side(style="thin", color="9E9E9E"); box = Border(left=thin, right=thin, top=thin, bottom=thin)
    F = lambda **k: Font(name="Arial", **k)
    wb = Workbook(); ws = wb.active; ws.title = "LR Register"
    HEADS = ["SN", "Date", "LR Number", "Name of Consignor", "Name of Consignee", "From", "To", "Truck Number"]
    KEYS_ = [None, "date", "lr_no", "consignor", "consignee", "frm", "to", "truck"]
    COLS = "ABCDEFGH"; LC = COLS[len(HEADS) - 1]; CENTER = (1, 2, 3, 8)
    for col, w in zip(COLS, (6, 12, 12, 32, 32, 16, 16, 15)):
        ws.column_dimensions[col].width = w
    def band(row, text, size, color, bold=True, fill=None, h=None):
        ws.merge_cells(f"A{row}:{LC}{row}"); c = ws[f"A{row}"]; c.value = text
        c.font = F(size=size, bold=bold, color=color); c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        if fill:
            for col in COLS:
                ws[f"{col}{row}"].fill = PatternFill("solid", fgColor=fill)
        if h:
            ws.row_dimensions[row].height = h
    band(1, cfg("COMPANY_NAME", "Transport Company").upper(), 18, ORANGE, h=30)
    band(2, cfg("COMPANY_ADDRESS").replace("\n", ", "), 10, "333333", bold=False, h=16)
    info = [x for x in (f"GSTIN: {cfg('GSTIN')}" if cfg("GSTIN") else "", f"Mob: {cfg('MOBILES')}" if cfg("MOBILES") else "", cfg("EMAIL")) if x]
    band(3, "     |     ".join(info), 9.5, "333333", bold=False, h=16)
    band(4, "LR REGISTER" + (f"   ({period})" if period else ""), 13, "FFFFFF", fill=BLUE, h=24)
    ws.row_dimensions[5].height = 6
    HDR, FIRST = 6, 7
    for i, h in enumerate(HEADS):
        c = ws.cell(HDR, i + 1, h)
        c.font = F(size=10.5, bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor=ORANGE)
        c.alignment = Alignment(horizontal="center", vertical="center"); c.border = box
    ws.row_dimensions[HDR].height = 22
    extra = 50   # aage haath se likhne ke liye khaali lines
    LAST = FIRST + len(rows) + extra - 1
    for n in range(len(rows) + extra):
        r = FIRST + n
        if n < len(rows):
            x = rows[n]
            ws.cell(r, 1, n + 1)
            try:
                ws.cell(r, 2, dt.date.fromisoformat(str(x.get("date"))))
            except ValueError:
                ws.cell(r, 2, str(x.get("date") or ""))
            for col in range(3, len(HEADS) + 1):
                ws.cell(r, col, str(x.get(KEYS_[col - 1]) or ""))
        else:
            ws.cell(r, 1, f'=IF(C{r}="","",MAX($A${FIRST}:A{r - 1})+1)')
        for col in range(1, len(HEADS) + 1):
            c = ws.cell(r, col); c.border = box; c.font = F(size=10)
            c.alignment = Alignment(horizontal="center" if col in CENTER else "left", vertical="center", indent=0 if col in CENTER else 1)
            if n % 2:
                c.fill = PatternFill("solid", fgColor=BAND)
            if col >= 3:
                c.number_format = "@"
        ws.cell(r, 2).number_format = "dd-mm-yyyy"
        ws.row_dimensions[r].height = 18
        if n < len(rows):
            _xl_wrap_row(ws, r, [(4, 32), (5, 32), (6, 16), (7, 16), (8, 15)])
    dv = DataValidation(type="date", operator="greaterThan", formula1="DATE(2000,1,1)", allow_blank=True, showErrorMessage=True,
                        errorTitle="Date galat hai", error="Date dd-mm-yyyy mein likhein, jaise 10-12-2026")
    ws.add_data_validation(dv); dv.add(f"B{FIRST}:B{LAST}")
    ws.freeze_panes = f"A{FIRST}"; ws.auto_filter.ref = f"A{HDR}:{LC}{LAST}"
    ws.print_title_rows = f"{HDR}:{HDR}"; ws.print_area = f"A1:{LC}{LAST}"
    ws.page_setup.orientation = "landscape"; ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0; ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_options.horizontalCentered = True
    ws.page_margins.left = ws.page_margins.right = 0.4; ws.page_margins.top = 0.5; ws.page_margins.bottom = 0.6
    ws.oddFooter.center.text = "Page &P of &N"; ws.oddFooter.right.text = cfg("COMPANY_NAME"); ws.oddFooter.right.size = 8
    ws.sheet_view.showGridLines = False
    buf = io.BytesIO(); wb.save(buf)
    return buf.getvalue()

def _reg_add_cb():
    ss = st.session_state
    no = str(ss.get("rg_lr", "")).strip()
    if not no:
        ss["rgmsg"] = ("error", "LR Number zaroori hai."); return
    if not (str(ss.get("rg_cnor", "")).strip() or str(ss.get("rg_cnee", "")).strip()):
        ss["rgmsg"] = ("error", "Consignor ya Consignee ka naam daalein."); return
    if any(_norm_no(r["lr_no"]) == _norm_no(no) and (ss.get("rg_edit") is None or r.get("idx") != ss["rg_edit"]) for r in reg_rows(True)):
        ss["rgmsg"] = ("error", f"LR {no} pehle se register mein hai. Dobara nahi joda."); return
    rows = reg_manual()
    _reg_put(rows, {"date": str(ss["rg_date"]), "lr_no": no, "consignor": str(ss.get("rg_cnor", "")).strip(),
                 "consignee": str(ss.get("rg_cnee", "")).strip(), "frm": str(ss.get("rg_frm", "")).strip(),
                 "to": str(ss.get("rg_place_to", "")).strip(), "truck": str(ss.get("rg_truck", "")).strip().upper()})
    try:
        reg_manual_save(rows)
        ss["rgmsg"] = ("success", f"LR {no} " + ("badal di gayi." if ss.get("rg_edit") is not None else "register mein jud gayi."))
        ss["rg_edit"] = None
        for k in ("rg_lr", "rg_cnor", "rg_cnee", "rg_frm", "rg_place_to", "rg_truck"):
            ss[k] = ""
    except Exception as e:
        ss["rgmsg"] = ("error", f"Save nahi hua: {e}")


def register_page():
    ss = st.session_state
    st.subheader("📒 LR Register")
    st.caption("Software mein bani LR apne aap register mein aati hain. Bahar (haath se) bani LR neeche form se jodein.")
    ss.setdefault("rg_date", dt.date.today())
    with st.form("rg_form"):
        a, b = st.columns(2)
        a.date_input("Date", key="rg_date", format="DD-MM-YYYY")
        b.text_input("LR Number", key="rg_lr")
        a.text_input("Name of Consignor", key="rg_cnor")
        b.text_input("Name of Consignee", key="rg_cnee")
        a.text_input("From", key="rg_frm")
        b.text_input("To", key="rg_place_to")
        a.text_input("Truck Number", key="rg_truck")
        st.form_submit_button("💾 Badlav save karein" if ss.get("rg_edit") is not None else "➕ Register mein jodein", type="primary", use_container_width=True, on_click=_reg_add_cb)
    if "rgmsg" in ss:
        kind, txt = ss.pop("rgmsg"); getattr(st, kind)(txt)

    rows_all = reg_rows(st.checkbox("Software mein bani LR bhi register mein dikhayein", value=True, key="rg_inc"))
    dates = []
    for r in rows_all:
        try:
            dates.append(dt.date.fromisoformat(r["date"]))
        except ValueError:
            pass
    f1, f2 = st.columns(2)
    d_from = f1.date_input("Kab se", value=min(dates) if dates else dt.date.today(), format="DD-MM-YYYY", key="rg_from")
    d_to = f2.date_input("Kab tak", value=max(dates + [dt.date.today()]), format="DD-MM-YYYY", key="rg_to")
    def inrange(r):
        try:
            return d_from <= dt.date.fromisoformat(r["date"]) <= d_to
        except ValueError:
            return True
    rows = [r for r in rows_all if inrange(r)]
    st.write(f"**{len(rows)} LR**  ({d_from.strftime('%d-%m-%Y')} se {d_to.strftime('%d-%m-%Y')})")
    if rows:
        import pandas as pd
        pick_table(pd.DataFrame([{"SN": i + 1, "Date": fmt_d(r["date"]), "LR Number": r["lr_no"], "Name of Consignor": r["consignor"],
                                    "Name of Consignee": r["consignee"], "From": r.get("frm", ""), "To": r.get("to", ""),
                                    "Truck Number": r["truck"], "Kahan se": r["src"]}
                                   for i, r in enumerate(rows)]), A_regs(rows), "tb1")
        st.caption(CLICK)
    period = f"{d_from.strftime('%d-%m-%Y')} to {d_to.strftime('%d-%m-%Y')}" if rows else ""
    st.download_button("📥 Excel Register download karein", reg_xlsx(rows, period),
                       file_name=f"LR_Register_{d_from.strftime('%d-%m-%Y')}_to_{d_to.strftime('%d-%m-%Y')}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       type="primary", use_container_width=True)
    rk_reg_pdf(rows, period)

def _bill_table(df, acts):
    """List: line par click karke bill chunein; aakhri mein Edit / Delete."""
    st.caption("👇 List mein kisi bhi bill ki line par click karein, neeche uske Edit / PDF / Print button aa jayenge.")
    return sel_table(df, acts, "sb_table")


def _bill_pick_ui(shown, sel):
    """List click ya Bill number se ek bill chunein; kuch na chuna ho to None."""
    _click_wins(sel, "sb_jump", "_sb_last")
    j1, _j2 = st.columns([3, 1])
    jn = j1.text_input("Ya Bill number likhein", key="sb_jump", placeholder="Bill number").strip().upper()
    if jn:
        hit = [i for i, r in enumerate(shown) if str((r.get("bill") or {}).get("inv_no", "")).strip().upper() == jn]
        if not hit:
            j1.caption("Ye Bill number list mein nahi mila.")
            return None
        pick = hit[0]
    elif sel and sel[0] < len(shown):
        pick = sel[0]
    else:
        st.info("Upar list mein bill par click karein (ya Bill number likhein).")
        return None
    r_ = shown[pick]; b_ = r_.get("bill") or {}
    st.markdown(f"**Chuna gaya Bill: {b_.get('inv_no', '')}** | {b_.get('buyer', '')} | LR {r_.get('lr_no', '')}")
    return pick


def saved_bills_page():
    ss = st.session_state
    st.subheader("🗂️ Saved Bills")
    try:
        rows = [r for r in lr_all(True) if (r.get("bill") or {}).get("inv_no")]
    except Exception as e:
        st.error(f"Bills nahi mil paye: {e}"); return
    if not rows:
        st.info("Abhi koi bill save nahi hua. LR ka bill '🧾 Bill' section se banayein."); return
    def bdate(r):
        try:
            return dt.date.fromisoformat(str(r["bill"].get("inv_date")))
        except ValueError:
            return None
    q = st.text_input("🔍 Dhoondhein (Invoice No / Party / GSTIN / LR No / Truck)", key="sb_q").strip().lower()
    ds = [x for x in (bdate(r) for r in rows) if x]
    f1, f2 = st.columns(2)
    d_from = f1.date_input("Kab se", value=min(ds) if ds else dt.date.today(), format="DD-MM-YYYY", key="sb_from")
    d_to = f2.date_input("Kab tak", value=max(ds + [dt.date.today()]), format="DD-MM-YYYY", key="sb_to")
    def keep(r):
        b = r["bill"]; dd = bdate(r)
        if dd and not (d_from <= dd <= d_to):
            return False
        hay = " ".join(str(x) for x in (b.get("inv_no"), b.get("buyer"), b.get("buyer_gstin"), r["lr_no"], b.get("vehicle"), r.get("truck"))).lower()
        return q in hay if q else True
    shown = sorted([r for r in rows if keep(r)], key=lambda r: (bdate(r) or dt.date.min, str(r["bill"].get("inv_no"))), reverse=True)
    tot_t = tot_g = 0.0
    table = []
    for r in shown:
        b = r["bill"]; rate, igst, taxable, tax, grand = tax_calc(b)
        tot_t += taxable; tot_g += grand
        table.append({"Invoice No": b.get("inv_no"), "Date": fmt_d(b.get("inv_date")), "LR No": r["lr_no"],
                      "Party (Bill to)": b.get("buyer"), "GSTIN": b.get("buyer_gstin", ""),
                      "GST": TAX_OPTS.get(tax_mode(b.get("tax")), ""), "Amount": inr(taxable),
                      "Tax (RCM)": inr(tax) if tax else "", "Bill Total": inr(grand)})
    st.write(f"**{len(shown)} bill**  |  Amount: Rs {inr(tot_t)}  |  Bill Total: Rs {inr(tot_g)}")
    if not shown:
        st.info("In filters mein koi bill nahi mila."); return
    import pandas as pd
    _sel = _bill_table(pd.DataFrame(table), [A_bill(r) for r in shown])
    idx = _bill_pick_ui(shown, _sel)
    if idx is None:
        return
    r = shown[idx]; b = r["bill"]
    try:
        pdf = make_bill_pdf(r, b)
    except Exception as e:
        st.error(f"Bill PDF nahi bani: {e}"); return
    c1, c2 = st.columns(2)
    c1.button("✏️ Bill kholein / badlein", type="primary", use_container_width=True, on_click=open_bill_cb, args=(r["lr_no"],))
    c2.download_button("📄 Bill PDF download", pdf, file_name=bill_pdf_name(r, b), mime="application/pdf", use_container_width=True)
    delete_ui("bill", r["lr_no"], f"Bill {b.get('inv_no', '')}", "Sirf bill hatega, LR saved rahenge.")
    p1, p2 = st.columns(2)
    with p1:
        print_button(pdf, f"🖨️ Bill {b.get('inv_no', '')} Print", "sbp")
    with p2:
        try:
            print_button(make_pdf(r), f"🖨️ LR {r['lr_no']} Print", "sbl")
        except Exception:
            pass
    with st.expander("👁️ Bill ka preview"):
        try:
            st.image(pdf_to_png(pdf), use_container_width=True)
        except Exception as e:
            st.caption(f"Preview nahi bana: {e}")

# ---------- REPORTS: din-wise / mahine-wise LR report (screen + Excel) ----------
def _lr_date(r):
    try:
        return dt.date.fromisoformat(str(r.get("date")))
    except ValueError:
        return None

def report_data(d_from, d_to):
    rows = []
    for r in lr_all():
        dd = _lr_date(r)
        if dd and d_from <= dd <= d_to:
            rows.append(r)
    return sorted(rows, key=lambda r: (_lr_date(r), str(r["lr_no"])))

def _months(d_from, d_to):
    out, y, m = [], d_from.year, d_from.month
    while (y, m) <= (d_to.year, d_to.month):
        out.append(dt.date(y, m, 1)); m += 1
        if m == 13:
            y, m = y + 1, 1
    return out

def report_xlsx(rows, d_from, d_to):
    """3 sheet: Day-wise, Month-wise (dono formulas se LR Details par), aur LR Details."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    ORANGE, BLUE, BAND, TOT = "E65100", "0D47A1", "F7F9FC", "FFF3E0"
    thin = Side(style="thin", color="9E9E9E"); box = Border(left=thin, right=thin, top=thin, bottom=thin)
    F = lambda **k: Font(name="Arial", **k)
    MONEY = '#,##0.00;-#,##0.00;"-"'; CNT = '0;-0;"-"'
    period = f"{d_from.strftime('%d-%m-%Y')} to {d_to.strftime('%d-%m-%Y')}"
    wb = Workbook()

    def header(ws, title, ncol, widths):
        cols = [chr(65 + i) for i in range(ncol)]; lc = cols[-1]
        for col, w in zip(cols, widths):
            ws.column_dimensions[col].width = w
        def band(row, text, size, color, bold=True, fill=None, h=None):
            ws.merge_cells(f"A{row}:{lc}{row}"); c = ws[f"A{row}"]; c.value = text
            c.font = F(size=size, bold=bold, color=color); c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            if fill:
                for col in cols:
                    ws[f"{col}{row}"].fill = PatternFill("solid", fgColor=fill)
            if h:
                ws.row_dimensions[row].height = h
        band(1, cfg("COMPANY_NAME", "Transport Company").upper(), 16, ORANGE, h=26)
        band(2, cfg("COMPANY_ADDRESS").replace("\n", ", "), 9.5, "333333", bold=False, h=15)
        info = [x for x in (f"GSTIN: {cfg('GSTIN')}" if cfg("GSTIN") else "", f"Mob: {cfg('MOBILES')}" if cfg("MOBILES") else "") if x]
        band(3, "     |     ".join(info), 9, "333333", bold=False, h=15)
        band(4, f"{title}   ({period})", 12.5, "FFFFFF", fill=BLUE, h=22)
        ws.row_dimensions[5].height = 6
        ws.sheet_view.showGridLines = False
        ws.page_setup.paperSize = ws.PAPERSIZE_A4; ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True; ws.print_options.horizontalCentered = True
        ws.page_margins.left = ws.page_margins.right = 0.4
        ws.oddFooter.center.text = "Page &P of &N"; ws.oddFooter.right.text = cfg("COMPANY_NAME"); ws.oddFooter.right.size = 8
        return cols

    def head_row(ws, heads, r=6):
        for i, h in enumerate(heads):
            c = ws.cell(r, i + 1, h); c.font = F(size=10, bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor=ORANGE); c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True); c.border = box
        ws.row_dimensions[r].height = 30

    def style_row(ws, r, n, ncol, center=(), fmt=None, total=False):
        for col in range(1, ncol + 1):
            c = ws.cell(r, col); c.border = box; c.font = F(size=10, bold=total)
            c.alignment = Alignment(horizontal="center" if col in center else ("right" if fmt and col in fmt else "left"), vertical="center", indent=0 if (col in center or (fmt and col in fmt)) else 1)
            if total:
                c.fill = PatternFill("solid", fgColor=TOT)
            elif n % 2:
                c.fill = PatternFill("solid", fgColor=BAND)
            if fmt and col in fmt:
                c.number_format = fmt[col]

    # ---- LR Details (pehle bana lete hain, baaki sheet isse formulas lete hain) ----
    det = wb.active; det.title = "LR Details"
    wd = header(det, "LR DETAILS", 13, (6, 11, 11, 26, 26, 13, 13, 13, 11, 10, 13, 13, 13))
    head_row(det, ["SN", "Date", "LR Number", "Consignor", "Consignee", "From", "To", "Truck No.", "Weight", "Freight Type",
                   "Total Freight (Rs)", "Advance (Rs)", "Balance (Rs)"])
    FIRST = 7
    for n, r in enumerate(rows):
        i = FIRST + n
        vals = [n + 1, _lr_date(r), str(r["lr_no"]), r.get("consignor", ""), r.get("consignee", ""), r.get("frm", ""), r.get("to", ""),
                r.get("truck", ""), wtxt(r), r.get("ftype", ""), lr_total(r), num(r.get("advance"))]
        for col, v in enumerate(vals, 1):
            det.cell(i, col, v)
        det.cell(i, 13, f"=K{i}-L{i}")
        style_row(det, i, n, 13, center=(1, 2, 3, 8, 10), fmt={11: MONEY, 12: MONEY, 13: MONEY})
        det.cell(i, 2).number_format = "dd-mm-yyyy"
        _xl_wrap_row(det, i, [(4, 26), (5, 26), (6, 13), (7, 13), (8, 13), (9, 11)])
    last = FIRST + max(len(rows), 1) - 1
    tr = last + 1
    det.cell(tr, 1, "Total"); det.merge_cells(f"A{tr}:J{tr}")
    for col, L in ((11, "K"), (12, "L"), (13, "M")):
        det.cell(tr, col, f"=SUM({L}{FIRST}:{L}{last})")
    style_row(det, tr, 0, 13, center=(1,), fmt={11: MONEY, 12: MONEY, 13: MONEY}, total=True)
    det.freeze_panes = f"A{FIRST}"; det.auto_filter.ref = f"A6:M{last}"; det.print_title_rows = "6:6"
    det.page_setup.orientation = "landscape"
    RNG = lambda col: f"'LR Details'!${col}${FIRST}:${col}${last}"

    # ---- Day-wise ----
    dw = wb.create_sheet("Day-wise", 0)
    header(dw, "DAY-WISE LR REPORT", 7, (6, 13, 12, 10, 16, 16, 16))
    head_row(dw, ["SN", "Date", "Day", "No. of LR", "Total Freight (Rs)", "Advance (Rs)", "Balance (Rs)"])
    days = [d_from + dt.timedelta(days=k) for k in range((d_to - d_from).days + 1)]
    for n, day in enumerate(days):
        i = FIRST + n
        dw.cell(i, 1, n + 1); dw.cell(i, 2, day); dw.cell(i, 3, day.strftime("%A"))
        dw.cell(i, 4, f"=COUNTIFS({RNG('B')},B{i})")
        dw.cell(i, 5, f"=SUMIFS({RNG('K')},{RNG('B')},B{i})")
        dw.cell(i, 6, f"=SUMIFS({RNG('L')},{RNG('B')},B{i})")
        dw.cell(i, 7, f"=E{i}-F{i}")
        style_row(dw, i, n, 7, center=(1, 2, 3, 4), fmt={4: CNT, 5: MONEY, 6: MONEY, 7: MONEY})
        dw.cell(i, 2).number_format = "dd-mm-yyyy"
    dl = FIRST + len(days) - 1; t = dl + 1
    dw.cell(t, 1, "Total"); dw.merge_cells(f"A{t}:C{t}")
    for col, L in ((4, "D"), (5, "E"), (6, "F"), (7, "G")):
        dw.cell(t, col, f"=SUM({L}{FIRST}:{L}{dl})")
    style_row(dw, t, 0, 7, center=(1, 4), fmt={4: CNT, 5: MONEY, 6: MONEY, 7: MONEY}, total=True)
    dw.freeze_panes = f"A{FIRST}"; dw.print_title_rows = "6:6"; dw.page_setup.orientation = "portrait"

    # ---- Month-wise ----
    mw = wb.create_sheet("Month-wise", 1)
    header(mw, "MONTH-WISE LR REPORT", 6, (6, 16, 10, 17, 17, 17))
    head_row(mw, ["SN", "Month", "No. of LR", "Total Freight (Rs)", "Advance (Rs)", "Balance (Rs)"])
    months = _months(d_from, d_to)
    for n, m1 in enumerate(months):
        i = FIRST + n
        nxt = dt.date(m1.year + (m1.month == 12), m1.month % 12 + 1, 1)
        lo, hi = max(m1, d_from), min(nxt - dt.timedelta(days=1), d_to)
        mw.cell(i, 1, n + 1); mw.cell(i, 2, m1.strftime("%B %Y"))
        cond = f'{RNG("B")},">="&DATE({lo.year},{lo.month},{lo.day}),{RNG("B")},"<="&DATE({hi.year},{hi.month},{hi.day})'
        mw.cell(i, 3, f"=COUNTIFS({cond})")
        mw.cell(i, 4, f"=SUMIFS({RNG('K')},{cond})")
        mw.cell(i, 5, f"=SUMIFS({RNG('L')},{cond})")
        mw.cell(i, 6, f"=D{i}-E{i}")
        style_row(mw, i, n, 6, center=(1, 2, 3), fmt={3: CNT, 4: MONEY, 5: MONEY, 6: MONEY})
    ml = FIRST + len(months) - 1; t = ml + 1
    mw.cell(t, 1, "Total"); mw.merge_cells(f"A{t}:B{t}")
    for col, L in ((3, "C"), (4, "D"), (5, "E"), (6, "F")):
        mw.cell(t, col, f"=SUM({L}{FIRST}:{L}{ml})")
    style_row(mw, t, 0, 6, center=(1, 3), fmt={3: CNT, 4: MONEY, 5: MONEY, 6: MONEY}, total=True)
    mw.freeze_panes = f"A{FIRST}"; mw.page_setup.orientation = "portrait"
    wb.active = 0
    buf = io.BytesIO(); wb.save(buf)
    return buf.getvalue()

def reports_page():
    import pandas as pd
    st.subheader("📊 LR Reports")
    today = dt.date.today()
    fy0 = today.year if today.month >= 4 else today.year - 1
    mode = st.radio("Kis samay ki report?", ["Is mahina", "Mahina chunein", "Financial year", "Apni dates"], horizontal=True, key="rp_mode")
    if mode == "Is mahina":
        d_from, d_to = today.replace(day=1), today
    elif mode == "Mahina chunein":
        opts = []
        y, m = today.year, today.month
        for _ in range(24):
            opts.append(dt.date(y, m, 1)); m -= 1
            if m == 0:
                y, m = y - 1, 12
        m1 = st.selectbox("Mahina", opts, format_func=lambda x: x.strftime("%B %Y"), key="rp_month")
        nxt = dt.date(m1.year + (m1.month == 12), m1.month % 12 + 1, 1)
        d_from, d_to = m1, min(nxt - dt.timedelta(days=1), today) if m1 <= today else nxt - dt.timedelta(days=1)
    elif mode == "Financial year":
        fy = st.selectbox("Financial year", [fy0 - k for k in range(5)], format_func=lambda y: f"{y}-{str(y + 1)[2:]} (Apr {y} - Mar {y + 1})", key="rp_fy")
        d_from, d_to = dt.date(fy, 4, 1), min(dt.date(fy + 1, 3, 31), today)
    else:
        c1, c2 = st.columns(2)
        d_from = c1.date_input("Kab se", value=today.replace(day=1), format="DD-MM-YYYY", key="rp_from")
        d_to = c2.date_input("Kab tak", value=today, format="DD-MM-YYYY", key="rp_to")
        if d_to < d_from:
            st.error("'Kab tak' ki date 'Kab se' ke baad honi chahiye."); return
    try:
        rows = report_data(d_from, d_to)
    except Exception as e:
        st.error(f"LR nahi mil paye: {e}"); return
    fr = sum(lr_total(r) for r in rows); adv = sum(num(r.get("advance")) for r in rows)
    st.caption(f"{d_from.strftime('%d-%m-%Y')} se {d_to.strftime('%d-%m-%Y')}")
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Kul LR", len(rows)); k2.metric("Freight", f"₹ {inr(fr)}"); k3.metric("Advance", f"₹ {inr(adv)}"); k4.metric("Balance", f"₹ {inr(fr - adv)}")
    if not rows:
        st.info("Is samay mein koi LR nahi bani.")
    t1, t2, t3 = st.tabs(["📅 Day-wise", "🗓️ Month-wise", "📄 LR list"])
    with t1:
        by = {}
        for r in rows:
            g = by.setdefault(_lr_date(r), [0, 0.0, 0.0]); g[0] += 1; g[1] += lr_total(r); g[2] += num(r.get("advance"))
        st.dataframe(pd.DataFrame([{"Date": dd.strftime("%d-%m-%Y"), "Day": dd.strftime("%A"), "No. of LR": v[0],
                                    "Freight": inr(v[1]), "Advance": inr(v[2]), "Balance": inr(v[1] - v[2])}
                                   for dd, v in sorted(by.items())]), hide_index=True, use_container_width=True)
        st.caption("Screen par sirf LR wale din. Excel mein poore samay ka har din aata hai.")
    with t2:
        bm = {}
        for r in rows:
            k = _lr_date(r).replace(day=1); g = bm.setdefault(k, [0, 0.0, 0.0]); g[0] += 1; g[1] += lr_total(r); g[2] += num(r.get("advance"))
        st.dataframe(pd.DataFrame([{"Month": k.strftime("%B %Y"), "No. of LR": v[0], "Freight": inr(v[1]), "Advance": inr(v[2]),
                                    "Balance": inr(v[1] - v[2])} for k, v in sorted(bm.items())]), hide_index=True, use_container_width=True)
    with t3:
        pick_table(pd.DataFrame([{"Date": _lr_date(r).strftime("%d-%m-%Y"), "LR No": r["lr_no"], "Consignor": r.get("consignor", ""),
                                    "Consignee": r.get("consignee", ""), "From": r.get("frm", ""), "To": r.get("to", ""),
                                    "Truck": r.get("truck", ""), "Freight": inr(lr_total(r))} for r in rows]), [A_lr(r) for r in rows], "tb2")
        st.caption(CLICK)
    st.download_button("📥 Excel Report download karein (Day-wise + Month-wise + LR Details)", report_xlsx(rows, d_from, d_to),
                       file_name=f"LR_Report_{d_from.strftime('%d-%m-%Y')}_to_{d_to.strftime('%d-%m-%Y')}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", type="primary", use_container_width=True)
    rk_lr_pdf(rows, d_from, d_to)

# ---------- Password (login ID nahi, sirf password) ----------
import secrets as _secrets

def _pw_hash(pw, salt=None):
    salt = salt or _secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), 200_000).hex()
    return f"{salt}${h}"

def _pw_ok(pw, stored):
    try:
        salt, h = stored.split("$", 1)
        return hmac.compare_digest(_pw_hash(pw, salt).split("$", 1)[1], h)
    except Exception:
        return False

def pw_get():
    """Saved password ka hash ('' = abhi password nahi bana). Online ho to Supabase, warna lr.db."""
    sb = _sb()
    if sb:
        import requests
        r = requests.get(sb[0] + "/rest/v1/" + SB_TABLE + f"?select=data&lr_no=eq.{PW_ROW}", headers=sb[1], timeout=20)
        _chk(r)
        rows = r.json()
        return rows[0]["data"] if rows else ""
    with db() as c:
        r = c.execute("select v from settings where k='APP_PASSWORD_HASH'").fetchone()
    return r[0] if r and r[0] else ""

def pw_set(pw):
    hv = _pw_hash(pw)
    sb = _sb()
    if sb:
        import requests
        h = dict(sb[1]); h["Prefer"] = "resolution=merge-duplicates"
        r = requests.post(sb[0] + "/rest/v1/" + SB_TABLE + "?on_conflict=lr_no", headers=h, timeout=20,
                          json={"lr_no": PW_ROW, "data": hv, "updated": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z"})
        _chk(r)
        return
    with db() as c:
        c.execute("insert or replace into settings values('APP_PASSWORD_HASH', ?)", (hv,))

def pw_check(pw, stored):
    """Saved password, ya secrets ka MASTER_PASSWORD (password bhool jaane par)."""
    master = str(S.get("MASTER_PASSWORD", "")).strip()
    return bool(pw) and ((stored and _pw_ok(pw, stored)) or (master and hmac.compare_digest(pw, master)))

def _login_header(name, emoji="🚚", logo_file="logo.png"):
    """Login page par beech mein company ka logo aur naam (logo na ho to purana title)."""
    import base64, html as _h
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), logo_file)
    if os.path.exists(p):
        try:
            b64 = base64.b64encode(open(p, "rb").read()).decode()
            st.markdown(
                f'<div style="text-align:center;margin:6px 0 2px"><img src="data:image/png;base64,{b64}" '
                f'style="max-height:140px;max-width:85%;object-fit:contain"></div>'
                f'<h2 style="text-align:center;margin:4px 0 10px">{_h.escape(str(name))}</h2>', unsafe_allow_html=True)
            return
        except Exception:
            pass
    st.title(f"{emoji} {name}")


def login_gate():
    ss = st.session_state
    if ss.get("auth"):
        return
    try:
        stored = pw_get()
    except Exception as e:
        st.error(f"Password check nahi ho paya: {e}")
        st.stop()
    _login_header((cfg("COMPANY_NAME") or "SN Voice LR"), "🚚")
    if not stored:
        st.subheader("🔐 Naya password banayein")
        st.caption("Pehli baar: app ke liye password rakhein. Aage se app kholne par sirf yahi password daalna hoga.")
        with st.form("pw_new"):
            p1 = st.text_input("Naya password", type="password")
            p2 = st.text_input("Password dobara", type="password")
            if st.form_submit_button("✅ Password set karein", type="primary", use_container_width=True):
                if len(p1) < 4:
                    st.error("Password kam se kam 4 akshar ka rakhein.")
                elif p1 != p2:
                    st.error("Dono password ek jaise nahi hain.")
                else:
                    try:
                        pw_set(p1); ss["auth"] = True; st.rerun()
                    except Exception as e:
                        st.error(f"Password save nahi hua: {e}")
    else:
        st.subheader("🔐 Password daalein")
        with st.form("pw_login"):
            p = st.text_input("Password", type="password")
            if st.form_submit_button("🔓 Kholein", type="primary", use_container_width=True):
                if pw_check(p, stored):
                    ss["auth"] = True; st.rerun()
                else:
                    st.error("Password galat hai.")
    st.stop()

# ---------- Bill QR viewer: QR scan karne par bill khulta hai ----------
if "bill" in st.query_params and str(S.get("BILL_ENABLED", "true")).strip().lower() not in ("false", "0", "no", "off"):
    try:
        _d, _b = bill_from_token(str(st.query_params["bill"]))
        st.title("🧾 " + (cfg("COMPANY_NAME") or "Invoice"))
        st.subheader(f"Invoice No: {_b['inv_no']}  |  LR: {_d['lr_no']}")
        _pdf = make_bill_pdf(_d, _b)
        _png = pdf_to_png(_pdf)
        if _png:
            st.image(_png, use_container_width=True)
        st.download_button("📄 Bill PDF download karein", _pdf, file_name=bill_pdf_name(_d, _b), mime="application/pdf",
                           use_container_width=True, type="primary")
    except Exception:
        st.error("Ye bill link sahi nahi hai ya badal diya gaya hai. Nayi QR scan karein.")
    st.stop()

# ---------- SOFTWARE_ACCESS (Secrets): "on" / "off" - poora software chalu ya band ----------
def access_on():
    """Secrets mein SOFTWARE_ACCESS na ho to chalu. off / false / no / 0 / band = band."""
    v = next((v for k, v in S.items() if str(k).strip().upper() == "SOFTWARE_ACCESS"), "on")
    return str(v).strip().lower() not in ("off", "false", "no", "0", "band", "stop", "disabled")

if not access_on():
    st.session_state["auth"] = False      # jo pehle se login hain wo bhi bahar
    _login_header(cfg("COMPANY_NAME") or "Voice LR")
    st.error("🔒 Software ka access abhi band hai.")
    st.info(str(S.get("ACCESS_MESSAGE") or "Dobara chalu karwane ke liye SSG Softech Solution se sampark karein: 9993199719"))
    st.caption("Aapka saara data surakshit hai.")
    st.stop()

login_gate()

# ---------- UI ----------
init()   # yahan, taaki saare helper functions pehle ban chuke hon (warna agla LR number galat aata tha)
st.title("🎤 बोलकर या फॉर्म भरकर LR बनाएं")
with st.expander("📲 Mobile par icon banayein – baar baar WhatsApp mein link na dhoondhein"):
    st.markdown(
        "Ek baar ye kar lein, phir mobile ki screen par software ka **icon** ban jayega. Us par tap karte hi software seedha khulega.\n\n"
        "**Android (Chrome):**\n"
        "1. Ye software **Chrome** mein kholein (WhatsApp ke andar khula ho to upar ⋮ dabakar **Open in Chrome** chunein).\n"
        "2. Chrome mein upar daayein **⋮ (teen dot)** dabayein.\n"
        "3. **Add to Home screen** (ya *Home screen par jodein*) dabayein, naam rakhein, phir **Add**.\n\n"
        "**iPhone (Safari):**\n"
        "1. Ye software **Safari** mein kholein.\n"
        "2. Neeche **Share ⬆️** button dabayein.\n"
        "3. **Add to Home Screen** chunkar **Add** dabayein.\n\n"
        "💡 Computer par: Chrome mein upar address bar ke paas ⭐ dabakar bookmark kar lein, ya ⋮ → *Cast, save and share* → **Install page as app**."
    )
st.caption("Prajapati Cargo Movers  |  SN Softech Solutions - Voice to LR")
st.caption(cfg("COMPANY_NAME"))
# Bill wala hissa ON/OFF - sirf Streamlit Secrets se (BILL_ENABLED = true / false). Customer ise nahi badal sakta.
BILL_ON = str(S.get("BILL_ENABLED", "true")).strip().lower() not in ("false", "0", "no", "off")
# ---------- 💾 Backup / Restore (saara data ek file mein; password kabhi file mein nahi jaata) ----------
def _bk_skip(k):
    k = str(k or "")
    return k == globals().get("PW_ROW", "__APP_PASSWORD__") or "PASSWORD" in k.upper()

def _bk_sb_fetch(sb):
    import requests
    out, off = [], 0
    while True:
        r = requests.get(sb[0] + "/rest/v1/" + SB_TABLE + f"?select=lr_no,data,updated&order=lr_no.asc&limit=1000&offset={off}", headers=sb[1], timeout=60)
        _chk(r)
        part = r.json()
        out += part; off += len(part)
        if len(part) < 1000:
            return out

def backup_make():
    """Saare LR, bill, party aur settings ek JSON dict mein."""
    out = {"app": "VoiceLR", "made": dt.datetime.now().isoformat(timespec="seconds"), "version": 1,
           "rows": [], "settings": {}, "parties": []}
    sb = _sb()
    if sb:
        for x in _bk_sb_fetch(sb):
            if not _bk_skip(x.get("lr_no")):
                out["rows"].append({"lr_no": x["lr_no"], "data": x.get("data") or "", "updated": x.get("updated") or ""})
    else:
        for d in lr_all(True):
            out["rows"].append({"lr_no": d["lr_no"], "data": json.dumps(lr_pack(d), ensure_ascii=False), "updated": d.get("_updated", "")})
    with db() as c:   # Company Details aur baaki settings
        try:
            for k, v in c.execute("select k, v from settings"):
                if not _bk_skip(k):
                    out["settings"][k] = v
        except Exception:
            pass
        try:
            out["parties"] = [r[0] for r in c.execute("select name from parties")]
        except Exception:
            pass
    return out

def backup_excel(bk):
    """Padhne layak Excel: LR sheet + Bills sheet (sirf dekhne/rakhne ke liye; restore JSON se hota hai)."""
    import io
    lrs, bills = [], []
    for x in bk["rows"]:
        if str(x["lr_no"]).startswith("__"):
            continue
        try:
            d = json.loads(x["data"])
        except Exception:
            continue
        try:
            pk, pg, ds = items_summary(d.get("items") or [])
        except Exception:
            pk, pg, ds = d.get("packages", ""), d.get("packing", ""), d.get("descr", "")
        lrs.append({"LR No": d.get("lr_no", ""), "Date": d.get("date", ""), "Consignor": d.get("consignor", ""),
                    "Consignee": d.get("consignee", ""), "From": d.get("frm", ""), "To": d.get("to", ""),
                    "Truck": d.get("truck", ""), "Packages": pk, "Packing": pg, "Description": ds,
                    "Weight": d.get("weight", ""), "Freight": d.get("freight", ""), "Advance": d.get("advance", ""),
                    "Pay Type": d.get("ftype", ""), "PO No": d.get("po_no", ""), "Bill No": (d.get("bill") or {}).get("inv_no", "")})
        b = d.get("bill")
        if b:
            bills.append({"Bill No": b.get("inv_no", ""), "Bill Date": b.get("inv_date", ""), "Party": b.get("buyer", ""),
                          "LR No": d.get("lr_no", ""), "Amount": b.get("amount", "") or d.get("freight", ""),
                          "Tax": b.get("tax", ""), "Remarks": b.get("remarks", "")})
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        pd.DataFrame(lrs or [{"LR No": ""}]).to_excel(w, sheet_name="LR", index=False)
        pd.DataFrame(bills or [{"Bill No": ""}]).to_excel(w, sheet_name="Bills", index=False)
    return buf.getvalue(), len(lrs), len(bills)

def backup_restore(bk):
    """Backup file ka data wapas daalta hai. Jo LR software mein abhi hain aur file mein nahi, wo nahi mitte."""
    rows = [x for x in bk.get("rows", []) if x.get("lr_no") and not _bk_skip(x.get("lr_no"))]
    n = 0
    sb = _sb()
    if sb:
        import requests
        h = dict(sb[1]); h["Prefer"] = "resolution=merge-duplicates"
        for i in range(0, len(rows), 500):
            part = [{"lr_no": x["lr_no"], "data": x["data"], "updated": x.get("updated") or "2000-01-01T00:00:00Z"} for x in rows[i:i + 500]]
            r = requests.post(sb[0] + "/rest/v1/" + SB_TABLE + "?on_conflict=lr_no", headers=h, timeout=60, json=part)
            _chk(r)
        n = len([x for x in rows if not str(x["lr_no"]).startswith("__")])
    else:
        for x in rows:
            if str(x["lr_no"]).startswith("__"):
                kv_set(x["lr_no"], x["data"])
                continue
            try:
                d = json.loads(x["data"])
            except Exception:
                continue
            d.setdefault("lr_no", x["lr_no"])
            try:
                d["packages"], d["packing"], d["descr"] = items_summary(d.get("items") or [])
            except Exception:
                pass
            for k in ("consignor", "consignee"):
                d.setdefault(k, "")
            lr_save(d); n += 1
    with db() as c:
        for k, v in (bk.get("settings") or {}).items():
            if not _bk_skip(k):
                c.execute("insert or replace into settings values(?,?)", (k, v))
        for p in bk.get("parties") or []:
            try:
                c.execute("insert or ignore into parties values(?)", (p,))
            except Exception:
                pass
    try:
        _lr_cache().clear()
    except Exception:
        pass
    st.cache_data.clear()
    return n

def backup_page():
    st.subheader("💾 Data Backup / Restore")
    if "is_super" in globals() and not is_super():
        st.warning("Backup / Restore sirf Super Admin kar sakta hai.")
        return
    try:
        where = storage_mode()
    except Exception:
        where = "Supabase (online)" if _sb() else "Is computer ki file"
    st.caption(f"Data abhi yahan hai: **{where}**. Hafte mein kam se kam ek baar backup download karke mobile / computer / Google Drive mein rakh lein.")
    st.markdown("#### 1️⃣ Backup download karein")
    if st.button("📦 Backup taiyaar karein", type="primary", key="bk_make"):
        try:
            with st.spinner("Saara data ikattha ho raha hai..."):
                bk = backup_make()
                st.session_state["_bk"] = (json.dumps(bk, ensure_ascii=False).encode("utf-8"), backup_excel(bk), bk["made"])
        except Exception as e:
            st.error(f"Backup nahi ban paya: {e}")
    if st.session_state.get("_bk"):
        js, (xl, n_lr, n_bill), made = st.session_state["_bk"]
        stamp = made[:16].replace(":", "-").replace("T", "_")
        st.success(f"Backup taiyaar ({made[:16].replace('T', ' ')}): **{n_lr} LR**, **{n_bill} Bill**.")
        a, b_ = st.columns(2)
        a.download_button("⬇️ Poora Backup (.json) – restore ke liye", js, f"VoiceLR_Backup_{stamp}.json", "application/json",
                          use_container_width=True, key="bk_dl_json")
        b_.download_button("⬇️ Excel (LR + Bills) – dekhne ke liye", xl, f"VoiceLR_Data_{stamp}.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", use_container_width=True, key="bk_dl_xl")
        st.caption("🔒 Password backup file mein nahi jaata. JSON file sambhal kar rakhein, isme aapka poora data hai.")
    st.divider()
    st.markdown("#### 2️⃣ Backup se data wapas laayein (Restore)")
    st.caption("Pehle liya hua **.json** backup chunein. File ke LR / Bill software mein wapas aa jayenge. Jo LR abhi software mein hain aur file mein nahi, wo nahi mitenge. Same LR number ho to file wala data lag jayega.")
    up = st.file_uploader("Backup file (.json)", type=["json"], key="bk_up")
    if up is not None:
        try:
            bk = json.loads(up.getvalue().decode("utf-8"))
            assert isinstance(bk, dict) and isinstance(bk.get("rows"), list)
        except Exception:
            st.error("Ye sahi backup file nahi hai. Isi software ka '📦 Backup' wala .json file chunein.")
            return
        n = len([x for x in bk["rows"] if not str(x.get("lr_no", "")).startswith("__")])
        nb = 0
        for x in bk["rows"]:
            try:
                nb += 1 if json.loads(x.get("data") or "{}").get("bill") else 0
            except Exception:
                pass
        st.info(f"File: {str(bk.get('made', ''))[:16].replace('T', ' ')} ka backup – **{n} LR**, **{nb} Bill**.")
        ok = st.checkbox("Haan, main is backup ka data software mein wapas daalna chahta hoon", key="bk_ok")
        if st.button("♻️ Restore karein", type="primary", disabled=not ok, key="bk_restore"):
            try:
                with st.spinner("Data wapas daala ja raha hai..."):
                    cnt = backup_restore(bk)
                st.success(f"✅ {cnt} LR wapas aa gaye. 'Saved LR' / 'Saved Bills' mein dekh lein.")
            except Exception as e:
                st.error(f"Restore nahi ho paya: {e}")

# ===================== TURANT DELETE + "WAPAS LAAYEIN" + HAR LINE MEIN EDIT / DELETE =====================
# Ek click = delete (kuch poochha nahi jaata). Usi page par "Wapas laayein" se entry jaisi thi waisi hi laut aati hai.
HAS_BTN = hasattr(st.column_config, "ButtonColumn")   # list ke andar button (naya Streamlit)
CLICK = "👉 Har line ke aakhir mein ✏️ Edit aur 🗑️ Delete hai (mobile par list ko side mein khiskayein)." if HAS_BTN else "👆 Line par click karein, neeche Edit aur Delete aayega."
_FULL = {"width": "stretch"} if tuple(int(x) for x in re.findall(r"\d+", st.__version__)[:2]) >= (1, 52) else {"use_container_width": True}

def _can_del():
    return True

def _row_url(sb):
    return sb[0] + "/rest/v1/" + SB_TABLE

def _row_get(key):
    """Database ki ek poori line jaisi hai waisi (na ho to None)."""
    sb = _sb(); key = str(key)
    if sb:
        import requests
        r = requests.get(_row_url(sb), headers=sb[1], params={"select": "lr_no,data,updated", "lr_no": "eq." + key}, timeout=20)
        _chk(r); j = r.json()
        return j[0] if j else None
    with db() as c:
        if key.startswith("__"):
            r = c.execute("select v from settings where k=?", (key,)).fetchone()
            return {"data": r[0]} if r else None
        c.row_factory = sqlite3.Row
        r = c.execute("select * from lr where lr_no=?", (key,)).fetchone()
        return dict(r) if r else None

def _row_put(key, row):
    sb = _sb(); key = str(key)
    if sb:
        import requests
        h = dict(sb[1]); h["Prefer"] = "resolution=merge-duplicates"
        _chk(requests.post(_row_url(sb), headers=h, params={"on_conflict": "lr_no"}, json={"lr_no": key, "data": row["data"], "updated": row["updated"]}, timeout=20))
        return
    with db() as c:
        if key.startswith("__"):
            c.execute("insert or replace into settings(k, v) values(?,?)", (key, row["data"]))
        else:
            ks = list(row)
            c.execute(f"insert or replace into lr({','.join(ks)}) values({','.join('?' * len(ks))})", [row[k] for k in ks])

def _row_del(key):
    sb = _sb(); key = str(key)
    if sb:
        import requests
        h = dict(sb[1]); h["Prefer"] = "return=representation"
        r = requests.delete(_row_url(sb), headers=h, params={"lr_no": "eq." + key}, timeout=20)
        _chk(r)
        if not r.json():
            raise RuntimeError("Supabase ne entry nahi hatayi")
        return
    with db() as c:
        c.execute("delete from settings where k=?" if key.startswith("__") else "delete from lr where lr_no=?", (key,))

def _row_edit(ops, key, fn):
    """Line ka data badlo; purani line 'Wapas laayein' ke liye yaad rakho."""
    r = _row_get(key)
    if not r or not r.get("data"):
        raise RuntimeError(f"{key} nahi mila")
    ops.append((key, r)); d = json.loads(r["data"]); fn(d)
    n = dict(r, data=json.dumps(d, ensure_ascii=False))
    if not str(key).startswith("__"):
        n["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if _sb() else dt.datetime.now().isoformat(timespec="seconds")
    _row_put(key, n)

def _row_drop(ops, key):
    r = _row_get(key)
    if not r:
        raise RuntimeError("ye entry ab list mein nahi hai")
    ops.append((key, r)); _row_del(key)

def _undo_ops(ops):
    for o in reversed(ops):
        if callable(o):
            o()
        else:
            _row_put(*o)

def _fresh():
    """Delete / wapas ke baad har list taaza ho."""
    st.cache_data.clear()
    pass

def _all_lr():
    return lr_all(True)

def _bill_auto(ds):
    """Bill ke wo khaane jo LR se apne aap bharte hain."""
    return {}

def _bill_unlink(inv, lrs, ops):
    pass

def _bill_del(rows, main, ops):
    """Bill hatao. LR rehte hain."""
    n = _norm_no(main["lr_no"]); inv = str((main.get("bill") or {}).get("inv_no", ""))
    for x in rows:
        if _norm_no((x.get("billed_in") or {}).get("lr")) == n:
            _row_edit(ops, x["lr_no"], lambda d: d.pop("billed_in", None))
    _row_edit(ops, main["lr_no"], lambda d: d.pop("bill", None))
    _bill_unlink(inv, [], ops)
    return inv

def _trim(x):
    return f"{x:.2f}".rstrip("0").rstrip(".") if x else ""

def _bill_drop(rows, main, n, ops):
    """Kai LR wale bill se ek LR nikaalo; bill baaki LR ka bana rehta hai. Bill hi hat gaya to uska number lautata hai."""
    b = json.loads(json.dumps(main["bill"])); by = {_norm_no(x["lr_no"]): x for x in rows}; m = _norm_no(main["lr_no"])
    own = "rows" if b.get("rows") else "lines"
    ls = b["rows"] if own == "rows" else []
    keep = [x for x in ls if _norm_no(x.get("lr_no")) != n]
    left = [by[k] for k in dict.fromkeys(_norm_no(x.get("lr_no")) for x in keep) if k in by and (k == m or not by[k].get("bill"))]
    if not keep or not left:
        return _bill_del(rows, main, ops)
    head = main if m != n else left[0]
    if own == "rows":
        b["rows"] = keep
    else:
        was = _bill_auto([by[_norm_no(x.get("lr_no"))] for x in ls if _norm_no(x.get("lr_no")) in by]); now = _bill_auto(left)
        for k, v in now.items():      # haath se badla hua mat chhedo
            if k in b and str(b.get(k) or "").strip().upper() == str(was.get(k) or "").strip().upper():
                b[k] = v
        b["lines"] = keep; b["lrs"] = [str(x.get("lr_no")) for x in keep]
        for k in ("rate", "runit", "descr", "hamali", "extra", "fr", "oth", "pickup"):
            if k in b:
                b[k] = keep[0].get(k, "")
        if "qty" in b:
            b["qty"] = keep[0].get("qty", "") if len(keep) == 1 else qty_total(keep)
        b["amount"] = _trim(round(sum(num(x.get("amount")) + sum(num(x.get(k)) for k in ()) for x in keep), 2))
    h = _norm_no(head["lr_no"])
    for x in [main] if h == m else left if own == "lines" else [head]:
        def fn(d, me=_norm_no(x["lr_no"]) == h):
            if me:
                d["bill"] = b; d.pop("billed_in", None)
            else:
                d.pop("bill", None); d["billed_in"] = {"inv_no": b.get("inv_no", ""), "lr": head["lr_no"]}
        _row_edit(ops, x["lr_no"], fn)
    return ""

def _lr_unlink(n, ops):
    """LR se judi payment / kharcha / challan ka link hatao. Paisa hisab mein rehta hai."""
    return ""

def _bill_of(rows, n):
    """LR n jis bill mein hai, us bill wali LR (ya None)."""
    d = next((x for x in rows if _norm_no(x["lr_no"]) == n), None) or {}
    if (d.get("bill") or {}).get("inv_no"):
        return d
    k = _norm_no((d.get("billed_in") or {}).get("lr"))
    return next((x for x in rows if x.get("bill") and ((k and _norm_no(x["lr_no"]) == k) or
                 any(_norm_no(y.get("lr_no")) == n for y in x["bill"].get("rows") or [] if isinstance(y, dict)))), None)

def _lr_del(no, ops):
    """Ek LR hatao; bill mein ho to bill se bhi nikal jaata hai (akela LR ho to bill bhi)."""
    n = _norm_no(no); d = next((x for x in lr_all() if _norm_no(x["lr_no"]) == n), None)
    if not d:
        raise RuntimeError("ye LR ab list mein nahi hai")
    rows = _all_lr(); more = ""
    me = _row_get(d["lr_no"])
    if not me:
        raise RuntimeError("ye LR ab list mein nahi hai")
    ops.append((d["lr_no"], me))
    main = _bill_of(rows, n)
    if main:
        inv = str(main["bill"].get("inv_no", ""))
        more = f" Uska Bill {inv} bhi delete ho gaya." if _bill_drop(rows, main, n, ops) else f" Bill {inv} ab baaki LR ka hai."
    more += _lr_unlink(n, ops) or ""
    _row_del(d["lr_no"])
    return more

def _party_del(k, ops):
    p = json.loads(kv_get(PARTY_KEY) or "{}")
    if k not in p:
        raise RuntimeError("ye party ab list mein nahi hai")
    rec = p.pop(k); kv_set(PARTY_KEY, json.dumps(p, ensure_ascii=False))
    def back():
        q = json.loads(kv_get(PARTY_KEY) or "{}"); q.setdefault(k, rec); kv_set(PARTY_KEY, json.dumps(q, ensure_ascii=False))
    ops.append(back)
    return f"Party {rec.get('name', k)} delete ho gayi."

def _reg_del(v, ops):
    idx, no = v; rows = json.loads(kv_get(REG_KEY) or "[]")
    if not (0 <= idx < len(rows) and _norm_no(rows[idx].get("lr_no")) == _norm_no(no)):
        idx = next((i for i, r in enumerate(rows) if _norm_no(r.get("lr_no")) == _norm_no(no)), -1)
    if idx < 0:
        raise RuntimeError("ye entry ab register mein nahi hai")
    rec = rows.pop(idx); reg_manual_save(rows); st.session_state["rg_edit"] = None
    def back():
        rs = json.loads(kv_get(REG_KEY) or "[]"); rs.insert(min(idx, len(rs)), rec); reg_manual_save(rs)
    ops.append(back)
    return f"LR {rec.get('lr_no')} register se delete ho gayi."

def _undo_cb():
    ss = st.session_state; u = ss.pop("undo", None)
    if not u:
        return
    try:
        if u["lr"] and _row_get(u["lr"]):
            raise RuntimeError(f"LR {u['lr']} number se nayi LR ban chuki hai")
        _undo_ops(u["ops"]); ss["delmsg"] = ("success", "Wapas aa gaya.")
    except Exception as e:
        ss["undo"] = u; ss["delmsg"] = ("error", f"Wapas nahi aaya: {e}.")
    _fresh(); ss["_tbl_gen"] = ss.get("_tbl_gen", 0) + 1

def _delete_cb(kind, no):
    ss = st.session_state; ops = []; lr = ""
    try:
        if not _can_del():
            raise PermissionError("delete sirf Super Admin kar sakta hai")
        if kind == "bill":
            rows = _all_lr(); main = next((x for x in lr_all(True) if _norm_no(x["lr_no"]) == _norm_no(no) and x.get("bill")), None)
            if not main:
                raise RuntimeError("ye bill ab list mein nahi hai")
            msg = f"Bill {_bill_del(rows, main, ops)} delete ho gaya. Uske LR saved hain."
        elif kind == "party":
            msg = _party_del(no, ops)
            if ss.get("pt_pick") == no:
                ss["pt_pick"] = "__new__"; _pt_load_cb()
        elif kind == "reg":
            msg = _reg_del(no, ops)
        else:
            lr = str(no); msg = f"LR {no} delete ho gaya." + _lr_del(no, ops)
            if _norm_no(ss.get("edit_lr")) == _norm_no(no):
                reset_form()          # form mein khula tha - galti se dobara save na ho
    except Exception as e:
        try:   # beech mein ruka to jo badla tha use wapas karo
            _undo_ops(ops)
        except Exception:
            pass
        _fresh(); ss["delmsg"] = ("error", f"Delete nahi hua: {e}."); return
    _fresh()
    ss["undo"] = {"ops": ops, "msg": msg, "page": ss.get("page"), "lr": lr}
    ss["bill_lr"] = ss["b_for"] = None
    for k in ("b_pick", "lr_pick", "sb_pick", "b_open_no"):
        ss.pop(k, None)
    ss["lr_jump"] = ss["sb_jump"] = ""
    ss["_tbl_gen"] = ss.get("_tbl_gen", 0) + 1   # list ka purana selection hatao

def _del_msg():
    ss = st.session_state
    if "delmsg" in ss:
        k_, t_ = ss.pop("delmsg"); getattr(st, k_)(t_)
    u = ss.get("undo")
    if u and u["page"] != ss.get("page"):
        ss.pop("undo"); u = None
    if u:
        c1, c2 = st.columns([3, 1])
        c1.success("🗑️ " + u["msg"]); c2.button("↩️ Wapas laayein", key="undo_btn", on_click=_undo_cb, **_FULL)

def delete_ui(kind, no, label, note="", k=""):
    """Ek click = turant delete."""
    if _can_del():
        st.button(f"🗑️ {label} Delete karein", key=f"del_{kind}_{no}{k}", help=note or None, on_click=_delete_cb, args=(kind, no), **_FULL)

def _tbl_sig(df):
    """List badalte hi purana click hat jaaye - warna wahi line number doosri entry par lag jaata."""
    return f"{hashlib.md5(df.to_csv(index=False).encode('utf-8')).hexdigest()[:12]}_{st.session_state.get('_tbl_gen', 0)}"

def _click_wins(sel, jump, last):
    """List mein nayi line par click hua to upar likha purana number hata do."""
    ss = st.session_state
    if sel and sel != ss.get(last):
        ss[jump] = ""
    ss[last] = list(sel or [])

def _row_cb(ck, acts, which):
    c = st.session_state.get(ck)
    x = acts[c["row"]].get(which) if c and c["row"] < len(acts) else None
    if x and which == "d":
        _delete_cb(*x)
    elif x:
        x[0](*x[1])

def act_cols(df, acts, key):
    """Har line ke aakhir mein Edit aur Delete button. acts[i] = {"e": (function, args), "d": (kind, no)}, na ho to None."""
    sig = f"{key}_{_tbl_sig(df)}"
    if not HAS_BTN:
        return df, {}, sig
    df = df.copy(); cc = {}
    for w, h, lab in (("e", "Edit", "✏️ Edit"), ("d", "Delete", "🗑️ Delete")):
        if w == "d" and not _can_del() or not any(x and x.get(w) for x in acts):
            continue
        df[h] = [lab if x and x.get(w) else None for x in acts]
        cc[h] = st.column_config.ButtonColumn(h, width=92, type="secondary", key=f"{w}_{sig}", on_click=_row_cb, args=(f"{w}_{sig}", [x or {} for x in acts], w))
    return df, cc, sig

def pick_table(df, acts, key):
    acts = list(acts); d, cc, sig = act_cols(df, acts, key)
    if HAS_BTN:
        st.dataframe(d, hide_index=True, column_config=cc, key=sig, **_FULL)
        return
    try:      # purana Streamlit: chuni hui line ke button neeche
        ev = st.dataframe(d, hide_index=True, on_select="rerun", selection_mode="single-row", key=sig, **_FULL)
        s = list(ev.selection.rows) if ev is not None else []
    except TypeError:
        st.dataframe(d, hide_index=True, **_FULL); s = []
    x = acts[s[0]] if s and s[0] < len(acts) else None
    if x:
        c1, c2 = st.columns(2)
        if x.get("e"):
            c1.button("✏️ Edit", key="re_" + key, on_click=x["e"][0], args=x["e"][1], **_FULL)
        if x.get("d") and _can_del():
            c2.button("🗑️ Delete", key="rd_" + key, on_click=_delete_cb, args=x["d"], **_FULL)

def sel_table(df, acts, key):
    """Edit / Delete wali list jisme line par click karke bhi chun sakte hain. Chuni hui rows lautata hai."""
    st.caption(CLICK)
    try:
        d, cc, sig = act_cols(df, list(acts), key)
        ev = st.dataframe(d, hide_index=True, on_select="rerun", selection_mode="single-row", key=sig, column_config=cc, **_FULL)
        return list(ev.selection.rows) if ev is not None else []
    except TypeError:   # bahut purana Streamlit
        st.dataframe(df, hide_index=True, **_FULL)
        return []

def A_lr(r):
    return {"e": (edit_lr_cb, (r,)), "d": ("lr", str(r["lr_no"]))} if r else None

def A_bill(r):
    return {"e": (open_bill_cb, (r["lr_no"],)), "d": ("bill", str(r["lr_no"]))}

def _pt_edit_cb(k):
    ss = st.session_state; ss["pt_pick"] = k; _pt_load_cb()
    ss["delmsg"] = ("info", f"✏️ {ss.get('pt_name') or 'Party'}: neeche form mein khul gayi hai. Badalkar Save karein.")

def A_party(k):
    return {"e": (_pt_edit_cb, (k,)), "d": ("party", k)}

def _reg_edit_cb(r):
    ss = st.session_state; ss["rg_edit"] = r["idx"]
    try:
        ss["rg_date"] = dt.date.fromisoformat(r["date"])
    except ValueError:
        pass
    for k, f in (("rg_lr", "lr_no"), ("rg_cnor", "consignor"), ("rg_cnee", "consignee"), ("rg_frm", "frm"), ("rg_place_to", "to"), ("rg_truck", "truck")):
        ss[k] = str(r.get(f, "") or "")
    ss["delmsg"] = ("info", f"✏️ LR {r.get('lr_no')}: form mein khul gayi hai. Badalkar 'Badlav save karein' dabayein.")

def _reg_put(rows, new):
    """Edit chal raha ho to wahi entry badlo, warna nayi jodo."""
    ed = st.session_state.get("rg_edit")
    if ed is not None and 0 <= ed < len(rows):
        rows[ed] = {**rows[ed], **{k: v for k, v in new.items() if k not in ("branch", "br")}}
    else:
        rows.append(new)

def A_regs(rows):
    by = {_norm_no(x["lr_no"]): x for x in lr_all()}
    return [{"e": (_reg_edit_cb, (dict(r),)), "d": ("reg", (r["idx"], str(r["lr_no"])))} if r.get("src") == "Form" else A_lr(by.get(_norm_no(r["lr_no"]))) for r in rows]

# ===================== REPORTS: PDF + EXCEL =====================
# Har report wahi data dikhati hai jo software mein pehle se hai. table = {"title", "heads": [(naam, chaudai, kism)], "rows", "total"}
# kism: t = likha hua, d = date, c = beech mein, n = ginti, r = rakam. total = True ho to n / r ka jod neeche.
_XL = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

def _rk_txt(v, k):
    if v is None or v == "":
        return ""
    if isinstance(v, dt.date):
        return v.strftime("%d-%m-%Y")
    if k == "r" and isinstance(v, (int, float)):
        return inr(v)
    if k == "n" and isinstance(v, (int, float)):
        return f"{v:,.3f}".rstrip("0").rstrip(".") if v % 1 else f"{int(v)}"
    return re.sub(r"\s*\n\s*", ", ", str(v)).replace("→", "-").replace("₹", "Rs ").replace("–", "-").replace("\u200b", "").strip()

def _rk_total(t):
    out = []
    for i, (_h, _w, k) in enumerate(t["heads"]):
        vs = [r[i] for r in t["rows"] if isinstance(r[i], (int, float))]
        out.append(round(sum(vs), 2) if k in "nr" and vs and _h not in t.get("nosum", ()) else "")
    if out and out[0] == "":
        out[0] = "TOTAL"
    return out

def _rk_head():
    g = lambda k: str(cfg(k) or "").strip()
    return g("COMPANY_NAME"), re.sub(r"\s*\n\s*", ", ", g("COMPANY_ADDRESS")), " | ".join(x for x in (f"GSTIN: {g('GSTIN')}" if g("GSTIN") else "", f"Mob: {g('MOBILES')}" if g("MOBILES") else "") if x)

def _rk_uni(items):
    """Hindi / Gujarati likhawat: har alag shabd-samuh ek chhote page par, font ek hi baar. items = [(html, chaudai, unchai)]"""
    try:
        import pymupdf as mu
    except ImportError:
        import fitz as mu
    buf = io.BytesIO(); wr = mu.DocumentWriter(buf)
    for h, w, ht in items:
        rc = mu.Rect(0, 0, w, ht + 2); dev = wr.begin_page(rc); t = mu.Story(h, user_css="body{margin:0;padding:0}", em=8); t.place(mu.Rect(0, 2, w, ht + 2)); t.draw(dev); wr.end_page()
    wr.close(); d = mu.open("pdf", buf.getvalue())
    return mu, d

@st.cache_data(ttl=900, max_entries=30, show_spinner=False)
def _rk_pdf(head, title, sub, tables, metrics):
    from html import escape
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen import canvas
    wide = max(sum(h[1] for h in t["heads"]) for t in tables) > 560
    W, H = (842, 595) if wide else (595, 842)
    M, SZ, LH = 24, 7.8, 10.2
    buf = io.BytesIO(); C = canvas.Canvas(buf, pagesize=(W, H)); C.setTitle(title); S_ = {"y": 0.0, "n": 0}; late, wm, lm = [], {}, {}
    DARK, SOFT, ZEB, LINE = (.17, .24, .36), (.88, .91, .95), (.97, .975, .985), (.72, .75, .8)
    def lat(s):
        if s not in lm:
            lm[s] = all(ord(ch) < 256 for ch in s)
        return lm[s]
    def tw(s, sz, b):
        k = (s, sz, b)
        if k not in wm:
            wm[k] = stringWidth(s, "Helvetica-Bold" if b else "Helvetica", sz) if lat(s) else len(s) * sz * .56
        return wm[k]
    def wrap(s, w, sz, b):
        if not s or tw(s, sz, b) <= w:
            return [s]
        out, cur = [], ""
        for word in s.split(" "):
            if tw((cur + " " + word).strip(), sz, b) <= w:
                cur = (cur + " " + word).strip(); continue
            if cur:
                out.append(cur)
            while tw(word, sz, b) > w and len(word) > 1:      # lamba shabd tod do
                k = len(word) - 1
                while k > 1 and tw(word[:k], sz, b) > w:
                    k -= 1
                out.append(word[:k]); word = word[k:]
            cur = word
        return out + ([cur] if cur else [])
    def put(x, y, w, lines, sz, b=False, al="l", col=(0, 0, 0)):
        """y = pehli line ka upar"""
        if all(map(lat, lines)):
            C.setFillColorRGB(*col); C.setFont("Helvetica-Bold" if b else "Helvetica", sz)
            for i, s in enumerate(lines):
                k = tw(s, sz, b); C.drawString(x if al == "l" else x + (w - k) / 2 if al == "c" else x + w - k, H - (y + sz + i * sz * 1.3), s)
        else:
            late.append((S_["n"] - 1, x, y - 1, (f'<p style="margin:0;font-family:sans-serif;font-size:{sz}px;line-height:1.15;{"font-weight:bold;" if b else ""}text-align:{dict(l="left", c="center", r="right")[al]};color:rgb({",".join(str(int(v * 255)) for v in col)})">{escape(" ".join(lines))}</p>', round(w, 1), round(len(lines) * sz * 1.35 + 6, 1))))
    def box(x, y, w, h, fill=None, line=LINE):
        C.setStrokeColorRGB(*line); C.setLineWidth(.5)
        if fill:
            C.setFillColorRGB(*fill)
        C.rect(x, H - y - h, w, h, stroke=1, fill=1 if fill else 0)
    def close():
        if S_["n"]:
            put(M, H - 20, W - 2 * M, [f"Page {S_['n']}"], 7, al="r", col=(.4, .4, .4)); put(M, H - 20, W - 2 * M, [title], 7, col=(.4, .4, .4)); C.showPage()
    def page():
        close(); S_["n"] += 1; S_["y"] = 22
    page()
    put(M, S_["y"], W - 2 * M, [head[0].upper()], 17, True, "c", DARK); S_["y"] += 24
    for s in head[1:]:
        if s:
            ls = wrap(s, W - 2 * M, 8, False); put(M, S_["y"], W - 2 * M, ls, 8, al="c"); S_["y"] += 11 * len(ls)
    S_["y"] += 5; box(M, S_["y"], W - 2 * M, 21, DARK, DARK)
    put(M + 7, S_["y"] + 4, (W - 2 * M) * .6, [title.upper()], 11, True, col=(1, 1, 1)); put(M + (W - 2 * M) * .5, S_["y"] + 5, (W - 2 * M) * .5 - 7, wrap(sub, (W - 2 * M) * .5 - 7, 9, True)[:1], 9, True, "r", (1, 1, 1)); S_["y"] += 27
    if metrics:
        w = (W - 2 * M) / len(metrics)
        for i, (a, v) in enumerate(metrics):
            box(M + i * w, S_["y"], w, 31, SOFT); put(M + i * w, S_["y"] + 4, w, [str(a)], 7.5, al="c"); put(M + i * w, S_["y"] + 14, w, [v if isinstance(v, str) else "Rs " + inr(v)], 11, True, "c", (.72, .1, .1) if not isinstance(v, str) and v < 0 else (0, 0, 0))
        S_["y"] += 38
    for t in tables:
        hs = t["heads"]; k = (W - 2 * M) / sum(h[1] for h in hs); ws = [h[1] * k for h in hs]; sz = SZ if k >= .8 else max(5.8, SZ * k / .8); lh = sz * 1.31      # bahut column = chhote akshar
        need = [tw("00-00-0000", sz, False) + 6.5 if h[2] == "d" else 0 for h in hs]; short = sum(max(0, n - w) for n, w in zip(need, ws)); free = sum(w for n, w, h in zip(need, ws, hs) if h[2] == "t") or 1      # date ek hi line mein
        ws = [max(n, w) if n else w - short * w / free if h[2] == "t" else w for n, w, h in zip(need, ws, hs)]; al = [dict(r="r", n="r", d="c", c="c").get(h[2], "l") for h in hs]
        def header():
            ls = [wrap(h[0], w - 5, sz, True) for h, w in zip(hs, ws)]; hh = max(map(len, ls)) * lh + 6; x = M
            for l_, w in zip(ls, ws):
                box(x, S_["y"], w, hh, DARK); put(x + 2.5, S_["y"] + 2.5, w - 5, l_, sz, True, "c", (1, 1, 1)); x += w
            S_["y"] += hh
        if S_["y"] > H - 95:
            page()
        if t.get("title"):
            put(M, S_["y"], W - 2 * M, [t["title"]], 10, True, col=DARK); S_["y"] += 16
        header()
        body = [(r, False) for r in t["rows"]] + ([(_rk_total(t), True)] if t.get("total") and t["rows"] else [])
        if not t["rows"]:
            put(M, S_["y"] + 5, W - 2 * M, ["Is samay mein koi entry nahi."], 8.5); S_["y"] += 20
        for n, (r, tot) in enumerate(body):
            ls = [wrap(_rk_txt(v, h[2]), w - 5, sz, tot) for v, h, w in zip(r, hs, ws)]; hh = max(max(map(len, ls)), 1) * lh + 4.5
            if S_["y"] + hh > H - 30:
                page(); header()
            x = M
            for i, (l_, w) in enumerate(zip(ls, ws)):
                box(x, S_["y"], w, hh, SOFT if tot else ZEB if n % 2 else None)
                put(x + 2.5, S_["y"] + 1.5, w - 5, l_, sz, tot, al[i], (.72, .1, .1) if hs[i][2] == "r" and isinstance(r[i], (int, float)) and r[i] < 0 else (0, 0, 0)); x += w
            S_["y"] += hh
        S_["y"] += 13
    close(); C.save()
    if not late:
        return buf.getvalue()
    uq = list(dict.fromkeys(x[3] for x in late)); mu, src = _rk_uni(uq); ix = {u: i for i, u in enumerate(uq)}; doc = mu.open("pdf", buf.getvalue())
    for pn, x, y, it in late:
        if ix[it] < src.page_count:
            doc[pn].show_pdf_page(mu.Rect(x, y, x + it[1], y + it[2] + 2), src, ix[it])
    try:
        doc.subset_fonts()
    except Exception:
        pass
    return doc.tobytes(garbage=3, deflate=True)

@st.cache_data(ttl=900, max_entries=30, show_spinner=False)
def _rk_xlsx(head, title, sub, tables, metrics):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter as GL
    s_ = Side(style="thin", color="B5BBC6"); bx = Border(left=s_, right=s_, top=s_, bottom=s_); F = lambda **k: Font(name="Arial", **k)
    wb = Workbook(); wb.remove(wb.active); used = set()
    def text(c, v):
        c.value = v
        if isinstance(v, str):
            c.data_type = "s"      # naam formula na ban jaaye
    for t in tables:
        nm = re.sub(r"[\[\]:*?/\\']", " ", t.get("sheet") or t.get("title") or title)[:28].strip() or "Report"; b, i = nm, 2
        while nm.lower() in used:
            nm = f"{b[:25]} {i}"; i += 1
        used.add(nm.lower()); ws = wb.create_sheet(nm); hs = t["heads"]; nc = max(len(hs), 2)
        top = [(head[0].upper(), 15, True), (head[1], 9, False), (head[2], 9, False), (f"{title.upper()}   ({sub})" if sub else title.upper(), 11.5, True)] + ([(t["title"], 10.5, True)] if t.get("title") and t["title"].upper() != title.upper() else [])
        for r, (v, sz, bold) in enumerate(top, 1):
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=nc); c = ws.cell(r, 1); text(c, v); c.font = F(size=sz, bold=bold); c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.row_dimensions[r].height = 24 if r == 1 else 17
        r0 = len(top) + 1
        for i, (h, w, _k) in enumerate(hs, 1):
            c = ws.cell(r0, i); text(c, h); c.font = F(size=10, bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="2B3D5C"); c.border = bx; c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.column_dimensions[GL(i)].width = max(9, w / 5.2)
        ws.row_dimensions[r0].height = 30
        n = r0
        for row in t["rows"]:
            n += 1
            for i, v in enumerate(row, 1):
                k = hs[i - 1][2]; c = ws.cell(n, i); text(c, None if v == "" else v); c.border = bx; c.font = F(size=10)
                c.alignment = Alignment(vertical="center", wrap_text=k == "t", horizontal="center" if k in "cd" else "right" if k in "nr" else None)
                c.number_format = {"r": "#,##0.00", "n": "#,##0.###", "d": "dd-mm-yyyy"}.get(k, "@")
                if k == "n" and isinstance(v, (int, float)) and not v % 1:
                    c.number_format = "#,##0"
        if t.get("total") and t["rows"]:
            for i, v in enumerate(_rk_total(t), 1):
                c = ws.cell(n + 1, i); c.border = bx; c.font = F(size=10, bold=True); c.fill = PatternFill("solid", fgColor="E1E7F0")
                if isinstance(v, (int, float)):
                    c.value = f"=SUM({GL(i)}{r0 + 1}:{GL(i)}{n})"; c.number_format = "#,##0.00" if hs[i - 1][2] == "r" else "#,##0.###" if v % 1 else "#,##0"
                elif v:
                    text(c, v)
        ws.freeze_panes = f"A{r0 + 1}"; ws.page_setup.paperSize = 9; ws.page_setup.orientation = "landscape" if len(hs) > 7 else "portrait"
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0; ws.sheet_properties.pageSetUpPr.fitToPage = True; ws.print_title_rows = f"{r0}:{r0}"
        if t["rows"]:
            ws.auto_filter.ref = f"A{r0}:{GL(len(hs))}{n}"
    buf = io.BytesIO(); wb.save(buf)
    return buf.getvalue()

def rk_buttons(title, sub, tables, metrics=(), key="rk", xl=True):
    """PDF + Excel download button."""
    fn = re.sub(r"[\s\\/:*?\"<>|&%#.,()=]+", "_", f"{title}_{sub}").strip("_")[:90]; cs = st.columns(2) if xl else [st]
    a = (_rk_head(), title, sub, tables, tuple(metrics))
    try:
        cs[0].download_button("📄 PDF download karein", _rk_pdf(*a), file_name=fn + ".pdf", mime="application/pdf", type="primary", key=key + "_pdf", **_FULL)
    except Exception as e:
        cs[0].error(f"PDF nahi bani: {e}")
    if xl:
        cs[1].download_button("📥 Excel download karein", _rk_xlsx(*a), file_name=fn + ".xlsx", mime=_XL, key=key + "_xl", **_FULL)

def rk_show(title, sub, tables, metrics=(), key="rk"):
    """Report screen par + PDF / Excel button."""
    if metrics:
        for c, (n, v) in zip(st.columns(len(metrics)), metrics):
            c.metric(n, v if isinstance(v, str) else f"₹ {inr(v)}")
    rk_buttons(title, sub, tables, metrics, key)
    for i, t in enumerate(tables):
        if t.get("title"):
            st.markdown(f"**{t['title']}**")
        if not t["rows"]:
            st.info("Is samay mein koi entry nahi."); continue
        rows = t["rows"] + ([_rk_total(t)] if t.get("total") else [])
        st.dataframe(pd.DataFrame([[_rk_txt(v, h[2]) for v, h in zip(r, t["heads"])] for r in rows], columns=[h[0] for h in t["heads"]]), hide_index=True, key=f"{key}_{i}", **_FULL)

def rk_df_table(df, title="", total=True):
    """DataFrame se report table: number wale khaane = rakam."""
    hs = []
    for c in df.columns:
        num_ = pd.api.types.is_numeric_dtype(df[c]); ln = max([len(str(c))] + [min(len(_rk_txt(v, "r" if num_ else "t")), 34) for v in df[c]])
        hs.append((str(c), max(38, ln * 4.6), ("n" if pd.api.types.is_integer_dtype(df[c]) else "r") if num_ else "t"))
    return {"title": title, "nosum": ("Din",), "heads": hs, "rows": [[None if v is None or v != v else v.item() if hasattr(v, "item") else v for v in r] for r in df.itertuples(index=False)], "total": total and any(h[2] in "nr" for h in hs)}

def _rk_ft(r):
    return re.sub(r"[^a-z]", "", str(r.get("ftype") or "").lower())

def _rk_tot(r):
    return round(float(num(r.get("freight"))), 2)

def _rk_got(r):
    """LR par mila paisa: advance; Paid LR = poora."""
    a = num(r.get("advance"))
    return max(a, _rk_tot(r)) if _rk_ft(r) in ("paid", "prepaid") else a

def _rk_goods(r):
    d = str(r.get("descr") or "").strip()
    return d or ", ".join(dict.fromkeys(str(i.get("descr") or "").strip() for i in r.get("items") or [] if str(i.get("descr") or "").strip()))

def _rk_pk(r):
    return sum(num(i.get("packages")) for i in r.get("items") or []) if r.get("items") else num(r.get("packages"))

def _rk_no(r):
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", str(r.get("lr_no") or ""))]

def _rk_period(key, first="Is mahina", every=False):
    """(kab se, kab tak) - na bane to None"""
    today = dt.date.today(); fy0 = today.year - (today.month < 4)
    o = ["Is mahina", "Mahina chunein", "Financial year", "Apni dates"] + (["Shuru se aaj tak"] if every else [])
    m = st.radio("Kis samay ki report?", o, index=o.index(first), horizontal=True, key=key + "m")
    if m == "Is mahina":
        return today.replace(day=1), today
    if m == "Mahina chunein":
        ms = [dt.date(today.year + (today.month - 1 - k) // 12, (today.month - 1 - k) % 12 + 1, 1) for k in range(36)]
        a = st.selectbox("Mahina", ms, format_func=lambda x: x.strftime("%B %Y"), key=key + "mm")
        return a, dt.date(a.year + a.month // 12, a.month % 12 + 1, 1) - dt.timedelta(days=1)
    if m == "Financial year":
        y = st.selectbox("Financial year", [fy0 - k for k in range(5)], format_func=lambda y: f"{y}-{str(y + 1)[2:]}", key=key + "fy")
        return dt.date(y, 4, 1), dt.date(y + 1, 3, 31)
    if m == "Apni dates":
        c1, c2 = st.columns(2)
        a = c1.date_input("Kab se", value=today.replace(day=1), format="DD-MM-YYYY", key=key + "a"); z = c2.date_input("Kab tak", value=today, format="DD-MM-YYYY", key=key + "z")
        if z < a:
            st.error("'Kab tak' ki date 'Kab se' ke baad honi chahiye."); return None
        return a, z
    return dt.date(2000, 1, 1), dt.date(2100, 1, 1)

def _rk_sub(p):
    return "Shuru se aaj tak" if p[0].year == 2000 else f"{p[0]:%d-%m-%Y} se {p[1]:%d-%m-%Y}"

def _rk_iso(x):
    try:
        return dt.date.fromisoformat(str(x)[:10])
    except ValueError:
        return None

# ---------- LR list ----------
def _rk_nb(t):
    """LR ka baaki = total - advance"""
    if not False:
        return t
    ix = [i for i, h in enumerate(t["heads"]) if h[0] != "Baaki Rs"]
    return {**t, "heads": [("LR par mila Rs" if h[0] == "Mila Rs" else h[0], *h[1:]) for h in t["heads"] if h[0] != "Baaki Rs"], "rows": [[r[i] for i in ix] for r in t["rows"]]}

def rk_lr_table(rows, title="LR list"):
    return _rk_nb({"title": title, "total": True, "heads": [("Date", 54, "d"), ("LR No", 48, "t"), ("Consignor", 116, "t"), ("Consignee", 118, "t"), ("From", 62, "t"), ("To", 62, "t"), ("Truck", 66, "t"), ("Maal", 84, "t"), ("Pkgs", 34, "n"), ("Weight", 46, "t"),
            ("Bhada type", 42, "c"), ("Total Rs", 62, "r"), ("Mila Rs", 58, "r"), ("Baaki Rs", 62, "r")],
            "rows": [[_lr_date(r) or "", str(r["lr_no"]), r.get("consignor", ""), r.get("consignee", ""), r.get("frm", ""), r.get("to", ""), str(r.get("truck") or "").upper(), _rk_goods(r), _rk_pk(r), wtxt(r), str(r.get("ftype") or ""),
                      _rk_tot(r), _rk_got(r), round(_rk_tot(r) - _rk_got(r), 2)] for r in sorted(rows, key=lambda r: (_lr_date(r) or dt.date.max, _rk_no(r)))]})

def rk_lr_day(rows):
    by, bm = {}, {}
    for r in rows:
        d = _lr_date(r)
        if d:
            for g, k in ((by, d), (bm, d.replace(day=1))):
                x = g.setdefault(k, [0, 0.0, 0.0]); x[0] += 1; x[1] += _rk_tot(r); x[2] += _rk_got(r)
    H = lambda n, k: [(n, 90, k), ("LR", 50, "n"), ("Total Rs", 100, "r"), ("Mila Rs", 100, "r"), ("Baaki Rs", 100, "r")]
    f = lambda v: [v[0], round(v[1], 2), round(v[2], 2), round(v[1] - v[2], 2)]
    return [_rk_nb(t) for t in [{"title": "Month-wise", "total": True, "heads": H("Mahina", "t"), "rows": [[k.strftime("%B %Y")] + f(v) for k, v in sorted(bm.items())]},
            {"title": "Day-wise", "total": True, "heads": H("Date", "d"), "rows": [[k] + f(v) for k, v in sorted(by.items())]}]]

def rk_lr_pdf(rows, a, z, key="rklr"):
    """Purani LR report ke saath PDF button."""
    rk_buttons("LR Report", _rk_sub((a, z)), rk_lr_day(rows) + [rk_lr_table(rows)], (), key, xl=False)

def rk_reg_pdf(rows, period, key="rkreg"):
    rk_buttons("LR Register", period, [{"title": "", "heads": [("SN", 26, "n"), ("Date", 54, "d"), ("LR No", 56, "t"), ("Consignor", 150, "t"), ("Consignee", 150, "t"), ("From", 76, "t"), ("To", 76, "t"), ("Truck No", 74, "t")],
                "rows": [[i + 1, _rk_iso(r.get("date")) or str(r.get("date") or ""), str(r.get("lr_no", "")), r.get("consignor", ""), r.get("consignee", ""), r.get("frm", ""), r.get("to", ""), str(r.get("truck") or "").upper()] for i, r in enumerate(rows)]}], (), key, xl=False)

# ---------- Invoice report ----------
def _rk_calc(b):
    """(rakam GST ke bina, GST, GST kaun bharega, bill total)"""
    rate, _i, taxable, tax, grand = tax_calc(b); m = tax_mode(b.get("tax")); return round(taxable, 2), round(tax, 2) if m.startswith("FCM") else 0.0, "" if m == "NONE" or not rate else f"RCM {rate:g}%" if m.startswith("RCM") else f"{rate:g}%", round(grand, 2)

def _rk_blrs(r, b):
    return [str(x) for x in (b.get("lrs") or [y.get("lr_no") for y in b.get("rows") or b.get("lines") or [] if isinstance(y, dict)]) if str(x or "").strip()] or [str(r["lr_no"])]

def rk_invoice():
    st.subheader("🧾 Invoice Report")
    p = _rk_period("rki_")
    if not p:
        return
    rows = [(r, r["bill"], _rk_iso(r["bill"].get("inv_date")) or _lr_date(r)) for r in lr_all(True) if (r.get("bill") or {}).get("inv_no")]
    rows = sorted([x for x in rows if x[2] and p[0] <= x[2] <= p[1]], key=lambda x: (x[2], _rk_no({"lr_no": x[1]["inv_no"]})))
    ps = {}
    for _r, b, _d in rows:
        ps.setdefault(_pkey(b.get("buyer")), str(b.get("buyer") or "").strip())
    who = st.selectbox("Party", [""] + sorted(ps, key=lambda k: ps[k].lower()), key="rki_p", format_func=lambda k: ps.get(k, "Sabhi party"))
    if who:
        rows = [x for x in rows if _pkey(x[1].get("buyer")) == who]
    T, by, bm = [], {}, {}
    for r, b, d in rows:
        amt, gst, how, tot = _rk_calc(b); T.append([str(b["inv_no"]), d, str(b.get("buyer") or ""), str(b.get("buyer_gstin") or ""), ", ".join(_rk_blrs(r, b)), amt, gst, how, tot])
        for g, k in ((by, _pkey(b.get("buyer"))), (bm, d.replace(day=1))):
            x = g.setdefault(k, [0, 0.0, 0.0, 0.0]); x[0] += 1; x[1] += amt; x[2] += gst; x[3] += tot
    f = lambda v: [v[0]] + [round(y, 2) for y in v[1:]]
    H = [("Bill", 45, "n"), ("Rakam Rs", 90, "r"), ("GST Rs", 80, "r"), ("Bill Total Rs", 95, "r")]
    ts = [{"title": "Invoice list", "total": True, "heads": [("Invoice No", 66, "t"), ("Date", 54, "d"), ("Party (Bill to)", 150, "t"), ("GSTIN", 92, "t"), ("LR No", 96, "t"), ("Rakam Rs", 74, "r"), ("GST Rs", 62, "r"), ("GST", 58, "c"), ("Bill Total Rs", 78, "r")], "rows": T},
          {"title": "Party-wise", "total": True, "heads": [("Party", 220, "t")] + H, "rows": [[ps[k]] + f(v) for k, v in sorted(by.items(), key=lambda x: -x[1][3])]},
          {"title": "Month-wise", "total": True, "heads": [("Mahina", 220, "t")] + H, "rows": [[k.strftime("%B %Y")] + f(v) for k, v in sorted(bm.items())]}]
    rk_show("Invoice Report" + (f" - {ps[who]}" if who else ""), _rk_sub(p), ts if T else ts[:1], (("Kul bill", str(len(T))), ("Rakam (bina GST)", round(sum(x[5] for x in T), 2)), ("GST", round(sum(x[6] for x in T), 2)), ("Bill Total", round(sum(x[8] for x in T), 2))), "rki")
    if any(str(x[7]).startswith("RCM") for x in T):
        st.caption("RCM wala GST party khud bharti hai, isliye wo Bill Total mein nahi juda.")

# ---------- Consignor / Consignee ledger aur party-wise baaki ----------
def _rk_payer(r):
    return str(r.get("consignee" if _rk_ft(r) == "topay" else "consignor") or r.get("consignor") or r.get("consignee") or "").strip()

def _rk_book():
    """Har entry: party, date, LR/Bill, vivran, rakam (Dr), mila (Cr). Bill bana ho to bill wali party aur bill ki rakam, warna To Pay = consignee, baaki = consignor."""
    rows = lr_all(True); ent, billed = [], {}
    for r in rows:
        b = r.get("bill") or {}
        if not b.get("inv_no"):
            continue
        amt, _g, _h, tot = _rk_calc(b); ls = [x for x in b.get("lines") or b.get("rows") or [] if isinstance(x, dict)]
        w = {_norm_no(x.get("lr_no")): num(x.get("amount")) for x in ls}; nos = _rk_blrs(r, b)
        for n in nos:
            k = _norm_no(n); billed[k] = {"party": str(b.get("buyer") or "").strip(), "inv": str(b["inv_no"]), "amt": round(tot * w[k] / sum(w.values()), 2) if sum(w.values()) and k in w else round(tot / len(nos), 2)}
        ent.append({"party": str(b.get("buyer") or "").strip(), "date": _rk_iso(b.get("inv_date")) or _lr_date(r) or dt.date.today(), "o": 0, "no": f"Bill {b['inv_no']}", "txt": "LR " + ", ".join(nos), "dr": tot, "cr": 0.0})
        if num(b.get("amt_recd")):
            ent.append({"party": str(b.get("buyer") or "").strip(), "date": _rk_iso(b.get("inv_date")) or _lr_date(r) or dt.date.today(), "o": 2, "no": f"Bill {b['inv_no']}", "txt": "Bill par mila", "dr": 0.0, "cr": num(b["amt_recd"])})
    for r in rows:
        k = _norm_no(r["lr_no"]); b = billed.get(k); d = _lr_date(r) or dt.date.today(); due = b["amt"] if b else _rk_tot(r); who = b["party"] if b else _rk_payer(r)
        way = f"{r.get('frm', '')} - {r.get('to', '')}".strip(" -"); txt = " | ".join(x for x in (way, str(r.get("truck") or "").upper(), _rk_goods(r)) if x)
        if not b and due:
            ent.append({"party": who, "date": d, "o": 0, "no": f"LR {r['lr_no']}", "txt": txt, "dr": due, "cr": 0.0})
        got = max(num(r.get("advance")), due) if _rk_ft(r) in ("paid", "prepaid") else num(r.get("advance"))
        if got:
            ent.append({"party": who, "date": d, "o": 1, "no": f"LR {r['lr_no']}", "txt": "Bhada mila (Paid)" if _rk_ft(r) in ("paid", "prepaid") else "LR par advance mila", "dr": 0.0, "cr": got})
    return rows, ent, billed

def _rk_names(rows, role):
    out = {}
    for r in rows:
        for n in ([r.get("consignor")] if role != "Consignee" else []) + ([r.get("consignee")] if role != "Consignor" else []) + ([(r.get("bill") or {}).get("buyer")] if role == "Sabhi party" else []):
            if str(n or "").strip():
                out.setdefault(_pkey(n), str(n).strip())
    return out

def rk_ledger():
    st.subheader("📗 Consignor / Consignee Ledger")
    role = st.radio("Kiska ledger?", ["Consignor", "Consignee", "Sabhi party"], horizontal=True, key="rkl_r")
    rows, ent, billed = _rk_book(); names = _rk_names(rows, role)
    if not names:
        st.info("Abhi koi party kisi saved LR mein nahi hai."); return
    if st.session_state.get("rkl_p") not in names:
        st.session_state["rkl_p"] = None
    pk = st.selectbox("Party chunein", sorted(names, key=lambda k: names[k].lower()), index=None, key="rkl_p", format_func=lambda k: names.get(k, ""), placeholder="Naam type karke dhoondhein")
    p = _rk_period("rkl_", "Financial year", True)
    if not pk or not p:
        return
    mine = [e for e in ent if _pkey(e["party"]) == pk]
    if st.checkbox("Jin LR ka bhada doosri party degi wo bhi dikhayein (rakam nahi judegi)", value=True, key="rkl_e"):
        for r in rows:
            b = billed.get(_norm_no(r["lr_no"])); who = b["party"] if b else _rk_payer(r)
            if _pkey(who) != pk and pk in (_pkey(r.get("consignor")), _pkey(r.get("consignee"))):
                mine.append({"date": _lr_date(r) or dt.date.today(), "o": 0, "no": f"LR {r['lr_no']}", "txt": f"{r.get('frm', '')} - {r.get('to', '')} | Bhada {who} dega", "dr": 0.0, "cr": 0.0})
    mine.sort(key=lambda e: (e["date"], e["o"], e["no"]))
    op = bal = round(sum(e["dr"] - e["cr"] for e in mine if e["date"] < p[0]), 2); T = [["", "", "Opening balance", None, None, op]] if p[0].year > 2000 else []
    for e in mine:
        if p[0] <= e["date"] <= p[1]:
            bal = round(bal + e["dr"] - e["cr"], 2); T.append([e["date"], e["no"], e["txt"], e["dr"] or None, e["cr"] or None, bal])
    dr, cr = (round(sum(x[i] or 0 for x in T), 2) for i in (3, 4))
    rk_show(f"Ledger - {names[pk]}", _rk_sub(p), [{"title": "", "sheet": "Ledger", "total": True, "nosum": ("Baaki Rs",), "heads": [("Date", 54, "d"), ("LR / Bill", 74, "t"), ("Vivran", 210, "t"), ("Rakam Rs (Dr)", 74, "r"), ("Mila Rs (Cr)", 74, "r"), ("Baaki Rs", 74, "r")], "rows": T}],
            (("Opening", op), ("Rakam", dr), ("Mila", cr), ("Lena baaki" if bal >= 0 else "Party ka jama", abs(bal))), "rkl")
    st.caption("Baaki mein minus (-) ka matlab party ka paisa jama hai. Bill bana ho to bill wali party ka naam aur bill ki rakam, warna To Pay LR consignee ka aur baaki LR consignor ka. Mila = LR ka advance aur Paid LR (baad mein aaya payment is software mein likha nahi jaata).")

def rk_due():
    st.subheader("👥 Party-wise baaki")
    _rows, ent, _b = _rk_book(); g = {}
    for e in ent:
        x = g.setdefault(_pkey(e["party"]), [e["party"] or "(naam nahi likha)", 0.0, 0.0]); x[1] += e["dr"]; x[2] += e["cr"]
    only = st.checkbox("Sirf jinse paisa baaki hai", value=True, key="rkd_o")
    T = sorted([[x[0], round(x[1], 2), round(x[2], 2), round(x[1] - x[2], 2)] for x in g.values() if not only or x[1] - x[2] > .5], key=lambda x: -x[3])
    rk_show("Party-wise baaki", f"{dt.date.today():%d-%m-%Y} tak", [{"title": "", "sheet": "Party baaki", "total": True, "heads": [("Party", 240, "t"), ("Kul rakam Rs", 95, "r"), ("Mil chuka Rs", 95, "r"), ("Baaki Rs", 95, "r")], "rows": T}], (("Party", str(len(T))), ("Kul baaki", round(sum(x[3] for x in T), 2))), "rkd")
    st.caption("Bill bana ho to bill wali party ka naam aur bill ki rakam, warna To Pay LR consignee ka aur baaki LR consignor ka. Mila = LR ka advance aur Paid LR (baad mein aaya payment is software mein likha nahi jaata).")

# ---------- Truck-wise ----------
def _rk_trucks(r):
    """{key: naam}"""
    return {re.sub(r"[^A-Z0-9]", "", str(x).upper()): str(x).strip().upper() for x in [r.get("truck")] if re.sub(r"[^A-Z0-9]", "", str(x).upper())}

def rk_truck():
    st.subheader("🚛 Truck-wise Report")
    p = _rk_period("rkt_")
    if not p:
        return
    rows = [r for r in lr_all() if _lr_date(r) and p[0] <= _lr_date(r) <= p[1]]; g, nm = {}, {}
    for r in rows:
        for k, n in (_rk_trucks(r) or {"": "(truck nahi likha)"}).items():
            nm.setdefault(k, n); g.setdefault(k, []).append(r)
    tk = st.selectbox("Truck", ["*"] + sorted(k for k in g if k), key="rkt_t", format_func=lambda k: "Sabhi truck" if k == "*" else nm.get(k, k))
    if tk != "*" and tk in g:
        L = g[tk]; t = rk_lr_table(L, "")
        rk_show(f"Truck Report - {nm[tk]}", _rk_sub(p), [t], (("LR", str(len(L))), ("Total", round(sum(map(_rk_tot, L)), 2)), ("LR par mila", round(sum(map(_rk_got, L)), 2)), ("Baaki", round(sum(_rk_tot(r) - _rk_got(r) for r in L), 2))), "rkt1"); return
    T = [[nm[k], len(v), _rk_pk_sum(v), ", ".join(dict.fromkeys(str(r.get("to") or "").strip() for r in v if r.get("to"))), max(map(_lr_date, v)), round(sum(map(_rk_tot, v)), 2), round(sum(map(_rk_got, v)), 2), round(sum(_rk_tot(r) - _rk_got(r) for r in v), 2)] for k, v in sorted(g.items(), key=lambda x: (x[0] == "", x[0]))]
    rk_show("Truck-wise Report", _rk_sub(p), [_rk_nb({"title": "", "sheet": "Truck-wise", "total": True, "heads": [("Truck", 84, "t"), ("LR", 34, "n"), ("Pkgs", 44, "n"), ("Kahan gaya", 170, "t"), ("Aakhri LR", 56, "d"), ("Total Rs", 74, "r"), ("Mila Rs", 74, "r"), ("Baaki Rs", 74, "r")], "rows": T})],
            (("Truck", str(len([k for k in g if k]))), ("LR", str(len(rows))), ("Total", round(sum(map(_rk_tot, rows)), 2))), "rkt")

def _rk_pk_sum(v):
    return round(sum(map(_rk_pk, v)), 2)

# ---------- Reports page ----------
def rep_center():
    R = {"📄 LR Report (day / month / LR list)": reports_page, "🧾 Invoice Report": rk_invoice, "🚛 Truck-wise Report": rk_truck, "📗 Consignor / Consignee Ledger": rk_ledger, "👥 Party-wise baaki": rk_due}
    if not BILL_ON:
        R.pop("🧾 Invoice Report")
    w = st.selectbox("📑 Kaunsi report chahiye?", list(R), key="rk_which") if len(R) > 1 else list(R)[0]
    R[w]()

MENU = ["Naya LR", "Saved LR", "🧾 Bill", "🗂️ Saved Bills", "📒 LR Register", "📊 Reports", "Company Details", "💾 Backup", "🔐 Password"]
if not BILL_ON:
    MENU = [m for m in MENU if m not in ("🧾 Bill", "🗂️ Saved Bills")]
if st.session_state.get("page") not in MENU:
    st.session_state["page"] = "Naya LR"
if st.session_state.get("_open_bill_next"):
    open_bill_cb(st.session_state.pop("_open_bill_next"))
page = st.radio("Menu", MENU, horizontal=True, key="page", label_visibility="collapsed")
if page not in ("Naya LR", "🧾 Bill", "Company Details", "💾 Backup", "🔐 Password", "🚚 Challan", "Subscription"):   # list wale page chaude, taaki Edit / Delete dikhe
    st.markdown("<style>[data-testid='stMainBlockContainer'], .block-container {max-width: 1500px !important;}</style>", unsafe_allow_html=True)
if page != "📒 LR Register":
    st.session_state["rg_edit"] = None      # adhura badlav agli nayi entry par na lage
_del_msg()   # kisi bhi page par delete ka jawab

if page == "💾 Backup":
    backup_page()

if page == "🔐 Password":
    st.subheader("Password badlein")
    with st.form("pw_change", clear_on_submit=True):
        old = st.text_input("Purana password", type="password")
        n1 = st.text_input("Naya password", type="password")
        n2 = st.text_input("Naya password dobara", type="password")
        if st.form_submit_button("💾 Password badlein", type="primary", use_container_width=True):
            try:
                if not pw_check(old, pw_get()):
                    st.error("Purana password galat hai.")
                elif len(n1) < 4:
                    st.error("Naya password kam se kam 4 akshar ka rakhein.")
                elif n1 != n2:
                    st.error("Naye dono password ek jaise nahi hain.")
                else:
                    pw_set(n1)
                    st.success("Password badal gaya. Agli baar naya password daalein.")
            except Exception as e:
                st.error(f"Password nahi badla: {e}")
    st.caption("Password bhool jaayein to Streamlit Secrets mein MASTER_PASSWORD = \"koi password\" daalkar usse khol sakte hain, phir yahan naya password rakh dein.")
    st.divider()
    if st.button("🚪 Logout", use_container_width=True):
        st.session_state["auth"] = False
        st.rerun()

if page == "🧾 Bill" and BILL_ON:
    bill_page()

if page == "🗂️ Saved Bills" and BILL_ON:
    saved_bills_page()

if page == "📒 LR Register":
    register_page()

if page == "📊 Reports":
    rep_center()


if page == "Naya LR":
    if st.session_state.get("edit_lr"):
        st.info(f"✏️ Edit mode: LR {st.session_state['edit_lr']} - badlav karke PDF download karein, LR apne aap update ho jaayega.")
    st.radio("LR ki bhasha", ["English", "हिन्दी (Devanagari)"], key="f_lang", horizontal=True,
             help="हिन्दी chunne par bola hua naam, jagah, maal Hindi (Devanagari) mein bharega aur PDF mein Hindi chhapega. "
                  "Haath se bhi Hindi type kar sakte hain (mobile par Hindi keyboard / Google Indic keyboard se).")
    _g = st.session_state.get("audio_gen", 0)
    st.audio_input("🎤 Mic dabake bolein, phir rok dein", key=f"mic_{_g}")
    st.file_uploader("📁 Ya voice file upload karein (WhatsApp voice note, mp3, m4a, wav, ogg, opus)",
                     type=["wav", "mp3", "m4a", "aac", "ogg", "opus", "oga", "flac"], key=f"upl_{_g}")
    st.text_area("Ya yahan type karein / bola hua text edit karein", key="spoken", height=80)
    st.button("🤖 Form bharein", type="primary", use_container_width=True, on_click=do_fill)
    if "msg" in st.session_state:
        kind, txt = st.session_state.pop("msg")
        getattr(st, kind)(txt)

    st.subheader("LR Form")
    plist = parties()
    c1, c2 = st.columns(2)
    c1.text_input("S. No. (LR No.)", key="f_lr_no")
    c2.date_input("Date", key="f_date")
    _no = _norm_no(st.session_state["f_lr_no"])
    if _no and _no in lr_numbers() and _norm_no(st.session_state.get("edit_lr")) != _no:
        st.warning(f"⚠️ LR {st.session_state['f_lr_no'].strip()} pehle se ban chuki hai! Naya LR number daalein, "
                   "ya purani LR badalni ho to 'Saved LR' se Edit karein.")
    _book = gst_book()
    _opts = sorted({_party_label(nm, g) for nm, g in party_book().values()}, key=str.upper)
    st.session_state["_pb_full"] = True
    _party_block()
    st.session_state["_pb_full"] = False
    c1, c2 = st.columns(2)
    c1.text_input("From", key="f_frm"); c2.text_input("To", key="f_to")
    c1, c2, c3 = st.columns(3)
    c1.text_input("Lorry No.", key="f_truck"); c2.text_input("Mobile (driver)", key="f_driver_mobile"); c3.text_input("Owner", key="f_owner")
    c1, c2 = st.columns(2)
    c1.text_input("Invoice No. (ek se zyada ho to comma se alag karein)", key="f_invoice"); c2.text_input("E-Way Bill No.", key="f_ewaybill")
    st.markdown("**Items** (Packages · Packing · Description · Weight sirf pehli line mein)")
    _wtext, _wunit = parse_wt(st.session_state["f_weight"])
    for i in range(int(st.session_state["n_items"])):
        a, b, c, w1, w2 = st.columns([1, 1.6, 3, 1.5, 1.1])
        hide = "visible" if i == 0 else "collapsed"
        a.text_input("Packages", key=f"f_ipk_{i}", label_visibility=hide, placeholder="Pkgs")
        b.text_input("Method of Packing", key=f"f_ipack_{i}", label_visibility=hide, placeholder="Packing")
        c.text_input("Description (said to contain)", key=f"f_idesc_{i}", label_visibility=hide, placeholder="Description")
        if i == 0:   # Actual / Charged weight sirf pehle item ke saath; 2nd, 3rd item mein khaali
            w1.text_input("Weight Actual", key="f_weight", placeholder="2 MT / 500 KG / Fixed",
                          help="Unit saath mein likhein: 2 MT, 500 KG ya Fixed. Sirf number likha to KG maana jaayega.")
            w2.text_input("Weight Charged", value=wtxt({"weight": _wtext, "wunit": _wunit}, "cweight"), disabled=True,
                          help="Apne aap bharta hai: MT, KG ya FIXED")
    i1, i2 = st.columns(2)
    i1.button("➕ Item jodein", use_container_width=True, on_click=add_item, disabled=st.session_state["n_items"] >= MAXI)
    i2.button("➖ Aakhri item hatayein", use_container_width=True, on_click=del_item, disabled=st.session_state["n_items"] <= 1)
    c1, c2 = st.columns(2)
    c1.text_input("Value", key="f_value"); c2.text_input("Quantity", key="f_quantity", placeholder="jaise 20 MT / 500 Bags")
    c1, c2, c3 = st.columns(3)
    c1.selectbox("To Pay / Paid", ["TBB", "To Pay", "Paid"], key="f_ftype")
    c2.text_input("Rate", key="f_rate", placeholder="jaise 1200/MT"); c3.text_input("Freight Rs.", key="f_freight")
    c1, c2, c3, c4 = st.columns(4)
    c1.text_input("Hamali", key="f_hamali"); c2.text_input("GSTIN Tax Ch.", key="f_gstch")
    c3.text_input("Risk Ch.", key="f_riskch"); c4.text_input("Less Advance", key="f_advance")
    tot = sum(num(st.session_state["f_" + k]) for k in ("freight", "hamali", "gstch", "riskch"))
    st.write(f"**Charges: Rs {tot:g}  |  TOTAL (advance ke baad): Rs {tot - num(st.session_state['f_advance']):g}**")
    c1, c2 = st.columns(2)
    c1.radio("GSTIN Tax to be paid by (LR par is box mein ✔ lagega)", ["Consignor", "Consignee", "Transporter"], key="f_gst_payer", horizontal=True)
    c2.multiselect("LR ki copies (chaaron default - har copy PDF mein ek page)", COPY_LIST, key="f_copies")

    if has_sign():
        st.checkbox("✍️ Seal + signature lagayein", value=True, key="f_sign")
    else:
        st.caption("Digital signature abhi nahi hai - 'Company Details' mein upload karein to LR aur bill par lagega.")
    d = {k: st.session_state["f_" + k] for k in KEYS}
    d["items"] = get_items(st.session_state)
    d["packages"], d["packing"], d["descr"] = items_summary(d["items"])
    d["sign"] = bool(st.session_state.get("f_sign", True)) and has_sign()
    d["weight"], d["wunit"] = parse_wt(st.session_state["f_weight"])
    d["cweight"] = ""; d["cunit"] = d["wunit"]
    d["ftype"] = st.session_state["f_ftype"]; d["date"] = str(st.session_state["f_date"])
    d["gst_payer"] = st.session_state["f_gst_payer"]; d["copies"] = list(st.session_state["f_copies"]) or list(ALL_COPIES)
    d["consignor_gst"] = str(st.session_state["f_cnor_gst"]).strip().upper() or gst_lookup(d["consignor"], _book)
    d["consignee_gst"] = str(st.session_state["f_cnee_gst"]).strip().upper() or gst_lookup(d["consignee"], _book)
    editing = st.session_state.get("edit_lr")
    pdf = make_pdf(d)
    fname = pdf_name(d)
    wa_to = cfg("WA_TO")
    if wa_ready() and wa_number(wa_to):
        st.checkbox(f"📲 Save karte hi PDF WhatsApp par {wa_number(wa_to)} ko bhejein", value=True, key="f_wa")
    send = wa_ready() and wa_number(wa_to) and st.session_state.get("f_wa", True)
    wa_args = ()
    if send:
        summary = f"{d['lr_no']} | {d['frm']} se {d['to']} | {d['consignor']}"[:200]
        caption = f"LR No: {d['lr_no']}\n{d['frm']} to {d['to']}\nConsignor: {d['consignor']}\nConsignee: {d['consignee']}\nLorry: {d['truck']}\nGoods: {d['packages']} {d['packing']} {d['descr']}"
        wa_args = (pdf, fname, wa_to, caption, summary)
    st.button(("💾 Update + 📄 PDF" if editing else "💾 Save + 📄 PDF") + (" + 📲 WhatsApp" if send else ""), type="primary", use_container_width=True, key='dfr2641', on_click=_defer_cb, args=('dfr2641',))
    _run_defer('dfr2641', save_pdf_cb, (d,) + wa_args)
    saved = _norm_no(d.get("lr_no")) in lr_numbers() and _norm_no(st.session_state.get("edit_lr")) == _norm_no(d.get("lr_no"))
    if saved and st.session_state.pop("auto_dl", None) == _norm_no(d.get("lr_no")):
        auto_download(pdf, fname)
        st.caption("PDF download ho raha hai. Na ho to neeche '📄 PDF dobara' dabayein.")
    if saved:
        b2, b3 = st.columns(2)
        b2.button("📄 PDF dobara download", use_container_width=True, key='dfr2649', on_click=_defer_cb, args=('dfr2649',))
        _run_defer('dfr2649', dl_cb, (d,), dl=(pdf, fname))
        try:
            b3.download_button("🔳 QR (PNG)", qr_png(lr_qr_payload(d)), file_name=f"{d['lr_no']}_QR.png", mime="image/png", use_container_width=True)
        except Exception as e:
            b3.caption(f"QR nahi bana: {e}")
        print_button(pdf, "🖨️ LR Print karein", "plr")
        st.caption("Save ke baad kuch badla ho to upar wala button phir dabayein - LR update hoke nayi PDF aayegi.")
    else:
        st.caption("PDF, Print aur QR ke liye upar '💾 Save + 📄 PDF' dabayein - isse LR pakka save hota hai.")
    if not wa_ready():
        st.caption("WhatsApp par apne aap bhejne ke liye secrets mein WA_TOKEN aur WA_PHONE_ID daalein.")
    if "msg2" in st.session_state:
        kind, txt = st.session_state.pop("msg2")
        getattr(st, kind)(txt)
    if BILL_ON:
        st.button("🧾 Is LR ka Bill banayein", use_container_width=True, key='dfr2665', on_click=_defer_cb, args=('dfr2665',))
        _run_defer('dfr2665', bill_from_form_cb, (d,))
    st.button("➕ Naya LR (form saaf)", use_container_width=True, on_click=reset_form)


def _lr_table(df, acts):
    """List: line par click karke LR chunein; aakhri mein Edit / Delete."""
    st.caption("👇 List mein kisi bhi LR ki line par click karein, neeche uske Edit / Bill / Print button aa jayenge.")
    return sel_table(df, acts, "lr_table")


def _lr_pick_ui(shown, sel):
    """List click ya LR number se ek LR chunein; kuch na chuna ho to None."""
    _click_wins(sel, "lr_jump", "_lr_last")
    j1, _j2 = st.columns([3, 1])
    jn = j1.text_input("Ya LR number likhein", key="lr_jump", placeholder="LR number").strip().upper()
    if jn:
        hit = [i for i, r in enumerate(shown) if str(r.get("lr_no", "")).strip().upper() == jn]
        if hit:
            pick = hit[0]
        else:
            j1.caption("Ye LR number list mein nahi mila.")
            return None
    elif sel and sel[0] < len(shown):
        pick = sel[0]
    else:
        st.info("Upar list mein LR par click karein (ya LR number likhein).")
        return None
    r_ = shown[pick]
    st.markdown(f"**Chuna gaya LR: {r_.get('lr_no', '')}** | {r_.get('date', '')} | {r_.get('consignor', '')} ➜ {r_.get('consignee', '')}")
    return pick


if page == "Saved LR":
    st.caption("Storage: " + storage_mode())
    try:
        rows = lr_all()
    except Exception as e:
        rows = []
        st.error(f"Saved LR nahi mil paye: {e}")
    if not rows:
        st.info("Abhi koi LR save nahi hua. Naya LR mein '💾 Save + 📄 PDF' dabate hi LR save ho jaata hai.")
    else:
        q = st.text_input("🔎 Khojein (LR number, party, truck, city...)", key="lr_q").strip().lower()
        def _line(r):
            return " ".join(str(r.get(k, "")) for k in ("lr_no", "consignor", "consignee", "frm", "to", "truck", "invoice", "ewaybill", "owner")).lower()
        shown = [r for r in rows if q in _line(r)] if q else rows
        def _dd(x):
            try:
                return dt.date.fromisoformat(str(x)).strftime("%d-%m-%Y")
            except ValueError:
                return str(x)
        df = pd.DataFrame([{"LR No": r["lr_no"], "Date": _dd(r["date"]), "Consignor": r["consignor"], "Consignee": r["consignee"],
                            "From": r["frm"], "To": r["to"], "Lorry": r["truck"], "Weight": wtxt(r), "Freight": r["freight"],
                            "Total": f"{lr_total(r):g}", "Advance": r["advance"], "Invoice": r["invoice"], "E-Way Bill": r.get("ewaybill", ""),
                            "Bill No": (r.get("bill") or {}).get("inv_no", "")} for r in shown])
        if not BILL_ON:
            df = df.drop(columns=["Bill No"])
        _sel_rows = _lr_table(df, [A_lr(r) for r in shown])
        if shown:
            idx = _lr_pick_ui(shown, _sel_rows)
            if idx is not None:
                e1, e2 = st.columns(2)
                e1.button("✏️ Ye LR edit karein / PDF dobara banayein", type="primary", use_container_width=True,
                          on_click=edit_lr_cb, args=(shown[idx],))
                if BILL_ON:
                    e2.button("🧾 Bill dekhein" if shown[idx].get("bill") else "🧾 Is LR ka Bill banayein", use_container_width=True,
                              on_click=open_bill_cb, args=(shown[idx]["lr_no"],))
                delete_ui("lr", shown[idx]["lr_no"], f"LR {shown[idx]['lr_no']}")
                p1, p2 = st.columns(2)
                with p1:
                    try:
                        print_button(make_pdf(shown[idx]), f"🖨️ LR {shown[idx]['lr_no']} Print", "slr")
                    except Exception as e:
                        st.caption(f"LR print nahi bana: {e}")
                with p2:
                    if BILL_ON and shown[idx].get("bill"):
                        try:
                            print_button(make_bill_pdf(shown[idx], shown[idx]["bill"]), f"🖨️ Bill {shown[idx]['bill'].get('inv_no', '')} Print", "sbill")
                        except Exception as e:
                            st.caption(f"Bill print nahi bana: {e}")
        else:
            st.warning("Koi LR nahi mila.")
        st.download_button("⬇️ Excel/CSV", df.to_csv(index=False).encode("utf-8-sig"), "lr_list.csv", "text/csv")

if page == "Company Details":
    st.caption("Ye details LR ke PDF mein upar chhapti hain. Badalkar Save karein.")
    FIELDS = [("COMPANY_NAME", "Company ka naam", ""), ("TAGLINE", "Tagline (naam ke neeche patti mein)", ""),
              ("COMPANY_ADDRESS", "Poora address", ""), ("PAN", "PAN No.", ""), ("TRANSPORT_ID", "Transport ID (LR par upar-baayen)", ""),
              ("GSTIN", "GSTIN (bill ke liye)", ""),
              ("MOBILES", "Mobile numbers (comma se alag, max 3)", ""), ("EMAIL", "Email (bill par)", ""),
              ("JURISDICTION", "Jurisdiction (jaise Raipur)", ""),
              ("BANK_NAME", "Bank ka naam", ""), ("BANK_BRANCH", "Bank branch", ""), ("BANK_AC", "Bank A/c No.", ""), ("BANK_IFSC", "IFSC Code", ""),
              ("APP_URL", "App ka online link (QR scan par LR isi se khulega, jaise https://xxxx.streamlit.app)", ""), ("LR_PREFIX", "LR number ka prefix (jaise PCM)", "LR"),
              ("WA_TO", "WhatsApp number jis par LR PDF jaana hai (country code ke saath)", ""),
              ("BILL_PREFIX", "Bill number ka prefix (jaise PCM/)", "INV/"),
              ("BILL_START", "Pehla bill number (is software se banne wala)", "1")]
    if not BILL_ON:
        FIELDS = [f for f in FIELDS if f[0] not in ("BILL_PREFIX", "BILL_START")]
    with st.form("company"):
        vals = {k: st.text_input(lab, value=cfg(k, dflt), key="cfg_" + k) for k, lab, dflt in FIELDS}
        logo = st.file_uploader("Logo (png/jpg) - LR ke upar-baayen kone mein lagega", type=["png", "jpg", "jpeg"])
        seal_up = st.file_uploader("Seal + signature (mohar ki photo, png/jpg) - LR aur bill ke neeche lagegi", type=["png", "jpg", "jpeg"])
        sign_up = st.file_uploader("Sirf signature (png/jpg) - tab lagega jab seal na ho", type=["png", "jpg", "jpeg"])
        if st.form_submit_button("💾 Save Company Details", use_container_width=True):
            with db() as c:
                for k, v in vals.items():
                    c.execute("insert or replace into settings values(?,?)", (k, v.strip()))
            try:
                if logo is not None:
                    open(LOGO, "wb").write(prep_png(logo.getvalue(), max_w=420))
                if sign_up is not None:
                    open(SIGN, "wb").write(prep_png(sign_up.getvalue(), ink=(20, 50, 200), max_w=700))
                if seal_up is not None:
                    open(SEAL, "wb").write(prep_png(seal_up.getvalue(), ink=(52, 28, 135), max_w=1200))
            except Exception as e:
                st.error(f"Image process nahi hui: {e}")
            st.success("Save ho gaya. Ab se PDF mein ye details aayengi.")
    cc1, cc2 = st.columns(2)
    if os.path.exists(LOGO):
        cc1.image(LOGO, width=90, caption="Current logo")
    if os.path.exists(SEAL):
        cc2.image(SEAL, width=200, caption="Current seal + signature")
        if cc2.button("🗑️ Seal hatayein"):
            os.remove(SEAL); st.rerun()
    elif os.path.exists(SIGN):
        cc2.image(SIGN, width=140, caption="Current signature")

st.session_state.pop("_defer", None)   # na chala ho to agli baar mat chalao
