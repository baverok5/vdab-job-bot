"""Read-only probe: what do Talent.com postings look like to the bot, and does the
closed check recognise the ones that are closed? Prints, changes nothing.

Part A: the Startup Atlas postings (one of them is known to be closed in a normal
browser, with a red "Sollicitaties worden niet langer geaccepteerd" banner).
Part B: every 6th Ready Talent job, verdict only.
"""
import json
import re

from playwright.sync_api import sync_playwright

import bot

COOKIE = re.compile(r"We hebben onze Servicevoorwaarden.*?OK\s", re.S)


def render(browser, url):
    page = browser.new_page(user_agent=bot.HEADERS["User-Agent"], locale="nl-BE",
                            extra_http_headers={"Accept-Language": bot.HEADERS["Accept-Language"]})
    try:
        r = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_function("document.body && document.body.innerText.length > 800", timeout=12000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        return (r.status if r else "?"), page.inner_text("body"), page.content()
    except Exception as e:
        return f"error {type(e).__name__}", "", ""
    finally:
        page.close()


def main():
    jobs = json.load(open(bot.JOBS_FILE, encoding="utf-8"))["jobs"]
    tal = [j for j in jobs if "talent.com" in (j.get("url") or "")]
    atlas = [j for j in tal if "atlas" in (j.get("company") or "").lower()]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        print(f"=== PART A: {len(atlas)} Startup Atlas postings")
        for j in atlas:
            status, text, html = render(browser, j["url"])
            body = COOKIE.sub("", re.sub(r"\s+", " ", text))
            words = sorted(set(re.findall(r"\b\w*(?:accept|sollicit|candidat|closed|gesloten|beschikbaar|expired|verlopen)\w*\b", html, re.I)))[:12]
            verdict, why = bot._talent_open(browser, j)
            print(f"\n[{j['id']}] {j['title'][:60]} | {j['company']} | http {status} | _talent_open -> {verdict}")
            print(f"   html words: {words}")
            print(f"   TEXT: {body[:900]}")
        print("\n=== PART B: every 6th Ready Talent job")
        res = {"closed": 0, "open": 0, "unknown": 0}
        for j in tal[::6]:
            verdict, why = bot._talent_open(browser, j)
            res["closed" if verdict is False else "open" if verdict else "unknown"] += 1
            if verdict is not True:
                print(f"   [{j['id']}] {j['title'][:50]} -> {verdict} {why or ''}")
        browser.close()
    print("\nSUMMARY", res)


if __name__ == "__main__":
    main()
