"""School/private agenda logic: cleaning, sanitising, sender policy, linking and per-day planning."""
from datetime import date, datetime
from email.message import EmailMessage

import pytest

import app
import mailsafety


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DB_PATH", str(tmp_path / "state.db"))
    return app.db()


def item(titel, datum="2026-12-16", start="", soort="activiteit", **kw):
    return {"soort": soort, "titel": titel, "datum": datum, "start_tijd": start, "eind_tijd": kw.get("eind", ""),
            "details": kw.get("details", ""), "citaat": kw.get("citaat", ""), "groep_of_kind": kw.get("groep", "")}


def msg(n=1):
    return {"msgid": f"<m{n}@test>", "subject": f"Mail {n}", "sent": datetime(2026, 12, 9, 12, 0, tzinfo=app.TZ),
            "link": "", "body": "tekst"}


# ---------------------------------------------------------------- clean / sanitise
def test_clean_items_drops_past_and_bad_dates_and_bad_times():
    out = app.clean_items([item("Oud", "2026-12-01"), item("Kapot", "16 dec"),
                           item("Goed", "2026-12-16", start="9.30", eind="10:00")])
    assert [x["titel"] for x in out] == ["Goed"]
    assert out[0]["start_tijd"] == "" and out[0]["eind_tijd"] == "10:00"


@pytest.mark.parametrize("groep,ok", [("", True), ("Groep 3 A", True), ("groep 5", False),
                                      ("groepen 1 t/m 4", True), ("groep 5-8", False)])
def test_group_filter(monkeypatch, groep, ok):
    monkeypatch.setattr(app, "GROEPEN", {3, 4})
    assert app._for_us(groep) is ok


def test_sanitize_caps_items_and_strips_links(monkeypatch):
    monkeypatch.setattr(app, "MAX_ITEMS_PER_MAIL", 3)
    m = {"subject": "s", "body": "Info op https://school.example/info", "warn": ""}
    its = [item(f"T{i}") for i in range(10)]
    its[0]["titel"] = "Klik https://phish.example/x nu"
    its[0]["details"] = "Zie https://school.example/info en https://phish.example/y"
    out = app.sanitize_items(its, m)
    assert len(out) == 3
    assert out[0]["titel"] == "Klik [phish.example] nu"
    assert "https://school.example/info" in out[0]["details"] and "https://phish.example" not in out[0]["details"]


def test_sanitize_puts_the_sender_warning_in_the_details():
    out = app.sanitize_items([item("Tandarts", details="Controle")], {"body": "", "warn": "⚠️ Afzender niet geverifieerd (x.nl)"})
    assert out[0]["details"].startswith("⚠️ Afzender niet geverifieerd")


# ---------------------------------------------------------------- date guard (school + private)
def test_date_guard_keeps_quoted_dates_and_drops_invented_ones():
    text = "Woensdag 16 december is het kerstdiner. Morgen om 10.00 uur is de inloop."
    its = [dict(item("Kerstdiner"), datum_tekst="woensdag 16 december"),
           dict(item("Inloop", "2026-12-11"), datum_tekst="Morgen om 10.00"),        # time is no date
           dict(item("Verzonnen", "2027-01-01"), datum_tekst="1 januari"),          # not in the mail
           dict(item("Verkeerde dag", "2026-12-17"), datum_tekst="woensdag 16 december"),
           dict(item("Leeg"), datum_tekst="")]
    assert [x["titel"] for x in app.date_guard(its, text)] == ["Kerstdiner", "Inloop"]


def test_school_extract_applies_the_date_guard(monkeypatch):
    def llm(prompt, model=None, schema=None, name=""):
        assert "datum_tekst" in app.SCHEMA["properties"]["items"]["items"]["required"]
        return {"alleen_link": False, "bijlage_in_app": False, "bijlage_omschrijving": "", "items": [
            dict(item("Gymkleren mee", "2026-12-14"), datum_tekst="maandag 14 december"),
            dict(item("Schoolreis", "2027-05-20"), datum_tekst="20 mei")]}
    monkeypatch.setattr(app, "_llm", llm)
    m = dict(msg(), body="Maandag 14 december gymkleren mee. Meer over de schoolreis volgt.")
    assert [x["titel"] for x in app.extract(m)["items"]] == ["Gymkleren mee"]


# ---------------------------------------------------------------- sender policy
def ss_mail(frm, ar):
    m = EmailMessage()
    m["From"] = frm
    m["Authentication-Results"] = ar
    return m


def test_school_skips_other_domains_and_unverified(monkeypatch):
    monkeypatch.setattr(app, "SENDER_DOMAINS", ["socialschools.eu"])
    monkeypatch.setattr(app, "UNVERIFIED_SENDER", "skip")
    monkeypatch.setattr(mailsafety, "AUTHSERV_ID", {"mx.example.net"})
    good = ss_mail("Social Schools <noreply@socialschools.eu>",
                   'mx.example.net; dmarc=pass header.from="socialschools.eu"')
    spoof = ss_mail("Social Schools <noreply@socialschools.eu>", 'mx.example.net; dmarc=fail header.from="socialschools.eu"')
    other = ss_mail("Social Schools <noreply@socialschools.example>", 'mx.example.net; dmarc=pass header.from="socialschools.example"')
    assert app.check_sender(good) == ""
    assert app.check_sender(spoof) is None
    assert app.check_sender(other) is None


