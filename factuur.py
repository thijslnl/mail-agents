"""Facturen uit privémail -> Seafile: <SEAFILE_DIR>/<jaar>/Factuur <Bedrijf> <YYYY-MM-DD>.<ext>

Used by priveagent.py (same env, same IMAP account, same EXCLUDE_FROM). Per mail:
  1. cheap pre-filter on the headers + BODYSTRUCTURE (invoice words in the subject, or a PDF attached);
  2. the LLM gets the mail text, the attachments (name + start of the PDF text) and the download-ish links,
     and says which of them are invoices, from which company, with which invoice date;
  3. the file is taken from the attachment, or downloaded from the link (only https, only public hosts,
     only if it really is a PDF; a link behind a login gives an ntfy message instead);
  4. uploaded with a Seafile library API token (only that one library), never twice (sha256).

Settings (.env.prive): SEAFILE_URL, SEAFILE_TOKEN, SEAFILE_DIR (default /), FACTUUR_LOOKBACK_DAYS,
FACTUUR_LOCAL_DIR (test: write files there instead of Seafile).
"""
from __future__ import annotations

import email
import hashlib
import imaplib
import ipaddress
import os
import re
import socket
import tempfile
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse

import certifi
import requests
import urllib3
from bs4 import BeautifulSoup

import app
import socialschools
import mailsafety
from app import E, TZ, log

SEAFILE_URL = E("SEAFILE_URL", "").rstrip("/")
SEAFILE_TOKEN = E("SEAFILE_TOKEN", "")
SEAFILE_DIR = "/" + E("SEAFILE_DIR", "/").strip("/")
LOOKBACK = int(E("FACTUUR_LOOKBACK_DAYS", str(app.LOOKBACK_DAYS)))
LOCAL_DIR = E("FACTUUR_LOCAL_DIR", "")
MAX_FILE = 25 * 1024 * 1024
MAX_PER_MAIL = 5
# a stored PDF must look like an invoice by itself, whatever the LLM was told by the mail
INVOICE_TEXT = re.compile(r"factu|invoice|rechnung|receipt|kwitantie|kassabon|btw|vat\b|ust|totaal|total|"
                          r"te betalen|amount|bedrag", re.I)
FILE_EXT = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png", "image/heic": "heic"}

KEYWORDS = re.compile(r"factu|invoice|rekening|receipt|kwitantie|betaalbewijs|aankoopbewijs|nota\b|"
                      r"rechnung|facture|creditnota|ontvangstbewijs|bon\b|bonnetje", re.I)
LINK_WORDS = re.compile(r"factu|invoice|rekening|receipt|pdf|download|bekijk|view|nota\b|bon\b", re.I)
INVOICE_LINK = re.compile(r"factu|invoice|receipt|pdf|download", re.I)
LINK_SKIP = re.compile(r"afmeld|unsubscribe|uitschrijv|privacy|voorwaarden|terms|cookie|facebook|instagram|"
                       r"linkedin|twitter|youtube|app ?store|google play|mailto:|tel:", re.I)


def enabled() -> bool:
    return bool(LOCAL_DIR or (SEAFILE_URL and SEAFILE_TOKEN))


def db(con) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS factuur_seen (msgid TEXT PRIMARY KEY, status TEXT, at TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS facturen (sha256 TEXT PRIMARY KEY, path TEXT, bedrijf TEXT, "
                "datum TEXT, msgid TEXT, subject TEXT, at TEXT)")


SCHEMA = {
    "type": "object",
    "properties": {"facturen": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "bron": {"type": "string"},
            "bedrijf": {"type": "string"},
            "factuurdatum": {"type": "string"},
            "datum_tekst": {"type": "string"},
            "achter_login": {"type": "boolean"},
        },
        "required": ["bron", "bedrijf", "factuurdatum", "datum_tekst", "achter_login"]}}},
    "required": ["facturen"],
}

