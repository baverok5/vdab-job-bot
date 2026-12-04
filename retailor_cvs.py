"""Remake the tailored CVs: one CV per Ready job, from the current CV.

Used after the CV or the tailoring rules change (cv_render.CV_VERSION), so the
whole backlog is remade in a few hours without running the full bot. Uses the
posting text saved with each letter when there is one, so most jobs need no page
read. Best fits first; stops at the time cap and the next run continues.

It also pulls back "tailored" CVs whose summary is really the general summary, so
they are written again with the stricter instructions.
"""
import glob
import json
import os
import re

from playwright.sync_api import sync_playwright

import bot
import cv_render

_SUMMARY_RX = re.compile(r"## (?:SUMMARY|PROFIEL)\n(.+)")


def pull_back_weak():
    """Strip the CV of every job whose tailored summary copies the general one."""
    masters = {"en": cv_render.load_master("en"), "nl": cv_render.load_master("nl")}
    n = 0
    for f in glob.glob(os.path.join(bot.PREPARED_DIR, "*.json")):
        try:
            d = json.load(open(f, encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not d.get("cv_pdf") or d.get("hand_written") or d.get("cv_ver") != cv_render.CV_VERSION:
            continue
        m = _SUMMARY_RX.search(d.get("cv_text", ""))
        master = masters["nl" if d.get("lang") == "nl" else "en"]
        if m and cv_render.summary_too_close(master["summary"], m.group(1)):
            for k in ("cv_pdf", "cv_text", "cv_ver", "cv_focus", "cv_fail", "cv_fail_ver"):
                d.pop(k, None)
            try:
                os.remove(os.path.join(bot.TAILORED_DIR, f"{d['id']}.pdf"))
            except OSError:
                pass
            json.dump(d, open(f, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            n += 1
    return n


def main():
    print(f"Pulled back {pull_back_weak()} CV(s) whose summary was just the general one.")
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
