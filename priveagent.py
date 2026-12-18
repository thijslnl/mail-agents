"""Privé-agent: personal mail -> agenda items in Radicale (calendar prive_agent) + ntfy push.

Same image and machinery as the school agent (app.py): LLM extraction, the link pass (dubbel / hoort bij /
los), per-day rendering (one all-day item per day + one item per timed appointment) and ntfy.
Differences: reads every mail folder except Trash/Spam/Sent/Drafts, skips Social Schools and the senders
in EXCLUDE_FROM, uses a prompt for personal mail, no Social Schools attachments.

Run with its own env file (.env.prive) and data dir (mounted on /data):
  python priveagent.py            loop every INTERVAL_MINUTES
  python priveagent.py --once     one run
"""
from __future__ import annotations

import email
import hashlib
import imaplib
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime

os.environ.setdefault("AGENT_NAME", "priveagent")
os.environ.setdefault("CATEGORY", "Prive")
os.environ.setdefault("LOOKBACK_DAYS", "14")

import app  # noqa: E402  (reads the environment above)
from app import E, TZ, log  # noqa: E402

sys.modules.setdefault("priveagent", sys.modules[__name__])  # factuur.py imports helpers from here
import factuur  # noqa: E402

# always skipped: school mail (has its own agent) + EXCLUDE_FROM (comma-separated substrings of From)
EXCLUDE_FROM = ["socialschools"] + [x.strip().lower() for x in E("EXCLUDE_FROM", "").split(",") if x.strip()]
SKIP_FOLDER_FLAGS = re.compile(r"\\(Trash|Junk|Spam|Sent|Drafts|All|Flagged)\b", re.I)

app.PREFIX = {"afspraak": "📅", "reis": "✈️", "deadline": "⏰", "betalen": "💶", "bezorging": "📦",
              "activiteit": "🎟️", "overig": "📌"}

SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "soort": {"type": "string", "enum": list(app.PREFIX)},
            "titel": {"type": "string"},
            "datum": {"type": "string"},
            "datum_tekst": {"type": "string"},
            "start_tijd": {"type": "string"},
            "eind_tijd": {"type": "string"},
            "locatie": {"type": "string"},
            "details": {"type": "string"},
            "citaat": {"type": "string"},
        },
        "required": ["soort", "titel", "datum", "datum_tekst", "start_tijd", "eind_tijd", "locatie", "details", "citaat"]}}},
    "required": ["items"],
}

PROMPT = """Je leest een e-mail uit een privémailbox. Haal ALLEEN concrete agendapunten eruit: iets op een
bepaalde datum waar de ontvanger iets mee moet of waar hij bij is.
- afspraak: tandarts, huisarts, kapper, garage, monteur/installateur, notaris, gesprek, keuring
- reis: vlucht, trein, boot, hotel/camping/vakantiehuis (aankomst), autohuur ophalen
- activiteit: wedstrijd, evenement of voorstelling met tickets/inschrijving, cursus, les, feest of
  uitnodiging waarvoor de ontvanger is aangemeld of uitgenodigd
- bezorging: een levering/ophaling op een genoemde datum (met tijdvak als dat er staat) waarvoor iemand
  thuis moet zijn
- deadline: aanmelden, opzeggen, verlengen, retourneren, documenten aanleveren vóór een datum
- betalen: rekening/factuur/termijn betalen vóór een datum (bedrag in details)
- overig: een andere concrete verplichting met datum
NEGEER: reclame, nieuwsbrieven, aanbiedingen of acties met een einddatum ("actie loopt tot ..."),
kortingscodes, enquêtes, verzendbevestigingen zonder bezorgdatum, automatische incasso's (die gaan vanzelf),
bevestigingen van iets dat al gebeurd is, algemene informatie zonder datum. Liever niets dan iets
onzekers of verzonnen.

Verzonden: {sent}. Kalender rond de verzenddatum (gebruik deze om weekdagen en relatieve data op te
lossen, reken niet zelf):
{calendar}

Regels:
- datum als YYYY-MM-DD; een datum zonder jaartal ligt na de verzenddatum.
- datum_tekst: de datum LETTERLIJK zoals die in de mail staat ("zaterdag 6 maart 2027", "15-09-2027",
  "Mon, 1 Feb 2027", "morgen"). Staat de datum van het evenement/de afspraak NIET in de mail (alleen een
  inschrijving of betaling zonder datum), dan is het GEEN item: verzin geen datum en gebruik nooit de
  verzenddatum of 1 januari als gok.
- Alleen dingen die NA het verzendmoment gebeuren.
- start_tijd/eind_tijd als HH:MM in Nederlandse tijd, of "" als onbekend. Vlucht: vertrektijd en
  aankomsttijd (lokale tijden), titel met vluchtnummer en route, bv. "Vlucht XX1234 AMS → BCN".
- Hotel/camping/vakantiehuis: één item op de aankomstdag (soort reis, inchecktijd als die er staat),
  met in details tot wanneer en het boekingsnummer. Een terugvlucht is een eigen item.
- titel kort en concreet (max 60 tekens). locatie: adres of plaats als genoemd, anders "".
- details: 1-2 zinnen: wat, waar, boekings-/ordernummer, bedrag, wat je mee moet nemen.
- citaat: de letterlijke zin(nen) uit de mail waarop het item gebaseerd is (max 400 tekens).
- Twee verschillende dingen zijn twee items; details van hetzelfde ding horen in details.

Van: {sender}
Onderwerp: {subject}

Bericht:
{body}
"""

