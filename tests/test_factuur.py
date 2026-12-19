"""Invoices: mail parsing, download guard, Seafile naming, and the per-mail flow with the LLM mocked."""
from datetime import datetime
from email.message import EmailMessage

import pytest

import app
import factuur
import mailsafety

PDF = b"%PDF-1.4 fake invoice"


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DB_PATH", str(tmp_path / "state.db"))
    c = app.db()
    factuur.db(c)
    return c


@pytest.fixture(autouse=True)
def private_policy(monkeypatch):
    monkeypatch.setattr(app, "SENDER_DOMAINS", [])
    monkeypatch.setattr(app, "UNVERIFIED_SENDER", "warn")
    monkeypatch.setattr(mailsafety, "AUTHSERV_ID", {"mx.example.net"})
    monkeypatch.setattr(factuur, "file_text", lambda data: "FACTUUR Factuurdatum: 01-12-2026 Totaal € 12,50")


def mail(verified=True, pdf=PDF, html=""):
    m = EmailMessage()
    m["From"] = "Coolblue <factuur@coolblue.nl>"
    m["Subject"] = "Je factuur"
    m["Authentication-Results"] = ('mx.example.net; dmarc=pass header.from="coolblue.nl"' if verified
                                   else 'mx.example.net; dmarc=fail header.from="coolblue.nl"')
    m.set_content("Hierbij je factuur van 1 december 2026.")
    if html:
        m.add_alternative(html, subtype="html")
    if pdf:
        m.add_attachment(pdf, maintype="application", subtype="pdf", filename="factuur-123.pdf")
    m.add_attachment(b"\x89PNG" + b"0" * 100, maintype="image", subtype="png", filename="logo.png")
    return m


def meta():
    return {"msgid": "<f1@test>", "sender": "Coolblue <factuur@coolblue.nl>", "subject": "Je factuur",
            "sent": datetime(2026, 12, 2, 9, 0, tzinfo=app.TZ)}


def llm_says(*facturen):
    return lambda prompt, model=None, schema=None, name="": {"facturen": [
        dict({"bron": "B0", "bedrijf": "Coolblue B.V.", "factuurdatum": "2026-12-01", "datum_tekst": "01-12-2026",
              "achter_login": False}, **f) for f in facturen]}


@pytest.fixture
def saved(monkeypatch):
    out = []
    monkeypatch.setattr(factuur, "save", lambda year, name, data: (out.append((year, name, data)) or (f"/F/{year}/{name}", True)))
    return out


# ---------------------------------------------------------------- parsing
def test_attachments_skip_small_logos():
    names = [a["name"] for a in factuur.attachments(mail())]
    assert names == ["factuur-123.pdf"]


def test_links_keep_invoice_links_and_drop_unsubscribe():
    html = ('<a href="https://shop.example/invoice/1.pdf">Download factuur</a>'
            '<a href="https://shop.example/unsubscribe">Afmelden</a>'
            '<a href="mailto:x@shop.example">factuur vragen</a><a href="https://shop.example/">Home</a>')
    assert [x["url"] for x in factuur.links(mail(pdf=None, html=html))] == ["https://shop.example/invoice/1.pdf"]


@pytest.mark.parametrize("raw,clean", [("Coolblue B.V.", "Coolblue"), ("Acme Electronics BV", "Acme Electronics"),
                                       ("A/B: C*D?", "A B C D"), ("", "Onbekend")])
def test_company_name_is_safe_as_file_name(raw, clean):
    assert factuur.clean_name(raw) == clean


def test_unique_name():
    assert factuur._unique("Factuur X 2026-12-01.pdf", {"Factuur X 2026-12-01.pdf": 1,
                                                        "Factuur X 2026-12-01 (2).pdf": 1}) == "Factuur X 2026-12-01 (3).pdf"


# ---------------------------------------------------------------- download guard
def resolver(table, calls=None):
    def getaddrinfo(host, port, *a, **k):
        if calls is not None:
            calls.append(host)
        answer = table[host]
        answer = answer.pop(0) if isinstance(answer, list) else answer
        return [(None, None, None, None, (ip, 0)) for ip in answer.split(",")]
    return getaddrinfo


class Resp:
    def __init__(self, status, location="", body=b""):
        self.status, self.headers, self.body = status, {"Location": location}, body

    def stream(self, n):
        yield self.body

    def release_conn(self):
        pass


def test_download_refuses_http_and_private_hosts(monkeypatch):
    monkeypatch.setattr(factuur.socket, "getaddrinfo", resolver({"shop.example": "93.184.216.34",
                                                                 "router.local": "192.168.1.10",
                                                                 "mixed.example": "93.184.216.34,127.0.0.1"}))
    monkeypatch.setattr(factuur, "_get", lambda url, ip: pytest.fail("must not connect"))
    assert factuur.download("http://shop.example/f.pdf") is None
    assert factuur.download("https://router.local/f.pdf") is None
    assert factuur.download("https://mixed.example/f.pdf") is None     # one private answer is enough to refuse


