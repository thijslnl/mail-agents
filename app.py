"""Social Schools -> agenda.

Reads Social Schools notification e-mails over IMAP, extracts obligations
(activities, things to bring, deadlines, days off) with an LLM (OpenRouter, Ollama or Anthropic),
writes them as events with alarms to a CalDAV calendar (Radicale), and sends
a push notification through Home Assistant and/or ntfy.
When a mail only says "see the attachments in Social Schools", the attachments are fetched from the
Social Schools webapp (socialschools.py) and their text is added to the LLM input.
"""
from __future__ import annotations

import email
import hashlib
import imaplib
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import caldav
from caldav.lib import error as caldav_error
import requests

import mailsafety
import socialschools
from bs4 import BeautifulSoup
from icalendar import Alarm, Calendar, Event

# ---------------------------------------------------------------- config
E = os.environ.get
AGENT = E("AGENT_NAME", "schoolagent")      # app name (OpenRouter), UID prefix, log name
CATEGORY = E("CATEGORY", "School")          # CATEGORIES on every event
TZ = ZoneInfo(E("TZ", "Europe/Amsterdam"))

IMAP_HOST = E("IMAP_HOST", "")
IMAP_PORT = int(E("IMAP_PORT", "993"))
IMAP_USER = E("IMAP_USER", "")
IMAP_PASSWORD = E("IMAP_PASSWORD", "")
IMAP_FOLDER = E("IMAP_FOLDER", "INBOX")              # comma-separated, e.g. INBOX,Trash
IMAP_FROM_FILTER = E("IMAP_FROM_FILTER", "socialschools")
LOOKBACK_DAYS = int(E("LOOKBACK_DAYS", "14"))