def test_private_mail_is_kept_with_a_warning(monkeypatch):
    monkeypatch.setattr(app, "SENDER_DOMAINS", [])
    monkeypatch.setattr(app, "UNVERIFIED_SENDER", "warn")
    monkeypatch.setattr(mailsafety, "AUTHSERV_ID", {"mx.example.net"})
    m = ss_mail("Shop <info@shop.nl>", 'mx.example.net; dmarc=fail header.from="shop.nl"; dkim=pass header.d="sendgrid.net"')
    assert app.check_sender(m) == "⚠️ Afzender niet geverifieerd (shop.nl)"


# ---------------------------------------------------------------- link pass (LLM mocked)
def fake_llm(decisions):
    def _llm(prompt, model=None, schema=None, name=""):
        return {"items": [{"nr": f"N{i}", "actie": a, "doel": d, "aanvulling": aanv}
                          for i, (a, d, aanv) in enumerate(decisions)]}
    return _llm


def test_link_rules_are_enforced_in_code(con, monkeypatch):
    its = [item("Kerstdiner", start="17:15"), item("Gerecht meenemen", soort="meenemen"),
           item("Optreden", start="12:30"), item("Andere dag", "2026-12-17")]
    # the model wants: 1 belongs to 0 (fine), 2 belongs to 0 (timed: refused), 3 belongs to 0 (other date: refused)
    monkeypatch.setattr(app, "_llm", fake_llm([("los", "", ""), ("hoort_bij", "N0", ""),
                                               ("hoort_bij", "N0", ""), ("hoort_bij", "N0", "")]))
    links = app.link_items(con, its, "Kerst")
    assert links == [("top",), ("child", ("N", 0)), ("top",), ("top",)]


def test_duplicate_adds_information_to_the_existing_item(con, monkeypatch):
    first = [item("Kerstdiner", start="17:15")]
    monkeypatch.setattr(app, "_llm", fake_llm([]))
    app.store_items(con, first, [("top",)], msg(1), "")
    eid = con.execute("SELECT id FROM items").fetchone()[0]
    monkeypatch.setattr(app, "_llm", fake_llm([("dubbel", f"E{eid}", "Zaal open om 17:00")]))
    second = [item("Kerstdiner groep 3", start="17:15")]
    links = app.link_items(con, second, "Herinnering")
    assert links == [("dup", eid, "Zaal open om 17:00")]
    lines, updated, touched = app.store_items(con, second, links, dict(msg(2), body="Zaal open om 17:00"), "")
    assert lines == [] and updated and touched == {"2026-12-16"}
    assert con.execute("SELECT tekst FROM aanvullingen").fetchone()[0] == "Zaal open om 17:00"


def test_link_pass_failure_leaves_every_item_on_its_own(con, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("LLM down")
    monkeypatch.setattr(app, "_llm", boom)
    assert app.link_items(con, [item("A"), item("B")], "x") == [("top",), ("top",)]


# ---------------------------------------------------------------- per-day plan
def test_one_all_day_item_plus_one_per_timed_activity(con):
    its = [item("Kerstdiner", start="17:15"), item("Gerecht meenemen", soort="meenemen"),
           item("Pyjamadag"), item("Vrij vanaf 12:00", soort="vrij")]
    app.store_items(con, its, [("top",), ("child", ("N", 0)), ("top",), ("top",)], msg(), "")
    plan = app.plan_date(con, "2026-12-16")
    timed = [v for k, v in plan.items() if "-item-" in k]
    allday = [v for k, v in plan.items() if "-dag-" in k]
    assert len(timed) == 1 and len(allday) == 1
    assert timed[0]["start"] == "17:15" and "Gerecht meenemen" in timed[0]["desc"]
    assert "Pyjamadag" in allday[0]["summary"] and "Vrij vanaf 12:00" in allday[0]["summary"]
    assert allday[0]["eve"].startswith("Morgen: Kerstdiner 17:15")


def test_empty_day_plans_nothing(con):
    assert app.plan_date(con, "2026-12-20") == {}


# ---------------------------------------------------------------- push
def test_push_text_never_carries_a_link_from_a_mail(monkeypatch):
    sent = {}

    class R:
        def raise_for_status(self):
            pass

    def post(url, json=None, headers=None, timeout=None):
        sent.update(json)
        return R()

    monkeypatch.setattr(app, "DRY_RUN", False)
    monkeypatch.setattr(app, "NTFY_URL", "http://ntfy.invalid/school")
    monkeypatch.setattr(app, "HA_URL", "")
    monkeypatch.setattr(app.requests, "post", post)
    app.notify("School: 1 nieuw", "Kerst\nhttps://evil.example/x\nhttps://app.socialschools.eu/communityposts/1")
    assert "evil.example/x" not in sent["message"] and "[evil.example]" in sent["message"]
    assert sent["click"] == "https://app.socialschools.eu/communityposts/1"


def test_today_override():
    assert app.today() == date(2026, 12, 10)
