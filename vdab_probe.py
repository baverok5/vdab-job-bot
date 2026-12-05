"""Read-only probe: what do VDAB's 'gesloten' and 'jobPosting' fields say for every
Ready VDAB job? Our checker only reads status/gepubliceerd. Changes nothing.
"""
import collections
import json

from playwright.sync_api import sync_playwright

import bot

jobs = json.load(open("docs/jobs.json"))["jobs"]
vd = sorted((j for j in jobs if "vdab.be" in (j.get("url") or "")), key=lambda j: j.get("found_at") or "")
print(f"{len(vd)} VDAB jobs in Ready")
tally = collections.Counter()
closed = []
with sync_playwright() as pw:
    br = pw.chromium.launch()
    for i, j in enumerate(vd):
        try:
            http, d = bot._vdab_api_response(br, j["url"])
        except Exception as e:
            tally["error " + type(e).__name__] += 1
            bot._VDAB_PAGE.pop("page", None)
            continue
        if not isinstance(d, dict):
            tally[f"http {http} no json"] += 1
            continue
        key = (http, d.get("status"), d.get("gepubliceerd"), repr(d.get("gesloten")))
        tally[key] += 1
        if i < 3 or d.get("gesloten"):
            print(j.get("found_at"), "|", j.get("title"), "|", j["url"])
            print("   status", d.get("status"), "gepubliceerd", d.get("gepubliceerd"), "gesloten", repr(d.get("gesloten")),
                  "aantalJobs", d.get("aantalJobs"), "wijziging", d.get("laatsteWijzigingDatum"))
            print("   jobPosting:", json.dumps(d.get("jobPosting"), ensure_ascii=False)[:400])
        if d.get("gesloten"):
            closed.append(j)
    br.close()
print("\nTALLY (http, status, gepubliceerd, gesloten):")
for k, n in tally.most_common():
    print(f"  {n:4d}  {k}")
print(f"\ngesloten truthy: {len(closed)} of {len(vd)}")
print("by month found:", collections.Counter((j.get('found_at') or '')[:7] for j in closed))