OLLAMA_URL = E("OLLAMA_URL", "http://ollama:11434").rstrip("/")
OLLAMA_MODEL = E("OLLAMA_MODEL", "qwen2.5:7b")
OLLAMA_NUM_CTX = int(E("OLLAMA_NUM_CTX", "8192"))
OLLAMA_TIMEOUT = int(E("OLLAMA_TIMEOUT", "1800"))   # CPU inference is slow; be patient
LLM_PROVIDER = E("LLM_PROVIDER", "openrouter")      # openrouter | ollama | anthropic
OPENROUTER_API_KEY = E("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = E("OPENROUTER_MODEL", "")          # open-weight model id, see .env.example
LINK_MODEL = E("LINK_MODEL", "mistralai/mistral-5-flash")  # grouping pass (open-weight)
OPENROUTER_APP_URL = E("OPENROUTER_APP_URL", "https://schoolagent.local")  # app attribution (no personal data)
OPENROUTER_ZDR = E("OPENROUTER_ZDR", "true").lower() in ("1", "true", "yes")  # zero-data-retention providers only
ANTHROPIC_API_KEY = E("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = E("ANTHROPIC_MODEL", "claude-haiku-4-5")

CALDAV_URL = E("CALDAV_URL", "")            # full calendar URL (Radicale) or server root
CALDAV_USER = E("CALDAV_USER", "")
CALDAV_PASSWORD = E("CALDAV_PASSWORD", "")
CALDAV_CALENDAR_NAME = E("CALDAV_CALENDAR_NAME", "")  # only used when CALDAV_URL is a server root
REMINDER_HOUR = int(E("REMINDER_HOUR", "19"))        # alarm the evening before, at this hour
REMINDER_TIMED_MINUTES = int(E("REMINDER_TIMED_MINUTES", "60"))  # extra alarm before timed events

HA_URL = E("HA_URL", "").rstrip("/")
HA_TOKEN = E("HA_TOKEN", "")
HA_NOTIFY_SERVICE = E("HA_NOTIFY_SERVICE", "")       # e.g. mobile_app_my_phone
NTFY_URL = E("NTFY_URL", "")                         # e.g. https://ntfy.example.nl/school
NTFY_TOKEN = E("NTFY_TOKEN", "")

DB_PATH = E("DB_PATH", "/data/state.db")
INTERVAL_MINUTES = int(E("INTERVAL_MINUTES", "60"))
DRY_RUN = E("DRY_RUN", "false").lower() in ("1", "true", "yes")
MAX_BODY_CHARS = int(E("MAX_BODY_CHARS", "20000"))
NOTIFY_MAX_AGE_HOURS = int(E("NOTIFY_MAX_AGE_HOURS", "48"))  # older mails: calendar only, no push

# groups of your own child(ren), e.g. "3,4": items explicitly meant only for other groups are skipped
GROEPEN = {int(x) for x in re.findall(r"\d+", E("GROEPEN", ""))}
# sender check (see mailsafety.py): only mail from these domains (empty = any), and what to do with mail whose
# sender cannot be verified (needs AUTHSERV_ID): "skip" it or process it with a "warn"ing
SENDER_DOMAINS = [x.strip().lower() for x in E("SENDER_DOMAINS", "socialschools.eu").split(",") if x.strip()]
UNVERIFIED_SENDER = E("UNVERIFIED_SENDER", "skip").strip().lower()
MAX_ITEMS_PER_MAIL = int(E("MAX_ITEMS_PER_MAIL", "15"))

SS_USER = E("SS_USER", "")
SS_PASSWORD = E("SS_PASSWORD", "")
SS_DATA_DIR = E("SS_DATA_DIR", "/data")               # session file + attachments/
SS_HEALTH_HOUR = int(E("SS_HEALTH_HOUR", "7"))        # daily connection check from this hour
SS_ENABLED = bool(SS_USER and SS_PASSWORD)

logging.basicConfig(level=E("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(AGENT)


def today() -> date:
    """Local date in TZ (the slim image has no system zoneinfo, so date.today() would be UTC)."""
    if E("TODAY"):                      # tests only: pretend it is this date (YYYY-MM-DD)
        return date.fromisoformat(E("TODAY"))
    return datetime.now(TZ).date()


DAGEN = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]


def nl_date(d: date) -> str:
    return f"{DAGEN[d.weekday()]} {d.isoformat()}"

# ---------------------------------------------------------------- state
def db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute("CREATE TABLE IF NOT EXISTS messages (msgid TEXT PRIMARY KEY, subject TEXT, "
                "processed_at TEXT, n_items INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS events (uid TEXT PRIMARY KEY, msgid TEXT, "
                "titel TEXT, datum TEXT, created_at TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
    # one row per extracted item; parent = the activity it belongs to (same date, one level deep)
    con.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, datum TEXT, start TEXT, eind TEXT, "
                "soort TEXT, titel TEXT, details TEXT, citaat TEXT, groep TEXT, parent INTEGER, msgid TEXT, "
                "subject TEXT, sent TEXT, link TEXT, bijlage TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS aanvullingen (item INTEGER, tekst TEXT, citaat TEXT, msgid TEXT, "
                "subject TEXT, sent TEXT, link TEXT)")
    # calendar events rendered from items (per date: one all-day item + one per timed activity)
    con.execute("CREATE TABLE IF NOT EXISTS rendered (uid TEXT PRIMARY KEY, datum TEXT, sig TEXT, seq INTEGER, "
                "deleted INTEGER DEFAULT 0)")
    return con


def kv_get(con, k: str, default: str = "") -> str:
    row = con.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return row[0] if row else default


def kv_set(con, k: str, v: str) -> None:
    con.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, v))
    con.commit()

# ---------------------------------------------------------------- mail
def _decode(s: str | None) -> str:
    return str(make_header(decode_header(s))) if s else ""


def body_text(msg: email.message.Message) -> str:
    plain, html = [], []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        ctype = part.get_content_type()
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/plain":
            plain.append(text)
        elif ctype == "text/html":
            html.append(text)
    if html:  # HTML usually carries the full message; plain part is often a stub
        soup = BeautifulSoup("\n".join(html), "html.parser")
        for t in soup(["script", "style"]):
            t.decompose()
        text = soup.get_text("\n")
    else:
        text = "\n".join(plain)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return text[:MAX_BODY_CHARS]


_LINK_TEXT = re.compile(r"Bekijk (het bericht|het evenement|de bijlagen?|de foto's) in Social Schools", re.I)


def app_link(msg: email.message.Message) -> str:
    """'Bekijk het bericht in Social Schools' link (app.socialschools.eu/communityposts/<id>?role=<roleid>)."""
    links = []
    for part in msg.walk():
        if part.get_content_type() != "text/html":
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        for a in BeautifulSoup(payload, "html.parser").find_all("a", href=True):
            href = a["href"]
            if href.startswith("https://app.socialschools.eu/") and _LINK_TEXT.search(a.get_text(" ", strip=True)):
                links.append(href)
    return next((u for u in links if "/communityposts/" in u), links[0] if links else "")


_MAAND = {"jan": 1, "feb": 2, "mrt": 3, "maa": 3, "mar": 3, "apr": 4, "mei": 5, "may": 5, "jun": 6, "jul": 7,
          "aug": 8, "sep": 9, "okt": 10, "oct": 10, "nov": 11, "dec": 12}


def date_matches(datum: str, tekst: str) -> bool:
    """The quoted date text must agree with the ISO date (day, month and, if given, year).
    Text without a day number ("morgen", "zaterdag") cannot be checked and passes."""
    try:
        d = date.fromisoformat(datum.strip())
    except ValueError:
        return False
    t = tekst.lower()
    found = []
    for y, mo, da in re.findall(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", t):
        found.append((int(da), int(mo), int(y)))
    for da, mo, y in re.findall(r"\b(\d{1,2})[-/.](\d{1,2})(?:[-/.](\d{2,4}))?\b", t):
        found.append((int(da), int(mo), int(y) + (2000 if len(y) == 2 else 0) if y else None))
    for da, mon, y in re.findall(r"\b(\d{1,2})(?:e|st|nd|rd|th)?\s+(?:of\s+)?([a-z]{3})[a-z]*\.?,?(?:\s+(\d{4}))?", t):
        if mon in _MAAND:
            found.append((int(da), _MAAND[mon], int(y) if y else None))
    for mon, da, y in re.findall(r"\b([a-z]{3})[a-z]*\.?\s+(\d{1,2}),?(?:\s+(\d{4}))?", t):
        if mon in _MAAND:
            found.append((int(da), _MAAND[mon], int(y) if y else None))
    # lists and ranges: "26 & 27 januari", "26 en 27 jan", "26-27 januari", "1 t/m 3 april 2027"
    for da1, da2, mon, y in re.findall(r"\b(\d{1,2})(?:e)?\s*(?:&|en|t/m|tot en met|tot|-|–|,)\s*(\d{1,2})(?:e)?\s+"
                                       r"([a-z]{3})[a-z]*\.?,?(?:\s+(\d{4}))?", t):
        if mon in _MAAND:
            lo, hi = sorted((int(da1), int(da2)))
            found += [(x, _MAAND[mon], int(y) if y else None) for x in range(lo, hi + 1)]
    found = [(da, mo, y) for da, mo, y in found if 1 <= da <= 31 and 1 <= mo <= 12]   # "10.00" is a time
    if not found:
        return True
    return any(da == d.day and mo == d.month and (y is None or y == d.year) for da, mo, y in found)


def date_guard(items: list[dict], text: str) -> list[dict]:
    """Drop items whose date is not backed by the mail: datum_tekst must be literally in the text and agree
    with datum (guards against invented dates and dates taken from the wrong sentence)."""
    flat = " ".join(text.split()).lower()
    kept = []
    for it in items:
        dt = " ".join((it.get("datum_tekst") or "").split()).lower()
        if not dt or dt not in flat:
            log.info("skip '%s' %s: date text %r not in the mail", it.get("titel"), it.get("datum"), dt)
            continue
        if not date_matches(it.get("datum") or "", dt):
            log.info("skip '%s' %s: date does not match the quoted %r", it.get("titel"), it.get("datum"), dt)
            continue
        kept.append(it)
    return kept


def check_sender(msg, subject: str = "") -> str | None:
    """None = skip this mail; "" = sender verified; otherwise a warning line for the calendar and the push."""
    dom = mailsafety.from_domain(msg.get("From", ""))
    if SENDER_DOMAINS and not any(mailsafety.aligned(d, dom) for d in SENDER_DOMAINS):
        log.warning("skip '%s': sender domain %s is not in SENDER_DOMAINS", subject, dom or "?")
        return None
    ok, why = mailsafety.sender_verified(msg)
    if ok:
        return ""
    if UNVERIFIED_SENDER == "warn":
        log.info("'%s' from %s: %s -> processed with a warning", subject, dom, why)
        return f"⚠️ Afzender niet geverifieerd ({dom or 'onbekend'})"
    log.warning("skip '%s' from %s: %s", subject, dom, why)
    return None


def sanitize_items(items: list[dict], m: dict) -> list[dict]:
    """LLM output is untrusted: cap the number of items, no links in titles, only links that are in the mail."""
    src = (m.get("body") or "") + " " + " ".join(a.get("text", "") for a in m.get("attachments") or [])
    if len(items) > MAX_ITEMS_PER_MAIL:
        log.warning("'%s': %d items, keeping the first %d", m.get("subject"), len(items), MAX_ITEMS_PER_MAIL)
    out = []
    for it in items[:MAX_ITEMS_PER_MAIL]:
        it["titel"] = " ".join(mailsafety.no_links(it.get("titel") or "").split())[:80]
        for k in ("details", "citaat"):
            it[k] = mailsafety.known_links(it.get(k) or "", src)[:600]
        if m.get("warn"):
            it["details"] = f"{m['warn']}\n{it['details']}".strip()
        out.append(it)
    return out


def fetch_new(con: sqlite3.Connection) -> list[dict]:
    since = (today() - timedelta(days=LOOKBACK_DAYS)).strftime("%d-%b-%Y")
    out = []
    with imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT) as M:
        M.login(IMAP_USER, IMAP_PASSWORD)
        seen = set()
        # several folders: Social Schools mails often get deleted (-> Trash) before the hourly run
        for folder in [f.strip() for f in IMAP_FOLDER.split(",") if f.strip()]:
            typ, _ = M.select(f'"{folder}"', readonly=True)
            if typ != "OK":
                log.warning("IMAP folder '%s' not found", folder)
                continue
            crit = f'(SINCE {since} FROM "{IMAP_FROM_FILTER}")' if IMAP_FROM_FILTER else f"(SINCE {since})"
            typ, data = M.search(None, crit)
            for num in data[0].split():
                typ, msgdata = M.fetch(num, "(BODY.PEEK[])")
                msg = email.message_from_bytes(msgdata[0][1])
                msgid = (msg.get("Message-ID") or "").strip() or hashlib.sha1(msgdata[0][1]).hexdigest()
                if msgid in seen or con.execute("SELECT 1 FROM messages WHERE msgid=?", (msgid,)).fetchone():
                    continue
                seen.add(msgid)
                subject = " ".join(_decode(msg.get("Subject")).split())
                warn = check_sender(msg, subject)
                if warn is None:
                    con.execute("INSERT OR REPLACE INTO messages VALUES (?,?,?,?)",
                                (msgid, subject, datetime.now(TZ).isoformat(), 0))
                    con.commit()
                    continue
                try:
                    sent = parsedate_to_datetime(msg.get("Date")).astimezone(TZ)
                except Exception:
                    sent = datetime.now(TZ)
                out.append({"msgid": msgid, "subject": subject, "warn": warn,
                            "sender": _decode(msg.get("From")), "sent": sent, "body": body_text(msg),
                            "link": app_link(msg)})
    return out

# ---------------------------------------------------------------- LLM
SCHEMA = {
    "type": "object",
    "properties": {
        "alleen_link": {"type": "boolean"},
        "bijlage_in_app": {"type": "boolean"},
        "bijlage_omschrijving": {"type": "string"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "soort": {"type": "string",
                              "enum": ["activiteit", "meenemen", "deadline", "vrij", "betalen", "overig"]},
                    "titel": {"type": "string"},
                    "datum": {"type": "string"},
                    "datum_tekst": {"type": "string"},
                    "start_tijd": {"type": "string"},
                    "eind_tijd": {"type": "string"},
                    "details": {"type": "string"},
                    "groep_of_kind": {"type": "string"},
                    "citaat": {"type": "string"},
                },
                "required": ["soort", "titel", "datum", "datum_tekst", "start_tijd", "eind_tijd", "details",
                             "groep_of_kind", "citaat"],
            },
        },
    },
    "required": ["alleen_link", "bijlage_in_app", "bijlage_omschrijving", "items"],
}