LINK_PROMPT = """Je ordent een persoonlijke agenda. Per dag komt er één verzamelitem voor de hele dag, plus een
apart agenda-item voor elke afspraak of activiteit met een tijd. Dingen die bij een afspraak/activiteit/reis
horen (iets meenemen, documenten, inchecken, parkeren) moeten in dat item komen, niet los.

Bepaal voor elk NIEUW item (N...) precies één actie:
- "dubbel": het is DEZELFDE zaak als een bestaand item (E...) op dezelfde datum, ook met een andere titel
  (bv. een herinnering of wijziging van dezelfde afspraak, dezelfde vlucht, dezelfde boeking). doel = dat
  E-nummer. aanvulling = concrete nieuwe informatie die nog niet in het bestaande item staat (nieuwe tijd,
  gate, adres, boekingsnummer, bedrag), in één korte zin; anders "".
- "hoort_bij": iets wat je moet meenemen, doen of regelen VOOR een afspraak/activiteit/reis op DEZELFDE
  datum (bestaand E-item of nieuw N-item). doel = dat nummer. aanvulling = "". Een nieuw item met een
  eigen tijd is NOOIT "hoort_bij".
- "los": het hoort nergens bij. doel = "", aanvulling = "".
Twijfel je bij "dubbel", kies dan "hoort_bij" of "los".

Bestaande items in de agenda (nummer | datum | tijd | titel: notitie; ingesprongen = hoort al bij het
item erboven):
{existing}

Nieuwe items uit de mail "{subject}" (nummer | datum | tijd | soort | titel: details „citaat”):
{new}

Geef voor ELK nieuw item (N0 t/m N{last}) een regel terug.
"""
app.LINK_PROMPT = LINK_PROMPT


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
    if not found:
        return True
    return any(da == d.day and mo == d.month and (y is None or y == d.year) for da, mo, y in found)


def excluded(sender: str) -> bool:
    s = sender.lower()
    return any(x in s for x in EXCLUDE_FROM)


def fetch_new(con) -> list[dict]:
    since = (app.today() - timedelta(days=app.LOOKBACK_DAYS)).strftime("%d-%b-%Y")
    out, seen = [], set()
    with imaplib.IMAP4_SSL(app.IMAP_HOST, app.IMAP_PORT) as M:
        M.login(app.IMAP_USER, app.IMAP_PASSWORD)
        for line in M.list()[1]:
            line = line.decode(errors="replace")
            if SKIP_FOLDER_FLAGS.search(line.split(")")[0]):
                continue
            mm = re.search(r'"([^"]+)"$', line) or re.search(r"(\S+)$", line)
            folder = mm.group(1)
            if folder.lower() in ("trash", "spam", "junk", "sent", "sent items", "drafts"):
                continue
            if M.select(f'"{folder}"', readonly=True)[0] != "OK":
                continue
            for num in M.search(None, f"(SINCE {since})")[1][0].split():
                hdr = M.fetch(num, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM)])")[1][0][1]
                h = email.message_from_bytes(hdr)
                sender = app._decode(h.get("From"))
                msgid = (h.get("Message-ID") or "").strip()
                if excluded(sender) or (msgid and (msgid in seen or con.execute(
                        "SELECT 1 FROM messages WHERE msgid=?", (msgid,)).fetchone())):
                    continue
                raw = M.fetch(num, "(BODY.PEEK[])")[1][0][1]
                msg = email.message_from_bytes(raw)
                msgid = msgid or hashlib.sha1(raw).hexdigest()
                if msgid in seen or con.execute("SELECT 1 FROM messages WHERE msgid=?", (msgid,)).fetchone():
                    continue
                seen.add(msgid)
                try:
                    sent = parsedate_to_datetime(msg.get("Date")).astimezone(TZ)
                except Exception:
                    sent = datetime.now(TZ)
                out.append({"msgid": msgid, "subject": " ".join(app._decode(msg.get("Subject")).split()),
                            "sender": sender, "sent": sent, "body": app.body_text(msg), "link": "",
                            "folder": folder})
    return out


