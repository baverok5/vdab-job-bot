#!/usr/bin/env python3
"""Build Baver's CV from structured data: master or tailored to one job.

The CV lives in cv_master.en.json / cv_master.nl.json (same ids in both). From
that one source this file produces

  * an HTML page in the two-column design (teal sidebar with photo), one A4 page,
    printed to PDF with Chromium,
  * the plain-markdown copy the letter writer and the app read,
  * a *tailored* copy for one job: the bot's DeepSeek call picks and orders the
    CV's own bullets and rewrites the headline and summary; merge_tailored()
    below then checks that nothing was invented before it is used.

Run `python3 cv_render.py` to rebuild the master files after editing a JSON:
  cv.md, cv.nl.md, docs/cv.en.md, docs/cv.nl.md, docs/cv.pdf, docs/cv-nl.pdf
"""
import base64
import copy
import html
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PHOTO = os.path.join(HERE, "cv_photo.jpg")
TEAL = "#0f6e6e"
CV_VERSION = 4          # bump when the CV content/design changes: tailored CVs are remade
                        # (3: tailored CVs keep ALL the work and only reorder it;
                        #  4: two-column design, Episto ended 12/2026)
MASTER = {"en": os.path.join(HERE, "cv_master.en.json"),
          "nl": os.path.join(HERE, "cv_master.nl.json")}


def load_master(lang):
    with open(MASTER["nl" if lang == "nl" else "en"], encoding="utf-8") as f:
        return json.load(f)


# ---- inline markup: **bold** and [text](url) ------------------------------
_TOKEN = re.compile(r"\*\*(.+?)\*\*|\[([^\]]+)\]\(([^)]+)\)")


def inline_html(s):
    out, pos = [], 0
    for m in _TOKEN.finditer(s):
        out.append(html.escape(s[pos:m.start()]))
        if m.group(1) is not None:
            out.append("<b>" + inline_html(m.group(1)) + "</b>")
        else:
            out.append('<a href="%s">%s</a>' % (html.escape(m.group(3), quote=True),
                                                html.escape(m.group(2))))
        pos = m.end()
    out.append(html.escape(s[pos:]))
    return "".join(out)


def plain(s):
    return _TOKEN.sub(lambda m: m.group(1) or m.group(2), s)


# ---- markdown (what the letter writer and the app read) -------------------
def to_markdown(d):
    h = d["headings"]
    c = d["contact"]
    L = ["# " + d["name"], d["headline"], " | ".join(c[:3])]
    if c[3:]:
        L.append(" | ".join(c[3:]))
    if d.get("languages"):
        L.append(" · ".join(d["languages"]))
    L += ["", "## " + h["summary"], d["summary"], "", "## " + h["experience"]]
    for e in d["experience"]:
        L += ["", "### " + e["title"]] + ["- " + b["t"] for b in e["bullets"]]
    L += ["", "## " + h["projects"]]
    if d.get("projects_intro"):
        L.append(d["projects_intro"])
    if d.get("projects_flat"):                      # one line per project
        L += ["- " + b["t"] for p in d["projects"] for b in p["bullets"]]
    else:
        for p in d["projects"]:
            L += ["", "### " + p["title"]] + ["- " + b["t"] for b in p["bullets"]]
    L += ["", "## " + h["skills"]]
    L += ["- **%s:** %s" % (s["label"], ", ".join(s["items"]))
          for s in d["skills"] if not s.get("optional")]
    L += ["", "## " + h["education"]] + ["- " + x for x in d["education"]]
    L += ["", "## " + h["certifications"]] + ["- " + x for x in d["certifications"]]
    return "\n".join(L) + "\n"