PROMPT = """Je leest een bericht van de basisschool (Social Schools) aan ouders.
Haal ALLEEN concrete verplichtingen en data eruit waar ouders of kinderen iets mee moeten:
- activiteit: uitje, gym, voorstelling, viering, inloop/kijkmoment voor ouders, oudergesprek
- meenemen: iets wat het kind op een dag mee moet nemen of aan mag/moet (gymkleren, extra tas,
  speelgoed op een speelgoeddag, verkleedkleren, kersttrui of pyjama op een themadag)
- deadline: aanmelden, intekenlijst invullen, formulier inleveren, reageren vóór een datum
- vrij: ALLEEN als kinderen geen school hebben of eerder uit zijn (studiedag, vakantie, vrije dag)
- betalen: ouderbijdrage of bedrag betalen vóór een datum
- overig: ALLEEN een evenement/oproep waarvoor ouders gevraagd worden te helpen of materialen te
  brengen; titel begint met "Hulp gevraagd: ". Een filmpje of aflevering is geen item.
Negeer sfeerverslagen, terugblikken, foto's en algemene info zonder datum.

Verzonden: {sent}. Kalender rond de verzenddatum (gebruik deze om weekdagen en relatieve data op te
lossen, reken niet zelf):
{calendar}

Regels:
- datum als YYYY-MM-DD, altijd uit de kalender hierboven of een expliciete datum in de tekst.
  "morgen", "maandag", "volgende week dinsdag", "a.s. vrijdag" zijn relatief aan de verzenddatum.
  Staat er alleen "volgende week" zonder dag, gebruik dan de maandag van die week.
  Een datum zonder jaartal ligt na de verzenddatum: "4 januari" in een mail uit december is volgend jaar.
- datum_tekst: het stukje tekst waar die datum LETTERLIJK staat, exact overgenomen uit het bericht of de
  bijlage ("woensdag 16 december", "16-12", "morgen", "volgende week dinsdag"). Staat er voor een item
  geen datum in de tekst, dan is het GEEN item: verzin geen datum en gebruik niet de verzenddatum.
- Alleen dingen die NA het verzendmoment gebeuren. Wat al gebeurd is ("vandaag waren de kinderen
  vrij", "deze week hebben we ...") is een terugblik: overslaan.
- Iets dat "mogelijk" of "nog niet zeker" is: overslaan. Liever niets dan iets onzekers of verzonnen.
- start_tijd/eind_tijd als HH:MM, of "" als onbekend. Nederlandse tijden: "tien voor half 9" = 08:20,
  "kwart over acht" = 08:15, "half 9" = 08:30, "kwart voor 9" = 08:45.
- titel kort en concreet (max 60 tekens), bv. "Gymkleren mee" of "Aanmelden schoolreis".
- details: 1-2 zinnen met wat je moet doen/meenemen, inclusief bedragen of links als die er staan.
- groep_of_kind: groep/klas als genoemd (bv. "Groep 3 A"), anders "".
- citaat: de letterlijke zin(nen) uit het bericht of de bijlage waarop dit item gebaseerd is
  (exact overgenomen, niet herschreven, max 400 tekens).
- Twee verschillende dingen op dezelfde dag zijn twee items (de agenda groepeert ze daarna zelf).
  Een detail van hetzelfde ding (bv. "zet naam en groep op de schaal" bij "gerechtje meenemen") is
  geen apart item maar hoort in de details van dat item.
- alleen_link=true ALLEEN als de mail geen eigen berichttekst heeft (alleen "je hebt een nieuw
  bericht"). Een korte begeleidende tekst bij een bijlage of filmpje is wél inhoud: dan false.
- Deze mail heeft bijlagen in de app: {heeft_bijlage}. Zo ja: bijlage_in_app=true en
  bijlage_omschrijving = korte naam van de bijlage, afgeleid uit onderwerp of tekst van DEZE mail; zo nee: false en "".
  Haal uit de tekst wél alle data die er staan, ook als details in de bijlage staan.
- Staat de tekst van een bijlage onder het bericht ("--- Bijlage: ... ---"), lees die net zo: haal ook
  daar de verplichtingen uit (nieuwsbrieven bevatten vaak meerdere data). Dezelfde zaak die zowel in
  het bericht als in de bijlage staat is één item.

{fence_rule}

{mail}
"""

