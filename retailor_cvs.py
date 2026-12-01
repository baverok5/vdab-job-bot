"""Remake the tailored CVs: one CV per Ready job, from the current CV.

Used after the CV or the tailoring rules change (cv_render.CV_VERSION), so the
whole backlog is remade in a few hours without running the full bot. Uses the
posting text saved with each letter when there is one, so most jobs need no page
read. Best fits first; stops at the time cap and the next run continues.
"""
import os

from playwright.sync_api import sync_playwright

import bot


def main():
    jobs = bot.load_json(bot.JOBS_FILE, {"updated": "", "jobs": []})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        try:
            n = bot.backfill_tailored_cvs(browser, jobs, budget=2000,
                                          max_minutes=float(os.environ.get("RETAILOR_MINUTES", "150")))
        finally:
            browser.close()
    # a posting found closed while re-reading was moved to Closed: save that too
    bot.save_json(bot.JOBS_FILE, {k: v for k, v in jobs.items()
                                  if k not in ("listing", "verdicts", "dropped")})
    left = sum(1 for j in jobs["jobs"] if not bot.has_tailored_cv(j.get("id")))
    print(f"Done: {n} CV(s) made, {left} Ready job(s) still without a current tailored CV.")


if __name__ == "__main__":
    main()
