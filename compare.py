"""Compare LLM extraction across models on the same Social Schools mails (always dry: writes nothing
to CalDAV, sends no push, does not touch state.db).

  python compare.py --fetch                 # fetch mails over IMAP into /data/test/mails.json
  python compare.py MODEL [MODEL ...]       # run models on the cached mails, write a report
  options: --max N (newest N mails), --only SUBSTR (subject filter)
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime

import app

TEST_DIR = "/data/test"
MAILS = f"{TEST_DIR}/mails.json"


def _write(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def fetch() -> None:
    app.DB_PATH = ":memory:"           # empty state: see every mail in the lookback window
    msgs = app.fetch_new(app.db())
    for m in msgs:
        m["sent"] = m["sent"].isoformat()
    msgs.sort(key=lambda m: m["sent"], reverse=True)
    _write(MAILS, json.dumps(msgs, ensure_ascii=False, indent=1))
    print(f"{len(msgs)} mail(s) saved to {MAILS}")
    for m in msgs:
        print(f"  {m['sent'][:10]}  {len(m['body']):6d} chars  {m['subject']}")


def load(max_n: int | None, only: str | None) -> list[dict]:
    msgs = json.load(open(MAILS))
    if only:
        msgs = [m for m in msgs if only.lower() in m["subject"].lower()]
    msgs = msgs[:max_n] if max_n else msgs
    for m in msgs:
        m["sent"] = datetime.fromisoformat(m["sent"])
    return msgs


def run(models: list[str], msgs: list[dict]) -> None:
    stamp = datetime.now(app.TZ).strftime("%Y%m%d-%H%M%S")
    res: dict = {"models": models, "mails": []}
    totals = {mo: {"cost": 0.0, "secs": 0.0, "errors": 0, "items": 0, "in": 0, "out": 0} for mo in models}
    for m in msgs:
        entry = {"subject": m["subject"], "sent": m["sent"].isoformat(), "chars": len(m["body"]), "runs": {}}
        for mo in models:
            t0 = time.time()
            try:
                out, err = app.extract(m, model=mo), None
            except Exception as e:                      # keep going; report the failure
                out, err = None, f"{type(e).__name__}: {str(e)[:200]}"
            secs = time.time() - t0
            u = dict(app.LAST_USAGE) if out is not None else {}
            app.LAST_USAGE = {}
            t = totals[mo]
            t["secs"] += secs
            t["cost"] += float(u.get("cost") or 0)
            t["in"] += int(u.get("prompt_tokens") or 0)
            t["out"] += int(u.get("completion_tokens") or 0)
            t["errors"] += err is not None
            t["items"] += len((out or {}).get("items", []))
            entry["runs"][mo] = {"result": out, "error": err, "secs": round(secs, 1), "usage": u}
            print(f"{mo:45s} {secs:5.1f}s  {'ERR ' + err if err else str(len(out.get('items', []))) + ' item(s)'}"
                  f"  | {m['subject'][:50]}", flush=True)
        res["mails"].append(entry)
    res["totals"] = totals
    _write(f"{TEST_DIR}/results-{stamp}.json", json.dumps(res, ensure_ascii=False, indent=1))
    _write(f"{TEST_DIR}/report-{stamp}.md", report(res))
    print(f"\nreport: {TEST_DIR}/report-{stamp}.md")


def report(res: dict) -> str:
    today = app.today().isoformat()
    L = [f"# Model comparison ({datetime.now(app.TZ):%Y-%m-%d %H:%M})", ""]
    L.append("| model | items | errors | tokens in/out | cost $ | avg s/mail |")
    L.append("|---|---|---|---|---|---|")
    n = max(len(res["mails"]), 1)
    for mo, t in res["totals"].items():
        L.append(f"| {mo} | {t['items']} | {t['errors']} | {t['in']}/{t['out']} | {t['cost']:.5f} | {t['secs']/n:.1f} |")
    for e in res["mails"]:
        L += ["", f"## {e['sent'][:10]} — {e['subject']} ({e['chars']} chars)"]
        for mo, r in e["runs"].items():
            if r["error"]:
                L.append(f"- **{mo}**: ERROR {r['error']}")
                continue
            o = r["result"]
            flags = []
            if o.get("alleen_link"):
                flags.append("alleen_link")
            if o.get("bijlage_in_app"):
                flags.append(f"bijlage: {o.get('bijlage_omschrijving') or '?'}")
            prov = (r["usage"] or {}).get("provider") or "?"
            L.append(f"- **{mo}** ({prov}, {r['secs']}s){' — ' + '; '.join(flags) if flags else ''}")
            for it in o.get("items", []):
                tijd = "-".join(x for x in (it.get("start_tijd"), it.get("eind_tijd")) if x) or "hele dag"
                past = " *(verleden)*" if it.get("datum", "") < today else ""
                grp = f" [{it['groep_of_kind']}]" if it.get("groep_of_kind") else ""
                L.append(f"    - {it.get('datum')} {tijd} · {it.get('soort')} · {it.get('titel')}{grp}{past}")
                if it.get("details"):
                    L.append(f"      <br>_{it['details']}_")
            if not o.get("items"):
                L.append("    - (geen items)")
    return "\n".join(L) + "\n"


def main() -> None:
    args = sys.argv[1:]
    if not args or args == ["-h"]:
        print(__doc__)
        return
    os.makedirs(TEST_DIR, mode=0o700, exist_ok=True)
    if "--fetch" in args:
        fetch()
        return
    max_n = only = None
    if "--max" in args:
        i = args.index("--max"); max_n = int(args[i + 1]); del args[i:i + 2]
    if "--only" in args:
        i = args.index("--only"); only = args[i + 1]; del args[i:i + 2]
    run(args, load(max_n, only))


if __name__ == "__main__":
    main()