def extract(m: dict) -> list[dict]:
    sent = m["sent"]
    prompt = PROMPT.format(sent=f"{app.nl_date(sent.date())} {sent:%H:%M}", calendar=app.calendar_table(sent.date()),
                           sender=m["sender"], subject=m["subject"], body=m["body"])
    items = app._llm(prompt, schema=SCHEMA, name="prive_items").get("items", [])
    flat = " ".join(m["body"].split()).lower() + " " + m["subject"].lower()
    kept = []
    for it in items:
        dt = " ".join((it.get("datum_tekst") or "").split()).lower()
        if not dt or dt not in flat:      # guard against invented dates
            log.info("skip '%s' %s: date text %r not in the mail", it.get("titel"), it.get("datum"), dt)
            continue
        if not date_matches(it.get("datum") or "", dt):
            log.info("skip '%s' %s: date does not match the quoted %r", it.get("titel"), it.get("datum"), dt)
            continue
        kept.append(it)
    items = kept
    for it in items:
        loc = (it.get("locatie") or "").strip()
        if loc and loc.lower() not in (it.get("details") or "").lower():
            it["details"] = f"{(it.get('details') or '').strip()}\n📍 {loc}".strip()
    return items


def run_once() -> None:
    con = app.db()
    msgs = sorted(fetch_new(con), key=lambda m: m["sent"])
    log.info("%d new message(s)", len(msgs))
    holder = [None]

    def cal_get():
        holder[0] = holder[0] or app.get_calendar()
        return holder[0]

    for m in msgs:
        fresh = datetime.now(TZ) - m["sent"] <= timedelta(hours=app.NOTIFY_MAX_AGE_HOURS)
        try:
            items = app.clean_items(extract(m))
        except Exception as e:
            log.error("LLM failed for '%s': %s (will retry next run)", m["subject"], e)
            continue
        try:
            links = app.link_items(con, items, m["subject"])
            lines, updated, touched = app.store_items(con, items, links, m, "")
            for d in sorted(touched):
                app.render_date(con, cal_get, d)
        except Exception as e:
            con.rollback()
            log.exception("calendar update failed for '%s' (will retry next run): %s", m["subject"], e)
            continue
        if (lines or updated) and fresh:
            title = " + ".join(x for x in (f"{len(lines)} nieuw" if lines else "",
                                           f"{len(updated)} aangevuld" if updated else "") if x)
            app.notify(f"Agenda: {title}", f"{m['subject']}\n" + "\n".join(lines + [f"➕ {u}" for u in updated]))
        con.execute("INSERT OR REPLACE INTO messages VALUES (?,?,?,?)",
                    (m["msgid"], m["subject"], datetime.now(TZ).isoformat(), len(lines)))
        con.commit()
        log.info("'%s' [%s]: %d nieuw, %d aangevuld", m["subject"], m["folder"], len(lines), len(updated))
    if factuur.enabled():
        try:
            factuur.run(con)
        except Exception:
            log.exception("factuur run failed (will retry next run)")


def main() -> None:
    if "--facturen-sinds" in sys.argv:   # one-off backfill, no pushes: --facturen-sinds 2026-01-01 [--limit N]
        since = date.fromisoformat(sys.argv[sys.argv.index("--facturen-sinds") + 1])
        limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else 0
        factuur.run(app.db(), since=since, notify=False, limit=limit)
        return
    once = "--once" in sys.argv
    while True:
        try:
            run_once()
        except Exception:
            log.exception("run failed")
        if once:
            break
        time.sleep(app.INTERVAL_MINUTES * 60)


if __name__ == "__main__":
    main()
