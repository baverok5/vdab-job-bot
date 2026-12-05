"""Read-only probe: can a server tell that a LinkedIn posting stopped taking applications?

Hypothesis from the first probe: in LinkedIn's guest job fragment a CLOSED posting has no
"apply-button" (and only 1 top-card-layout__cta instead of 5), the known closed Dripl job
4497639238 included. This checks every Ready LinkedIn job, paced and with retries, and prints
the table. Changes nothing.
"""
import collections
import json
import re
import time

import requests

import bot

KNOWN_CLOSED = "4497639238"


def fetch(jid):
    for wait in (0, 25, 60):
        if wait:
            time.sleep(wait)
        try:
            r = requests.get(bot.LI_GUEST_JOB + jid, headers=bot.LI_HEADERS, timeout=25)
        except Exception as e:
            return f"err {type(e).__name__}", ""
        if r.status_code != 429:
            return r.status_code, r.text
    return 429, ""


def main():
    jobs = json.load(open(bot.JOBS_FILE, encoding="utf-8"))["jobs"]
    li = [j for j in jobs if "linkedin.com" in (j.get("url") or "")]
    ids = {str(j["id"]): j for j in li}
    ids.setdefault(KNOWN_CLOSED, {"id": KNOWN_CLOSED, "title": "Demand Gen Marketeer", "company": "Dripl", "found_at": ""})
    tally = collections.Counter()
    rows = []
    for n, (jid, j) in enumerate(ids.items()):
        st, t = fetch(jid)
        low = t.lower()
        apply_btn = low.count("apply-button")
        cta = low.count("top-card-layout__cta")
        marker = next((m for m in bot.LI_CLOSED_MARKERS if m in low), "") or ("not currently accepting" if "not currently accepting" in low else "")
        if st != 200 or len(t) < 5000:
            kind = f"unreadable({st})"
        elif marker:
            kind = "CLOSED-marker"
        elif apply_btn == 0:
            kind = "no-apply-button"
        else:
            kind = "open"
        tally[kind] += 1
        rows.append((jid, j, kind, apply_btn, cta, len(t)))
        print(f"[{jid}] {kind:15} apply={apply_btn} cta={cta} len={len(t):6} | {str(j.get('title'))[:40]} | {str(j.get('company'))[:22]} | found {str(j.get('found_at'))[:10]}", flush=True)
        time.sleep(3)
    print("\nTALLY", dict(tally))
    noap = [r for r in rows if r[2] == "no-apply-button"]
    print(f"no-apply-button jobs: {len(noap)}; known closed Dripl classified as: {[r[2] for r in rows if r[0] == KNOWN_CLOSED]}")
    for jid, j, kind, a, c, ln in noap[:3]:
        st, t = fetch(jid)
        txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))
        print(f"   SAMPLE no-apply [{jid}] {txt[:420]}")


if __name__ == "__main__":
    main()