# Social Schools footer/link lines; markers tell whether attachments or an event (RSVP) are present
_FOOTER_START = re.compile(r"\n\s*(Bekijk (de foto's|de bijlagen|het bericht|het evenement) in Social Schools"
                           r"|Wil je geen e-mail ontvangen)", re.I)
_HAS_ATTACHMENT = re.compile(r"Bekijk de bijlagen? in Social Schools", re.I)


def strip_footer(body: str) -> str:
    mt = _FOOTER_START.search(body)
    return body[:mt.start()].rstrip() if mt else body


def calendar_table(sent: date) -> str:
    start = sent - timedelta(days=sent.weekday() + 7)          # monday of the previous week
    return "\n".join(f"  {nl_date(start + timedelta(days=i))}" + ("  <- verzonden" if start + timedelta(days=i) == sent else "")
                     for i in range(35))


def attachment_block(m: dict) -> str:
    return "".join(f"\n\n--- Bijlage: {a['name']} ---\n{a['text']}" for a in m.get("attachments") or [] if a["text"])


LAST_USAGE: dict = {}


def extract(m: dict, model: str | None = None) -> dict:
    heeft_bijlage = bool(_HAS_ATTACHMENT.search(m["body"]))
    sent = m["sent"]
    prompt = PROMPT.format(sent=f"{nl_date(sent.date())} {sent:%H:%M}", calendar=calendar_table(sent.date()),
                           heeft_bijlage="ja" if heeft_bijlage else "nee",
                           fence_rule=mailsafety.FENCE_RULE,
                           mail=mailsafety.fence(f"Onderwerp: {m['subject']}\n\nBericht:\n"
                                                 + strip_footer(m["body"]) + attachment_block(m)))
    res = _llm(prompt, model)
    res["items"] = date_guard(res.get("items", []),
                              f"{m['subject']} {strip_footer(m['body'])} {attachment_block(m)}")
    # the footer marker is reliable; do not let the model guess about attachments
    res["bijlage_in_app"] = heeft_bijlage
    if heeft_bijlage:
        res["bijlage_omschrijving"] = (res.get("bijlage_omschrijving") or "").strip() or m["subject"]
        res["alleen_link"] = False      # the attachment push already says "look in the app"
    else:
        res["bijlage_omschrijving"] = ""
    return res


def _llm(prompt: str, model: str | None = None, schema: dict = SCHEMA, name: str = "school_items") -> dict:
    global LAST_USAGE
    if LLM_PROVIDER == "openrouter":
        # only providers that support the schema and do not train on data
        provider = {"require_parameters": True, "data_collection": "deny"}
        if OPENROUTER_ZDR:
            provider["zdr"] = True
        body = {"model": model or OPENROUTER_MODEL,
                "temperature": 0,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": name, "strict": True, "schema": schema}},
                "usage": {"include": True},
                "provider": provider}
        hdr = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "HTTP-Referer": OPENROUTER_APP_URL, "X-Title": AGENT}
        r = requests.post("https://openrouter.ai/api/v1/chat/completions", timeout=180, headers=hdr, json=body)
        if r.status_code == 404 and "Filter by Parameters" in r.text:
            # some (reasoning) models take no temperature; with require_parameters that leaves no endpoint
            del body["temperature"]
            r = requests.post("https://openrouter.ai/api/v1/chat/completions", timeout=180, headers=hdr, json=body)
        r.raise_for_status()
        j = r.json()
        LAST_USAGE = dict(j.get("usage") or {}, provider=j.get("provider"))
        content = j["choices"][0]["message"]["content"]
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
        return json.loads(content)
    if LLM_PROVIDER == "anthropic":
        r = requests.post("https://api.anthropic.com/v1/messages", timeout=120,
                          headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"},
                          json={"model": ANTHROPIC_MODEL, "max_tokens": 4000,
                                "tools": [{"name": "save", "description": "Sla de gevonden items op",
                                           "input_schema": schema}],
                                "tool_choice": {"type": "tool", "name": "save"},
                                "messages": [{"role": "user", "content": prompt}]})
        r.raise_for_status()
        return next(b["input"] for b in r.json()["content"] if b["type"] == "tool_use")
    r = requests.post(f"{OLLAMA_URL}/api/chat", timeout=OLLAMA_TIMEOUT, json={
        "model": OLLAMA_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "format": schema,
        "stream": False,
        "keep_alive": "5m",
        "options": {"temperature": 0, "num_ctx": OLLAMA_NUM_CTX},
    })
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])


LINK_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"nr": {"type": "string"},
                       "actie": {"type": "string", "enum": ["los", "hoort_bij", "dubbel"]},
                       "doel": {"type": "string"},
                       "aanvulling": {"type": "string"}},
        "required": ["nr", "actie", "doel", "aanvulling"]}}},
    "required": ["items"],
}