# ---- HTML / PDF -----------------------------------------------------------
# Two columns, as in Baver's own CV: a teal sidebar (photo, contact, languages,
# skills, education, certifications) and the main column (name, summary,
# experience with the dates on the right, projects).
SIDE_W = "64mm"
CSS = """
@page { size: A4; margin: 0; }
* { box-sizing: border-box; }
html, body { margin: 0; }
body { font-family: "Liberation Sans", Arial, Helvetica, sans-serif; font-size: 9.2pt;
       line-height: 1.3; color: #1b1b1b; -webkit-print-color-adjust: exact;
       print-color-adjust: exact; }
a { color: %(teal)s; text-decoration: none; }
.page { display: flex; min-height: 297mm; }
.side { width: %(side)s; flex: none; background: %(teal)s; color: #fff;
        padding: 13mm 5.5mm 8mm 6.5mm; font-size: 8.4pt; line-height: 1.32; }
.side a { color: #fff; }
.side img { display: block; width: 34mm; height: 34mm; margin: 0 auto 6mm; border-radius: 50%%;
            border: 0.9mm solid #fff; object-fit: cover; }
.side h2 { margin: 4.2mm 0 1.6mm; padding-bottom: 0.6mm; color: #fff; font-size: 10pt;
           font-weight: 700; border-bottom: 0.3mm solid rgba(255,255,255,.7); letter-spacing: .2pt; }
.side h4 { margin: 1.8mm 0 0.3mm; font-size: 8.4pt; font-weight: 700; }
.side .ln { margin: 0 0 0.3mm; }
.side .edu { margin: 0 0 1.6mm; }
.main { flex: 1; padding: 10mm 10mm 8mm 8mm; }
h1 { margin: 0; font-size: 25pt; line-height: 1.05; font-weight: 700; }
.headline { margin: 1mm 0 0; color: %(teal)s; font-weight: 700; font-size: 10.6pt; }
.main h2 { margin: 4.2mm 0 1.4mm; padding-bottom: 0.5mm; color: %(teal)s; font-size: 11pt;
           font-weight: 700; border-bottom: 0.3mm solid %(teal)s; break-after: avoid; }
p { margin: 0; }
h3 { display: flex; justify-content: space-between; gap: 3mm; margin: 1.6mm 0 0.3mm;
     font-size: 9.4pt; font-weight: 700; break-after: avoid; }
h3 .dates { flex: none; color: #666; font-weight: 400; font-size: 8.4pt; }
ul { margin: 0; padding: 0; list-style: none; }
li { position: relative; padding-left: 4mm; margin: 0.25mm 0; break-inside: avoid; }
li::before { content: "\\2022"; position: absolute; left: 0.8mm; }
.intro { color: #666; font-size: 8.4pt; margin-bottom: 1.2mm; }
.proj { margin: 0 0 1.5mm; break-inside: avoid; }
.block { break-inside: avoid; }
""" % {"teal": TEAL, "side": SIDE_W}

_DATES = re.compile(r"^(.*?),\s*((?:\d{2}/)?\d{4}\s*[–-]\s*(?:(?:\d{2}/)?\d{4}|now|present|heden|nu))\s*$",
                    re.I)


def split_title(title):
    """'Packaging Operator – Katoen Natie, 04/2025 – 11/2025' -> (role/company, dates)."""
    m = _DATES.match(title or "")
    return (m.group(1), m.group(2)) if m else (title, "")


def _photo_tag():
    try:
        with open(PHOTO, "rb") as f:
            b = base64.b64encode(f.read()).decode()
        return '<img src="data:image/jpeg;base64,%s" alt="">' % b
    except OSError:
        return ""


def to_html(d, zoom=1.0):
    h = d["headings"]
    parts = ['<!doctype html><html lang="%s"><head><meta charset="utf-8">'
             "<title>%s - CV</title><style>%s .page{zoom:%s}</style></head><body><div class=\"page\">"
             % (d.get("lang", "en"), html.escape(d["name"]), CSS, zoom)]
    # sidebar
    side = [_photo_tag()]
    side.append("<h2>%s</h2>%s" % (h.get("contact", "CONTACT"), "".join(
        '<div class="ln">%s</div>' % inline_html(x) for x in d["contact"])))
    if d.get("languages"):
        side.append("<h2>%s</h2>%s" % (h.get("languages", "LANGUAGES"), "".join(
            '<div class="ln">%s</div>' % inline_html(x) for x in d["languages"])))
    side.append("<h2>%s</h2>%s" % (h["skills"], "".join(
        "<h4>%s</h4><div>%s</div>" % (html.escape(s["label"]), html.escape(", ".join(s["items"])))
        for s in d["skills"] if not s.get("optional"))))
    side.append("<h2>%s</h2>%s" % (h["education"], "".join(
        '<div class="edu">%s</div>' % inline_html(x) for x in d["education"])))
    side.append("<h2>%s</h2>%s" % (h["certifications"], "".join(
        '<div class="edu">%s</div>' % inline_html(x) for x in d["certifications"])))
    parts.append('<aside class="side">%s</aside>' % "".join(side))
    # main column
    main = ["<h1>%s</h1><div class=\"headline\">%s</div>"
            % (html.escape(d["name"]), inline_html(d["headline"]))]
    main.append("<h2>%s</h2><p>%s</p>" % (h["summary"], inline_html(d["summary"])))

    def blocks(items):
        for e in items:
            t, dates = split_title(e["title"])
            yield ('<div class="block"><h3><span>%s</span><span class="dates">%s</span></h3>'
                   '<ul>%s</ul></div>'
                   % (inline_html(t), html.escape(dates),
                      "".join("<li>%s</li>" % inline_html(b["t"]) for b in e["bullets"])))

    main.append("<h2>%s</h2>" % h["experience"] + "".join(blocks(d["experience"])))
    if d["projects"]:
        main.append("<h2>%s</h2>" % h["projects"])
        if d.get("projects_intro"):
            main.append('<div class="intro">%s</div>' % inline_html(d["projects_intro"]))
        if d.get("projects_flat"):
            main.append("".join('<div class="proj">%s</div>' % inline_html(b["t"])
                                for p in d["projects"] for b in p["bullets"]))
        else:
            main.append("".join(blocks(d["projects"])))
    parts.append('<main class="main">%s</main>' % "".join(main))
    parts.append("</div></body></html>")
    return "".join(parts)