PROMPT = """Je bekijkt een e-mail uit een privémailbox en bepaalt of er een FACTUUR bij zit die bewaard moet
worden: een factuur, creditnota, (kassa)bon, betaalbewijs of receipt van een aankoop, abonnement of dienst,
als bijlage (B...) of als link om de factuur te downloaden/bekijken (L...).
GEEN factuur: offertes, bestel- of verzendbevestigingen zonder factuur, betaalherinneringen zonder
factuurbestand, polissen, jaaropgaven, loonstroken, contracten, tickets/boardingpasses, nieuwsbrieven,
reclame, algemene voorwaarden, logo's/plaatjes in de handtekening.

Geef per factuur:
- bron: het nummer van de bijlage (B0, B1, ...) of de link (L0, L1, ...) met de factuur. Zit dezelfde
  factuur er als bijlage én als link bij, kies de bijlage. Elke factuur maar één keer.
- bedrijf: de naam van het bedrijf dat de factuur stuurt, kort en zoals mensen het noemen ("Coolblue",
  "Vattenfall", "Gemeente Utrecht"), zonder B.V./N.V./Ltd en zonder slogans.
- factuurdatum: de datum van de factuur als YYYY-MM-DD (factuurdatum of datum van de aankoop/betaling,
  NIET de vervaldatum). Onbekend: "".
- datum_tekst: die datum LETTERLIJK zoals hij in de mail of in de bijlage staat; "" als onbekend.
- achter_login: true als de link naar een portaal/account gaat waar je moet inloggen ("log in op Mijn ...
  om je factuur te bekijken"), false voor een bijlage of een directe downloadlink.
Geen factuur in deze mail: een lege lijst.

{fence_rule}

{mail}
"""


# ---------------------------------------------------------------- mail parts
def attachments(msg) -> list[dict]:
    out = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        name = app._decode(part.get_filename()) if part.get_filename() else ""
        ctype = part.get_content_type()
        if ctype == "application/octet-stream" and name.lower().endswith(".pdf"):
            ctype = "application/pdf"
        if ctype not in FILE_EXT or (ctype != "application/pdf" and not name):
            continue  # inline images without a name are logos
        data = part.get_payload(decode=True) or b""
        if not data or len(data) > MAX_FILE or (ctype.startswith("image/") and len(data) < 30_000):
            continue  # tiny images are logos/icons
        out.append({"name": name or "bijlage.pdf", "ctype": ctype, "data": data,
                    "text": file_text(data) if ctype == "application/pdf" else ""})
    return out


def file_text(data: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        return socialschools.pdf_text(f.name)


def links(msg) -> list[dict]:
    out, seen = [], set()
    for part in msg.walk():
        if part.get_content_type() != "text/html":
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        html = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
            href, text = a["href"].strip(), " ".join(a.get_text(" ", strip=True).split())
            if not href.startswith(("http://", "https://")) or href in seen:
                continue
            if LINK_SKIP.search(text) or LINK_SKIP.search(href) or not (LINK_WORDS.search(text) or LINK_WORDS.search(href)):
                continue
            seen.add(href)
            out.append({"text": text[:80] or "(geen tekst)", "url": href})
    return out[:15]


# ---------------------------------------------------------------- downloads
def public_ip(host: str) -> str | None:
    """Resolve once; the address is only usable if EVERY address of the host is public (no LAN, no localhost)."""
    try:
        ips = [i[4][0] for i in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)]
    except OSError:
        return None
    if not ips or not all(ipaddress.ip_address(ip).is_global for ip in ips):
        return None
    return next((ip for ip in ips if ":" not in ip), ips[0])


def _get(url: str, ip: str):
    """GET over TLS to exactly this IP (the one that was checked), certificate checked for the host name."""
    u = urlparse(url)
    pool = urllib3.HTTPSConnectionPool(ip, u.port or 443, server_hostname=u.hostname, assert_hostname=u.hostname,
                                       cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(),
                                       timeout=urllib3.Timeout(connect=15, read=30), retries=False)
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    return pool.urlopen("GET", path, redirect=False, preload_content=False,
                        headers={"Host": u.netloc.split("@")[-1], "User-Agent": "Mozilla/5.0 (factuur-agent)"})


