"""Read-only probe: does VDAB say anything about a posting being closed that our
checker misses? Opens the oldest Ready VDAB jobs, prints the vacancy API's status
and date fields plus what the visible page says. Changes nothing.
"""
import json
import re

from playwright.sync_api import sync_playwright

import bot

N = 40
DATEISH = re.compile(r"datum|date|einde|verval|sluit|publ|status|actief|gepubliceerd|aantal|open", re.I)
TEXT_RX = re.compile(r"[^.\n]{0,60}(niet meer|verlopen|gesloten|ingevuld|afgesloten|offline|"
                     r"niet langer|solliciteren kan|solliciteer)[^.\n]{0,60}", re.I)


def flat(d, pre=""):
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(flat(v, f"{pre}{k}."))
    elif isinstance(d, list):
        if d and not isinstance(d[0], (dict, list)):
            out[pre[:-1]] = d[:3]
    else:
        out[pre[:-1]] = d
    return out


jobs = json.load(open("docs/jobs.json"))["jobs"]
vd = sorted((j for j in jobs if "vdab.be" in (j.get("url") or "")), key=lambda j: j.get("found_at") or "")
sample = vd[:N]
print(f"{len(vd)} VDAB jobs in Ready; probing the {len(sample)} oldest")
with sync_playwright() as pw:
    br = pw.chromium.launch()
    full = br.new_page(locale="nl-BE")
    for i, j in enumerate(sample):
        print("\n==", j.get("found_at"), "|", j.get("title"), "|", j.get("company"), "|", j["url"])
        try:
            http, d = bot._vdab_api_response(br, j["url"])
        except Exception as e:
            print("   api error", type(e).__name__, str(e)[:120])
            continue
        print("   api http", http)
        f = flat(d) if isinstance(d, dict) else {}
        if i == 0:
            print("   ALL KEYS:", sorted(f)[:200])
        print("   fields:", {k: v for k, v in f.items() if DATEISH.search(k)})
        try:
            full.goto(j["url"], wait_until="networkidle", timeout=45000)
            txt = full.inner_text("body")
            hits = sorted({m.group(0).strip() for m in TEXT_RX.finditer(txt)})[:6]
            print("   page:", len(txt), "chars;", hits)
        except Exception as e:
            print("   page error", type(e).__name__)
    br.close()