def pdf_pages(pdf_bytes):
    return len(re.findall(rb"/Type\s*/Page[^s]", pdf_bytes))


def render_pdf(browser, d, out_path=None):
    """Print the CV to PDF. Returns (bytes, page_count); writes out_path if given."""
    page = browser.new_page()
    try:
        # One page is the target: a longer text (Dutch runs ~8% longer) is shrunk a
        # few percent at a time instead of spilling onto a second page.
        for zoom in (1.0, 0.97, 0.94, 0.91, 0.88):
            page.set_content(to_html(d, zoom), wait_until="load")
            data = page.pdf(format="A4", print_background=True, prefer_css_page_size=True)
            if pdf_pages(data) <= 1:
                break
    finally:
        page.close()
    if out_path:
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(data)
    return data, pdf_pages(data)


# ---- tailoring: take the model's pick, keep only what is true -------------
_NUM = re.compile(r"\d[\d.,]*\d|\d")


def _numbers(s):
    return {n.strip(".,") for n in _NUM.findall(s)}


def _all_text(d):
    t = [d["headline"], d["summary"]]
    for sec in ("experience", "projects"):
        for e in d[sec]:
            t.append(e["title"])
            t += [b["t"] for b in e["bullets"]]
    for s in d["skills"]:
        t += s["items"]
    return " ".join(t)


# Tools and languages a job posting may ask for that are NOT in the CV. A tailored
# headline, summary or reworded bullet that names one of them is thrown away: the
# model had put "WordPress/Webflow", Python, HubSpot and Salesforce on CVs.
_TOOL_DENY = ("webflow", "hubspot", "photoshop", "illustrator", "indesign", "mailchimp",
              "salesforce", "hootsuite", "marketo", "shopify", "magento", "wix",
              "squarespace", "after effects", "final cut", "adobe", "zapier", "tableau",
              "power bi", "looker", "hotjar", "klaviyo", "activecampaign", "jira", "asana",
              "python", "javascript", "typescript", "angular", "php", "sql", "html", "css",
              "html/css", "gsap", "react", "wpml", "gtm", "tag manager", "wordpress.com",
              "linkedin ads", "meta ads", "tiktok ads", "pinterest ads", "bing ads",
              "figma", "canva")      # gone from the Dec 2026 CV, so no longer claimed


def summary_too_close(master_summary, new_summary):
    """True when a 'tailored' summary is really the general one: same first words, or a
    large share of its 4-word runs copied. A webmaster job must not open with the story
    of moving from code into marketing."""
    def words(s):
        return re.findall(r"[\w']+", plain(s or "").lower())
    a, b = words(master_summary), words(new_summary)
    if not b:
        return True
    if a[:6] == b[:6]:
        return True
    grams = lambda w: {tuple(w[i:i + 4]) for i in range(len(w) - 3)}
    ga, gb = grams(a), grams(b)
    return bool(gb) and len(ga & gb) / len(gb) > 0.25


def unknown_tools(text, master):
    """Every tool/skill named in `text` that the real CV does not contain."""
    low = (text or "").lower()
    have = _all_text(master).lower()
    return [w for w in _TOOL_DENY
            if w not in have and re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low)]