def download(url: str) -> tuple[bytes, str] | None:
    """Follow redirects by hand (every hop must be https to a public host, and the connection goes to the
    address that was checked, so a DNS answer cannot change in between); return (data, ctype) for a PDF."""
    for _ in range(8):
        u = urlparse(url)
        ip = public_ip(u.hostname) if u.scheme == "https" and u.hostname else None
        if not ip:
            log.info("factuur: link skipped (not https/public): %s", u.hostname)
            return None
        r = _get(url, ip)
        try:
            if r.status in (301, 302, 303, 307, 308):
                url = urljoin(url, r.headers.get("Location", ""))
                continue
            if r.status != 200:
                return None
            data = b""
            for chunk in r.stream(64 * 1024):
                data += chunk
                if len(data) > MAX_FILE:
                    return None
        finally:
            r.release_conn()
        return (data, "application/pdf") if data[:5] == b"%PDF-" else None
    return None


# ---------------------------------------------------------------- Seafile
def _sf(method: str, path: str, **kw):
    r = requests.request(method, f"{SEAFILE_URL}/api/v2.1/via-repo-token/{path}", timeout=60,
                         headers={"Authorization": f"Token {SEAFILE_TOKEN}"}, **kw)
    return r


def _listdir(d: str) -> dict[str, int] | None:
    """name -> size (files) / -1 (folders); None if the folder does not exist."""
    r = _sf("GET", "dir/", params={"path": d})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return {x["name"]: (x.get("size", 0) if x.get("type") == "file" else -1) for x in r.json().get("dirent_list", [])}


def _ensure_dir(d: str) -> dict[str, int]:
    names = _listdir(d)
    if names is not None:
        return names
    parent = os.path.dirname(d.rstrip("/")) or "/"
    if os.path.basename(d.rstrip("/")) not in _ensure_dir(parent):
        _sf("POST", "dir/", params={"path": d}, data={"operation": "mkdir"}).raise_for_status()
    return {}


def _already_there(d: str, existing: dict[str, int], data: bytes) -> str:
    """A file of the same size whose content is identical (e.g. saved by hand) -> its name."""
    sha = hashlib.sha256(data).digest()
    for name, size in existing.items():
        if size != len(data):
            continue
        r = _sf("GET", "download-link/", params={"path": f"{d}/{name}"})
        if not r.ok:
            continue
        u = urlparse(r.json())
        got = requests.get(f"{SEAFILE_URL}{u.path}", timeout=60)
        if got.ok and hashlib.sha256(got.content).digest() == sha:
            return name
    return ""


def _unique(name: str, existing) -> str:
    stem, ext = os.path.splitext(name)
    n, out = 2, name
    while out in existing:
        out, n = f"{stem} ({n}){ext}", n + 1
    return out


def save(year: str, name: str, data: bytes) -> tuple[str, bool]:
    """Returns (path, new); new=False when the identical file was already in the folder."""
    d = f"{SEAFILE_DIR.rstrip('/')}/{year}"
    if LOCAL_DIR:
        local = os.path.join(LOCAL_DIR, d.strip("/"))
        os.makedirs(local, exist_ok=True)
        name = _unique(name, set(os.listdir(local)))
        with open(os.path.join(local, name), "wb") as f:
            f.write(data)
        return f"{d}/{name}", True
    existing = _ensure_dir(d)
    same = _already_there(d, existing, data)
    if same:
        return f"{d}/{same}", False
    name = _unique(name, existing)
    r = _sf("GET", "upload-link/", params={"path": d})
    r.raise_for_status()
    # the link points at the public SERVICE_URL; upload over the LAN instead
    up = urlparse(r.json())
    url = f"{SEAFILE_URL}{up.path}?ret-json=1"
    requests.post(url, timeout=120, files={"file": (name, data)},
                  data={"parent_dir": d, "replace": "0"}).raise_for_status()
    return f"{d}/{name}", True


# ---------------------------------------------------------------- per mail
def clean_name(s: str) -> str:
    s = re.sub(r"\b(B\.?V\.?|N\.?V\.?|Ltd\.?|GmbH|Inc\.?|BV|NV|VOF|v\.o\.f\.)\s*$", "", s.strip(), flags=re.I)
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", s)
    return " ".join(s.split()).strip(" .,-")[:40] or "Onbekend"