LINK_PROMPT = """Je ordent een schoolagenda voor ouders. Per dag komt er één verzamelitem voor de hele dag, plus
een apart agenda-item voor elke activiteit met een tijd. Dingen die bij een activiteit horen (iets
meenemen, een lijst invullen, een hulpvraag voor die activiteit) moeten in het item van die activiteit
komen, niet los in de agenda.

Bepaal voor elk NIEUW item (N...) precies één actie:
- "dubbel": het is DEZELFDE zaak als een bestaand item (E...) op dezelfde datum, ook met een andere titel
  (bv. "Kerstdiner" en "Kerstfeest op school" op dezelfde avond; "Spullen mee voor kerststukjes" en
  "Meenemen voor kerststukjes"). doel = dat E-nummer. aanvulling = concrete informatie uit het nieuwe
  item die NOG NIET in het bestaande item staat (tijd, plek, bedrag, iets extra om mee te nemen, een
  wijziging), in één korte zin; anders "".
- "hoort_bij": het is iets wat je moet meenemen, doen, regelen of helpen VOOR een activiteit op
  DEZELFDE datum (een bestaand E-item of een nieuw N-item), bv. "Uitnodiging meenemen", "Gerechtje maken"
  of "Schaal voorzien van naam" -> het kerstfeest/kerstdiner; "Kerstdinerlijst invullen" -> het
  kerstdiner; "Glazen potten inleveren voor de aankleding" -> dat feest. doel = het nummer van die
  activiteit; heeft die activiteit zelf een tijd, des te beter. aanvulling = "".
  Een nieuw item met een eigen tijd is NOOIT "hoort_bij": dat wordt een eigen agenda-item.
- "los": het hoort nergens bij (een eigen activiteit, vrije dag, losse deadline, gymkleren voor gym).
  doel = "", aanvulling = "".
Hoort iets bij een item dat zelf "hoort_bij" of "dubbel" is, kies dan als doel de activiteit waar dat
item bij hoort. Noemen twee items hetzelfde feest of dezelfde activiteit (kerst, kerstdiner,
kerstfeest, schoolreis, ...), dan horen ze bij elkaar. Twijfel je bij "dubbel", kies dan "hoort_bij"
of "los".

Bestaande items in de agenda (nummer | datum | tijd | titel: notitie; ingesprongen = hoort al bij het
item erboven):
{existing}

Nieuwe items uit de mail "{subject}" (nummer | datum | tijd | soort | titel: details „citaat”):
{new}

Geef voor ELK nieuw item (N0 t/m N{last}) een regel terug.
"""

ITEM_COLS = ("id", "datum", "start", "eind", "soort", "titel", "details", "citaat", "groep", "parent",
             "msgid", "subject", "sent", "link", "bijlage")


def _short(s: str, n: int = 200) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def items_on(con, dates) -> list[dict]:
    dates = list(dates)
    if not dates:
        return []
    rows = con.execute(f"SELECT {','.join(ITEM_COLS)} FROM items WHERE datum IN ({','.join('?' * len(dates))}) "
                       "ORDER BY datum, start, id", dates).fetchall()
    return [dict(zip(ITEM_COLS, r)) for r in rows]


def link_items(con, items: list[dict], subject: str) -> list[tuple]:
    """Third LLM pass (LINK_MODEL): per new item ("top",) | ("child", ("E", id) | ("N", i)) | ("dup", id, aanvulling).
    Code enforces the structure: same date only, one level deep, timed items are never a child."""
    dec: list[dict] = [{"actie": "los"} for _ in items]
    ex_rows = items_on(con, {it["datum"] for it in items})
    if items and (ex_rows or len(items) > 1):
        ex_txt = []
        for r in ex_rows:
            if r["parent"] is None:
                ex_txt.append(f"E{r['id']} | {r['datum']} | {r['start'] or '-'} | {r['titel']}: {_short(r['details'])}")
                ex_txt += [f"    E{c['id']} | {c['datum']} | {c['start'] or '-'} | {c['titel']}: {_short(c['details'])}"
                           for c in ex_rows if c["parent"] == r["id"]]
        new_txt = "\n".join(f"N{i} | {it['datum']} | {it['start_tijd'] or '-'} | {it['soort']} | {it['titel']}: "
                            f"{_short(it.get('details', ''))} „{_short(it.get('citaat', ''), 300)}”"
                            for i, it in enumerate(items))
        try:
            res = _llm(LINK_PROMPT.format(existing="\n".join(ex_txt) or "(nog niets op deze data)", subject=subject,
                                          new=new_txt, last=len(items) - 1),
                       model=LINK_MODEL, schema=LINK_SCHEMA, name="link")
            for r in res.get("items", []):
                mm = re.fullmatch(r"N?(\d+)", (r.get("nr") or "").strip())
                if mm and int(mm[1]) < len(items):
                    dec[int(mm[1])] = {"actie": r.get("actie"), "doel": (r.get("doel") or "").strip().upper(),
                                       "aanvulling": (r.get("aanvulling") or "").strip()}
        except Exception as e:
            log.warning("link pass failed, every item stands alone: %s", e)
    ex = {r["id"]: r for r in ex_rows}

    def top_of(eid: int) -> int:
        return ex[eid]["parent"] if ex[eid]["parent"] is not None else eid

    def resolve(i: int, seen: frozenset) -> tuple:
        it, d = items[i], dec[i]
        mm = re.fullmatch(r"([EN])(\d+)", d.get("doel", ""))
        if not mm:
            return ("top",)
        kind, n = mm[1], int(mm[2])
        if d.get("actie") == "dubbel" and kind == "E" and n in ex and ex[n]["datum"] == it["datum"]:
            return ("dup", n, d.get("aanvulling", ""))
        if d.get("actie") != "hoort_bij" or it["start_tijd"]:
            return ("top",)
        if kind == "E" and n in ex and ex[n]["datum"] == it["datum"]:
            return ("child", ("E", top_of(n)))
        if kind == "N" and n < len(items) and n != i and n not in seen and items[n]["datum"] == it["datum"]:
            t = resolve(n, seen | {i})
            if t[0] == "top":
                return ("child", ("N", n))
            if t[0] == "child":
                return t
            return ("child", ("E", top_of(t[1])))      # parent is a duplicate of an existing item
        return ("top",)

    out = [resolve(i, frozenset()) for i in range(len(items))]
    for it, o in zip(items, out):
        tgt = {"top": "eigen item", "dup": f"dubbel met E{o[1]}" if o[0] == "dup" else "",
               "child": f"hoort bij {o[1][0]}{o[1][1]}" if o[0] == "child" else ""}[o[0]]
        log.info("link: %s %s '%s' -> %s", it["datum"], it["start_tijd"] or "-", it["titel"], tgt)
    return out