def test_download_connects_to_the_address_that_was_checked(monkeypatch):
    # DNS rebinding: first answer public, a second lookup would give the LAN; there must be no second lookup
    calls, used = [], []
    monkeypatch.setattr(factuur.socket, "getaddrinfo",
                        resolver({"shop.example": ["93.184.216.34", "192.168.1.10"]}, calls))
    monkeypatch.setattr(factuur, "_get", lambda url, ip: used.append(ip) or Resp(200, body=PDF))
    assert factuur.download("https://shop.example/f.pdf") == (PDF, "application/pdf")
    assert calls == ["shop.example"] and used == ["93.184.216.34"]


def test_download_follows_redirects_but_checks_every_hop(monkeypatch):
    monkeypatch.setattr(factuur.socket, "getaddrinfo", resolver({"shop.example": "93.184.216.34",
                                                                 "internal.example": "10.0.0.5"}))
    hops = {"https://shop.example/f": Resp(302, "https://internal.example/f.pdf"),
            "https://shop.example/ok": Resp(200, body=PDF), "https://shop.example/html": Resp(200, body=b"<html>"),
            "https://shop.example/r": Resp(301, "/ok")}
    monkeypatch.setattr(factuur, "_get", lambda url, ip: hops[url])
    assert factuur.download("https://shop.example/f") is None          # redirect into the LAN
    assert factuur.download("https://shop.example/ok") == (PDF, "application/pdf")
    assert factuur.download("https://shop.example/r") == (PDF, "application/pdf")   # relative redirect
    assert factuur.download("https://shop.example/html") is None       # login page, not a PDF


def test_pinned_request_keeps_host_name_for_tls(monkeypatch):
    seen = {}

    class Pool:
        def __init__(self, host, port, **kw):
            seen.update(kw, host=host, port=port)

        def urlopen(self, method, path, **kw):
            seen.update(path=path, headers=kw["headers"], redirect=kw["redirect"])
            return Resp(200)
    monkeypatch.setattr(factuur.urllib3, "HTTPSConnectionPool", Pool)
    factuur._get("https://shop.example/a/f.pdf?id=1", "93.184.216.34")
    assert seen["host"] == "93.184.216.34" and seen["port"] == 443
    assert seen["server_hostname"] == seen["assert_hostname"] == "shop.example"
    assert seen["cert_reqs"] == "CERT_REQUIRED" and seen["redirect"] is False
    assert seen["path"] == "/a/f.pdf?id=1" and seen["headers"]["Host"] == "shop.example"


# ---------------------------------------------------------------- per mail
def test_invoice_from_attachment_is_saved_once(con, saved, monkeypatch):
    monkeypatch.setattr(app, "_llm", llm_says({}, {"bron": "B7"}))     # B7 does not exist: ignored
    lines = factuur.handle(con, meta(), mail(), fresh=True)
    assert saved == [("2026", "Factuur Coolblue 2026-12-01.pdf", PDF)]
    assert lines == ["🧾 /F/2026/Factuur Coolblue 2026-12-01.pdf"]
    assert factuur.handle(con, meta(), mail(), fresh=True) == []        # same file again: sha256 known
    assert len(saved) == 1


def test_unconfirmed_date_falls_back_to_the_mail_date(con, saved, monkeypatch):
    monkeypatch.setattr(app, "_llm", llm_says({"factuurdatum": "2026-11-11", "datum_tekst": "11 november 2026"}))
    factuur.handle(con, meta(), mail(), fresh=False)
    assert saved[0][1] == "Factuur Coolblue 2026-12-02.pdf"


def test_pdf_without_invoice_words_is_not_saved(con, saved, monkeypatch):
    monkeypatch.setattr(factuur, "file_text", lambda data: "Leuke aanbiedingen deze week!")
    monkeypatch.setattr(app, "_llm", llm_says({}))
    assert factuur.handle(con, meta(), mail(), fresh=True) == []
    assert saved == []


def test_unverified_sender_is_saved_with_a_warning(con, saved, monkeypatch):
    monkeypatch.setattr(app, "_llm", llm_says({}))
    lines = factuur.handle(con, meta(), mail(verified=False), fresh=True)
    assert lines[0] == "⚠️ Afzender niet geverifieerd (coolblue.nl)" and lines[1].startswith("🧾")


def test_login_link_gives_a_message_without_the_link(con, saved, monkeypatch):
    html = '<a href="https://mijn.energie.example/facturen?token=abc">Bekijk je factuur</a>'
    monkeypatch.setattr(app, "_llm", llm_says({"bron": "L0", "bedrijf": "Energie", "achter_login": True}))
    monkeypatch.setattr(factuur, "download", lambda url: None)
    lines = factuur.handle(con, meta(), mail(pdf=None, html=html), fresh=True)
    assert saved == []
    assert len(lines) == 1 and "mijn.energie.example" in lines[0] and "token=abc" not in lines[0]


def test_prompt_puts_the_mail_inside_the_fence(con, saved, monkeypatch):
    seen = {}

    def llm(prompt, model=None, schema=None, name=""):
        seen["p"] = prompt
        return {"facturen": []}
    monkeypatch.setattr(app, "_llm", llm)
    factuur.handle(con, meta(), mail(), fresh=True)
    begin, end = seen["p"].rindex("=====MAIL-BEGIN====="), seen["p"].rindex("=====MAIL-END=====")
    assert begin < seen["p"].index("Hierbij je factuur") < end
    assert begin < seen["p"].index("Van: Coolblue") < end
