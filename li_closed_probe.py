"""Read-only probe: can a server tell that a LinkedIn posting stopped taking applications?

The Dripl "Demand Gen Marketeer" posting (4497639238) shows "Not currently accepting
applications" to a signed-in visitor. This prints what the guest endpoint and the public
page return for it and for other Ready LinkedIn jobs. Changes nothing.
"""
import json
import re

import requests

import bot

KNOWN_CLOSED = "4497639238"
SIGNALS = ("closed-job", "no longer accepting", "not currently accepting", "accepting applications",
           "apply-button", "top-card-layout__cta", "sign in", "authwall", "num-applicants", "applicants",
           "validthrough", "jobstate", "expired", "closed")


def signals(text):
    low = text.lower()
    return {s: low.count(s) for s in SIGNALS if s in low}


def get(url):
    try:
        r = requests.get(url, headers=bot.LI_HEADERS, timeout=25, allow_redirects=True)
        return r.status_code, r.text, r.url
    except Exception as e:
        return f"err {type(e).__name__}", "", url


def main():
    jobs = json.load(open(bot.JOBS_FILE, encoding="utf-8"))["jobs"]
    li = [j for j in jobs if "linkedin.com" in (j.get("url") or "")]
    li.sort(key=lambda j: j.get("found_at") or "")
    pick = {str(j["id"]): j for j in li[:20] + li[-20:]}
    pick.setdefault(KNOWN_CLOSED, {"id": KNOWN_CLOSED, "title": "Demand Gen Marketeer (known closed)", "company": "Dripl"})
    for jid, j in pick.items():
        sg, tg, _ = get(bot.LI_GUEST_JOB + jid)
        sp, tp, up = get(bot.LI_PUBLIC_JOB + jid)
        print(f"\n[{jid}] {str(j.get('title'))[:44]} | {str(j.get('company'))[:20]} | found {j.get('found_at')}")
        print(f"   guest : http {sg} len {len(tg)} {signals(tg)}")
        print(f"   public: http {sp} len {len(tp)} final={up[:60]} {signals(tp)}")
        if jid == KNOWN_CLOSED:
            for name, t in (("guest", tg), ("public", tp)):
                txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))
                print(f"   {name} TEXT: {txt[:900]}")
                for m in re.finditer(r".{160}(?:accepting|closed-job|validThrough|jobState).{160}", t, re.S | re.I):
                    ctx = re.sub(r"\s+", " ", m.group(0))[:340]
                    print(f"   {name} CONTEXT: {ctx}")
                    break


if __name__ == "__main__":
    main()