def store_items(con, items: list[dict], links: list[tuple], m: dict, bijlage_note: str) -> tuple[list, list, set]:
    """Write the new items to the DB according to the link decisions.
    Returns (push lines for new items, push lines for updated existing items, touched dates)."""
    src = (m["msgid"], m["subject"], m["sent"].isoformat(), m.get("link") or "", bijlage_note)
    ex = {r["id"]: r for r in items_on(con, {it["datum"] for it in items})}
    new_id: dict[int, int] = {}
    lines, updated, touched = [], [], set()

    def dd(d: str) -> str:
        x = date.fromisoformat(d)
        return f"{DAGEN[x.weekday()][:2]} {x:%d-%m}"

    def insert(it: dict, parent) -> int:
        row = con.execute("SELECT id FROM items WHERE msgid=? AND titel=? AND datum=?",
                          (m["msgid"], it["titel"], it["datum"])).fetchone()
        if row:                       # retry of a half-processed mail
            return row[0]
        cur = con.execute(f"INSERT INTO items ({','.join(ITEM_COLS[1:])}) VALUES ({','.join('?' * 14)})",
                          (it["datum"], it["start_tijd"], it["eind_tijd"], it["soort"], it["titel"],
                           it.get("details", ""), it.get("citaat", ""), it.get("groep_of_kind", ""), parent, *src))
        touched.add(it["datum"])
        return cur.lastrowid

    kids_of_new: dict[int, list] = {}
    for i, (it, ln) in enumerate(zip(items, links)):
        if ln[0] == "top":
            new_id[i] = insert(it, None)
    for i, (it, ln) in enumerate(zip(items, links)):
        if ln[0] == "child":
            kind, n = ln[1]
            pid = n if kind == "E" else new_id[n]
            new_id[i] = insert(it, pid)
            if kind == "E":
                updated.append(f"{dd(it['datum'])} – {ex[n]['titel']}: + {it['titel']}")
            else:
                kids_of_new.setdefault(n, []).append(it["titel"])
        elif ln[0] == "dup":
            e, aanv = ex[ln[1]], mailsafety.known_links(ln[2], m.get("body") or "")[:300]
            changes = []
            if it["start_tijd"] and not e["start"] and e["parent"] is None:
                con.execute("UPDATE items SET start=?, eind=? WHERE id=?", (it["start_tijd"], it["eind_tijd"], e["id"]))
                changes.append(f"tijd {it['start_tijd']}")
            if aanv and not con.execute("SELECT 1 FROM aanvullingen WHERE item=? AND msgid=?",
                                        (e["id"], m["msgid"])).fetchone():
                con.execute("INSERT INTO aanvullingen VALUES (?,?,?,?,?,?,?)",
                            (e["id"], aanv, it.get("citaat", ""), *src[:4]))
                changes.append(aanv)
            if changes:
                touched.add(e["datum"])
                updated.append(f"{dd(e['datum'])} – {e['titel']}: {'; '.join(changes)}")
            else:
                log.info("'%s' %s is already in the calendar as '%s'", it["titel"], it["datum"], e["titel"])
    for i, it in enumerate(items):
        if links[i][0] == "top":
            tijd = f" {it['start_tijd']}" if it["start_tijd"] else ""
            extra = f" (+ {', '.join(kids_of_new[i])})" if i in kids_of_new else ""
            lines.append(f"{dd(it['datum'])}{tijd} – {it['titel']}{extra}")
    return lines, updated, touched


def _for_us(groep: str) -> bool:
    """True when the item has no group, or names one of GROEPEN ("Groep 3 A", "groepen 1 t/m 4")."""
    nums = set()
    for a, b in re.findall(r"(\d+)\s*(?:t/m|tot en met|-)\s*(\d+)", groep):
        nums |= set(range(int(a), int(b) + 1))
    nums |= {int(x) for x in re.findall(r"\d+", groep)}
    nums = {n for n in nums if 1 <= n <= 8}
    return not nums or bool(nums & GROEPEN)


def clean_items(items: list[dict]) -> list[dict]:
    good, now = [], today()
    for it in items:
        try:
            d = date.fromisoformat(it["datum"].strip())
        except Exception:
            log.warning("skip item with bad date: %s", it)
            continue
        if d < now:
            continue
        if GROEPEN and not _for_us(it.get("groep_of_kind") or ""):
            log.info("skip '%s' %s: only for %s", it.get("titel"), d, it["groep_of_kind"])
            continue
        it["_date"] = d
        for k in ("start_tijd", "eind_tijd"):
            v = (it.get(k) or "").strip()
            it[k] = v if re.fullmatch(r"\d{1,2}:\d{2}", v) else ""
        good.append(it)
    return good

# ---------------------------------------------------------------- calendar
PREFIX = {"activiteit": "🏫", "meenemen": "🎒", "deadline": "⏰", "vrij": "🏖️", "betalen": "💶", "overig": "📌"}


def _hm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def _summary(x: dict) -> str:
    groep = f" ({x['groep']})" if x.get("groep") else ""
    return f"{PREFIX.get(x['soort'], '📌')} {x['titel']}{groep}"


def _block(x: dict, kids: dict, aanv: dict, head: bool) -> list[str]:
    """Text for one top-level item: details, quote, additions, and the things that belong to it."""
    out = [_summary(x)] if head else []
    if x["details"]:
        out.append(x["details"].strip())
    cit = " ".join((x["citaat"] or "").split())[:500]
    if cit:
        out.append(f"„{cit}”")
    out += [f"➕ {a['tekst']} (uit '{a['subject']}')" for a in aanv.get(x["id"], [])]
    ks = kids.get(x["id"], [])
    if ks:
        out.append("")
        out.append("Meenemen / regelen:")
        for k in ks:
            out.append(f"• {PREFIX.get(k['soort'], '📌')} {k['titel']}" + (f": {k['details'].strip()}" if k["details"] else ""))
            out += [f"  ➕ {a['tekst']}" for a in aanv.get(k["id"], [])]
    return out


def _sources(rows: list[dict]) -> list[str]:
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: r["sent"]):
        key = (r["subject"], r["sent"][:10])
        if key in seen:
            continue
        seen.add(key)
        sent = datetime.fromisoformat(r["sent"])
        out.append(f"• {r['subject']} ({sent:%d-%m-%Y})" + (f"\n  {r['bijlage']}" if r.get("bijlage") else "")
                   + (f"\n  {r['link']}" if r.get("link") else ""))
    return ["", "Bron:" if len(out) == 1 else "Bronnen:", *out] if out else []


def _ics(uid: str, d: date, summary: str, desc: str, start: str, end: str, url: str, cats: list[str],
         eve_text: str, seq: int, stamp: datetime) -> str:
    cal = Calendar()
    cal.add("prodid", "-//schoolagent//NL")
    cal.add("version", "2.0")
    ev = Event()
    ev.add("uid", uid)
    ev.add("dtstamp", stamp)
    ev.add("sequence", seq)
    ev.add("summary", summary)
    ev.add("description", desc)
    if url:
        ev.add("url", url)
    ev.add("categories", cats)
    if start:
        s = datetime(d.year, d.month, d.day, *_hm(start), tzinfo=TZ)
        e = datetime(d.year, d.month, d.day, *_hm(end), tzinfo=TZ) if end else s + timedelta(hours=1)
        if e <= s:
            e = s + timedelta(hours=1)
        ev.add("dtstart", s)
        ev.add("dtend", e)
    else:
        ev.add("dtstart", d)
        ev.add("dtend", d + timedelta(days=1))
        ev.add("transp", "TRANSPARENT")
    # one alarm per day the evening before (on the day item, or on the first timed item)
    eve = datetime(d.year, d.month, d.day, REMINDER_HOUR, 0, tzinfo=TZ) - timedelta(days=1)
    if eve_text and eve > datetime.now(TZ):
        a = Alarm()
        a.add("action", "DISPLAY")
        a.add("description", eve_text)
        a.add("trigger", eve.astimezone(timezone.utc))
        ev.add_component(a)
    if start and REMINDER_TIMED_MINUTES > 0:
        a = Alarm()
        a.add("action", "DISPLAY")
        a.add("description", summary)
        a.add("trigger", timedelta(minutes=-REMINDER_TIMED_MINUTES))
        ev.add_component(a)
    cal.add_component(ev)
    return cal.to_ical().decode()