def unknown_tool(text, master):
    """The first tool/skill named in `text` that the real CV does not contain, or None."""
    found = unknown_tools(text, master)
    return found[0] if found else None


def merge_tailored(master, t, lang="en"):
    """Build a tailored CV from `master` and the model's answer `t`.

    The model may reorder and drop the CV's own bullets, reword them lightly,
    and rewrite the headline and summary. Everything it returns is checked:
    unknown ids are ignored, and a headline, summary or rewritten bullet with a
    number or web address that is not in the real CV is thrown away (the master
    text is used instead). The three main jobs always stay. Returns None only if
    the answer is not a JSON object."""
    if not isinstance(t, dict):
        return None
    allowed_nums = _numbers(_all_text(master)) | _numbers(" ".join(master["contact"]))
    master_text = _all_text(master).lower()
    master_links = set(re.findall(r"\(([^)]+)\)", json.dumps(master, ensure_ascii=False)))

    def clean_text(s, maxlen=900):
        s = re.sub(r"\s+", " ", str(s or "")).strip()
        if not s or len(s) > maxlen:
            return None
        if _numbers(s) - allowed_nums:                 # an invented figure
            return None
        if unknown_tool(s, master):                    # a tool he does not have
            return None
        if re.search(r"https?://|www\.", s):
            if set(re.findall(r"\(([^)]+)\)", s)) - master_links or \
                    re.search(r"(?<!\()https?://", s):
                return None
        return s

    out = copy.deepcopy(master)

    headline = clean_text(t.get("headline"), 120)
    if headline:
        out["headline"] = headline
    summary = clean_text(t.get("summary"), 1100)
    if summary and 40 <= len(summary.split()) <= 150:
        out["summary"] = summary

    def pick(section, given):
        """ORDER ONLY. Nothing the candidate has done is ever left out of a tailored
        CV: the model's list says what comes first; every job, project and bullet it
        did not mention follows, in the CV's own order."""
        by_id = {e["id"]: e for e in master[section]}
        said = {}
        for g in (given if isinstance(given, list) else []):
            e = by_id.get(g.get("id")) if isinstance(g, dict) else None
            if e is not None and e["id"] not in said:
                said[e["id"]] = g
        res = []
        for eid in list(said) + [i for i in by_id if i not in said]:
            e, g = by_id[eid], said.get(eid) or {}
            bm = {b["id"]: b for b in e["bullets"]}
            bullets = []
            for gb in (g.get("bullets") or []):
                bid = gb.get("id") if isinstance(gb, dict) else gb
                if bid not in bm or any(b["id"] == bid for b in bullets):
                    continue
                text = bm[bid]["t"]
                if isinstance(gb, dict) and gb.get("text"):
                    new = clean_text(gb["text"], 400)
                    # a rewrite must stay close to the real line: same length
                    # class and still mention the same tools/sites
                    if new and 0.6 <= len(new) / max(len(text), 1) <= 1.5:
                        text = new
                bullets.append({"id": bid, "t": text})
            for b in e["bullets"]:             # whatever the model left out stays, after the rest
                if not any(x["id"] == b["id"] for x in bullets):
                    bullets.append(dict(b))
            res.append({"id": eid, "title": e["title"], "bullets": bullets})
        return res

    order = [e["id"] for e in master["experience"]]
    exp = pick("experience", t.get("experience"))
    exp.sort(key=lambda e: order.index(e["id"]))      # the jobs stay newest first
    out["experience"] = exp
    out["projects"] = pick("projects", t.get("projects"))      # relevant ones first, none removed

    skills = []
    by_label = {s["label"].lower(): s for s in master["skills"]}
    for g in (t.get("skills") if isinstance(t.get("skills"), list) else []):
        base = by_label.get(str(g.get("label", "")).lower()) if isinstance(g, dict) else None
        if not base or any(s["label"] == base["label"] for s in skills):
            continue
        have = {i.lower(): i for i in base["items"]}
        items = []
        for i in (g.get("items") or []):
            real = have.get(str(i).lower())
            if real and real not in items:
                items.append(real)
        items += [i for i in base["items"] if i not in items]      # none dropped, the rest follow
        if items:
            skills.append({"label": base["label"], "items": items})
    for s in master["skills"]:                         # never lose a whole line
        if not s.get("optional") and not any(x["label"] == s["label"] for x in skills):
            skills.append(copy.deepcopy(s))
    # An optional line (Design) is hidden on the general CV; it appears only when
    # the model chose it for this job, and then it is a normal line.
    for s in skills:
        if by_label[s["label"].lower()].get("optional"):
            s["optional"] = False
    out["skills"] = skills
    return out


