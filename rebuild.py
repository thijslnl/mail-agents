"""Rebuild the school calendar from the mails (after a change in how items are grouped).

  ./run.sh python rebuild.py --dry    preview: reprocess into /data/test/rebuild.db, no calendar writes, no push
  ./run.sh python rebuild.py --live   back up all schoolagent events to /data/backup-<time>/, delete the ones
                                      from today on, clear the item state and reprocess (no pushes)

Mails from the last REBUILD_DAYS days (default 45) are read again; past events stay untouched."""
import os
import shutil
import sys
from datetime import datetime

live = "--live" in sys.argv
if not live and "--dry" not in sys.argv:
    sys.exit(__doc__)
os.environ["LOOKBACK_DAYS"] = os.environ.get("REBUILD_DAYS", "45")
os.environ["NTFY_URL"] = ""
os.environ["HA_NOTIFY_SERVICE"] = ""
if not live:
    os.makedirs("/data/test", exist_ok=True)
    shutil.copy(os.environ.get("DB_PATH", "/data/state.db"), os.environ.setdefault("REBUILD_DB", "/data/test/rebuild.db"))
    os.environ["DB_PATH"] = os.environ["REBUILD_DB"]
    os.environ["DRY_RUN"] = "true"

import app  # noqa: E402  (reads the environment above at import)

con = app.db()
if live:
    cal = app.get_calendar()
    backup = f"/data/backup-{datetime.now(app.TZ):%Y%m%d-%H%M%S}"
    os.makedirs(backup)
    n_del = 0
    for ev in cal.events():
        comp = ev.icalendar_component
        uid = str(comp.get("uid", ""))
        if not uid.endswith("@schoolagent"):
            continue
        open(f"{backup}/{uid.replace('/', '_')}.ics", "w").write(ev.data)
        start = comp.decoded("dtstart")
        if (start.date() if isinstance(start, datetime) else start) >= app.today():
            ev.delete()
            n_del += 1
    print(f"backup in {backup}; {n_del} event(s) from today on removed")
for t in ("messages", "events", "items", "aanvullingen", "rendered"):
    con.execute(f"DELETE FROM {t}")
con.commit()
app.run_once()
if not live:
    print("\n================ PREVIEW ================")
    for (d,) in con.execute("SELECT DISTINCT datum FROM items ORDER BY datum"):
        for uid, w in app.plan_date(con, d).items():
            kind = f"{w['start']}-{w['end'] or '?'}" if w["start"] else "hele dag"
            print(f"\n### {d} [{kind}] {w['summary']}\n{w['desc']}")
