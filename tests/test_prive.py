"""Private agent: the guards that keep invented or misplaced dates out of the calendar."""
from datetime import datetime

import pytest

import app
import priveagent


@pytest.mark.parametrize("datum,tekst,ok", [
    ("2027-04-03", "zaterdag 3 april 2027", True),
    ("2027-08-22", "22-08-2027", True),
    ("2027-04-03", "3rd of april", True),
    ("2027-04-01", "april 1, 2027", True),
    ("2027-04-01", "Thu, 1 Apr 2027", True),
    ("2027-04-04", "zaterdag 3 april 2027", False),     # wrong day
    ("2027-10-25", "25-10-2026", False),                # payment date taken as event date (real bug)
    ("2027-04-03", "morgen", True),                     # cannot be checked: passes
    ("3 april", "3 april", False),                      # not an ISO date
    ("2027-01-26", "26 & 27 januari", True),            # lists and ranges of days
    ("2027-01-26", "26 en 27 jan", True),
    ("2027-04-02", "1 t/m 3 april 2027", True),
    ("2027-04-05", "1 t/m 3 april 2027", False),
])
def test_date_matches(datum, tekst, ok):
    assert priveagent.date_matches(datum, tekst) is ok


def test_excluded_senders():
    assert priveagent.excluded("Social Schools <noreply@socialschools.eu>")


def test_extract_drops_invented_dates_and_fences_the_mail(monkeypatch):
    seen = {}

    def llm(prompt, model=None, schema=None, name=""):
        seen["p"] = prompt
        return {"items": [
            {"soort": "activiteit", "titel": "Hardloopwedstrijd", "datum": "2027-06-12", "datum_tekst": "12 juni 2027",
             "start_tijd": "10:00", "eind_tijd": "", "locatie": "Zwolle", "details": "Start 10:00", "citaat": ""},
            {"soort": "activiteit", "titel": "Verzonnen", "datum": "2027-01-01", "datum_tekst": "1 januari 2027",
             "start_tijd": "", "eind_tijd": "", "locatie": "", "details": "", "citaat": ""}]}
    monkeypatch.setattr(app, "_llm", llm)
    m = {"sender": "Org <info@org.nl>", "subject": "Inschrijving", "warn": "",
         "sent": datetime(2026, 12, 1, 10, 0, tzinfo=app.TZ), "body": "Je start op 12 juni 2027 om 10:00 in Zwolle."}
    items = priveagent.extract(m)
    assert [x["titel"] for x in items] == ["Hardloopwedstrijd"]
    assert "📍 Zwolle" in items[0]["details"]
    p = seen["p"]
    assert p.rindex("=====MAIL-BEGIN=====") < p.index("Je start op") < p.rindex("=====MAIL-END=====")