def from_markdown(md, lang):
    """Rebuild the CV data from the markdown that to_markdown wrote (as stored in a
    tailored CV's cv_text), so a design or photo change can re-print every tailored CV
    without writing them again. Name, contact, headings and education come from the
    master; headline, summary, jobs, projects and skills from the text."""
    m = load_master(lang)
    h = m["headings"]
    lines = md.splitlines()
    d = copy.deepcopy(m)
    d["headline"] = lines[1].strip() if len(lines) > 1 else m["headline"]
    sec, cur = None, None
    summary, exp, proj, skills = [], [], [], []
    for ln in lines[2:]:
        if ln.startswith("## "):
            title = ln[3:].strip()
            sec = next((k for k, v in h.items() if v == title), None)
            cur = None
            continue
        if not ln.strip():
            continue
        if sec == "summary":
            summary.append(ln.strip())
        elif sec in ("experience", "projects"):
            target = exp if sec == "experience" else proj
            if ln.startswith("### "):
                cur = {"id": f"{sec}{len(target)}", "title": ln[4:].strip(), "bullets": []}
                target.append(cur)
            elif ln.startswith("- "):
                if cur is None:                      # flat projects: one line each
                    target.append({"id": f"{sec}{len(target)}", "title": "",
                                   "bullets": [{"id": f"b{len(target)}", "t": ln[2:].strip()}]})
                else:
                    cur["bullets"].append({"id": f"b{len(cur['bullets'])}", "t": ln[2:].strip()})
        elif sec == "skills":
            mm = re.match(r"- \*\*(.+?):\*\* (.*)", ln.strip())
            if mm:
                skills.append({"label": mm.group(1), "items": [i.strip() for i in mm.group(2).split(", ") if i.strip()]})
    if summary:
        d["summary"] = " ".join(summary)
    if exp:
        d["experience"] = exp
    if proj:
        d["projects"] = proj
    if skills:
        d["skills"] = skills
    return d


def rerender_tailored(prepared_dir="docs/prepared"):
    """Re-print every tailored CV PDF from its stored text (after a photo/design change)."""
    import glob
    from playwright.sync_api import sync_playwright
    n = 0
    with sync_playwright() as pw:
        browser = _launch(pw)
        try:
            for f in sorted(glob.glob(os.path.join(prepared_dir, "*.json"))):
                try:
                    dj = json.load(open(f, encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                pdf = os.path.join(prepared_dir, "cv", f"{dj.get('id')}.pdf")
                if (not dj.get("cv_pdf") or not dj.get("cv_text") or not os.path.exists(pdf)
                        or dj.get("cv_ver") != CV_VERSION):
                    continue
                data = from_markdown(dj["cv_text"], "nl" if dj.get("lang") == "nl" else "en")
                render_pdf(browser, data, pdf)
                n += 1
        finally:
            browser.close()
    print(f"re-printed {n} tailored CV(s)")


# ---- command line: rebuild the master CV files ----------------------------
def _launch(pw):
    try:
        return pw.chromium.launch(args=["--no-sandbox"])
    except Exception:
        return pw.chromium.launch(executable_path="/opt/pw-browsers/chromium",
                                  args=["--no-sandbox"])


def build_masters():
    from playwright.sync_api import sync_playwright
    jobs = (("en", "cv.md", "docs/cv.en.md", "docs/cv.pdf"),
            ("nl", "cv.nl.md", "docs/cv.nl.md", "docs/cv-nl.pdf"))
    with sync_playwright() as pw:
        browser = _launch(pw)
        try:
            for lang, md, pub_md, pdf in jobs:
                d = load_master(lang)
                text = to_markdown(d)
                for p in (md, pub_md):
                    with open(os.path.join(HERE, p), "w", encoding="utf-8") as f:
                        f.write(text)
                _, pages = render_pdf(browser, d, os.path.join(HERE, pdf))
                print(f"{lang}: {pdf} ({pages} page(s)), {md}, {pub_md}")
        finally:
            browser.close()


if __name__ == "__main__":
    build_masters()
    if "--tailored" in sys.argv:          # python3 cv_render.py --tailored
        rerender_tailored()
