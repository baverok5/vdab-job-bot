"""Read-only probe: what do Talent.com postings look like to the bot? Prints, changes nothing.

Looks for job-state fields in the page's own data (JSON in script tags / API calls)
for the known closed example (381722451, Startup Atlas Donna, closed in a normal browser)
next to jobs that look open, to see whether closed jobs can be told apart from a server.
"""
import json
import re

from playwright.sync_api import sync_playwright

import bot

IDS = ("381722451", "664974448", "930482894", "304244228")
KEY = re.compile(r'"([A-Za-z_]*(?:expire|clos|accept|activ|status|state|valid|apply|publish|available)[A-Za-z_]*)"\s*:\s*(true|false|null|-?\d+(?:\.\d+)?|"[^"]{0,40}")', re.I)


def main():
    jobs = {str(j["id"]): j for j in json.load(open(bot.JOBS_FILE, encoding="utf-8"))["jobs"]}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        for jid in IDS:
            j = jobs.get(jid)
            if not j:
                continue
            page = browser.new_page(user_agent=bot.HEADERS["User-Agent"], locale="nl-BE",
                                    extra_http_headers={"Accept-Language": bot.HEADERS["Accept-Language"]})
            api = []
            page.on("response", lambda r: api.append((r.status, r.url[:140]))
                    if r.request.resource_type in ("xhr", "fetch") else None)
            try:
                page.goto(j["url"], wait_until="domcontentloaded", timeout=30000)
                try:
                    page.wait_for_function("document.body && document.body.innerText.length > 800", timeout=12000)
                except Exception:
                    pass
                page.wait_for_timeout(2500)
                html = page.content()
                scripts = page.eval_on_selector_all("script:not([src])", "els => els.map(e => e.textContent)")
            except Exception as e:
                print(f"\n[{jid}] error {type(e).__name__}")
                page.close()
                continue
            page.close()
            print(f"\n[{jid}] {j['title'][:50]} | {j['company']}")
            print(f"   xhr/fetch calls: {api[:8]}")
            found = {}
            for s in scripts:
                for m in KEY.finditer(s):
                    found.setdefault(m.group(1), set()).add(m.group(2))
            show = {k: sorted(v)[:4] for k, v in found.items() if len(v) <= 4}
            print(f"   state-like keys in inline JSON ({len(found)}): {json.dumps(show, ensure_ascii=False)[:1500]}")
            for m in re.finditer(r".{120}(?:system_date_expired|no_longer_accepting).{120}", html, re.S):
                print("   CONTEXT:", re.sub(r"\s+", " ", m.group(0))[:260])
                break
        browser.close()


if __name__ == "__main__":
    main()
