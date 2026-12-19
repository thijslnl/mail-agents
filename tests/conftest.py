"""Test setup: fixed date, no network, no real calendar/push/LLM. Run: pip install -r requirements-dev.txt && pytest"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.update({
    "TZ": "Europe/Amsterdam",
    "TODAY": "2026-12-10",
    "DB_PATH": os.path.join(tempfile.mkdtemp(), "state.db"),
    "DRY_RUN": "true",
    "NTFY_URL": "",
    "HA_URL": "",
    "AUTHSERV_ID": "mx.example.net",
    "OPENROUTER_API_KEY": "test",
    "SEAFILE_URL": "http://seafile.invalid",
    "SEAFILE_TOKEN": "test",
})