def plan_date(con, d: str) -> dict:
    """Desired calendar content for one date: {uid: {summary, desc, start, end, url, cats, eve}}.
    One all-day item collects everything without a time; every timed activity gets its own item;
    things that belong to an activity are listed inside it."""
    its = items_on(con, [d])
    if not its:
        return {}
    ids = [x["id"] for x in its]
    aanv: dict[int, list] = {}
    for item, tekst, subject, sent, link in con.execute(
            f"SELECT item, tekst, subject, sent, link FROM aanvullingen WHERE item IN ({','.join('?' * len(ids))}) "
            "ORDER BY sent", ids):
        aanv.setdefault(item, []).append({"tekst": tekst, "subject": subject, "sent": sent, "link": link})
    kids: dict[int, list] = {}
    for x in its:
        if x["parent"] is not None:
            kids.setdefault(x["parent"], []).append(x)
    tops = [x for x in its if x["parent"] is None]
    timed = sorted((x for x in tops if x["start"]), key=lambda x: (x["start"], x["id"]))
    untimed = [x for x in tops if not x["start"]]
    eve = "Morgen: " + ", ".join([f"{x['titel']} {x['start']}" for x in timed] + [x["titel"] for x in untimed])
    want = {}

    def src_rows(group: list[dict]) -> list[dict]:
        rows = []
        for x in group:
            rows += [x, *kids.get(x["id"], [])]
            rows += [dict(a, bijlage="") for k in [x, *kids.get(x["id"], [])] for a in aanv.get(k["id"], [])]
        return rows

    for i, x in enumerate(timed):
        rows = src_rows([x])
        want[f"{AGENT}-item-{x['id']}@{AGENT}"] = {
            "summary": _summary(x), "desc": "\n".join(_block(x, kids, aanv, head=False) + _sources(rows)).strip(),
            "start": x["start"], "end": x["eind"], "url": x["link"] or "",
            "cats": [CATEGORY, x["soort"]], "eve": eve if (i == 0 and not untimed) else ""}
    if untimed:
        if len(untimed) == 1:
            summary = _summary(untimed[0])
            body = _block(untimed[0], kids, aanv, head=False)
        else:
            summary = " · ".join(f"{PREFIX.get(x['soort'], '📌')} {x['titel'].replace('Hulp gevraagd: ', 'Hulp: ')}"
                                 for x in untimed)
            body = []
            for x in untimed:
                body += _block(x, kids, aanv, head=True) + [""]
        rows = src_rows(untimed)
        want[f"{AGENT}-dag-{d}@{AGENT}"] = {
            "summary": summary, "desc": "\n".join(body + _sources(rows)).strip(), "start": "", "end": "",
            "url": next((x["link"] for x in untimed if x["link"]), ""),
            "cats": [CATEGORY, *sorted({x["soort"] for x in untimed})], "eve": eve}
    return want


def render_date(con, cal_get, d: str) -> None:
    """Bring the calendar in line with plan_date(d): create, update or remove this date's events.
    An event the user deleted in the calendar stays deleted."""
    want = plan_date(con, d)
    day = date.fromisoformat(d)
    cur = {u: (s, q, dl) for u, s, q, dl in con.execute("SELECT uid, sig, seq, deleted FROM rendered WHERE datum=?", (d,))}
    for uid, w in want.items():
        args = (uid, day, w["summary"], w["desc"], w["start"], w["end"], w["url"], w["cats"], w["eve"])
        sig = hashlib.sha1(_ics(*args, 0, datetime(2000, 1, 1, tzinfo=timezone.utc)).encode()).hexdigest()
        old = cur.get(uid)
        if old and (old[2] or old[0] == sig):
            continue
        seq = old[1] + 1 if old else 0
        ics = _ics(*args, seq, datetime.now(timezone.utc))
        if DRY_RUN:
            log.info("[dry-run %s] %s %s\n%s", "update" if old else "event", d, w["summary"], w["desc"])
            continue
        cal = cal_get()
        if old:
            try:
                obj = cal.get_event_by_uid(uid)
            except caldav_error.NotFoundError:
                log.info("'%s' was deleted in the calendar; leaving it deleted", w["summary"])
                con.execute("UPDATE rendered SET deleted=1 WHERE uid=?", (uid,))
                continue
            obj.data = ics
            obj.save()
            log.info("calendar updated: %s %s", d, w["summary"])
        else:
            cal.save_event(ics)
            log.info("calendar event: %s %s", d, w["summary"])
        con.execute("INSERT OR REPLACE INTO rendered VALUES (?,?,?,?,0)", (uid, d, sig, seq))
    for uid, (_, _, deleted) in cur.items():
        if uid in want:
            continue
        if not deleted and not DRY_RUN:
            try:
                cal_get().get_event_by_uid(uid).delete()
                log.info("calendar event removed (merged elsewhere): %s", uid)
            except caldav_error.NotFoundError:
                pass
        if not DRY_RUN:
            con.execute("DELETE FROM rendered WHERE uid=?", (uid,))


def get_calendar():
    client = caldav.DAVClient(url=CALDAV_URL, username=CALDAV_USER, password=CALDAV_PASSWORD)
    if CALDAV_CALENDAR_NAME:
        for c in client.principal().calendars():
            if c.name == CALDAV_CALENDAR_NAME:
                return c
        raise SystemExit(f"Calendar '{CALDAV_CALENDAR_NAME}' not found")
    return client.calendar(url=CALDAV_URL)

