"""Social Schools webapp client: fetch attachments (PDFs) of posts that the e-mail only links to.

Auth: OpenID Connect authorization-code + PKCE against login.socialschools.eu (public client
"eu.socialschools.webapp", same as the webapp). No refresh token is issued, so when the API answers
401/403 we run the authorize flow again: the identity-server session cookie usually makes that silent,
otherwise we post the login form. Token + cookies are kept in /data/ss_session.json (chmod 600).

Polite by design: ~1 request/second, a descriptive User-Agent, only the posts list (no per-post detail
calls, so no "seen" statistics) and only the attachments of mails we are processing.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
import subprocess
import tempfile
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import requests

log = logging.getLogger("schoolagent.ss")

SSO = "https://login.socialschools.eu"
API = "https://api.socialschools.eu/api/v1/"
CLIENT_ID = "eu.socialschools.webapp"
REDIRECT = "https://app.socialschools.eu/callback.html"
SCOPE = "openid SocsWebApi"
UA = "schoolagent/0.2 (personal calendar sync for one parent; python-requests)"
MEDIA_DOCUMENT = 3          # media.type: 1 image, 2 video, 3 document
PAGE_SIZE = 30
MAX_PAGES = 3               # never walk further back than ~90 posts
MAX_TEXT_CHARS = 15000      # per attachment, before it goes to the LLM


class SSError(Exception):
    """Short, secret-free reason; used verbatim in the failure push."""


# ---------------------------------------------------------------- schema validation
def _check(obj, spec, path="$"):
    """Tiny structural validator. spec: type, {key: spec} for dicts, [spec] for lists of spec."""
    if isinstance(spec, dict):
        if not isinstance(obj, dict):
            raise SSError(f"onverwacht API-antwoord ({path} is geen object)")
        for k, sub in spec.items():
            if k not in obj:
                raise SSError(f"onverwacht API-antwoord ({path}.{k} ontbreekt)")
            _check(obj[k], sub, f"{path}.{k}")
    elif isinstance(spec, list):
        if not isinstance(obj, list):
            raise SSError(f"onverwacht API-antwoord ({path} is geen lijst)")
        for i, x in enumerate(obj):
            _check(x, spec[0], f"{path}[{i}]")
    elif spec is not None and not isinstance(obj, spec):
        raise SSError(f"onverwacht API-antwoord ({path} heeft type {type(obj).__name__})")


TOKEN_SCHEMA = {"access_token": str, "expires_in": int, "token_type": str}
CURRENT_SCHEMA = {"roles": [{"type": int, "school": {"id": int, "name": str}}]}
POSTS_SCHEMA = {"totalCount": int, "values": [{
    "id": int, "title": str, "created": str,
    "media": [{"id": int, "type": int, "fileName": str, "fullPath": (str, type(None))}]}]}


# ---------------------------------------------------------------- helpers
def _norm(s: str) -> str:
    return " ".join(s.lower().split())


def _slug(s: str, n: int = 60) -> str:
    s = re.sub(r"[^\w\- ]+", "", s, flags=re.UNICODE).strip()
    return re.sub(r"\s+", "-", s)[:n].strip("-") or "bericht"


def _safe_filename(s: str) -> str:
    s = os.path.basename(s.replace("\\", "/"))
    return re.sub(r"[^\w\-. ,()+]+", "_", s, flags=re.UNICODE)[:120] or "bijlage"


def pdf_text(path: str) -> str:
    """Text layer via pypdf; OCR (tesseract, Dutch) only when there is no text layer."""
    try:
        from pypdf import PdfReader
        text = "\n".join((p.extract_text() or "") for p in PdfReader(path).pages)
    except Exception as e:
        log.warning("pypdf failed on %s: %s", os.path.basename(path), e)
        text = ""
    if len(text.strip()) >= 40:
        return text
    log.info("no text layer in %s, trying OCR", os.path.basename(path))
    try:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["pdftoppm", "-r", "200", "-l", "10", "-png", path, f"{tmp}/p"],
                           check=True, capture_output=True, timeout=300)
            parts = []
            for f in sorted(os.listdir(tmp)):
                r = subprocess.run(["tesseract", f"{tmp}/{f}", "-", "-l", "nld"],
                                   capture_output=True, text=True, timeout=300)
                parts.append(r.stdout)
            return "\n".join(parts)
    except Exception as e:
        log.warning("OCR failed on %s: %s", os.path.basename(path), e)
        return text


# ---------------------------------------------------------------- client
class SocialSchools:
    def __init__(self, user: str, password: str, data_dir: str = "/data"):
        self.user, self.password = user, password
        self.data_dir = data_dir
        self.session_file = os.path.join(data_dir, "ss_session.json")
        self.att_dir = os.path.join(data_dir, "attachments")
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "nl"})
        self.token: str | None = None
        self.role_headers: dict = {}
        self.school_name = ""
        self._last = 0.0
        self._posts_cache: list[dict] | None = None
        self._load()

    # -- persistence
    def _load(self):
        try:
            with open(self.session_file) as f:
                st = json.load(f)
            self.token = st.get("access_token")
            self.role_headers = st.get("role_headers") or {}
            self.school_name = st.get("school_name", "")
            for c in st.get("cookies", []):
                self.s.cookies.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("ignoring unreadable Social Schools session file: %s", type(e).__name__)

    def _save(self):
        st = {"access_token": self.token, "role_headers": self.role_headers, "school_name": self.school_name,
              "saved": datetime.now(timezone.utc).isoformat(),
              "cookies": [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                          for c in self.s.cookies if "socialschools.eu" in c.domain]}
        tmp = self.session_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(st, f)
        os.replace(tmp, self.session_file)

    # -- http
    def _throttle(self):
        wait = 1.0 - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def _req(self, method: str, url: str, **kw) -> requests.Response:
        self._throttle()
        try:
            return self.s.request(method, url, timeout=30, **kw)
        except requests.RequestException as e:
            raise SSError(f"netwerkfout ({type(e).__name__})") from None

    # -- auth
    def login(self):
        """Authorization code + PKCE. Silent when the identity-server cookie is still valid."""
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_hex(16)
        q = dict(client_id=CLIENT_ID, redirect_uri=REDIRECT, response_type="code", scope=SCOPE, state=state,
                 code_challenge=challenge, code_challenge_method="S256", response_mode="query")
        url, used_password = f"{SSO}/connect/authorize?{urlencode(q)}", False
        for _ in range(8):
            if url.startswith(REDIRECT):
                break
            r = self._req("GET", url, allow_redirects=False)
            if r.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, r.headers.get("location", ""))
                continue
            host = urlsplit(r.url).netloc
            if host != urlsplit(SSO).netloc:
                raise SSError(f"onverwachte loginpagina op {host} (SSO?)")
            if r.status_code == 200 and "/Account/Login" in r.url and not used_password:
                if not self.user or not self.password:
                    raise SSError("SS_USER/SS_PASSWORD niet ingesteld")
                tok = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', r.text)
                ret = re.search(r'name="ReturnUrl"[^>]*value="([^"]*)"', r.text)
                if not tok or not ret:
                    raise SSError("loginformulier herkend niet meer")
                used_password = True
                r = self._req("POST", r.url, allow_redirects=False, data={
                    "ReturnUrl": html.unescape(ret.group(1)), "Username": self.user, "Password": self.password,
                    "button": "login", "__RequestVerificationToken": tok.group(1)})
                if r.status_code == 200:
                    raise SSError("inloggen geweigerd (wachtwoord gewijzigd?)")
                url = urljoin(SSO, r.headers.get("location", ""))
                continue
            if re.search(r"2fa|mfa|twofactor|verify|otp", urlsplit(r.url).path, re.I):
                raise SSError("tweestapsverificatie gevraagd")
            raise SSError(f"login: onverwacht antwoord {r.status_code} op {urlsplit(r.url).path}")
        qs = parse_qs(urlsplit(url).query)
        if not url.startswith(REDIRECT) or qs.get("state", [""])[0] != state or "code" not in qs:
            raise SSError("login: geen autorisatiecode ontvangen")
        r = self._req("POST", f"{SSO}/connect/token", data=dict(
            grant_type="authorization_code", redirect_uri=REDIRECT, code=qs["code"][0],
            code_verifier=verifier, client_id=CLIENT_ID))
        if r.status_code != 200:
            raise SSError(f"token: HTTP {r.status_code}")
        t = r.json()
        _check(t, TOKEN_SCHEMA)
        self.token = t["access_token"]
        self.role_headers = {}
        log.info("Social Schools login ok (%s)", "met wachtwoord" if used_password else "stil via sessie-cookie")
        self._load_role()
        self._save()

    def _load_role(self):
        r = self._req("GET", API + "useraccounts/current", headers={"Authorization": f"Bearer {self.token}"})
        if r.status_code != 200:
            raise SSError(f"account ophalen: HTTP {r.status_code}")
        cur = r.json()
        _check(cur, CURRENT_SCHEMA)
        if not cur["roles"]:
            raise SSError("account heeft geen rol")
        role = next((x for x in cur["roles"] if x.get("roleTypeDescription") == "Parent"), cur["roles"][0])
        self.role_headers = {"roletypeid": str(role["type"]), "schoolid": str(role["school"]["id"])}
        self.school_name = role["school"].get("displayName") or role["school"]["name"]

    def api(self, path: str, params: dict | None = None, schema=None) -> dict:
        """GET with stored token; re-login once on 401/403 (or when there is no token yet)."""
        for attempt in (1, 2):
            if not self.token or not self.role_headers:
                self.login()
            r = self._req("GET", API + path, params=params,
                          headers={"Authorization": f"Bearer {self.token}", **self.role_headers})
            if r.status_code in (401, 403) and attempt == 1:
                log.info("Social Schools API %d, logging in again", r.status_code)
                self.token = None
                continue
            if r.status_code != 200:
                raise SSError(f"API {path.split('?')[0]}: HTTP {r.status_code}")
            try:
                j = r.json()
            except ValueError:
                raise SSError(f"API {path}: geen JSON") from None
            if schema:
                _check(j, schema)
            return j
        raise SSError("API blijft toegang weigeren")

    # -- features
    def health_check(self) -> str:
        j = self.api("communityposts", {"offset": 0, "limit": 1, "filterType": 0}, POSTS_SCHEMA)
        return f"{j['totalCount']} berichten zichtbaar"

    def _posts(self, page: int) -> list[dict]:
        j = self.api("communityposts", {"offset": page * PAGE_SIZE, "limit": PAGE_SIZE, "filterType": 0},
                     POSTS_SCHEMA)
        return j["values"]

    def find_post(self, subject: str, sent: datetime) -> dict | None:
        """Match on title (mail subject = '<school> - <title>', may be truncated) and created ±1 day."""
        if self.school_name and subject.startswith(self.school_name + " - "):
            subj = subject[len(self.school_name) + 3:]
        else:
            subj = re.sub(r"^.*? - ", "", subject, count=1)
        subj = _norm(subj)
        sent_d = sent.astimezone(timezone.utc).date()
        if self._posts_cache is None:
            self._posts_cache = []
        for page in range(MAX_PAGES):
            if len(self._posts_cache) <= page * PAGE_SIZE:
                self._posts_cache.extend(self._posts(page))
            window = self._posts_cache[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
            for p in window:
                try:
                    created = datetime.fromisoformat(p["created"].replace("Z", "+00:00")).date()
                except ValueError:
                    continue
                t = _norm(p["title"])
                if abs((created - sent_d).days) <= 1 and t and (t == subj or t.startswith(subj) or subj.startswith(t)):
                    return p
            if not window or len(window) < PAGE_SIZE:
                break
            oldest = min(datetime.fromisoformat(p["created"].replace("Z", "+00:00")).date() for p in window)
            if oldest < sent_d - timedelta(days=1):
                break          # we are already past the mail's date
        return None

    def download(self, url: str, dest: str):
        # urllib, not requests: urllib3 upper-cases %-escapes and that breaks the CloudFront signature
        self._throttle()
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read(50 * 1024 * 1024 + 1)
        except Exception as e:
            raise SSError(f"bijlage downloaden mislukt ({type(e).__name__})") from None
        if len(data) > 50 * 1024 * 1024:
            raise SSError("bijlage groter dan 50 MB")
        tmp = dest + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)

    def attachments_for(self, subject: str, sent: datetime) -> list[dict]:
        """Returns [{name, path, text}] for the document attachments of the matching post.
        Raises SSError when the connection itself fails; returns [] when no post/attachment matches."""
        post = self.find_post(subject, sent)
        if not post:
            log.info("no Social Schools post matches '%s'", subject)
            return []
        docs = [m for m in post["media"] if m["type"] == MEDIA_DOCUMENT and m.get("fullPath")]
        if not docs:
            log.info("post #%s has no document attachments", post["id"])
            return []
        created = post["created"][:10]
        folder = os.path.join(self.att_dir, f"{created}_{_slug(post['title'])}")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        out = []
        for m in docs:
            name = _safe_filename(m["fileName"])
            path = os.path.join(folder, name)
            if not os.path.exists(path):
                self.download(m["fullPath"], path)
                log.info("downloaded attachment %s (%d kB)", name, os.path.getsize(path) // 1024)
            if name.lower().endswith(".pdf"):
                text = pdf_text(path)
            elif name.lower().endswith(".txt"):
                text = open(path, errors="replace").read()
            else:
                text = ""
                log.info("attachment %s: no text extraction for this file type", name)
            text = re.sub(r"[ \t\xa0]+", " ", text)
            text = re.sub(r"\n\s*\n+", "\n\n", text).strip()[:MAX_TEXT_CHARS]
            out.append({"name": m["fileName"], "path": path, "text": text})
        return out
