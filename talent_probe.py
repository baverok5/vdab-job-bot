"""Read-only probe: what do Talent.com postings look like to the bot, and does the
closed check recognise the ones that are closed? Prints, changes nothing."""
import json
import re

from playwright.sync_api import sync_playwright

import bot


def main():
    jobs = json.load(open(bot.JOBS_FILE, encoding="utf-8"))["jobs"]
    tal = [j for j in jobs if "talent.com" in (j.get("url") or "")]
    tal.sort(key=lambda j: j.get("found_at") or "")          # oldest first: likeliest closed
    print(f"{len(tal)} Talent jobs in Ready; probing the 24 oldest")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        res = {"closed": 0, "open": 0, "unknown": 0}
        for j in tal[:24]:
            page = browser.new_page(user_agent=bot.HEADERS["User-Agent"], locale="nl-BE",
                                    extra_http_headers={"Accept-Language": bot.HEADERS["Accept-Language"]})
            status = text = ""
            try:
                r = page.goto(j["url"], wait_until="domcontentloaded", timeout=30000)
                status = r.status if r else "?"
                try:
                    page.wait_for_function("document.body && document.body.innerText.length > 800", timeout=12000)
                except Exception:
                    pass
                page.wait_for_timeout(800)
                text = page.inner_text("body")
                final = page.url
            except Exception as e:
                final = f"error {type(e).__name__}"
            finally:
                page.close()
            verdict, why = bot._talent_open(browser, j)
            res["closed" if verdict is False else "open" if verdict else "unknown"] += 1
            head = re.sub(r"\s+", " ", text[:700])
            print(f"\n[{j['id']}] {j['title'][:50]} | found {j.get('found_at')} | http {status} | final {final[:70]}")
            print(f"   len={len(text)} | banner regex hit={bool(bot._TALENT_CLOSED_RX.search(text[:3500]))} | "
                  f"has 'Functieomschrijving'={'Functieomschrijving' in text} | _talent_open -> {verdict}")
            print(f"   TEXT: {head}")
        browser.close()
    print("\nSUMMARY", res)


if __name__ == "__main__":
    main()