def _date(it: dict, texts: str, sent: datetime) -> date:
    date_matches = app.date_matches
    dt = " ".join((it.get("datum_tekst") or "").split()).lower()
    try:
        d = date.fromisoformat((it.get("factuurdatum") or "").strip())
    except ValueError:
        return sent.date()
    if dt and dt in texts and date_matches(d.isoformat(), dt) and d <= sent.date() + timedelta(days=31):
        return d
    log.info("factuur: date %s / %r not confirmed, using the mail date", d, dt)
    return sent.date()


def handle(con, m: dict, msg, fresh: bool) -> list[str]:
    """Returns the lines for the push message."""
    warn = app.check_sender(msg, m["subject"])
    if warn is None:
        return []
    m["warn"] = warn
    atts, lnks = attachments(msg), links(msg)
    if not atts and not lnks:
        return []
    body = app.body_text(msg)
    sent = m["sent"]
    bijlagen = "\n".join(f"B{i} | {a['name']} | {a['ctype']} | {len(a['data']) // 1024} kB | "
                         f"{' '.join(a['text'].split())[:1200]}" for i, a in enumerate(atts)) or "(geen)"
    links_txt = "\n".join(f"L{i} | {x['text']} | {urlparse(x['url']).hostname}" for i, x in enumerate(lnks)) or "(geen)"
    prompt = PROMPT.format(fence_rule=mailsafety.FENCE_RULE, mail=mailsafety.fence(
        f"Van: {m['sender']}\nOnderwerp: {m['subject']}\nVerzonden: {sent:%Y-%m-%d %H:%M}\n\n"
        f"Bijlagen (nummer | bestandsnaam | type | grootte | begin van de tekst):\n{bijlagen}\n\n"
        f"Links (nummer | linktekst | domein):\n{links_txt}\n\nBericht:\n{body[:8000]}"))
    found = app._llm(prompt, schema=SCHEMA, name="facturen").get("facturen", [])
    log.info("factuur: '%s' (%s): %d attachment(s), %d link(s) -> %s", m["subject"], m["sender"], len(atts),
             len(lnks), [(x.get("bron"), x.get("bedrijf"), x.get("factuurdatum")) for x in found] or "no invoice")
    texts = " ".join((body + " " + m["subject"] + " " + " ".join(a["text"] for a in atts)).split()).lower()
    lines, used = [], set()
    if m.get("warn"):
        lines.append(m["warn"])
    for it in found[:MAX_PER_MAIL]:
        src = (it.get("bron") or "").strip().upper()
        if src in used:
            continue
        used.add(src)
        bedrijf = clean_name(it.get("bedrijf") or "")
        file = None
        if re.fullmatch(r"B\d+", src) and int(src[1:]) < len(atts):
            a = atts[int(src[1:])]
            if a["ctype"] == "application/pdf" and not INVOICE_TEXT.search(a["text"]):
                log.info("factuur: %s attachment %s has no invoice words in it, skipped", bedrijf, a["name"])
                continue
            if a["ctype"] != "application/pdf" and m.get("warn"):
                log.info("factuur: image %s from an unverified sender, skipped", a["name"])
                continue
            file = (a["data"], a["ctype"])
        elif re.fullmatch(r"L\d+", src) and int(src[1:]) < len(lnks):
            url = lnks[int(src[1:])]["url"]
            # the chosen link first, then the other invoice-looking links of this mail (often one is a portal,
            # another the direct PDF)
            tries = [url] + [x["url"] for x in lnks if x["url"] != url and INVOICE_LINK.search(x["text"])]
            got = None
            for u in tries:
                try:
                    got = download(u)
                except Exception as e:
                    log.info("factuur: download failed for %s: %s", bedrijf, e)
                if got:
                    break
            if got and not INVOICE_TEXT.search(file_text(got[0])):
                log.info("factuur: PDF behind the %s link has no invoice words in it, skipped", bedrijf)
                got = None
            if got:
                file = (got[0], got[1])
            else:
                log.info("factuur: %s link is no direct PDF (login=%s)", bedrijf, it.get("achter_login"))
                if fresh:
                    lines.append(f"🔒 {bedrijf}: niet automatisch op te halen, download hem zelf via de mail "
                                 f"({mailsafety.host(url)})")
                continue
        else:
            log.info("factuur: unknown source %r in '%s'", src, m["subject"])
            continue
        data, ctype = file
        sha = hashlib.sha256(data).hexdigest()
        if con.execute("SELECT 1 FROM facturen WHERE sha256=?", (sha,)).fetchone():
            log.info("factuur: %s already saved (same file)", bedrijf)
            continue
        d = _date(it, texts, sent)
        ext = FILE_EXT[ctype]           # only these types get this far: never .exe/.html from a mail
        path, new = save(str(d.year), f"Factuur {bedrijf} {d.isoformat()}.{ext}", data)
        con.execute("INSERT INTO facturen VALUES (?,?,?,?,?,?,?)",
                    (sha, path, bedrijf, d.isoformat(), m["msgid"], m["subject"], datetime.now(TZ).isoformat()))
        con.commit()
        if not new:
            log.info("factuur: %s was already in Seafile as %s", bedrijf, path)
            continue
        log.info("factuur: saved %s (from '%s')", path, m["subject"])
        lines.append(f"🧾 {path}")
    return lines


