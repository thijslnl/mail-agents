"""Replay saved mails (from compare.py --fetch) through the real run_once, without IMAP.
Usage: python test_ss.py SUBJECT_SUBSTR...   (use DRY_RUN=true and a test DB_PATH!)"""
import json, sys
from datetime import datetime
import app

subs = [a.lower() for a in sys.argv[1:]]
mails = json.load(open("/data/test/mails.json"))
sel = [dict(m, sent=datetime.fromisoformat(m["sent"])) for m in mails
       if any(s in m["subject"].lower() for s in subs)]
print(f"{len(sel)} mail(s): {[m['subject'] for m in sel]}")
app.fetch_new = lambda con: sel
app.run_once()