# ---------------------------------------------------------------- notify
def notify(title: str, message: str) -> None:
    click = re.search(r"https://app\.socialschools\.eu/\S+", message)
    title, message = mailsafety.no_links(title)[:120], mailsafety.no_links(message)[:2000]
    if DRY_RUN:
        log.info("[dry-run notify] %s: %s", title, message)
        return
    if HA_URL and HA_TOKEN and HA_NOTIFY_SERVICE:
        try:
            requests.post(f"{HA_URL}/api/services/notify/{HA_NOTIFY_SERVICE}", timeout=15,
                          headers={"Authorization": f"Bearer {HA_TOKEN}"},
                          json={"title": title, "message": message}).raise_for_status()
            log.info("push sent via HA: %s", title)
        except Exception as e:
            log.error("HA notify failed: %s", e)
    if NTFY_URL:
        try:
            # JSON publish (POST to the server root) so UTF-8/emoji titles survive; NTFY_URL = <server>/<topic>
            base, topic = NTFY_URL.rstrip("/").rsplit("/", 1)
            h = {"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else {}
            body = {"topic": topic, "title": title, "message": message, "tags": ["school"]}
            if click:
                body["click"] = click.group(0)
            requests.post(base, json=body, headers=h, timeout=15).raise_for_status()
            log.info("push sent via ntfy: %s", title)
        except Exception as e:
            log.error("ntfy failed: %s", e)

# ---------------------------------------------------------------- Social Schools
_SS: socialschools.SocialSchools | None = None


def ss() -> socialschools.SocialSchools:
    global _SS
    if _SS is None:
        _SS = socialschools.SocialSchools(SS_USER, SS_PASSWORD, SS_DATA_DIR)
    return _SS


def ss_status(con, ok: bool, reason: str = "") -> None:
    """One push when the connection breaks, silence while broken, one push when it works again."""
    prev = kv_get(con, "ss_status", "ok")
    if ok:
        if prev == "fail":
            log.info("Social Schools connection works again")
            notify("Social Schools-koppeling werkt weer", "Bijlagen worden weer automatisch meegelezen.")
        kv_set(con, "ss_status", "ok")
    else:
        log.warning("Social Schools connection failed: %s", reason)
        if prev != "fail":
            notify("Social Schools-koppeling werkt niet meer",
                   f"Social Schools-koppeling werkt niet meer: {reason}\n"
                   "Mails worden nog wel verwerkt, bijlagen niet. Je krijgt bericht als het weer werkt.")
        kv_set(con, "ss_status", "fail")
        kv_set(con, "ss_reason", reason)


def ss_guard(con, fn, *args):
    """Run a Social Schools call; translate any failure into the status push. Returns None on failure."""
    try:
        res = fn(*args)
    except socialschools.SSError as e:
        ss_status(con, False, str(e))
        return None
    except Exception as e:  # never let the webapp break the mail route
        log.exception("Social Schools internal error")
        ss_status(con, False, f"interne fout ({type(e).__name__})")
        return None
    ss_status(con, True)
    return res


def ss_daily_check(con, force: bool = False) -> None:
    now = datetime.now(TZ)
    if not SS_ENABLED:
        return
    if not force and (now.hour < SS_HEALTH_HOUR or kv_get(con, "ss_health_date") == now.date().isoformat()):
        return
    res = ss_guard(con, ss().health_check)
    kv_set(con, "ss_health_date", now.date().isoformat())
    if res:
        log.info("Social Schools health check ok: %s", res)

# ---------------------------------------------------------------- main
def run_once() -> None:
    con = db()
    msgs = sorted(fetch_new(con), key=lambda m: m["sent"])     # oldest first, so later mails add to earlier ones
    log.info("%d new message(s)", len(msgs))
    nonlocal_cal = [None]               # CalDAV connection, opened on first use

    def cal_get():
        nonlocal_cal[0] = nonlocal_cal[0] or get_calendar()
        return nonlocal_cal[0]

    ss_broken = False
    for m in msgs:
        fresh = datetime.now(TZ) - m["sent"] <= timedelta(hours=NOTIFY_MAX_AGE_HOURS)
        push = notify if fresh else (lambda t, msg: log.info("[no push, mail older than %dh] %s", NOTIFY_MAX_AGE_HOURS, t))
        if SS_ENABLED and not ss_broken and _HAS_ATTACHMENT.search(m["body"]):
            atts = ss_guard(con, ss().attachments_for, m["subject"], m["sent"])
            ss_broken = atts is None        # do not retry (wrong password!) for every mail in this run
            m["attachments"] = atts = atts or []
            for a in atts:
                log.info("attachment '%s': %d chars of text", a["name"], len(a["text"]))
        try:
            res = extract(m)
        except Exception as e:
            log.error("LLM failed for '%s': %s (will retry next run)", m["subject"], e)
            continue
        if res.get("alleen_link"):
            push("Social Schools: bericht zonder inhoud",
                 f"'{m['subject']}' bevat alleen een link; lees het in de app.")
        bijlage = ""
        gelezen = any(a["text"] for a in m.get("attachments") or [])
        if gelezen:
            bijlage = ", ".join(a["name"] for a in m["attachments"])
        elif res.get("bijlage_in_app"):
            bijlage = (res.get("bijlage_omschrijving") or "bijlage").strip()
        note = (f"📎 Bijlage (meegelezen): {bijlage}" if gelezen else f"📎 Bijlage in Social Schools-app: {bijlage}") \
            if bijlage else ""
        items = clean_items(sanitize_items(res.get("items", []), m))
        try:
            links = link_items(con, items, m["subject"])
            lines, updated, touched = store_items(con, items, links, m, note)
            for d in sorted(touched):
                render_date(con, cal_get, d)
        except Exception as e:
            con.rollback()
            log.exception("calendar update failed for '%s' (will retry next run): %s", m["subject"], e)
            continue
        extra = (f"\n📎 Bijlage meegelezen: {bijlage}" if gelezen else f"\n📎 Bijlage in de app bekijken: {bijlage}") \
            if bijlage else ""
        if lines or updated:
            title = " + ".join(x for x in (f"{len(lines)} nieuw" if lines else "",
                                           f"{len(updated)} aangevuld" if updated else "") if x)
            body = "\n".join(lines + [f"➕ {u}" for u in updated])
            push(f"School: {title} in agenda", f"{m['subject']}\n{body}{extra}"
                 + (f"\n{m['link']}" if m.get("link") else ""))
        elif bijlage and not gelezen:
            push("School: bijlage in de app", f"{m['subject']}{extra}" + (f"\n{m['link']}" if m.get("link") else ""))
        con.execute("INSERT OR REPLACE INTO messages VALUES (?,?,?,?)",
                    (m["msgid"], m["subject"], datetime.now(TZ).isoformat(), len(lines)))
        con.commit()
        log.info("'%s': %d nieuw, %d aangevuld", m["subject"], len(lines), len(updated))


def main() -> None:
    if "--ss-check" in sys.argv:        # one-off Social Schools connection check (with status push)
        ss_daily_check(db(), force=True)
        return
    once = "--once" in sys.argv
    while True:
        try:
            run_once()
        except Exception:
            log.exception("run failed")
        if once:
            break
        try:
            ss_daily_check(db())
        except Exception:
            log.exception("Social Schools daily check failed")
        time.sleep(INTERVAL_MINUTES * 60)


if __name__ == "__main__":
    main()