# ---------------------------------------------------------------- IMAP scan
def run(con, since: date | None = None, notify: bool = True, limit: int = 0) -> None:
    db(con)
    since = since or (app.today() - timedelta(days=LOOKBACK))
    from priveagent import SKIP_FOLDER_FLAGS, excluded
    todo = []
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
            nums = M.search(None, f"(SINCE {since:%d-%b-%Y})")[1][0].split()
            for num in nums:
                typ, data = M.fetch(num, "(BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT)])")
                if typ != "OK":
                    continue
                struct = b" ".join(x[0] if isinstance(x, tuple) else x for x in data if x).decode(errors="replace")
                hdr = next((x[1] for x in data if isinstance(x, tuple)), b"")
                h = email.message_from_bytes(hdr)
                msgid = (h.get("Message-ID") or "").strip() or f"{folder}:{num.decode()}"
                sender, subject = app._decode(h.get("From")), " ".join(app._decode(h.get("Subject")).split())
                if con.execute("SELECT 1 FROM factuur_seen WHERE msgid=?", (msgid,)).fetchone() \
                        or any(t[1] == msgid for t in todo):
                    continue
                if excluded(sender):
                    status = "excluded"
                elif KEYWORDS.search(subject) or re.search(r'"application" "(pdf|octet-stream)"', struct, re.I):
                    todo.append((folder, num, msgid, sender, subject))
                    continue
                else:
                    status = "no-match"
                con.execute("INSERT OR REPLACE INTO factuur_seen VALUES (?,?,?)",
                            (msgid, status, datetime.now(TZ).isoformat()))
            con.commit()
        log.info("factuur: %d candidate mail(s) since %s", len(todo), since)
        saved = 0
        for folder, num, msgid, sender, subject in todo[:limit or None]:
            M.select(f'"{folder}"', readonly=True)
            raw = M.fetch(num, "(BODY.PEEK[])")[1][0][1]
            msg = email.message_from_bytes(raw)
            try:
                sent = parsedate_to_datetime(msg.get("Date")).astimezone(TZ)
            except Exception:
                sent = datetime.now(TZ)
            fresh = notify and datetime.now(TZ) - sent <= timedelta(hours=app.NOTIFY_MAX_AGE_HOURS)
            m = {"msgid": msgid, "sender": sender, "subject": subject, "sent": sent}
            try:
                lines = handle(con, m, msg, fresh)
            except Exception as e:
                con.rollback()
                log.error("factuur: failed for '%s': %s (will retry next run)", subject, e)
                continue
            con.execute("INSERT OR REPLACE INTO factuur_seen VALUES (?,?,?)",
                        (msgid, "done", datetime.now(TZ).isoformat()))
            con.commit()
            saved += sum(1 for x in lines if x.startswith("🧾"))
            done = [x for x in lines if x.startswith(("🧾", "🔒"))]
            if done and fresh:
                title = "Factuur opgeslagen" if all(x.startswith("🧾") for x in done) else "Factuur"
                app.notify(("⚠️ " if lines[0].startswith("⚠️") else "") + title, f"{subject}\n" + "\n".join(lines))
        log.info("factuur: %d file(s) saved", saved)
