"""
VDAB Job Bot — finds English-only, no-experience jobs and prepares applications.

How it works (runs on GitHub Actions every hour):
1. Scrapes VDAB job search results for English-language jobs
2. For each NEW job: renders the full description in a headless browser
   (VDAB is a JavaScript app + bot-protected API, so plain HTTP can't see it)
3. Asks Gemini: "Does this need Dutch/French? Does it require experience?"
4. If it passes: Gemini writes a tailored cover letter + email + CV summary
5. Saves everything to docs/jobs.json (shown on the dashboard)
6. Sends a Telegram message so you know there's a new match
"""

import hashlib
import json
import os
import re
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
import html
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

import cv_render
import geo_be

# ---------------------------------------------------------------- settings

# Several searches, not just "english", to widen the net for jobs open to an
# English speaker (many don't literally contain the word "english"). We collect
# titles+URLs cheaply here; the AI then screens each one. The list accumulates
# across runs, so coverage keeps growing instead of being capped at one search.
# We deliberately do NOT scan all ~200k VDAB jobs: ~95% require Dutch/French, so
# rendering+screening them would burn the budget on guaranteed rejections.
def _search(term):
    return f"https://www.vdab.be/vindeenjob/vacatures?trefwoord={term.replace(' ', '%20')}"

# What the candidate wants NOW (Dec 2026): any job in Belgium that needs no
# specialist qualification and works in English, with little or no Dutch,
# nearest to Zwijndrecht first. These are searched FIRST on every run.
PRIORITY_SEARCH_URLS = (
    ["https://www.vdab.be/vindeenjob/jobs/english-jobs"]
    + [_search(t) for t in
       ("english", "engels", "english speaking", "engelstalig", "fluent english",
        "english only", "no dutch", "geen nederlands", "international", "turkish", "turks",
        "customer service english", "klantendienst engels", "customer support",
        "warehouse", "magazijn", "magazijnier", "magazijnmedewerker", "orderpicker",
        "logistiek medewerker", "logistics", "inpakker", "verpakker", "packer",
        "productiemedewerker", "production operator", "operator", "productie",
        "assembly", "montage", "picker", "haven antwerpen", "port of antwerp",
        "chauffeur b", "koerier", "bezorger", "delivery driver", "leveringen",
        "receptionist", "onthaal", "front desk", "hotel", "hospitality", "horeca",
        "keukenhulp", "afwasser", "kitchen", "barista", "bar", "restaurant",
        "winkelmedewerker", "verkoper", "retail", "store", "kassa",
        "call center", "contact center", "helpdesk", "service desk",
        "administratief medewerker", "office assistant", "data entry", "back office",
        "airport", "luchthaven", "zaventem", "event", "host", "steward",
        "allround medewerker", "polyvalent medewerker", "zonder ervaring",
        "no experience", "starter", "junior", "interim", "flexi")]
)
# His old field (marketing / SEO / web / content / AI) is still fine, just no
# longer the focus: a shorter list, walked after the above on every run.
ROTATING_SEARCH_URLS = [
    _search(t) for t in
    ("digital marketing", "marketing", "seo", "content", "wordpress", "webmaster",
     "e-commerce", "webshop", "social media", "online marketing", "marketing assistant",
     "communicatie", "copywriter", "google ads", "ai", "web design",
     "sales support", "customer success", "administrative", "communication")
]
SEARCHES_PER_RUN = int(os.environ.get("SEARCHES_PER_RUN", "100"))   # one run a day: walk every rotating search each run

# Titles in his OLD field (marketing / SEO / web). Still welcome, no longer first.
# NOTE: no bare "sea\b" here — see the _PRIORITY_TIERS comment below. It matched
# the English word in "Sea Logistics" / "Sea Freight", which pulled shipping
# roles into the target field and, downstream, onto the Ready tab.
MARKETING_RX = re.compile(
    r"seo\b|sem\b|\bsea[-\s/&]*(?:seo|sem|specialist|manager|expert|marketeer|"
    r"consultant|campaign|advertis|adverteren|social|ads)\b|(?:seo|sem)[-\s/&]+sea\b|"
    r"google\s*ads|marketing|marketeer|marketer|content|"
    # \bweb\w* not \bweb\b — "Webmaster", "Webdeveloper", "Webredacteur" and
    # "Webbeheerder" are single words, so a boundary after "web" missed every
    # one of them even though they are squarely this candidate's field.
    r"wordpress|copywrit|social\s*media|communicat|digital|\bweb\w*|website|"
    r"web\s*design|webdesign|webshop|front[-\s]?end|\bux\b|\bui\b|e-?commerce|"
    r"growth|\bbrand(?:ing|s)?\b|campaign|advertis|"
    # AI strategy / marketing / automation roles are the target field too. Without
    # this a title like "Jr AI Strategist" is "not marketing", which got it dropped
    # at EURES collection and evicted from the listing before it was ever screened.
    r"\bai\b|a\.i\.|artificial\s*intell|generative|prompt\s*engineer|\bgeo\b|\bllm", re.I)


def is_marketing(title):
    return bool(MARKETING_RX.search(title or ""))


# Jobs anyone can learn on the job — the new target (Dec 2026). Dutch and English
# wording, because VDAB titles are Dutch even when the work is not.
GENERAL_RX = re.compile(
    r"warehouse|magazijn|logisti|order\s*pick|picker|packer|packing|inpak|verpak|packag|"
    r"production|productie|\boperator|assembl|montage|\bline\s*worker|lijnwerker|"
    r"customer\s*(?:service|support|care|success|experience|contact)|klanten(?:dienst|service)|"
    r"call\s*cent|contact\s*cent|helpdesk|help\s*desk|service\s*desk|\bsupport\b|"
    r"reception|onthaal|front\s*desk|concierge|\bhotel|hospitality|horeca|restaurant|"
    r"kitchen|keuken|afwas|dishwash|barista|bartender|\bbar\b|waiter|waitress|serveerster|"
    r"zaalmedewerker|kelner|catering|retail|\bstore|\bshop\b|winkel|verkoper|verkoopster|"
    r"verkoopmedewerker|sales\s*(?:assistant|associate|advisor|adviseur)|cashier|kassa|"
    r"deliver|bezorg|koerier|courier|chauffeur\s*b\b|driver|levering|"
    r"administrat|\badmin\b|office|kantoor|data\s*entry|back\s*office|secretar|"
    r"\bhost(?:ess)?\b|steward|airport|luchthaven|ground\s*handl|"
    r"baggage|bagage|check-?in|event|promot|crew|allround|polyvalent|helper|\bhulp|"
    r"stock|voorraad|inventory|fulfil|sorter|sorteer|scanner|quality\s*control|"
    r"tour\s*guide|tutor|instructor|\btrainer|nanny|au\s*pair|"
    r"medewerker|employee|assistant|assistent|operative|associate|\bagent\b", re.I)
# The word "English" (or Turkish, his mother tongue) in the title itself: the
# surest sign the job can be done without Dutch.
ENGLISH_TITLE_RX = re.compile(r"\benglish\b|\bengels\w*|engelstalig|\bturkish\b|\bturks\b|"
                              r"\bturkse\b|international|\bexpat|no dutch|geen nederlands", re.I)


def is_target(title):
    """Worth keeping in the listing: a general no-specialty job, an English job, or
    his old field."""
    t = title or ""
    return bool(GENERAL_RX.search(t) or ENGLISH_TITLE_RX.search(t) or MARKETING_RX.search(t))


def _idnum(j):
    """Ids are strings. Sorted as text, a 10-digit LinkedIn id ("4482144737")
    ranks BELOW every 8-digit VDAB id ("74417360"), because "4" < "7"."""
    try:
        return int(j["id"])
    except (KeyError, TypeError, ValueError):
        return 0


def trim_listing(allv, other_cap=8000, linkedin_cap=4000):
    """Keep every target listing (general / English / old field, see is_target)
    ever collected, plus the newest
    non-marketing ones. The cap used to be one pool of 8000 sorted by the id AS
    TEXT, so all 8000 slots went to VDAB and EURES and every LinkedIn job whose
    title did not read as marketing was dropped before screening — "Jr AI
    Strategist" (BOI), found by the search on its first page, among them. LinkedIn
    ids are >= 1e9 (EURES ids are kept under that on purpose), so they get a pool
    of their own, and the sort is numeric."""
    mkt = [j for j in allv if is_target(j.get("title", ""))]
    rest = [j for j in allv if not is_target(j.get("title", ""))]
    li = sorted((j for j in rest if _idnum(j) >= 10**9), key=_idnum, reverse=True)[:linkedin_cap]
    other = sorted((j for j in rest if _idnum(j) < 10**9), key=_idnum, reverse=True)[:other_cap]
    return sorted(mkt + li + other, key=_idnum, reverse=True)


# The order inside the screening queue. The AI budget only stretches to so many
# full reads per run, so spend it where the candidate is most likely to be hired:
#   0: the title itself says English / Turkish / international
#   1: a general job anyone can learn (warehouse, hospitality, customer service...)
#   2: his old field (marketing / SEO / web / content / AI)
#   3: everything else
_PRIORITY_TIERS = (ENGLISH_TITLE_RX, GENERAL_RX, MARKETING_RX)
_ENTRY_RX = re.compile(r"\bintern\b|internship|\bstage\b|stagiair|junior|\bjr\.?\b|"
                       r"trainee|starter|entry[-\s]level|zonder ervaring|no experience", re.I)
# Titles that ask for a specialist or a senior go one tier back.
SPECIALIST_RX = re.compile(
    r"\bsenior\b|\bsr\.?\b|\blead\b|\bhead\b|director|directeur|\bchief\b|\bvp\b|"
    r"principal|manager|engineer|ingenieur|developer|ontwikkelaar|architect|"
    r"accountant|boekhoud|controller|jurist|lawyer|advocaat|nurse|verpleeg|\barts\b|doctor|"
    r"pharmac|apothe|psycholo|therapeut|teacher|leerkracht|leraar|docent|"
    r"technician|technieker|technicus|elektricien|electrician|mechanic|mecanicien|"
    r"monteur|lasser|welder|loodgieter|plumber|schrijnwerker|carpenter|metser|"
    r"analyst|analist|consultant|scientist|researcher", re.I)


def title_priority(title):
    """Lower sorts first: the tier (see _PRIORITY_TIERS), entry-level wording half
    a tier forward, a specialist or senior title one tier back."""
    t = title or ""
    tier = next((n for n, rx in enumerate(_PRIORITY_TIERS) if rx.search(t)), len(_PRIORITY_TIERS))
    if _ENTRY_RX.search(t):
        tier -= 0.5
    if SPECIALIST_RX.search(t):
        tier += 1
    return tier


def job_km(job):
    """Straight-line km from Zwijndrecht, or 999 when the place is unknown (the
    unknowns then queue after every job with a known place)."""
    k = geo_be.km_from_home(job.get("location") or "", job.get("title") or "")
    return 999 if k is None else k

# Title pre-screen: the AI reads plain job titles in cheap batches (no page
# render) to shortlist the ones worth a full look, so rendering + full screening
# is spent only on plausible jobs. This is what lets coverage scale.
TITLE_SCREEN_CAP = int(os.environ.get("TITLE_SCREEN_CAP", "2200"))  # titles/run
TITLE_BATCH = 40                                                   # titles per AI call

CANDIDATE_ONELINE = (
    "Looking for ANY job in Belgium that needs no specialist qualification and works "
    "in English, with little or no Dutch. Lives in Zwijndrecht (Antwerp), B driving "
    "licence and own car. Has worked as a packaging operator in logistics (Katoen "
    "Natie), ran a tango studio and taught classes, and did web / SEO / digital "
    "marketing for ~3 years. English fluent, Turkish native, Dutch B1 writing / "
    "A2+ speaking, NO French. KEEP eagerly: warehouse, order picking, packing, "
    "unskilled production / line work, delivery (B licence), customer service or "
    "support in English or Turkish, call centre, reception, hotel / hospitality / "
    "restaurant / kitchen help / barista, retail / shop / cashier, admin / office / "
    "data entry, airport and event jobs, any 'English speaking' job, and his old "
    "field (marketing, SEO, content, web, e-commerce, AI). NOT: skilled trades "
    "(electrician, welder, mechanic, CNC), licensed or degree professions (nurse, "
    "doctor, accountant, engineer, lawyer, teacher), senior / lead / director, "
    "C/CE truck or forklift-certificate jobs, jobs that need French."
)

JOBS_FILE = "docs/jobs.json"      # matched jobs (dashboard reads this)
SEEN_FILE = "seen.json"           # every job ID we fully evaluated (render + AI)
SCREEN_FILE = "screen.json"       # cheap title-screen state: shortlist + rejects
CV_FILE = "cv.md"                 # your master CV
PREPARED_DIR = "docs/prepared"    # pre-written email + cover letter per match
TAILORED_DIR = os.path.join(PREPARED_DIR, "cv")   # <id>.pdf: the CV tailored to that job
CV_TAILOR_BUDGET = int(os.environ.get("CV_TAILOR_BUDGET", "120"))   # backfill per run

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
# Two models on purpose:
#  - EVAL is the high-volume yes/no language filter run every hour on dozens of
#    jobs. flash-lite has a much bigger free daily quota (~1000 req/day vs ~250
#    for flash), so the hourly bot stops hitting 429 quota walls by evening.
#  - WRITE is only used on demand when you actually apply, so quality matters
#    more than volume — it stays on the stronger flash model.
GEMINI_EVAL_MODEL = os.environ.get("GEMINI_EVAL_MODEL", "gemini-2.5-flash-lite")
GEMINI_WRITE_MODEL = os.environ.get("GEMINI_WRITE_MODEL", "gemini-2.5-flash")
GEMINI_URL_TMPL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "{model}:generateContent?key=" + GEMINI_KEY
)

# DeepSeek (OpenAI-compatible) — paid but very cheap and, unlike Gemini's free
# tier, no tiny daily request cap. When a key is present it becomes the default
# engine for the high-volume job evaluation, so the bot can screen the whole
# English job set instead of ~25 jobs/day. ~$0.0005 per job → $5 ≈ 8-10k jobs.
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
# "deepseek-chat" was a V3-era alias that DeepSeek retired; requests still land
# on Flash, but on an alias with no guarantee about where it points next.
# Pinned to the cheap model by name instead: deepseek-flash IS V4.1-Flash,
# and "deepseek-v4-flash" is itself a legacy alias for the same thing. The
# expensive model is deepseek-v4-pro, which this bot has never called.
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
# V4.1 Flash has a "thinking" mode, taken by {"thinking": {"type": "enabled" |
# "disabled"}}. It is on by default and reasoning is billed as output. MEASURED
# with the "DeepSeek probe" workflow on 2 Oct 2026, on the real screening prompt:
# reasoning was 73 of 518 output tokens on a pass and 25 of 160 on a fail
# (14-16%), and disabling it gave identical verdicts on both samples. So it is a
# modest saving, not the main cost: the main cost was the length of what each
# read wrote (see the "FAIL" instructions in eval_prompt). Two samples do not
# prove equal quality across 700 postings, so this is one environment variable
# from being put back.
#   disabled / enabled : send that value
#   default            : send nothing (what the bot did until now)
DS_THINKING = os.environ.get("DS_THINKING", "disabled").strip().lower()
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"

# Which engine screens jobs / writes letters. Prefer DeepSeek for both when its
# key exists: letters are now pre-written for EVERY match (dozens per run), which
# would blow through Gemini's tiny free daily quota.
EVAL_PROVIDER = os.environ.get(
    "EVAL_PROVIDER", "deepseek" if DEEPSEEK_API_KEY else "gemini")
WRITE_PROVIDER = os.environ.get(
    "WRITE_PROVIDER", "deepseek" if DEEPSEEK_API_KEY else "gemini")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.8",
}

READY_CAP = 1500                  # every match fits; 600 was silently deleting 229
REVET_MAX_PRIORITY = float(os.environ.get("REVET_MAX_PRIORITY", "2.5"))  # 0 = SEO/SEA ... 3 = unrelated
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "700"))  # progress is checkpointed, so a long run is safe
# Of those, how many to read in the early pass over the already-collected
# listing, before the closed-sweep and the multi-hour collection phase.
EARLY_SCREEN_READS = int(os.environ.get("EARLY_SCREEN_READS", "300"))
# Shortest posting text worth asking the AI about. Below this there is no
# description to read, only a heading, and the model invents the rest.
MIN_JOB_TEXT = 300

# LinkedIn issues job ids in order, so the gap between a posting's id and the
# newest id we hold is its age — measured at ~496,570 ids/day between 14 Jul and
# 1 Aug 2026. This is the only reliable staleness signal available: the "no
# longer accepting applications" banner is invisible from GitHub's runners
# (LinkedIn answers them with a login wall), and a months-old posting is almost
# always closed. A 45-day gate keeps a genuinely open 5-week-old internship while
# dropping the likes of a 2-year-old listing that surfaced looking "new today".
LI_IDS_PER_DAY = 496570
LI_MAX_AGE_DAYS = int(os.environ.get("LI_MAX_AGE_DAYS", "45"))


def li_age_days(job_id, newest_id):
    """Estimated age in days of a LinkedIn posting; 0 for anything else."""
    try:
        jid = int(job_id)
    except (TypeError, ValueError):
        return 0.0
    if not newest_id or jid < 1_000_000_000:      # VDAB (8) / board (9) ids
        return 0.0
    return max(0.0, (newest_id - jid) / LI_IDS_PER_DAY)


def newest_linkedin_id(jobs):
    ids = [int(j["id"]) for j in list(jobs.get("listing", [])) + list(jobs.get("jobs", []))
           if str(j.get("id", "")).isdigit() and int(j["id"]) >= 1_000_000_000]
    return max(ids) if ids else 0
CHECKPOINT_EVERY = 25  # save + git-push progress this often so a long run can't lose its work
CHECKPOINT_MIN_SECONDS = 15 * 60   # ...but never commit more often than this

# Bump this whenever the fit criteria in evaluate_job change. Saved matches that
# were judged under an older version get re-vetted (a one-time migration) so the
# pool reflects the newest rules instead of leaving stale bad matches around.
CRITERIA_VERSION = 20      # v20 (Dec 2026): any no-specialty job in English; fluent Dutch fails
# Bump when the cheap title-screen rules change, to force a one-time re-screen of
# every previously title-dropped job under the new rules.
TITLE_SCREEN_VERSION = 4   # v4: general jobs (warehouse, hospitality, production line...)
                           # are the target now, so every dropped title is re-read
# Bump when the closed-posting check itself gets smarter, so every job checked by
# the older, weaker version is queued for a fresh look instead of coasting on a
# verdict that method could not actually reach. Version 1 read LinkedIn over
# plain HTTP and called genuinely closed jobs open; version 2 renders the page.
CLOSED_CHECK_VERSION = 2
# Closed jobs are kept (so the app can show them) up to this many, newest first.
# They live in jobs.json next to Ready, not in listing.json: removing a job from
# Ready and filing it under Closed then happens in ONE file. The mid-run
# checkpoint commits jobs.json but not listing.json, so a run that died partway
# would otherwise have taken jobs out of Ready without listing them anywhere.
CLOSED_CAP = int(os.environ.get("CLOSED_CAP", "2000"))   # also feeds your Applied/Skipped history, so keep it roomy
# Every Ready job is re-checked on every run, oldest-checked first. This caps how
# long that may take, so a slow site cannot stretch the run past the 01:00 UTC
# DeepSeek peak; whatever is left over is simply first in line next run.
CLOSED_SWEEP_MINUTES = float(os.environ.get("CLOSED_SWEEP_MINUTES", "75"))
# Sentinel returned by the detail fetchers when a posting exists but is closed
# (LinkedIn "No longer accepting applications"). Distinct from None (= unreadable,
# retry later) so callers actively drop it instead of leaving it in Ready.
LI_CLOSED = "__CLOSED__"

# Posts that are somebody advertising THEMSELVES for hire, not a vacancy. A
# LinkedIn post titled "SEO Reporting Specialist" whose body opens "Why Hire Me"
# reached Ready and ranked third. These phrases are first-person job-seeking and
# effectively never appear in a real employer's advert, so they can be caught
# before spending an AI read on them.
SELF_PROMO_RX = re.compile(
    r"why hire me|\bhire me\b|open to work|#?opentowork|"
    r"\bmy (?:cv|resume|portfolio)\b|available for (?:freelance|hire|projects)|"
    r"i am (?:a|an) [a-z ]{2,30}(?:freelancer|specialist|consultant|marketer|"
    r"developer|designer)\b|op zoek naar (?:werk|een job)|ik zoek (?:werk|een job)|"
    r"ik ben (?:een )?(?:freelance|zelfstandig)", re.I)

# Links that are a tracking redirect rather than a job page — EnglishJobs sends
# every vacancy through /clickout/<hash>, and rendering one yields no posting
# text. Reading these can never succeed, so they are retired on the first
# failure instead of being retried forever.
REDIRECT_URL_RX = re.compile(r"/clickout(?:_alt)?/|/redirect/|/out\?|/goto/", re.I)
REJECTED_CAP = 2000   # show (almost) every not-a-fit so coverage is auditable

# Jobs to always exclude (candidate only has a B driver's licence and does not
# want cleaning/domestic roles). Matched against the job title/slug.
EXCLUDE_RX = re.compile(
    r"poets|huishoud|schoonma|kuis|cleaner|cleaning|household\s*help|"
    r"domestic|"                                    # cleaning / household
    r"truck\s*driver|vrachtwagen|\bce[-\s]?(driver|chauffeur|truck)|"
    r"chauffeur\s*ce|rijbewijs\s*c\b|rijbewijs\s*ce|\bc/ce\b|\bce\b\s*truck|"  # C/CE truck
    r"\bstudent|jobstudent|studenten|vakantie(job|werk)|vacation\s*job",  # student jobs
    re.I,
)


def is_excluded(title):
    return bool(EXCLUDE_RX.search(title or ""))


# Roles the candidate clearly can't do, recognisable from the title alone:
# skilled/manual trades, licensed, medical, aviation, production-line work.
# Cheap pre-filter so we never spend the scarce Gemini quota on obvious non-fits
# — and so they can't sneak back into the pool. Nuanced cases (senior / finance /
# analyst / engineer titles) are left to evaluate_job, which actually reads the CV.
INELIGIBLE_RX = re.compile(
    # Unskilled production / line work is fine now (he packed at Katoen Natie);
    # machine operators usually need a technical background, so they stay out.
    r"machine\s*operator|machineoperator|meat\s*sector|slacht|"
    r"\bgrinder\b|\bwelder\b|\blasser\b|\bcnc\b|heftruck|reachtruck|forklift|"
    r"maintenance\s*technician|onderhoudstechnicus|onderhoudstechnieker|"
    r"medical\s*technologist|laborant|\bnurse\b|verpleeg|"
    r"first\s*officer|\bpilot\b|piloot|cabin\s*crew|"
    r"\bwelding\b|metaalbewerker",
    re.I,
)

INELIGIBLE_REASON = ("This role needs hands-on trade/production experience, a "
                     "licence, or a qualification your CV doesn't show.")


def is_ineligible(title):
    return bool(INELIGIBLE_RX.search(title or ""))


# ---------------------------------------------------------------- helpers

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


class QuotaExhausted(Exception):
    """Raised when Gemini keeps returning 429 — the daily/per-minute quota is spent,
    so retrying just burns more of it. Callers stop the run gracefully."""


class DeepSeekOutOfCredit(Exception):
    """Raised on DeepSeek's 402 Payment Required — the prepaid balance is empty.
    Unlike a 429 this never clears by itself, so ask_llm switches to Gemini for
    the rest of the run rather than failing every call."""


def ask_gemini(prompt, expect_json=False, model=None):
    """Send a prompt to Gemini, return the text reply (or parsed JSON).

    On a 429 we retry only briefly. A 429 usually means the free-tier quota is
    exhausted, in which case hammering it 4× (the old behaviour) wasted ~2 min
    and 4 requests per job for nothing — so we raise QuotaExhausted fast and let
    the run bail while the listing/pool it already has stays intact."""
    url = GEMINI_URL_TMPL.format(model=model or GEMINI_WRITE_MODEL)
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    if expect_json:
        body["generationConfig"] = {"responseMimeType": "application/json"}
    rate_limited = 0
    for attempt in range(3):
        try:
            r = requests.post(url, json=body, timeout=60)
            if r.status_code == 429:            # quota / rate limit
                rate_limited += 1
                if rate_limited >= 2:           # two in a row → quota is gone
                    raise QuotaExhausted()
                time.sleep(6)                   # one short retry for a per-minute blip
                continue
            if r.status_code == 503:            # server busy — transient
                time.sleep(4 * (attempt + 1))
                continue
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            if expect_json:
                text = re.sub(r"^```(json)?|```$", "", text.strip(), flags=re.M)
                return json.loads(text)
            return text
        except QuotaExhausted:
            raise
        except Exception as e:
            print(f"  Gemini error (attempt {attempt+1}): {e}")
            time.sleep(3)
    return None


# ---- What a run actually costs -------------------------------------------
# DeepSeek returns a usage block on every response; the bot used to discard it,
# so "what did that run cost?" had no answer short of the billing dashboard.
# V4.1-Flash list prices, USD per million tokens (third-party figures, so the
# totals below are approximate). Peak is 01:00-04:00 and 06:00-10:00 UTC on
# weekdays and costs exactly double; everything else, the whole weekend
# included, is off-peak.
DS_PRICE = {                       # (cached input, fresh input, output)
    "peak":    (0.006, 0.30, 1.20),
    "offpeak": (0.003, 0.15, 0.60),
}
_ds = {"calls": 0, "hit": 0, "miss": 0, "out": 0, "reasoning": 0,
       "cost": 0.0, "peak_calls": 0, "peak_cost": 0.0,
       "models": {}, "kinds": {}}

# Two hard stops on DeepSeek spend, because a schedule only ever *aims* at the
# cheap hours and a run can drift out of them (GitHub fires cron jobs hours
# late, and a run reading 700 postings takes about five).
#   * peak guard : no DeepSeek calls while peak pricing is in force. Manual runs
#                  (workflow_dispatch) are exempt. DS_PEAK_GUARD=0 disables.
#   * run budget : stop once this run has spent DS_RUN_BUDGET dollars.
# Either stop raises QuotaExhausted, which every AI loop already handles by
# stopping cleanly and leaving the unread jobs queued for the next run.
DS_RUN_BUDGET = float(os.environ.get("DS_RUN_BUDGET", "0.25"))
DS_PEAK_GUARD = (os.environ.get("DS_PEAK_GUARD", "1") != "0"
                 and os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch")
_ds_stop_said = False
_DS_THINKING_REJECTED = False      # set if the API refuses the thinking field


def _ds_is_peak(now=None):
    now = now or datetime.now(timezone.utc)
    if now.weekday() >= 5:         # the whole weekend bills off-peak
        return False
    return 1 <= now.hour < 4 or 6 <= now.hour < 10


def ds_blocked():
    """Why DeepSeek must not be called right now, or None if it may be."""
    if DS_PEAK_GUARD and _ds_is_peak():
        return "DeepSeek peak pricing (double rate) is in force"
    if _ds["cost"] >= DS_RUN_BUDGET:
        return f"this run's DeepSeek budget (${DS_RUN_BUDGET:.2f}) is spent"
    return None


def _ds_kind(prompt):
    """What a call was for, from the first words of its prompt — so the summary
    can say where the money went instead of just how much."""
    head = (prompt or "")[:60]
    if head.startswith("Belgian job titles"):
        return "titles"
    if head.startswith("You screen Belgian job postings"):
        return "reads"
    if "career writer" in head:
        return "letters"
    return "other"


def _ds_record(usage, model=None, kind="other"):
    """Tally one response's tokens and what they cost at the rate in force now."""
    if not usage:
        return
    hit = int(usage.get("prompt_cache_hit_tokens") or 0)
    miss = int(usage.get("prompt_cache_miss_tokens") or 0)
    if not hit and not miss:       # no cache breakdown: treat it all as fresh
        miss = int(usage.get("prompt_tokens") or 0)
    out = int(usage.get("completion_tokens") or 0)
    reasoning = int((usage.get("completion_tokens_details") or {})
                    .get("reasoning_tokens") or 0)
    peak = _ds_is_peak()
    p_hit, p_miss, p_out = DS_PRICE["peak" if peak else "offpeak"]
    cost = (hit * p_hit + miss * p_miss + out * p_out) / 1_000_000
    _ds["calls"] += 1
    _ds["hit"] += hit
    _ds["miss"] += miss
    _ds["out"] += out
    _ds["reasoning"] += reasoning
    _ds["cost"] += cost
    if peak:
        _ds["peak_calls"] += 1
        _ds["peak_cost"] += cost
    if model:
        _ds["models"][model] = _ds["models"].get(model, 0) + 1
    k = _ds["kinds"].setdefault(kind, {"calls": 0, "out": 0, "cost": 0.0})
    k["calls"] += 1
    k["out"] += out
    k["cost"] += cost


def ds_cost_summary():
    if not _ds["calls"]:
        return "DeepSeek: no calls this run."
    tin = _ds["hit"] + _ds["miss"]
    part = (f", ${_ds['peak_cost']:.3f} of it at peak rates ({_ds['peak_calls']} calls)"
            if _ds["peak_calls"] else ", all of it off-peak")
    think = (f", of which {_ds['reasoning']:,} were reasoning" if _ds["reasoning"] else "")
    lines = [f"DeepSeek: {_ds['calls']:,} calls, {tin + _ds['out']:,} tokens "
             f"({tin:,} in / {_ds['out']:,} out{think}, "
             f"{_ds['hit'] / max(tin, 1):.0%} of input served from cache) "
             f"- about ${_ds['cost']:.3f}{part}"]
    if _ds["models"]:
        lines.append("  served by: " + ", ".join(
            f"{m} x{n}" for m, n in sorted(_ds["models"].items())))
    if _ds["kinds"]:
        lines.append("  by purpose: " + " | ".join(
            f"{k} {v['calls']} calls ${v['cost']:.3f} ({v['out'] // max(v['calls'], 1)} out/call)"
            for k, v in sorted(_ds["kinds"].items(), key=lambda kv: -kv[1]["cost"])))
    return "\n".join(lines)


def ask_deepseek(prompt, expect_json=False):
    """Call DeepSeek's OpenAI-compatible chat endpoint. Returns text or parsed
    JSON. DeepSeek is paid (cheap) with no tiny daily cap, so no QuotaExhausted
    dance — a 429 here is a brief rate blip, not a wall."""
    global _DS_THINKING_REJECTED
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}",
               "Content-Type": "application/json"}
    body = {
        "model": DEEPSEEK_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "stream": False,
    }
    if expect_json:
        body["response_format"] = {"type": "json_object"}
    if DS_THINKING in ("disabled", "enabled") and not _DS_THINKING_REJECTED:
        body["thinking"] = {"type": DS_THINKING}
    for attempt in range(4):
        try:
            r = requests.post(DEEPSEEK_URL, headers=headers, json=body, timeout=120)
            if r.status_code == 429:
                time.sleep(4 * (attempt + 1))
                continue
            # If the API does not accept the thinking field, a wrong guess about
            # its name must not take the whole bot down: drop it, remember that,
            # and carry on exactly as before.
            if (r.status_code == 400 and "thinking" in body
                    and "thinking" in (r.text or "").lower()):
                _DS_THINKING_REJECTED = True
                body.pop("thinking", None)
                print("  DeepSeek rejected the thinking field — continuing without it.")
                continue
            # 402 = the prepaid balance is empty. Retrying cannot fix that, and
            # every later call would burn 4 more attempts while the run quietly
            # screens nothing. Raise so ask_llm can switch to Gemini instead.
            if r.status_code == 402:
                raise DeepSeekOutOfCredit(
                    "DeepSeek returned 402 Payment Required — the account balance is empty.")
            r.raise_for_status()
            data = r.json()
            _ds_record(data.get("usage"), data.get("model"), _ds_kind(prompt))
            text = data["choices"][0]["message"]["content"]
            if expect_json:
                text = re.sub(r"^```(json)?|```$", "", text.strip(), flags=re.M)
                return json.loads(text)
            return text
        except DeepSeekOutOfCredit:
            raise
        except Exception as e:
            print(f"  DeepSeek error (attempt {attempt+1}): {e}")
            time.sleep(3)
    return None


# Set once a 402 is seen, so the rest of the run goes straight to Gemini instead
# of re-discovering the empty balance on every single call.
_DEEPSEEK_DEAD = False


def ask_llm(prompt, expect_json=False, provider=None, gemini_model=None):
    """Route a prompt to the chosen engine. DeepSeek for cheap high-volume
    screening; Gemini otherwise (with the caller's chosen Gemini model).

    If DeepSeek's balance runs out mid-run it would otherwise fail every call
    and the run would screen nothing while still reporting success — the bot
    looked healthy for three days that way. Fall back to Gemini instead: its
    free tier is small, so far fewer jobs get through, but the feed keeps
    moving until the balance is topped up."""
    global _DEEPSEEK_DEAD, _ds_stop_said
    provider = provider or EVAL_PROVIDER
    if provider == "deepseek" and DEEPSEEK_API_KEY and not _DEEPSEEK_DEAD:
        why = ds_blocked()
        if why:
            # Stop, do not fall back: Gemini's free quota is tiny and would just
            # produce a handful of reads at a different quality. Whatever is
            # unread stays queued and the next run picks it up.
            if not _ds_stop_said:
                _ds_stop_said = True
                print(f"  ⏸  Stopping AI for this run: {why}. "
                      f"Unread jobs stay queued for the next run.")
            raise QuotaExhausted()
        try:
            return ask_deepseek(prompt, expect_json)
        except DeepSeekOutOfCredit as e:
            _DEEPSEEK_DEAD = True
            print(f"  ⚠️  {e}\n"
                  f"  ⚠️  Falling back to Gemini for the rest of this run "
                  f"(small free quota — top up DeepSeek to restore full speed).")
            send_telegram(
                "<b>⚠️ DeepSeek balance empty</b>\nThe job bot fell back to "
                "Gemini's small free quota, so far fewer jobs get screened per "
                "run. Top up DeepSeek to restore full speed.")
    if not GEMINI_KEY:
        return None
    return ask_gemini(prompt, expect_json, model=gemini_model or GEMINI_WRITE_MODEL)


def send_telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT:
        print("  (Telegram not configured, skipping notification)")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT, "text": message,
                  "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=30,
        )
    except Exception as e:
        print(f"  Telegram error: {e}")


# ---------------------------------------------------------------- scraping

def _slug_title(url):
    """Turn a VDAB job URL (.../vacatures/{id}/{slug}) into a readable title."""
    m = re.search(r"/vacatures/\d+/([^/?#]+)", url)
    if not m:
        return "Vacature"
    words = m.group(1).replace("-", " ").strip()
    return (words[:1].upper() + words[1:]) if words else "Vacature"


def _dismiss_cookies(page):
    for sel in (
        "#onetrust-accept-btn-handler",
        'button:has-text("Alle cookies aanvaarden")',
        'button:has-text("Aanvaarden")',
        'button:has-text("Accepteren")',
        'button:has-text("Accept all")',
    ):
        try:
            page.click(sel, timeout=1500)
            return
        except Exception:
            pass


NEXT_BTN = "a:has-text('Volgende'), button:has-text('Volgende')"


def collect_links(browser, search_url, cap=5000, budget_s=40, max_pages=25):
    """Walk VDAB's real search results page by page (clicking the "Volgende"
    next button) collecting (job_url, job_id) pairs. VDAB uses numbered
    pagination, not infinite scroll. Bounded by cap links / budget / max_pages."""
    page = browser.new_page(
        user_agent=HEADERS["User-Agent"],
        locale="nl-BE",
        extra_http_headers={"Accept-Language": HEADERS["Accept-Language"]},
    )
    found = {}
    t0 = time.time()
    pages_done = 0
    try:
        page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
        _dismiss_cookies(page)
        page.wait_for_timeout(1800)

        stagnant = 0
        for pages_done in range(1, max_pages + 1):
            hrefs = page.eval_on_selector_all(
                "a[href*='/vindeenjob/vacatures/']",
                "els => els.map(e => e.getAttribute('href'))",
            )
            before = len(found)
            for h in hrefs:
                m = re.search(r"/vindeenjob/vacatures/(\d+)", h or "")
                if m:
                    url = h if h.startswith("http") else "https://www.vdab.be" + h
                    found[m.group(1)] = url.split("?")[0]
            added = len(found) - before

            if len(found) >= cap or time.time() - t0 > budget_s:
                break

            nxt = page.query_selector(NEXT_BTN)
            if not nxt:
                break
            try:
                nxt.scroll_into_view_if_needed(timeout=1500)
                nxt.click(timeout=2500)
            except Exception:
                break
            page.wait_for_timeout(1500)

            if added == 0:  # a page added nothing new → we've reached the end
                stagnant += 1
                if stagnant >= 2:
                    break
            else:
                stagnant = 0

        print(f"  collect: {len(found)} links, {pages_done} pages, {int(time.time() - t0)}s")
    except Exception as e:
        print(f"  collect error {search_url}: {e}")
    finally:
        page.close()
    return {(u, jid) for jid, u in found.items()}


# ---- LinkedIn (secondary source) -------------------------------------------
# LinkedIn has no open API and blocks scrapers hard (HTTP 999/429 on datacenter
# IPs like GitHub Actions). The only public path is the "jobs-guest" endpoints,
# which return listings + descriptions WITHOUT login. Best-effort: every failure
# is swallowed so the VDAB run is never affected, and on a rate-limit block we
# back off for the rest of the run. LinkedIn ids are ~10 digits (VDAB ~8), so
# they don't collide; jobs carry src="linkedin" and are applied to via LinkedIn.
# Split like the VDAB searches: the on-target queries run every time, the rest
# rotate a slice per run. Asking for all 40 in one run is ~180 requests, which
# earned an HTTP 429 and cost us the tail of the list anyway — half the volume
# per run covers the same ground over two runs without the block.
LI_PRIORITY_KEYWORDS = [
    # Dec 2026: any job without a specialty that works in English, most likely
    # hires first (a rate-limit block can end the LinkedIn pass early, so the
    # order is also the priority).
    "english speaking", "english", "fluent english", "english customer service",
    "customer service english", "customer support english", "turkish speaking",
    "turkish", "no dutch required", "international",
    "warehouse", "warehouse operative", "warehouse associate", "warehouse worker",
    "order picker", "picker packer", "packer", "logistics operator", "logistics assistant",
    "production operator", "production worker", "operator", "assembly",
    "delivery driver", "courier", "driver",
    "customer service", "customer support", "customer care", "call center",
    "contact center", "helpdesk", "service desk", "it support",
    "receptionist", "front desk", "front office", "guest relations", "concierge",
    "hotel", "hospitality", "restaurant", "kitchen assistant", "barista", "waiter",
    "bartender", "catering",
    "retail", "sales associate", "store associate", "shop assistant", "cashier",
    "administrative assistant", "office assistant", "data entry", "back office",
    "admin", "secretary",
    "airport", "ground handling", "check-in agent", "event staff", "host",
    "entry level", "no experience", "junior", "graduate", "starter", "trainee",
    "remote customer support",
]
# His old field, still searched every run, after the above.
LI_OLD_FIELD_KEYWORDS = [
    # SEO / SEA
    "seo", "seo specialist", "seo manager", "seo consultant", "seo analyst",
    "seo copywriter", "seo content", "seo executive", "search engine optimization",
    "technical seo", "sea specialist", "ppc specialist", "sem specialist",
    # AI: "Jr AI Strategist" (BOI, Antwerp) was open for weeks and never
    # collected. A probe confirmed LinkedIn returns it first for "ai strategist";
    # it was missed because the old 7-minute LinkedIn budget ran out before this
    # term was reached. These run right after SEO so a block later cannot cost them.
    "ai strategist", "junior ai", "ai marketing", "ai specialist", "ai consultant",
    "prompt engineer", "ai automation", "ai content", "geo specialist",
    "generative ai", "junior consultant ai", "ai coordinator", "ai assistant",
    "ai operations", "ai implementation", "llm specialist", "no-code",
    "automation specialist", "workflow automation", "chatbot",
    # Web / WordPress / site building / e-commerce
    "webmaster", "wordpress", "wordpress developer", "wordpress specialist",
    "wordpress consultant", "web designer", "web design", "website manager",
    "web editor", "web content", "web content manager", "woocommerce", "shopify",
    "shopify developer", "elementor", "webflow", "front-end", "frontend developer",
    "web developer", "junior web developer", "webshop", "webshop manager",
    "e-commerce", "e-commerce manager", "e-commerce specialist",
    "ux designer", "ui designer",
    # Digital marketing
    "digital marketing", "digital marketeer", "digital marketing specialist",
    "digital marketing executive", "digital marketing coordinator",
    "online marketing", "online marketeer", "marketing", "marketing specialist",
    "marketing executive", "marketing coordinator", "marketing officer",
    "google ads", "performance marketing", "growth marketing", "growth marketer",
    "content marketing", "content marketeer", "content manager", "content specialist", "content creator",
    "performance marketeer", "growth marketeer", "brand marketeer",
    "marketing communications", "marketing & communicatie", "social media marketeer",
    "graphic designer", "grafisch vormgever", "visual designer",
    "copywriter", "email marketing", "crm specialist", "marketing automation",
    "conversion optimization", "digital specialist", "communications",
    "communication officer", "communication specialist",
    # Entry level: exactly this candidate's level, narrow enough that the whole
    # result set is seen.
    "junior marketing", "junior digital marketing", "marketing assistant",
    "marketing medewerker", "trainee marketing", "marketing intern",
    "digital marketing intern", "marketing internship", "seo intern",
    "stage marketing", "stage digitale marketing", "marketing stagiair",
    "junior seo", "junior content", "junior wordpress", "junior copywriter",
    "graduate marketing", "management trainee digital",
    # Remote (the candidate already works fully remote)
    "remote marketing", "remote seo", "remote content", "remote wordpress",
    "work from home marketing",
    # Dutch titles
    "marketeer", "digitale marketeer", "webredacteur", "online redacteur",
    "communicatiemedewerker", "marketing en communicatie", "zoekmachine marketing",
    "seo medewerker", "e-commerce medewerker",
]
# Looser or vaguer terms. These ALSO run every run (see LI_ROTATE_PER_RUN) — they
# only come after the list above, so a block costs these first.
LI_ROTATING_KEYWORDS = [
    "social media", "social media manager", "social media specialist",
    "social media coordinator", "content intern", "communications intern",
    "stage communicatie", "stage content", "stage social media",
    "community manager", "cms", "web analyst", "analytics", "aeo", "llm",
    "digital project coordinator", "marketing technologist", "product marketing",
    "marketing operations", "ux writer", "digital consultant", "digital strategist",
    "customer success",
]
# The old field goes first among the rotating terms; all of them run every run.
LI_ROTATING_KEYWORDS = LI_OLD_FIELD_KEYWORDS + LI_ROTATING_KEYWORDS
LI_ROTATE_PER_RUN = len(LI_ROTATING_KEYWORDS)   # one run a day: search them all, every run
LI_GUEST_SEARCH = ("https://www.linkedin.com/jobs-guest/jobs/api/"
                   "seeMoreJobPostings/search")
LI_GUEST_JOB = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/"
# The guest endpoint above returns ONLY the description body, so the "No longer
# accepting applications" banner — which lives in the posting's top card — can
# never appear in it. That is why closed LinkedIn jobs kept sitting in the feed.
# The public job page does render that banner for logged-out visitors.
LI_PUBLIC_JOB = "https://www.linkedin.com/jobs/view/"
LI_CLOSED_MARKERS = (
    "no longer accepting applications",
    "aanvaardt geen sollicitaties meer",
    "not currently accepting applications",
    "no longer available",
    "closed-job",
)
LI_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9,nl;q=0.8",
    "X-Requested-With": "XMLHttpRequest",
}


def _li_job_id(card):
    urn = card.get("data-entity-urn", "") or ""
    m = re.search(r"jobPosting:(\d+)", urn)
    if m:
        return m.group(1)
    a = card.select_one("a[href*='/jobs/view/']")
    if a and a.get("href"):
        m = re.search(r"/jobs/view/(?:[^/?]*-)?(\d+)", a["href"])
        if m:
            return m.group(1)
    return None


def collect_linkedin(keywords=None, pages_per_kw=6, budget_s=7200, known=None, state=None):
    """Scrape LinkedIn's public guest job search for Belgium. Returns
    {id: {id,url,title,company,location,src}}. Swallows all errors.

    sortBy=DD asks for newest-first. LinkedIn's default is relevance, which for a
    crawler that only reads the first pages means a fresh posting can sit behind
    a hundred older "more relevant" ones and never be collected at all.

    LinkedIn answers HTTP 429 after a short burst, but it recovers within
    seconds-to-minutes and the 429s are patchy (a probe saw one on page 5 of one
    term and none on the next term a second later). The old code treated the
    first block as the end of the whole pass, which on a 147-term list would have
    thrown away everything after it. Now: wait and retry, move a still-blocked
    term to the end of the queue, cool down for five minutes if several terms in
    a row stay blocked, and only give up after three such cool-downs."""
    keywords = list(keywords or (LI_PRIORITY_KEYWORDS + LI_ROTATING_KEYWORDS))
    # The 2-hour budget used to run out after ~55 of ~140 terms, always at the same
    # place, so "marketing", "content marketing", "social media"... were never
    # searched at all. Two fixes: terms cut off last run go FIRST this run, and a
    # term stops paging once two pages bring nothing we have not already got from
    # an earlier run (results are newest first, so older pages are known too).
    known = set(known or ())
    if state is not None:
        tail = [k for k in state.get("li_kw_tail", []) if k in keywords]
        keywords = tail + [k for k in keywords if k not in tail]
        state["li_kw_tail"] = []
    found, t0 = {}, time.time()
    st = {"stuck": 0, "cool": 0}

    def fetch(kw, pg):
        """Response, or None while LinkedIn keeps blocking us."""
        for wait in (0, 20, 60):
            if wait:
                time.sleep(wait)
            try:
                r = requests.get(LI_GUEST_SEARCH,
                                 params={"keywords": kw, "location": "Belgium",
                                         # 60 days, not 30: postings a month old
                                         # are still open and were falling off
                                         # the edge of the window unseen.
                                         "f_TPR": "r5184000", "sortBy": "DD",
                                         "start": pg * 10},
                                 headers=LI_HEADERS, timeout=25)
            except Exception as e:
                print(f"  linkedin search error ({kw}): {e}")
                return False
            if r.status_code not in (429, 999, 403):
                return r
            print(f"  linkedin blocked (HTTP {r.status_code}) on {kw!r} p{pg}"
                  + (f" — retrying after {[20, 60][wait == 20]} s" if wait < 60 else ""))
        return None

    def scrape(kw):
        """True when the term was read to the end, False if it was cut short by a block."""
        dry = 0
        for pg in range(pages_per_kw):
            if time.time() - t0 > budget_s:
                return True
            r = fetch(kw, pg)
            if r is None:
                st["stuck"] += 1
                if st["stuck"] >= 3:
                    st["cool"] += 1
                    if st["cool"] > 3:
                        raise StopIteration
                    print("  linkedin: blocked on 3 terms in a row — cooling down 5 min")
                    time.sleep(300)
                    st["stuck"] = 0
                return False
            if r is False or r.status_code != 200 or not r.text.strip():
                return True
            st["stuck"] = 0
            soup = BeautifulSoup(r.text, "html.parser")
            added = fresh = 0
            for c in soup.select("li"):
                jid = _li_job_id(c)
                if not jid or jid in found:
                    continue
                fresh += jid not in known
                te = c.select_one(".base-search-card__title, h3")
                title = te.get_text(strip=True) if te else ""
                if not title:
                    continue
                ce = c.select_one(".base-search-card__subtitle, h4")
                le = c.select_one(".job-search-card__location")
                found[jid] = {
                    "id": jid,
                    "url": f"https://www.linkedin.com/jobs/view/{jid}",
                    "title": title,
                    "company": ce.get_text(strip=True) if ce else "",
                    "location": le.get_text(strip=True) if le else "",
                    "src": "linkedin",
                }
                added += 1
            print(f"  linkedin '{kw}' p{pg}: +{added}, {fresh} never seen before (total {len(found)})")
            # A page with nothing new (to this run or to any earlier run) usually
            # means the rest of this term is ground already covered — give it one
            # more page before moving on. Two such pages in a row does mean done.
            dry = dry + 1 if fresh == 0 else 0
            if dry >= 2:
                return True
            time.sleep(4.0)   # slow on purpose: a run a day, time is free, and bursts draw a 429
        return True

    deferred, pos = [], 0
    try:
        for pos, kw in enumerate(keywords):
            if time.time() - t0 > budget_s:
                print(f"  linkedin: budget spent, {kw!r} onwards skipped this run "
                      f"({len(keywords) - pos} terms go first next run)")
                break
            if not scrape(kw):
                deferred.append(kw)
        else:
            pos = len(keywords)
        for kw in deferred:                      # one more try at the blocked terms
            if time.time() - t0 > budget_s:
                break
            print(f"  linkedin: second try for {kw!r}")
            scrape(kw)
    except StopIteration:
        print("  linkedin: still blocked after three cool-downs — stopping for this run")
    if state is not None:
        state["li_kw_tail"] = keywords[pos:] + [k for k in deferred if k not in keywords[pos:]]
    print(f"  linkedin: collected {len(found)} jobs in {int(time.time() - t0)}s")
    return found


# ---------------------------------------------------------------------------
# Third source: the English-language Belgian job boards. LinkedIn and VDAB miss
# jobs that are only advertised on these, and several of them are where the
# English-speaking-in-Belgium postings actually live.
#
# Their HTML cannot be inspected from here (the sandbox is firewalled from every
# one of them, same as VDAB and LinkedIn), so this deliberately avoids per-site
# CSS selectors that I would only be guessing at. Instead it renders a listing
# page and keeps the links that look like job postings, which is a shape every
# board shares. Each board logs what it fetched and the first titles it found,
# so the run log says exactly which config needs correcting.
JOB_BOARDS = [
    # No "www." on this one — that hostname does not resolve at all, which is
    # what the first run's "failed" was. Listing paths below are the site's own.
    {"name": "englishjobs.be",
     # This board doesn't host postings: every vacancy is a /clickout/<hash>
     # redirect to the employer's own page, which is where applying happens
     # anyway. Rendering the redirect lands on the real posting.
     "job_rx": r"^/clickout(?:_alt)?/[0-9a-f]{6,}",
     "pages": ["https://englishjobs.be/in/antwerp",
               "https://englishjobs.be/in/mechelen",
               "https://englishjobs.be/in/ghent",
               "https://englishjobs.be/in/brussels",
               "https://englishjobs.be/jobs/customer_service",
               "https://englishjobs.be/jobs/logistics",
               "https://englishjobs.be/jobs/warehouse",
               "https://englishjobs.be/jobs/hospitality",
               "https://englishjobs.be/jobs/administration",
               "https://englishjobs.be/jobs/sales",
               "https://englishjobs.be/jobs/marketing",
               "https://englishjobs.be/jobs/intern_internship"]},
    {"name": "jobinbelgium.com",
     # Postings live under /vacancies/<slug> — 141 of them on the search page.
     "job_rx": r"^/vacancies/[^/]{3,}",
     "pages": ["https://www.jobinbelgium.com/",
               "https://www.jobinbelgium.com/jobs/",
               "https://www.jobinbelgium.com/?s=english",
               "https://www.jobinbelgium.com/?s=antwerp",
               "https://www.jobinbelgium.com/?s=customer",
               "https://www.jobinbelgium.com/?s=warehouse",
               "https://www.jobinbelgium.com/?s=hotel",
               "https://www.jobinbelgium.com/?s=assistant",
               "https://www.jobinbelgium.com/?s=marketing"]},
    {"name": "stepstone.be",
     # Confirmed working: /jobs--<Title>-<City>-<Company>--<id>-inline.html.
     "pages": ["https://www.stepstone.be/jobs/english",
               "https://www.stepstone.be/jobs/customer-service",
               "https://www.stepstone.be/jobs/warehouse",
               "https://www.stepstone.be/jobs/logistics",
               "https://www.stepstone.be/jobs/receptionist",
               "https://www.stepstone.be/jobs/administrative-assistant",
               "https://www.stepstone.be/jobs/call-center",
               "https://www.stepstone.be/jobs/operator",
               "https://www.stepstone.be/jobs/driver",
               "https://www.stepstone.be/jobs/retail",
               "https://www.stepstone.be/jobs/hospitality",
               "https://www.stepstone.be/jobs/marketing",
               "https://www.stepstone.be/jobs/digital-marketing",
               "https://www.stepstone.be/jobs/seo",
               "https://www.stepstone.be/jobs/content",
               "https://www.stepstone.be/jobs/wordpress",
               "https://www.stepstone.be/jobs/e-commerce"]},
    # Two attempts each, both evidence-based, both dead. jobsinbrussels.com went
    # from 181 links to serving the runner a page with zero anchors — it is
    # blocking us or rendering entirely in JS. findajobinbelgium.com links only
    # /search and /alllocations, never a posting. Left in with a single cheap
    # page each in case they change; they cost a couple of seconds a run.
    {"name": "jobsinbrussels.com",
     "pages": ["https://www.jobsinbrussels.com/search?q=marketing"]},
    {"name": "findajobinbelgium.com",
     "pages": ["http://www.findajobinbelgium.com/search?language=English+only"]},
]
# Generic shape of a job-detail URL across boards: a /job/, /vacature/, /vacancy/,
# /offre/... segment followed by a slug with some substance to it.
BOARD_JOB_RX = re.compile(
    r"/(?:job|jobs|vacature|vacatures|vacancy|vacancies|offre|offres|emploi|"
    r"emplois|position|opening|listing)[a-z-]*[-/][^?#]{8,}", re.I)
# Editorial and browse pages that sit under the same /job... prefix as the real
# vacancies. Round two pulled in "/blog/job-description/project-manager" and
# "/blog/job-sector/be-or-become-a-marketing-and-sales-employee" as if they were
# jobs; they are career-advice articles.
BOARD_SKIP_RX = re.compile(
    r"/(?:blog|news|article|advice|guide|tips|about|faq|press|company|companies|"
    r"employer|employers|recruiter|category|categories|sector|sectors)(?:/|$)", re.I)
# What actually distinguishes a posting from a browse page: postings carry an id.
# Slug shape alone is not enough — "/jobs/Government-and-Social-Profit" and
# "/jobs/construction-material-and-real-estate" are categories that look exactly
# like role slugs. A board whose postings have no id in the URL needs its own
# "job_rx" in JOB_BOARDS, taken from the link census the misses print below.
BOARD_SLUG_RX = re.compile(r"\d{4,}")
BOARD_PER_PAGE = 60          # links kept per listing page
BOARD_BUDGET_S = 900


def board_job_id(url):
    """Stable numeric id for a board posting. Numeric because the whole pipeline
    sorts on int(id); 9 digits keeps it clear of VDAB's 8 and LinkedIn's 10."""
    h = int(hashlib.sha1(url.encode("utf-8")).hexdigest()[:12], 16)
    return str(100_000_000 + h % 900_000_000)


def dedupe_key(title, company):
    """What counts as 'the same job' across two boards. Titles get punctuation and
    the usual (m/v/x)-style noise stripped; without a company name the title alone
    is too weak a key ("Digital Marketing Intern" is a dozen different jobs), so
    those are kept rather than silently dropped."""
    t = re.sub(r"\(.*?\)|\bm/v/x\b|\bm/f\b|\bh/f\b", " ", (title or "").lower())
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    c = re.sub(r"[^a-z0-9]+", " ", (company or "").lower()).strip()
    c = re.sub(r"\b(nv|sa|bv|bvba|sprl|srl|vzw|asbl|group|belgium|belgie)\b", "", c).strip()
    return f"{t}|{c}" if t and c else None


def _full(parts):
    """Path plus query, for the link census. jobinbelgium.com linked 141 things
    that all share the path /vacancies/ — the difference between them has to be
    in the query string, and a census that drops it can't show that."""
    return parts.path + (f"?{parts.query}" if parts.query else "")


def board_url_is_posting(path, board=None):
    """Is this board path one vacancy, rather than a category listing or a
    career-advice article? A board with a confirmed detail-URL shape says so
    with its own job_rx; otherwise we fall back to "the URL carries an id"."""
    if BOARD_SKIP_RX.search(path):
        return False
    own = (board or {}).get("job_rx")
    if own:
        return bool(re.search(own, path, re.I))
    return bool(BOARD_SLUG_RX.search(path))


# Jobs that are simply not in Belgium. LinkedIn's Belgium search returns plenty
# of them — a Vietnamese-language SEO post, a Barcelona agency role, call-centre
# work in Lisbon. They are only worth showing if the work can actually be done
# from here, which means remote AND in English.
BE_PLACE_RX = re.compile(
    r"belgi|brussel|bruxelles|vlaan|flemish|wallon|antwerp|gent\b|ghent|leuven|louvain|"
    r"li[eè]ge|charleroi|brugge|bruges|hasselt|mechelen|namur|namen|kortrijk|aalst|genk|"
    r"oostende|ostend|sint-niklaas|roeselare|turnhout|zaventem|diegem|waterloo|wavre|"
    r"mons|tournai|ieper|lier\b|herentals|deinze|dendermonde|halle|vilvoorde|tienen|"
    r"geel\b|mol\b|beveren|wilrijk|berchem|kontich|aartselaar|edegem|schoten|ranst|"
    r"limburg|brabant|hainaut|west-vl|oost-vl|kempen|ardennes|eupen|arlon|verviers", re.I)
FOREIGN_PLACE_RX = re.compile(
    r"\b(spain|espa[nñ]a|portugal|greece|france|germany|deutschland|netherlands|holland|"
    r"austria|[oö]sterreich|vietnam|vi[eệ]t\s*nam|india|poland|polska|romania|bulgaria|"
    r"czech|hungary|turkey|t[uü]rkiye|morocco|egypt|u\.?a\.?e\.?|united arab|"
    r"united states|u\.?s\.?a\.?|canada|brazil|mexico|philippines|indonesia|malaysia|"
    r"singapore|china|japan|korea|ukraine|serbia|croatia|slovenia|slovakia|lithuania|"
    r"latvia|estonia|finland|sweden|norway|denmark|iceland|ireland|united kingdom|"
    r"england|scotland|switzerland|italy|italia|malta|cyprus|israel|south africa|"
    r"nigeria|kenya|argentina|colombia|chile|peru|australia|new zealand|pakistan|"
    r"bangladesh|sri lanka|nepal|thailand|taiwan|hong kong|"
    r"barcelona|madrid|valencia|sevilla|lisbon|lisboa|porto|athens|thessaloniki|"
    r"paris|lyon|marseille|bordeaux|toulouse|nantes|berlin|munich|m[uü]nchen|hamburg|"
    r"cologne|k[oö]ln|frankfurt|d[uü]sseldorf|stuttgart|amsterdam|rotterdam|utrecht|"
    r"eindhoven|the hague|den haag|maastricht|breda|tilburg|vienna|wien|zurich|z[uü]rich|"
    r"geneva|gen[eè]ve|basel|london|manchester|birmingham|dublin|milan|milano|rome|roma|"
    r"turin|naples|warsaw|warszawa|krak[oó]w|bucharest|sofia|prague|praha|budapest|"
    r"istanbul|ankara|izmir|hanoi|ho chi minh|saigon|bangalore|bengaluru|mumbai|"
    r"new delhi|hyderabad|chennai|cairo|casablanca|tunis|lagos|nairobi|"
    r"s[aã]o paulo|buenos aires|toronto|vancouver|new york|san francisco|dubai|"
    # US states and cities. LinkedIn geocoded a Tampa, Florida vacancy to the
    # Belgian town of Spa because the employer is a "Medical Spa", so the
    # location field said Belgium while the posting said South Tampa. The
    # company name and the location the AI read from the posting both have to
    # be able to give the game away.
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|wisconsin|wyoming|tampa|miami|orlando|jacksonville|atlanta|boston|chicago|houston|dallas|austin|denver|seattle|portland|phoenix|philadelphia|detroit|los angeles|san diego|san jose|las vegas|charlotte|nashville|minneapolis|pittsburgh|baltimore|montreal|calgary|ottawa)\b", re.I)
# Writing systems no Belgian vacancy uses. This is what catches a posting whose
# location field says "Unknown" but whose title is Vietnamese.
NONLOCAL_SCRIPT_RX = re.compile(
    "[ĂăƠơƯưẠ-ỹĐđ]"   # Vietnamese
    "|[Ѐ-ӿ֐-׿؀-ۿ]"                        # Cyrillic/Hebrew/Arabic
    "|[ऀ-ॿ฀-๿]"                                     # Devanagari/Thai
    "|[぀-ヿ一-鿿가-힯]")                       # JP/CN/KR
REMOTE_RX = re.compile(r"\bremote\b|work from home|telewerk|thuiswerk|\banywhere\b|"
                       r"\bhybrid\b", re.I)
ENGLISH_OK_RX = re.compile(r"\benglish\b|\bengels\b", re.I)
# Remote that genuinely reaches Belgium, rather than remote inside one country.
GLOBAL_REMOTE_RX = re.compile(
    r"\banywhere\b|world\s*wide|globally|any country|fully distributed|"
    r"remote[^.\n]{0,20}\b(?:europe|eu|emea|global|worldwide)\b|"
    r"\b(?:europe|eu|emea)[- ]?(?:based|wide)\b|within the eu\b|"
    r"\bbelgium\b|\bbelgi[eë]\b", re.I)
# The employer naming a country you must live in settles it, remote or not.
RESIDENCE_RX = re.compile(
    r"must\s+(?:be\s+)?(?:located|based|resid\w+|liv\w+)|"
    r"you\s+must\s+live|require[sd]?\s+residen\w+|"
    r"(?:located|based|residing)\s+in\s+(?!belgi)", re.I)


def is_far_away(title, company, location):
    """Is this posting outside Belgium?"""
    if NONLOCAL_SCRIPT_RX.search(f"{title or ''} {company or ''} {location or ''}"):
        return True
    if BE_PLACE_RX.search(location or ""):
        return False
    return bool(FOREIGN_PLACE_RX.search(location or "")
                or FOREIGN_PLACE_RX.search(company or ""))


def job_is_reachable(job):
    """Somewhere abroad is only worth offering if you could do it from Belgium.

    "Remote" is not the same as remote-from-here. "Remote - Colombia" means
    remote *within Colombia*, and that posting's own requirements said "Must be
    located in Colombia" — it passed the first version of this rule because the
    word remote appeared. So when the location names a foreign country, only an
    explicitly borderless arrangement rescues it."""
    loc = job.get("location") or ""
    if not is_far_away(job.get("title"), job.get("company"), loc):
        return True
    blob = f"{loc} {job.get('details') or ''}"
    if RESIDENCE_RX.search(blob):          # "must be located in X" — that's that
        return False
    if FOREIGN_PLACE_RX.search(loc):
        return bool(GLOBAL_REMOTE_RX.search(blob))
    return bool(REMOTE_RX.search(blob) and ENGLISH_OK_RX.search(blob))


VAGUE_FIELD_RX = re.compile(r"not specified|not stated|unspecified", re.I)


def looks_like_self_promo(job):
    """A freelancer advertising themselves, not a vacancy. One LinkedIn account
    posted "Remote Google Ads Specialist", "SEO Reporting Specialist",
    "Performance Marketeer" and more within minutes of each other — no employer,
    no address to apply to, and every concrete field left blank. A real employer
    names itself; there is nothing to apply to here."""
    company = (job.get("company") or "").strip().lower()
    if company and company != "unknown":
        return False
    if (job.get("apply_email") or "").strip():
        return False
    return len(VAGUE_FIELD_RX.findall(job.get("details") or "")) >= 3


# Every job the bot has judged, kept forever: {id: [status, score, reason, date]}.
# The not-a-fit pool is capped at REJECTED_CAP full records, so 10,473 jobs that
# HAD been read showed up in the app as untouched entries in "All jobs" with no
# explanation — which is what made the tab useless and the question "why isn't
# this job in my feed?" unanswerable. This index is ~90 bytes a job, so it can
# cover everything without the file growing unreasonably.
VERDICT_MATCH, VERDICT_NOFIT, VERDICT_TITLE, VERDICT_UNREAD = "m", "n", "t", "u"
VERDICT_CLOSED = "c"   # posting no longer accepts applications


def record_verdict(jobs, job_id, status, score=0, reason=""):
    jobs.setdefault("verdicts", {})[str(job_id)] = [
        status, int(score or 0), " ".join((reason or "").split())[:160],
        datetime.now(timezone.utc).strftime("%Y-%m-%d")]


LISTING_FILE = "docs/listing.json"   # the browse pool, loaded separately


def save_jobs_split(jobs):
    """Write the feed as two files.

    Everything lived in one 21.5 MB jobs.json, and a phone showed "Loading
    jobs..." with an empty Ready tab until the whole thing had arrived. Ready is
    the part you look at, and it is under a megabyte; the browse listing, the
    verdict index and the dropped log are only needed for All jobs and search,
    so they load afterwards in the background.
    """
    # Distance from home on every Ready / Not-a-fit / Closed job, so the app can
    # list the nearest first. None when the posting names no Belgian place.
    for pool in ("jobs", "rejected", "closed"):
        for j in jobs.get(pool) or []:
            if isinstance(j, dict):
                j["km"] = geo_be.km_from_home(j.get("location") or "", j.get("title") or "")
    heavy = {k: jobs.get(k) for k in ("listing", "verdicts", "dropped") if k in jobs}
    light = {k: v for k, v in jobs.items() if k not in heavy}
    save_json(JOBS_FILE, light)
    save_json(LISTING_FILE, heavy)
    print(f"  saved: jobs.json {os.path.getsize(JOBS_FILE)/1048576:.1f} MB, "
          f"listing.json {os.path.getsize(LISTING_FILE)/1048576:.1f} MB")


def _note_dropped(jobs, job_id, url, why):
    """Keep a short, bounded record of jobs retired without a verdict, so the
    feed can say what became of a posting instead of it just not being there."""
    log = jobs.setdefault("dropped", {})
    log[str(job_id)] = {"url": url, "why": why,
                        "at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")}
    if len(log) > 400:                    # keep the newest, bound the file
        for k in sorted(log, key=lambda k: log[k]["at"])[:len(log) - 400]:
            log.pop(k, None)


def drop_self_promo_matches(jobs):
    keep, dropped = [], 0
    for j in jobs.get("jobs", []):
        if not looks_like_self_promo(j):
            keep.append(j)
            continue
        j["why_bad"] = ("No employer named, no way to apply, and every concrete "
                        "detail left blank — an advert for a freelancer's own "
                        "services rather than a vacancy.")
        j["reason"] = j["why_bad"]
        jobs.setdefault("rejected", []).insert(0, j)
        dropped += 1
    if dropped:
        jobs["jobs"] = keep
        print(f"  dropped {dropped} self-promotion post(s) from Ready")
    return dropped


def drop_unreachable_matches(jobs):
    """Move abroad-and-not-remote matches out of Ready."""
    keep, dropped = [], 0
    for j in jobs.get("jobs", []):
        if job_is_reachable(j):
            keep.append(j)
            continue
        j["why_bad"] = (f"Not in Belgium ({j.get('location') or 'location unclear'}) "
                        f"and not an English-language remote role.")
        j["reason"] = j["why_bad"]
        jobs.setdefault("rejected", []).insert(0, j)
        dropped += 1
    if dropped:
        jobs["jobs"] = keep
        print(f"  dropped {dropped} match(es) abroad without remote+English from Ready")
    return dropped


def drop_stale_matches(jobs):
    """Take postings too old to still be open out of Ready. They keep their
    evaluation in `rejected`, so nothing is re-screened from scratch, but they
    stop being offered as something to apply to."""
    newest = newest_linkedin_id(jobs)
    today = datetime.now(timezone.utc).date()
    keep, dropped = [], 0
    for j in jobs.get("jobs", []):
        age = li_age_days(j.get("id"), newest)
        # VDAB and the boards carry no id we can date, so use how long the job
        # has been sitting here. It was assumed VDAB drops closed vacancies from
        # its own pages, so nothing aged out — after the August pause, 156 of the
        # matches in Ready were ones first seen over six weeks earlier.
        if not age:
            try:
                first = datetime.strptime((j.get("found_at") or "")[:10], "%Y-%m-%d").date()
                age = (today - first).days
            except ValueError:
                age = 0
        if age > LI_MAX_AGE_DAYS:
            j["why_bad"] = (f"First seen about {int(age)} days ago — a vacancy open "
                            f"this long has almost always been filled.")
            j["reason"] = j["why_bad"]
            jobs.setdefault("rejected", []).insert(0, j)
            dropped += 1
            continue
        keep.append(j)
    if dropped:
        jobs["jobs"] = keep
        print(f"  dropped {dropped} match(es) older than {LI_MAX_AGE_DAYS} days from Ready")
    return dropped


def prune_board_listings(jobs):
    """Drop board entries already saved that the current rules reject. Round two
    of this feature let blog posts and category pages into the listing, where
    they would sit forever eating screening budget; this cleans them out on the
    next run instead of needing a hand-edit of the data file."""
    by_host = {b["name"]: b for b in JOB_BOARDS}
    bad = {j["id"] for j in jobs.get("listing", [])
           if j.get("src") in by_host
           and not board_url_is_posting(urlsplit(j.get("url", "")).path,
                                        by_host[j["src"]])}
    if not bad:
        return 0
    jobs["listing"] = [j for j in jobs.get("listing", []) if j["id"] not in bad]
    jobs["jobs"] = [j for j in jobs.get("jobs", []) if j["id"] not in bad]
    print(f"  boards: pruned {len(bad)} saved non-vacancy links "
          f"(category/blog pages)")
    return bad


def collect_boards(browser, budget_s=BOARD_BUDGET_S):
    """Render each board's listing pages and return {id: {...}} for the postings
    found. Best-effort per board: one that changes its markup or blocks us logs a
    line and the others carry on."""
    found, t0 = {}, time.time()
    for board in JOB_BOARDS:
        if time.time() - t0 > budget_s:
            print(f"  boards: budget spent, {board['name']} onwards skipped this run")
            break
        rx = re.compile(board["job_rx"], re.I) if board.get("job_rx") else BOARD_JOB_RX
        host = board["name"]
        got = 0
        for url in board["pages"]:
            if time.time() - t0 > budget_s:
                break
            page = None
            try:
                page = browser.new_page(user_agent=HEADERS["User-Agent"], locale="en-GB")
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1500)     # let the listing hydrate
                html = page.content()
            except Exception as e:
                # The message matters: ERR_NAME_NOT_RESOLVED (wrong domain) and a
                # timeout are different problems, and the type name alone said
                # nothing on the first run.
                print(f"  board {host}: {url} failed — "
                      f"{' '.join(str(e).split())[:130]}")
                continue
            finally:
                if page:
                    try:
                        page.close()
                    except Exception:
                        pass
            soup = BeautifulSoup(html, "html.parser")
            anchors = soup.select("a[href]")
            added, sample = 0, []
            host_paths = Counter()          # same-host paths, for the miss diagnostic
            host_examples = {}              # one full path per shape, as evidence
            for a in anchors:
                href = urljoin(url, (a.get("href") or "").strip())
                parts = urlsplit(href)
                if parts.scheme not in ("http", "https"):
                    continue
                if not parts.netloc.endswith(host):
                    continue
                # Match on the PATH only. Matching the whole URL would fire on
                # the hostname itself for a board like "jobs-in-brussels.com".
                if not rx.search(parts.path):
                    # Record the shape (first two path segments) of the links we
                    # skipped, so a run where nothing matches still reveals what
                    # the real posting URLs look like — the config can then be
                    # corrected instead of guessed at a second time.
                    seg = "/".join(parts.path.split("/")[:3]) or "/"
                    host_paths[seg] += 1
                    host_examples.setdefault(seg, _full(parts))
                    continue
                # Looks like a job URL, but the board's own browse pages and
                # career-advice articles sit under the same prefix.
                if not board_url_is_posting(parts.path, board):
                    host_paths[seg] += 1
                    host_examples.setdefault(seg, _full(parts))
                    continue
                href = urlunsplit((parts.scheme, parts.netloc, parts.path,
                                   parts.query, ""))
                jid = board_job_id(href)
                if jid in found:
                    continue
                title = " ".join((a.get_text(" ", strip=True) or "").split())[:140]
                if len(title) < 6:              # nav/logo links, not a posting
                    continue
                found[jid] = {"id": jid, "url": href, "title": title,
                              "company": "", "location": "", "src": host}
                added += 1
                if len(sample) < 3:
                    sample.append(title[:48])
                if added >= BOARD_PER_PAGE:
                    break
            got += added
            if added:
                print(f"  board {host}: {url} -> +{added} e.g. {sample}")
            else:
                # No posting matched: was the page even reachable (anchor count),
                # and what internal-link shapes did it actually carry?
                top = [f"{seg}({n})" for seg, n in host_paths.most_common(6)]
                print(f"  board {host}: {url} -> +0  "
                      f"[{len(anchors)} links, {sum(host_paths.values())} on-site] "
                      f"paths: {top or 'none on-site'}")
                # Frequency alone hides the postings: a vacancy URL appears once,
                # so it never reaches the top of that list while nav links do.
                # Print full one-off paths too — that is where the real posting
                # shape shows up.
                ones = [p for seg, p in host_examples.items() if host_paths[seg] == 1]
                if ones:
                    print("      one-off paths: "
                          + " | ".join(p[:70] for p in ones[:6]))
            time.sleep(1.5)
        print(f"  board {host}: {got} postings")
    print(f"  boards: collected {len(found)} postings in {int(time.time() - t0)}s")
    return found


# ---------------------------------------------------------------- EURES
# Fourth source: EURES, the European Commission's job-mobility portal. Every
# national public employment service feeds it, VDAB included, so it reaches the
# same Belgian vacancies as the VDAB scrape — but over a plain JSON API instead
# of a rendered page, which is far cheaper and does not break when markup moves.
#
# The request shape below is from the published API docs. The RESPONSE shape is
# not documented anywhere I could reach, and this sandbox is firewalled from
# europa.eu, so the parser tries the field names these APIs conventionally use
# and prints the actual keys it received on the first record of the run. That
# one log line is what turns the next run into a correction rather than a guess.
EURES_SEARCH = "https://europa.eu/eures/api/jv-searchengine/public/jv-search/search"
EURES_DETAIL_PAGE = "https://europa.eu/eures/portal/jv-se/jv-details/"
# The portal link above is for a human to click; this JSON endpoint is what the
# bot reads, because the portal page is a JS app that renders as an empty shell.
EURES_DETAIL_API = "https://europa.eu/eures/api/jv-searchengine/public/jv/id/"
# Descriptions from the search response, keyed by EURES id — the fallback when
# the detail call fails, and free because the search already returned them.
EURES_TEXT = {}
EURES_KEYWORDS = [
    "english", "warehouse", "logistics", "order picker", "production operator",
    "customer service", "call center", "receptionist", "hotel", "restaurant",
    "kitchen", "retail", "sales assistant", "cashier", "driver", "courier",
    "administrative assistant", "office assistant", "data entry", "packer",
    "seo", "digital marketing", "webmaster", "content marketing",
    "e-commerce", "online marketing", "communications", "marketing intern",
    "ai specialist", "ai strategist", "artificial intelligence",
    "wordpress", "web designer", "google ads", "digital marketeer",
    "content manager", "copywriter", "social media", "shopify",
    "seo specialist", "web design", "front-end", "marketing", "marketing assistant",
    "content creator", "ai marketing", "ai consultant", "prompt engineer",
    "geo specialist", "junior marketing", "webredacteur", "digital specialist",
]
EURES_PAGES = 4            # pages per keyword (one run a day, time is free)
EURES_PER_PAGE = 50
EURES_BUDGET_S = 600


# ---------------------------------------------------------------- more sources
# Added after probing candidate sites from GitHub's own servers (sources_probe.py):
#   * Talent.com and EuroBrussels answer normally; Indeed, Jobat, Jooble, Monster,
#     Glassdoor and Welcome to the Jungle sit behind Cloudflare-style checks and
#     are NOT used — getting past them means tricks that get the bot's IP banned.
#   * Remotive, Jobicy and RemoteOK publish their listings as JSON for exactly this.
# Each collector is best-effort and logs what it got, so a site that changes its
# markup shows up in the run log instead of failing silently.
EXTRA_TEXT = {}        # url -> posting text taken from an API, so no page render is needed
TALENT_BUDGET_S = 2700
EUROBRUSSELS_PAGES = [
    "https://www.eurobrussels.com/job_search",
    "https://www.eurobrussels.com/jobs/communication_public_relations",
]
# Locations a Belgian-based remote worker can take. US-only / LATAM-only is left out.
REMOTE_OK_LOCATION_RX = re.compile(
    r"world\s*wide|anywhere|global|europe|emea|\beu\b|belgi|netherlands|benelux|"
    r"\bremote\b(?!\s*[-–(]?\s*(?:us|usa|u\.s|canada|latam|apac|india|brazil))", re.I)
REMOTE_BAD_LOCATION_RX = re.compile(
    r"\b(?:usa?|u\.s\.?a?|united states|canada|latam|latin america|apac|india|brazil|"
    r"north america|americas?|australia|singapore|philippines)\b", re.I)


def extra_job_id(src, key):
    """Stable numeric id (< 1e9, like EURES) for a posting that has none of ours."""
    h = int(hashlib.sha1(f"{src}:{key}".encode("utf-8")).hexdigest()[:12], 16)
    return str(100_000_000 + h % 900_000_000)


def _plain_text(htm):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", htm or "")).split())


_TALENT_JS = """() => {
  const out = [], seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/view?id="]')) {
    const m = a.href.match(/[?&]id=([^&#]+)/);
    if (!m || seen.has(m[1])) continue;
    seen.add(m[1]);
    let el = a, txt = '';
    for (let i = 0; i < 6 && el; i++) {
      el = el.parentElement;
      const t = ((el && el.innerText) || '').trim();
      if (t.split('\\n').filter(x => x.trim()).length >= 3) { txt = t; break; }
    }
    out.push([m[1], (a.innerText || '').trim(), txt.slice(0, 500)]);
  }
  return out;
}"""
_TALENT_NOISE = re.compile(r"^(laat meer zien|show more|voir plus|nieuw|new|gesponsord|sponsored|"
                           r"snel solliciteren|easy apply)$", re.I)


def collect_talent(browser, keywords, budget_s=TALENT_BUDGET_S):
    """Talent.com Belgium, one results page per keyword. Each result card is read
    as: title, company, location on separate lines (the first three get printed
    so the run log shows whether that guess about the markup was right)."""
    found, t0, shown = {}, time.time(), 0
    for kw in keywords:
        if time.time() - t0 > budget_s:
            print(f"  talent: budget spent, {kw!r} onwards skipped this run")
            break
        page = None
        try:
            page = browser.new_page(user_agent=HEADERS["User-Agent"], locale="nl-BE")
            page.goto("https://be.talent.com/jobs?k=" + kw.replace(" ", "+") + "&l=Belgium",
                      wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3500)
            cards = page.evaluate(_TALENT_JS)
        except Exception as e:
            print(f"  talent {kw!r}: failed — {' '.join(str(e).split())[:110]}")
            continue
        finally:
            if page:
                try:
                    page.close()
                except Exception:
                    pass
        added = 0
        for tid, link_text, card in cards:
            lines = [l.strip() for l in card.split("\n") if l.strip()]
            # keep only lines with real text: result cards separate fields with
            # bullets ("•"), and one was being stored as the location
            lines = [l for l in lines if not _TALENT_NOISE.match(l) and re.search(r"[A-Za-zÀ-ÿ]{2}", l)]
            title = link_text if len(link_text) >= 6 and not _TALENT_NOISE.match(link_text) \
                else (lines[0] if lines else "")
            title = " ".join(title.split())[:140]
            if len(title) < 6:
                continue
            rest = [l for l in lines if l != title]
            company = rest[0][:80] if rest else ""
            location = rest[1][:80] if len(rest) > 1 else ""
            jid = extra_job_id("talent", tid)
            if jid in found:
                continue
            found[jid] = {"id": jid, "url": f"https://be.talent.com/view?id={tid}",
                          "title": title, "company": company, "location": location,
                          "src": "talent.com"}
            added += 1
            if shown < 3:
                shown += 1
                print(f"    talent sample: {title!r} | {company!r} | {location!r}")
        print(f"  talent {kw!r}: +{added} (total {len(found)})")
        time.sleep(3.0)
    return found


def collect_eurobrussels(browser):
    """English-language EU-affairs / communications jobs in Brussels. The site's
    keyword box does nothing for us (same page back for any keyword), so read its
    listing pages: /job_search (newest) and the Communication/PR category."""
    found = {}
    for url in EUROBRUSSELS_PAGES:
        page = None
        try:
            page = browser.new_page(user_agent=HEADERS["User-Agent"], locale="en-GB")
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)
            links = page.eval_on_selector_all(
                'a[href*="/job_display/"]',
                "els => els.map(e => [e.href, (e.innerText || '').trim()])")
        except Exception as e:
            print(f"  eurobrussels {url}: failed — {' '.join(str(e).split())[:110]}")
            continue
        finally:
            if page:
                try:
                    page.close()
                except Exception:
                    pass
        added = 0
        for href, text in links:
            m = re.search(r"/job_display/(\d+)/([^/?#]+)", href)
            if not m:
                continue
            jid = extra_job_id("eurobrussels", m.group(1))
            if jid in found:
                continue
            title = " ".join(text.split())[:140]
            if len(title) < 6:
                title = m.group(2).replace("_", " ").strip()
            found[jid] = {"id": jid, "url": f"https://www.eurobrussels.com/job_display/{m.group(1)}/{m.group(2)}",
                          "title": title, "company": "", "location": "Brussels",
                          "src": "eurobrussels.com"}
            added += 1
        print(f"  eurobrussels {url.rsplit('/', 1)[-1]}: +{added} (total {len(found)})")
        time.sleep(2.0)
    return found


def _remote_location_ok(loc):
    """True for worldwide / Europe / Belgium / plain "Remote" / unstated; False when
    the posting names only places outside reach ("USA", "Remote - US", "LATAM")."""
    loc = (loc or "").strip()
    if not loc or REMOTE_OK_LOCATION_RX.search(loc):
        return True
    return not REMOTE_BAD_LOCATION_RX.search(loc)


REMOTE_FIELD_TAG_RX = re.compile(r"\b(?:marketing|seo|content|copywrit\w*|social media|wordpress|"
                                 r"growth|ecommerce|e-commerce|digital marketing|ai marketing|web design|"
                                 r"community|email marketing)\b", re.I)


def _add_remote(found, src, key, url, title, company, location, descr, tags=None):
    if not title or not url or is_excluded(title) or is_ineligible(title):
        return 0
    tag_text = " ".join(str(t) for t in (tags or []))
    if not (is_target(title) or REMOTE_FIELD_TAG_RX.search(tag_text)):
        return 0
    if not _remote_location_ok(location):
        return 0
    jid = extra_job_id(src, key)
    if jid in found:
        return 0
    found[jid] = {"id": jid, "url": url, "title": " ".join(title.split())[:140],
                  "company": (company or "")[:80],
                  "location": (location or "Remote")[:80], "src": src}
    EXTRA_TEXT[url] = "\n".join(x for x in (title, company, f"Location: {location or 'Remote'}",
                                            _plain_text(descr)) if x)[:15000]
    return 1


def collect_remote_apis():
    """Remote-job boards that publish JSON: Remotive, Jobicy, RemoteOK. Kept to
    postings a Belgium-based person can take (worldwide / Europe / unstated), in
    the candidate's field. Request counts are deliberately tiny: Remotive asks for
    only a few calls a day."""
    found, hdr = {}, {"User-Agent": HEADERS["User-Agent"], "Accept": "application/json"}
    jobs_by_src = Counter()

    def get(url, **params):
        try:
            r = requests.get(url, params=params or None, headers=hdr, timeout=30)
            if r.status_code != 200:
                print(f"  remote api {url.split('/')[2]}: HTTP {r.status_code}")
                return None
            return r.json()
        except Exception as e:
            print(f"  remote api {url.split('/')[2]}: {type(e).__name__}")
            return None

    for cat in ("customer-support", "marketing", "writing"):      # Remotive
        d = get("https://remotive.com/api/remote-jobs", category=cat, limit=100)
        for x in (d or {}).get("jobs", []):
            jobs_by_src["remotive.com"] += _add_remote(
                found, "remotive.com", x.get("id"), x.get("url"), x.get("title"),
                x.get("company_name"), x.get("candidate_required_location"),
                x.get("description"))
        time.sleep(1.5)
    for params in ({"industry": "marketing", "geo": "europe"}, {"industry": "marketing"},   # Jobicy
                   {"tag": "seo"}, {"tag": "ai"}, {"tag": "wordpress"}):
        d = get("https://jobicy.com/api/v2/remote-jobs", count=100, **params)
        for x in (d or {}).get("jobs", []):
            jobs_by_src["jobicy.com"] += _add_remote(
                found, "jobicy.com", x.get("id"), x.get("url"), x.get("jobTitle"),
                x.get("companyName"), x.get("jobGeo"),
                x.get("jobDescription") or x.get("jobExcerpt"))
        time.sleep(1.5)
    d = get("https://remoteok.com/api")                                                  # RemoteOK
    for x in (d if isinstance(d, list) else []):
        if isinstance(x, dict) and x.get("position"):
            jobs_by_src["remoteok.com"] += _add_remote(
                found, "remoteok.com", x.get("id"), x.get("url") or x.get("apply_url"),
                x.get("position"), x.get("company"), x.get("location"), x.get("description"),
                tags=x.get("tags"))
    print(f"  remote apis: kept {dict(jobs_by_src)} (in the candidate's field, reachable from Belgium)")
    return found


def collect_more_sources(browser):
    """Talent.com + EuroBrussels + the remote-job APIs, as one {id: meta} dict."""
    found = {}
    try:
        kws = list(LI_PRIORITY_KEYWORDS) + list(LI_ROTATING_KEYWORDS)
        found.update(collect_talent(browser, kws))
    except Exception as e:
        print(f"  talent: stopped — {type(e).__name__}: {str(e)[:100]}")
    try:
        found.update(collect_eurobrussels(browser))
    except Exception as e:
        print(f"  eurobrussels: stopped — {type(e).__name__}: {str(e)[:100]}")
    try:
        found.update(collect_remote_apis())
    except Exception as e:
        print(f"  remote apis: stopped — {type(e).__name__}: {str(e)[:100]}")
    c = Counter(m["src"] for m in found.values())
    print(f"  more sources: {len(found)} postings {dict(c)}")
    return found



def eures_job_id(raw):
    """Stable 9-digit id for a EURES vacancy. It MUST stay under 1e9: anything
    at or above that is treated as a LinkedIn id by the staleness gate, and a
    larger id would redefine 'newest LinkedIn job' and age out the real ones."""
    h = int(hashlib.sha1(("eures:" + str(raw)).encode("utf-8")).hexdigest()[:12], 16)
    return str(100_000_000 + h % 900_000_000)


def _first(d, *names):
    """First present, non-empty value among candidate key names (nested dicts are
    searched one level down, which is where these APIs tend to put employer)."""
    for n in names:
        v = d.get(n)
        if isinstance(v, dict):
            v = v.get("name") or v.get("title") or v.get("label") or v.get("value")
        if isinstance(v, list) and v:
            v = v[0] if not isinstance(v[0], dict) else (
                v[0].get("name") or v[0].get("title") or v[0].get("label"))
        if v not in (None, "", []):
            return str(v)
    return ""


def _eures_records(payload):
    """Pull the vacancy list out of the response whatever it is called."""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for k in ("jvs", "data", "results", "items", "records", "content", "vacancies"):
        v = payload.get(k)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):                     # e.g. {"data": {"jvs": [...]}}
            for k2 in ("jvs", "results", "items", "records", "content"):
                if isinstance(v.get(k2), list):
                    return v[k2]
    return []


def collect_eures(budget_s=EURES_BUDGET_S):
    """Belgian vacancies from the EURES API: {id: {...}} like the other sources."""
    found, t0, shape_logged = {}, time.time(), False
    for kw in EURES_KEYWORDS:
        if time.time() - t0 > budget_s:
            print(f"  eures: budget spent, {kw!r} onwards skipped this run")
            break
        for page in range(1, EURES_PAGES + 1):
            body = {
                "resultsPerPage": EURES_PER_PAGE, "page": page,
                "sortSearch": "MOST_RECENT",
                # TITLE, not EVERYWHERE. "EVERYWHERE" matched almost anything —
                # a run brought back electricians, butchers and a crane operator,
                # and only 5% of what it collected was in this field at all.
                "keywords": [{"keyword": kw, "specificSearchCode": "TITLE"}],
                "publicationPeriod": None, "occupationUris": [], "skillUris": [],
                "requiredExperienceCodes": [], "positionScheduleCodes": [],
                "sectorCodes": [], "educationAndQualificationLevelCodes": [],
                "positionOfferingCodes": [], "locationCodes": ["be"],
                "euresFlagCodes": [], "otherBenefitsCodes": [], "requiredLanguages": [],
                "minNumberPost": None, "sessionId": "vdab-job-bot",
                "requestLanguage": "en",
            }
            try:
                r = requests.post(EURES_SEARCH, json=body, timeout=30, headers={
                    "Content-Type": "application/json", "Accept": "application/json",
                    "User-Agent": HEADERS["User-Agent"]})
                if r.status_code != 200:
                    print(f"  eures {kw!r} p{page}: HTTP {r.status_code}")
                    break
                payload = r.json()
            except Exception as e:
                print(f"  eures {kw!r} p{page} failed: {type(e).__name__}: "
                      f"{' '.join(str(e).split())[:100]}")
                break
            recs = _eures_records(payload)
            if not shape_logged:
                # The one line that makes the next run a correction, not a guess.
                top = list(payload)[:12] if isinstance(payload, dict) else "list"
                print(f"  eures: response keys={top}")
                if recs:
                    print(f"  eures: record keys={list(recs[0])[:25]}")
                shape_logged = True
            if not recs:
                print(f"  eures {kw!r} p{page}: 0 records")
                break
            added = skipped = 0
            for rec in recs:
                if not isinstance(rec, dict):
                    continue
                raw_id = _first(rec, "id", "jvId", "jobVacancyId", "vacancyId", "uuid")
                title = _first(rec, "title", "jobTitle", "name", "positionTitle")
                if not raw_id or not title:
                    continue
                # Belt and braces: whatever the API decides a keyword means, only
                # keep what is actually this field. Same test the rest of the
                # pipeline uses, so EURES cannot flood the listing with trades.
                if not is_target(title):
                    skipped += 1
                    continue
                url = _first(rec, "url", "applyUrl", "applicationUrl", "sourceUrl",
                             "originalUrl", "jvUrl") or (EURES_DETAIL_PAGE + raw_id)
                jid = eures_job_id(raw_id)
                desc = _first(rec, "description", "jvDescription", "content")
                if desc:
                    EURES_TEXT[raw_id] = desc
                if jid in found:
                    continue
                found[jid] = {
                    "id": jid, "url": url, "title": " ".join(title.split())[:140],
                    "company": _first(rec, "employer", "employerName", "company",
                                      "companyName", "organisation"),
                    "location": _first(rec, "location", "city", "locationName",
                                       "workLocation", "place"),
                    "src": "eures",
                }
                added += 1
            print(f"  eures {kw!r} p{page}: {len(recs)} records, +{added} new, "
                  f"{skipped} off-field")
            if len(recs) < EURES_PER_PAGE:
                break
            time.sleep(1)
    print(f"  eures: collected {len(found)} vacancies in {int(time.time() - t0)}s")
    return found


_CEFR = ("a1", "a2", "b1", "b2", "c1", "c2")
_LANG_NAMES = {"nl": "Dutch", "fr": "French", "en": "English", "de": "German"}


def _eures_profile(d):
    """EURES nests the vacancy under jvProfiles.<language>; the top level holds
    only ids and dates. Prefer the version in the posting's own language."""
    profiles = d.get("jvProfiles") if isinstance(d, dict) else None
    if not isinstance(profiles, dict) or not profiles:
        return {}
    pref = d.get("preferredLanguage")
    prof = profiles.get(pref) if pref in profiles else next(iter(profiles.values()))
    return prof if isinstance(prof, dict) else {}


def eures_lang_levels(d):
    """{"nl": "b2", "en": "b1"} from positionLanguages. EURES states the bar in
    requiredSkillLevel or, as VDAB feeds do, desiredSkillLevel (the portal shows
    it as "Dutch (B2 - Upper intermediate)"); failing both, the best score among
    the CEF competencies. This is the posting's own stated level, not a guess."""
    out = {}
    prof = _eures_profile(d)
    for item in prof.get("positionLanguages") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("languageCode") or "").lower()
        level = None
        for key in ("requiredSkillLevel", "desiredSkillLevel"):
            v = str(item.get(key) or "").lower()
            if v in _CEFR:
                level = v
                break
        if level is None:
            scores = [str(c.get("score") or "").lower() for c in item.get("competencies") or []
                      if isinstance(c, dict)]
            scores = [x for x in scores if x in _CEFR]
            level = max(scores, key=_CEFR.index) if scores else None
        if code and level:
            out[code] = max(level, out.get(code, level), key=_CEFR.index)
    return out


def _eures_requirements(d):
    """The language level EURES holds as structured data, rendered as text.

    A "Digital Marketeer & Front-end Specialist" carried "Dutch (B2 - Upper
    intermediate)" in this field while its description said nothing about
    language — so the model wrote "not specified level, likely B1 acceptable"
    and the job reached Ready with no Dutch warning. Facts the record already
    states should never be left to a guess.
    """
    out = []
    langs = [f"{_LANG_NAMES.get(c, c)} ({lv.upper()})"
             for c, lv in eures_lang_levels(d).items()]
    raw = d.get("languages") or d.get("languageSkills") or d.get("requiredLanguages") or []
    if isinstance(raw, dict):
        raw = [raw]
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str):
            langs.append(item)
            continue
        if not isinstance(item, dict):
            continue
        name = _first(item, "language", "name", "code", "languageCode", "label")
        level = _first(item, "level", "cefr", "cefrLevel", "proficiency",
                       "languageLevel", "levelCode")
        if name:
            langs.append(f"{name} ({level})" if level else str(name))
    if langs:
        out.append("Required languages: " + ", ".join(str(x) for x in langs))
    edu = _first(d, "educationLevel", "education", "requiredEducationLevel")
    if edu:
        out.append(f"Education level required: {edu}")
    exp = d.get("experience") or d.get("requiredExperience") or d.get("workExperience")
    if isinstance(exp, dict):
        exp = [exp]
    if isinstance(exp, list) and exp:
        bits = []
        for e in exp:
            if isinstance(e, str):
                bits.append(e)
            elif isinstance(e, dict):
                occ = _first(e, "occupation", "name", "label", "title")
                yrs = _first(e, "years", "duration", "yearsOfExperience")
                if occ:
                    bits.append(f"{occ} ({yrs} years)" if yrs else str(occ))
        if bits:
            out.append("Experience required: " + ", ".join(bits))
    if out:
        print(f"      eures requirements: {' | '.join(out)[:120]}")
    return "\n".join(out)


def fetch_eures_detail(url):
    """Job text for a EURES vacancy, over its JSON API.

    The portal link (…/jv-se/jv-details/<id>) is a JavaScript app: rendering it
    returns the site shell, so every EURES job was being evaluated as "a generic
    EURES website page" and rejected. The vacancy itself is available as JSON —
    and the search response already carried a description, cached during
    collection, which serves as the fallback when the detail call fails."""
    raw_id = unquote(url.rsplit("/", 1)[-1].split("?")[0])
    text = ""
    try:
        r = requests.get(EURES_DETAIL_API + quote(raw_id, safe=""),
                         params={"requestLang": "en"}, timeout=25,
                         headers={"Accept": "application/json",
                                  "User-Agent": HEADERS["User-Agent"]})
        if r.status_code != 200:
            # Silent before: a 404 here just fell through to the cached search
            # description, so a systematically wrong id format would have looked
            # like everything working.
            print(f"  eures detail {raw_id[:14]}…: HTTP {r.status_code}")
        if r.status_code == 200:
            d = r.json()
            if isinstance(d, dict):
                d = d.get("jv") or d.get("data") or d
                prof = _eures_profile(d)
                desc = _first(d, "description", "jvDescription", "content",
                              "descriptionText", "freeText") or prof.get("description")
                # Only with a real description. Returning title + employer alone
                # gave the AI ~50 characters to judge, and it duly invented one:
                # "Digitale afspraak - Manpower", a call-centre intake, came back
                # as "Digital Marketing Intern ... tasks likely include SEO,
                # content, social media" and scored 70%.
                if desc:
                    emp = prof.get("employer") if isinstance(prof.get("employer"), dict) else {}
                    parts = [_first(d, "title") or prof.get("title"),
                             _first(d, "employer", "employerName") or emp.get("name"), desc,
                             _eures_requirements(d)]
                    text = "\n\n".join(p for p in parts if p)
    except Exception as e:
        print(f"  eures detail {raw_id[:12]}…: {type(e).__name__}")
    if not text:
        text = EURES_TEXT.get(raw_id, "")          # description from the search hit
    if not text:
        return "", None
    text = re.sub(r"<[^>]+>", " ", text)           # descriptions can carry HTML
    text = " ".join(html.unescape(text).split())
    emails = [e for e in re.findall(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
        if not any(b in e.lower() for b in
                   ("europa.eu", "example.", "noreply", "no-reply"))]
    return text[:15000], (emails[0] if emails else None)


def linkedin_guest_gone(job_id):
    """True only when LinkedIn's guest description endpoint says the posting no
    longer exists (404/410). Anything else — 200, a rate-limit, a network blip —
    returns False, because this is used to *drop* jobs and a wrong True throws
    away a live vacancy."""
    try:
        r = requests.get(LI_GUEST_JOB + str(job_id), headers=LI_HEADERS, timeout=20)
    except Exception:
        return False
    return r.status_code in (404, 410)


def linkedin_is_closed(job_id, browser=None):
    """True if LinkedIn's public job page says the posting stopped taking
    applications, False if it clearly still accepts them, None if we could not
    tell (blocked, throttled, login wall, network error).

    None is deliberate: an unreadable page must never drop a live job, so the
    caller keeps anything it cannot positively confirm as closed.

    Plain HTTP gets a stripped page from LinkedIn: the first version of this
    check read one and reported a genuinely closed posting as open. So when a
    browser is available, render the page like a real visitor — that is how the
    banner actually reaches the DOM — and keep raw HTTP only as a fallback."""
    jid = str(job_id)
    if browser is not None:
        body = title = ""
        page = None
        try:
            page = browser.new_page(user_agent=HEADERS["User-Agent"], locale="en-US")
            page.goto(LI_PUBLIC_JOB + jid, timeout=30000, wait_until="domcontentloaded")
            page.wait_for_timeout(1200)          # let the top card settle
            body = page.inner_text("body").lower()
            title = (page.title() or "").lower()
        except Exception as e:
            print(f"  linkedin closed-check {jid}: render failed ({e})")
        finally:
            if page:
                try:
                    page.close()
                except Exception:
                    pass
        if len(body) > 400:
            hit = next((m for m in LI_CLOSED_MARKERS if m in body), None)
            if hit:
                print(f"  linkedin closed-check {jid}: CLOSED (rendered, matched {hit!r})")
                return True
            if any(w in body or w in title for w in ("sign in", "join linkedin", "aanmelden")):
                # The banner lives behind the wall, but a posting that has been
                # taken down entirely also disappears from the guest endpoint —
                # and that answer is readable without an account.
                if linkedin_guest_gone(jid):
                    print(f"  linkedin closed-check {jid}: GONE (guest endpoint 404)")
                    return True
                print(f"  linkedin closed-check {jid}: login wall — cannot tell")
                return None
            print(f"  linkedin closed-check {jid}: open (rendered, {len(body)} chars)")
            return False
        print(f"  linkedin closed-check {jid}: rendered {len(body)} chars — cannot tell")
        return None

    try:
        r = requests.get(LI_PUBLIC_JOB + jid, headers=LI_HEADERS, timeout=25)
    except Exception as e:
        print(f"  linkedin closed-check {jid}: unreachable ({e})")
        return None
    if r.status_code != 200 or len(r.text) < 2000:
        print(f"  linkedin closed-check {jid}: HTTP {r.status_code}, "
              f"{len(r.text)} bytes — cannot tell")
        return None
    page_l = r.text.lower()
    hit = next((m for m in LI_CLOSED_MARKERS if m in page_l), None)
    if hit:
        print(f"  linkedin closed-check {jid}: CLOSED (http, matched {hit!r})")
        return True
    return False


def fetch_linkedin_detail(job_id, check_closed=False):
    """Fetch one LinkedIn guest job description (no login). Returns (text, email).

    With check_closed=True it also asks the public page whether the posting is
    still open — used for jobs already in the feed, so closed ones drop out
    instead of lingering. It costs one extra request, so the wide screening
    pass leaves it off."""
    jid = str(job_id)
    try:
        r = requests.get(LI_GUEST_JOB + jid, headers=LI_HEADERS, timeout=25)
    except Exception as e:
        print(f"  linkedin detail error {jid}: {e}")
        return None, None
    if r.status_code != 200 or not r.text.strip():
        print(f"  linkedin detail {jid}: HTTP {r.status_code}")
        return None, None
    # The description fragment itself occasionally carries a closed marker.
    page_l = r.text.lower()
    if any(m in page_l for m in LI_CLOSED_MARKERS):
        print(f"  linkedin detail {jid}: closed (marker in description)")
        return LI_CLOSED, None
    if _li_no_apply(r.text):
        print(f"  linkedin detail {jid}: closed (no Apply button in the posting)")
        return LI_CLOSED, None
    if check_closed and linkedin_is_closed(jid) is True:
        return LI_CLOSED, None
    soup = BeautifulSoup(r.text, "html.parser")
    node = soup.select_one(".show-more-less-html__markup, .description__text")
    text = (node.get_text("\n", strip=True) if node
            else soup.get_text("\n", strip=True))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    time.sleep(1)  # be gentle — LinkedIn rate-limits aggressively
    if len(text) < 200:
        return None, None
    # Emails hide two ways: as visible text, or inside a mailto: link whose
    # anchor text is "apply here" (so the plain-text regex misses it). Grab both.
    mailtos = []
    for a in soup.select('a[href^="mailto:"]'):
        addr = a.get("href", "")[7:].split("?")[0].strip()
        if addr:
            mailtos.append(addr)
    emails = mailtos + re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    clean = [e for e in emails if "@" in e and not any(
        b in e.lower() for b in ("linkedin.com", "example.", "noreply", "no-reply"))]
    return text[:15000], (clean[0] if clean else None)


_TALENT_DESC_RX = re.compile(r"^(?:Functieomschrijving|Job description|Description du poste)\s*$", re.I | re.M)
_TALENT_TAIL_RX = re.compile(r"^(?:Gerelateerde|Vergelijkbare|Soortgelijke|Meer vacatures|Related jobs|Similar jobs)\b.*",
                             re.I | re.M)


def strip_page_chrome(url, text):
    """The site's own navigation text, without the posting. be.talent.com wraps every
    job in Dutch menus and notices ("Zoek vacatures", "Vacaturetype", "Inloggen"), so
    an English description counted as Dutch and got a Dutch letter and CV. Keep the
    description only: what follows the "Functieomschrijving" heading."""
    if "talent.com" in (url or ""):
        m = _TALENT_DESC_RX.search(text or "")
        if m:
            body = text[m.end():]
            t = _TALENT_TAIL_RX.search(body)
            body = (body[:t.start()] if t else body).strip()
            if len(body) > 80:
                return body
    return text


def fetch_job_detail(browser, url, job_id, check_closed=False):
    """Render one job page in a headless browser and return its readable text
    + any apply email. VDAB is a JS app with a bot-protected API, so a real
    browser is the only reliable way to see the posting. LinkedIn jobs use the
    guest HTTP endpoint instead (no browser render).

    check_closed is for jobs already in the feed: it additionally verifies the
    posting still accepts applications (LinkedIn only — VDAB drops closed
    vacancies from its own pages)."""
    if "linkedin.com" in (url or ""):
        return fetch_linkedin_detail(job_id, check_closed=check_closed)
    if EURES_DETAIL_PAGE in (url or ""):
        return fetch_eures_detail(url)
    if url in EXTRA_TEXT:                     # remote-job APIs already gave the posting
        return EXTRA_TEXT[url], None
    page = browser.new_page(
        user_agent=HEADERS["User-Agent"],
        locale="nl-BE",
        extra_http_headers={"Accept-Language": HEADERS["Accept-Language"]},
    )
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        # Wait until the SPA has actually rendered the posting (body fills up),
        # rather than the near-empty "Toepassing laden..." loading shell.
        try:
            page.wait_for_function(
                "document.body && document.body.innerText.length > 800",
                timeout=12000,
            )
        except Exception:
            pass
        page.wait_for_timeout(800)  # let late content settle
        body_text = page.inner_text("body")
        html = page.content()
    except Exception as e:
        print(f"  render error {url}: {e}")
        page.close()
        return None, None
    page.close()

    text = re.sub(r"\n{3,}", "\n\n", body_text).strip()
    print(f"  rendered {job_id}: {len(text)} chars of text")
    if "talent.com" in url and _TALENT_CLOSED_RX.search(text[:3500]):
        print(f"  talent {job_id}: closed (applications no longer accepted)")
        return LI_CLOSED, None
    if "talent.com" in url and (_talent_age_days(text) or 0) >= TALENT_MAX_AGE_DAYS:
        print(f"  talent {job_id}: {_talent_age_days(text)}+ days old, treated as closed")
        return LI_CLOSED, None
    if len(text) < 300 or "Toepassing laden" in text:
        print(f"  (page did not render real content for {job_id})")
        return None, None

    soup = BeautifulSoup(html, "html.parser")
    emails = []
    # Clickable mailto: links are the most reliable signal.
    for a in soup.select('a[href^="mailto:"]'):
        addr = a.get("href", "").replace("mailto:", "").split("?")[0].strip()
        if addr:
            emails.append(addr)
    # ...but VDAB postings very often list the application address as PLAIN TEXT
    # at the bottom ("Solliciteer via voornaam@bedrijf.be"), with NO mailto link.
    # The old code only read mailto links, so those jobs came back with an empty
    # recipient and the app's Gmail button had nowhere to send. Also scan the
    # rendered text so we catch the plain-text addresses too.
    for m in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text):
        emails.append(m)
    # Dedupe case-insensitively, drop VDAB's own / noise addresses, keep order
    # (so a real mailto beats a stray text match). Keep up to two — some
    # postings list two contacts.
    seen_e, clean = set(), []
    for e in emails:
        el = e.strip().strip(".,;:()<>[]").lower()
        if not el or el in seen_e:
            continue
        if any(bad in el for bad in ("vdab.be", "example.", "noreply", "no-reply",
                                     "sentry", ".png", ".jpg", ".gif", ".svg")):
            continue
        seen_e.add(el)
        clean.append(el)
    apply_email = ", ".join(clean[:2]) if clean else None

    return strip_page_chrome(url, text)[:15000], apply_email


# ---------------------------------------------------------------- AI steps

# Distinctive stopwords — only words that belong to ONE of the two languages.
# Shared spellings (we, in, is, of, team, ...) are deliberately left out, they
# carry no signal. The same two lists live in docs/index.html so the app and the
# bot always agree on a posting's language.
_NL_WORDS = {
    "de", "het", "een", "van", "en", "met", "voor", "wij", "jij", "jouw", "je",
    "ons", "onze", "bij", "naar", "niet", "ook", "wordt", "worden", "zijn",
    "heeft", "hebben", "dat", "deze", "die", "als", "maar", "kennis", "ervaring",
    "functie", "vacature", "werken", "medewerker", "opleiding", "taken",
    "profiel", "aanbod", "binnen", "jaar", "sollicitatie", "solliciteren",
    "zoeken", "bieden", "klanten", "bedrijf", "werk", "goede",
}
_EN_WORDS = {
    "the", "and", "you", "your", "our", "with", "for", "will", "are", "this",
    "have", "role", "experience", "skills", "work", "working", "about", "join",
    "looking", "candidate", "responsibilities", "requirements", "offer",
    "knowledge", "company", "years", "strong", "ability", "including", "please",
    "apply", "we're", "you'll",
}


def job_lang(*parts):
    """'en' if the posting is written in English, else 'nl'.

    Flanders is Dutch-first, so Dutch is the default: English only wins on a
    clear majority of distinctive stopwords. That keeps a Dutch posting with a
    few English buzzwords ("SEO specialist", "content marketing") in Dutch."""
    words = re.findall(r"[a-z']+", " ".join(p or "" for p in parts).lower())
    nl = sum(1 for w in words if w in _NL_WORDS)
    en = sum(1 for w in words if w in _EN_WORDS)
    return "en" if en > nl * 1.3 and en >= 8 else "nl"


def generate_application(job_text, cv_text, job_info=None, lang="nl"):
    """On-demand: write the full application email + cover letter + CV
    highlights for ONE job the user chose to apply to. Used by prepare.py.

    `lang` follows the posting: a Dutch vacancy gets Dutch documents, an English
    one gets English documents — the employer reads what they wrote in."""
    job_info = job_info or {}
    if lang == "en":
        style = """This posting is written in ENGLISH, so write EVERY document in
ENGLISH ONLY — no Dutch, and no "--- English version ---" separator."""
        fields = """  "email_subject": "short subject line in English (e.g. Application - <role>)",
  "email_body": "the complete application email in ENGLISH (110-160 words) ending with the signature block",
  "cover_letter": "the full cover letter in ENGLISH (250-330 words)","""
    else:
        style = """This posting is written in DUTCH and the employer is Flemish, so
write EVERY document in DUTCH ONLY — no English, and no "--- English version ---"
separator. Natural, correct Nederlands (the candidate has B1 Dutch and gets help
with writing — that is normal)."""
        fields = """  "email_subject": "short subject line in Dutch (e.g. Sollicitatie — <functie>)",
  "email_body": "the complete application email in DUTCH (110-160 words) ending with the signature block",
  "cover_letter": "the full cover letter (motivatiebrief) in DUTCH (250-330 words)","""
    prompt = f"""You are an expert career writer. Write application documents for this job,
based ONLY on the real CV below. NEVER invent experience, education, or skills
not in the CV. {style} Write all web addresses as bare text (baverok.com,
linkedin.com/in/baverok) — never markdown links, never http(s):// prefixes.

VOICE — personal and confident, like a real person writing to a real person:
- Write in the first person, warm and direct, the way Baver would talk to the
  hiring manager over coffee. Name the company and say something specific about
  what THEY do or ask for (from the posting) and why it appeals to him. No
  generic praise ("exciting opportunity", "dynamic team", "I am excited to apply").
- Open with the real experience from the CV that THIS job needs, not with
  enthusiasm. Pick by the kind of job:
  * warehouse, logistics, packing, production line: Packaging Operator at Katoen
    Natie (2025), hitting daily targets in a team;
  * hospitality, hotel, restaurant, reception, retail, events, any people-facing
    job: three years teaching tango classes and running the studio from opening to
    closing, every task big or small;
  * customer service, call centre, helpdesk, support: fluent English and native
    Turkish, client communication from his web and marketing work, calm with
    people (the studio), and quick with computers and new software;
  * admin, office, data entry, back office: fast and careful on a computer, years
    of web work, reporting in Search Console / GA4, AI tools;
  * delivery or driving: B licence and his own car, lives in Zwijndrecht;
  * marketing / SEO / web jobs: a real result (the 4.57% CTR and 53 clicks Google
    Ads test, the #3 / #4 Google rankings, the ~600-page site build).
  For a job outside marketing do NOT fill the letter with SEO results: at most
  one short line that he is good with computers, if the job uses them.
- Sound like someone reliable who can start the work and do it well. For a
  general job keep it plain and practical (letter 180-260 words), no jargon.
- Episto ended in December 2026: write about it in the PAST tense, never "I work
  at Episto". His freelance work (baverok.com) is ongoing.
- NEVER undersell him. Do not write "still developing", "eager to learn X",
  "limited experience", "I have not yet", "I know the basics", "although I
  lack", or any apology, hedge or admission of a gap. If the posting asks for
  something he does not have, DO NOT MENTION IT AT ALL: write about what he does
  have that is closest, stated as fact (e.g. for SEA: "I run Google Ads Search
  campaigns and chose buyer-intent keywords that earned a 4.57% CTR"). Never
  list requirements he misses and never say a skill is new to him.
- Dutch: state it as a plain fact only if the posting asks about languages, in
  one positive clause ("I work in English every day and I write and speak
  Dutch at a working level"). Never apologise for it, never call it "improving".

PRACTICAL FACTS you may use ONLY when the posting makes them relevant (location,
commuting, hours, start date, mobility). Never invent others:
- He lives in Zwijndrecht, near Antwerp, in Belgium, and has his own car.
  Working in or travelling to Brussels (or anywhere in Flanders / Brussels) is
  no problem for him. When the posting says the office is in Brussels, or asks
  for on-site / hybrid work or travel, say so in one natural sentence in the
  letter and in the email (e.g. "I have my own car, so the daily trip to your
  Brussels office is no problem").
- For any on-site job (warehouse, shop, hotel, office...), say in one natural
  sentence that he lives in Zwijndrecht near Antwerp and has his own car, so
  getting there, including early or late shifts, is no problem.
- Do not mention the car or his home town when the job is fully remote.
- Never claim things the CV does not say: no forklift certificate, no French,
  no security badge, no start date, no availability for shifts unless asked.

END the letter with a confident, specific closing: what he would do in the first
weeks, and a request to talk. No "I hope", no "I would be grateful".

WRITE LIKE A PERSON, NOT LIKE AI (the reader may be hunting for AI text):
- No em dashes and no en dashes anywhere; use a comma, a full stop or "and".
- Never use: delve, testament, tapestry, pivotal, crucial, vibrant, landscape, underscore,
  showcase, foster, passionate, thrilled, excited, eager, leverage, dynamic, fast-paced, seamless,
  robust, cutting-edge, "exactly the kind of", "I am writing to", "I look forward to the opportunity".
- No "not only ... but also", no "it is not just X, it is Y", no sentence ending in an "-ing"
  phrase that adds fake depth ("..., highlighting my commitment"), no list of three abstract nouns,
  no generic upbeat closing. Plain words: "is", "has", "did", "built".
- Vary the rhythm: some short sentences, some longer ones. Contractions are fine (I'm, I've).
  One concrete detail per paragraph (a number, a site, a client). Have a view about the job.
- Answer exactly what the posting asks. If it asks for work examples, say which ones he would
  send (the real results in the CV). If it gives a personal instruction (for example "no copy-pasted
  AI text, convince me"), answer it like a person in one plain sentence.
- If the posting's field matches one of his past roles, NAME that role in the email and the letter
  with one concrete line from the CV; never leave a directly relevant job out. Healthcare, medtech or
  clinical postings: the ViviDoctor front-end role on a healthcare web app (2018-2019). Logistics or
  warehouse: Katoen Natie. Teaching, hospitality or people-facing: the tango studio. Web or front-end:
  ViviDoctor and the sites he built.

Reply ONLY with JSON:
{{
{fields}
  "cv_highlights": "5 bullet points (one newline-separated string) reordering the CV's most relevant points for THIS job"
}}

The CV itself is handled separately (a copy tailored to this job is attached), so
the CV below is the source of facts for the letter. Do not paste it back.

THE JOB ({job_info.get('title', '')} at {job_info.get('company', '')}):
{job_text[:6000]}

THE REAL CV:
{cv_text}

Signature block to end email_body with:
Baver Ok
+32 470 42 48 36
baverok@gmail.com
baverok.com | linkedin.com/in/baverok"""
    docs = ask_llm(prompt, expect_json=True, provider=WRITE_PROVIDER,
                   gemini_model=GEMINI_WRITE_MODEL)
    return _humanize(docs, lang) if isinstance(docs, dict) else docs


# Words and marks that give machine-written letters away (from the humanizer guide
# based on Wikipedia's "Signs of AI writing"). A letter that still has any of them
# gets ONE rewrite pass that names exactly what to remove.
_AI_TELLS = re.compile(
    r"[—–]|\b(?:delve\w*|testament|tapestry|pivotal|crucial|vibrant|landscape|underscor\w+|"
    r"showcas\w+|foster\w*|passionate|thrilled|excited|eager|leverag\w+|dynamic|fast-paced|"
    r"seamless\w*|robust|cutting-edge|i am writing to|exactly the kind of|"
    r"not only\b.{0,80}\bbut also|it(?:'s| is) not just|i look forward to the opportunity|"
    r"i would welcome|i hope)\b", re.I)
_LETTER_FIELDS = ("email_subject", "email_body", "cover_letter")


def _ai_tells(docs):
    found = []
    for k in _LETTER_FIELDS:
        found += [m.group(0) for m in _AI_TELLS.finditer(str(docs.get(k, "")))]
    return found


def _claimed_tools(docs, lang):
    """Tools or skills a letter names that the real CV does not have (the model wrote
    "PHP", "Google Tag Manager", "HubSpot" into a webmaster letter)."""
    master = cv_render.load_master(lang)
    found = []
    for k in _LETTER_FIELDS:
        found += cv_render.unknown_tools(str(docs.get(k, "")), master)
    return found


def _humanize(docs, lang):
    """One targeted rewrite when the letter still reads like AI or claims a tool the
    candidate does not have. Keeps the facts, removes the flagged words, marks and
    claims, and is only accepted if it has fewer problems."""
    tells = _ai_tells(docs) + _claimed_tools(docs, lang)
    if not tells:
        return docs
    prompt = f"""Edit these application texts so they no longer read like AI wrote them. Keep every
fact, number, name and the language ({'English' if lang == 'en' else 'Dutch'}). Remove or replace exactly
these flagged words/marks wherever they occur: {sorted(set(t.lower() for t in tells))}.
Rules: no em dashes or en dashes (use a comma, a full stop or "and"); plain words; vary sentence
length; keep contractions; do not add new claims; do not lengthen the text; keep the signature
block unchanged. Any flagged word that is a TOOL or SKILL (for example PHP, HubSpot, Python) is
something the candidate does NOT have: delete the sentence or clause that claims it, and write
nothing about the gap (no "I'm learning", no "although"). Reply ONLY with JSON with the same
keys: {list(_LETTER_FIELDS)}.

{json.dumps({k: docs.get(k, '') for k in _LETTER_FIELDS}, ensure_ascii=False)}"""
    try:
        new = ask_llm(prompt, expect_json=True, provider=WRITE_PROVIDER,
                      gemini_model=GEMINI_WRITE_MODEL)
    except QuotaExhausted:
        return docs
    except Exception as e:
        print(f"  humanize: {type(e).__name__}: {e}")
        return docs
    if isinstance(new, dict) and all(new.get(k) for k in _LETTER_FIELDS) \
            and len(_ai_tells(new)) + len(_claimed_tools(new, lang)) < len(tells):
        return {**docs, **{k: new[k] for k in _LETTER_FIELDS}}
    return docs


def tailor_cv(job_text, info, lang):
    """Ask the writer model for a CV tailored to ONE posting and return it as
    structured data, or None. The model only picks, orders and lightly rewords
    the real CV's own lines (cv_render.merge_tailored rejects invented numbers,
    addresses and unknown ids), so a tailored CV never claims more than the
    master one."""
    master = cv_render.load_master(lang)
    compact = {
        "summary": master["summary"],
        "experience": [{"id": e["id"], "title": e["title"],
                        "bullets": [{"id": b["id"], "text": b["t"]} for b in e["bullets"]]}
                       for e in master["experience"]],
        "projects": [{"id": e["id"], "title": e["title"],
                      "bullets": [{"id": b["id"], "text": b["t"]} for b in e["bullets"]]}
                     for e in master["projects"]],
        "skills": master["skills"],
    }
    language = "ENGLISH" if lang == "en" else "DUTCH (natural, correct Nederlands)"
    prompt = f"""You tailor a real CV to one job posting. The candidate now applies to ANY job
in Belgium that needs no specialist qualification (warehouse, production line, hospitality,
retail, reception, customer service, admin, delivery...) as well as his old field, digital
marketing (SEO, GEO/AI search, Google Ads, WordPress/WooCommerce, AI tools). His other real
experience: Packaging Operator at Katoen Natie (logistics, 2025), three years as a tango
instructor who ran the studio, fluent English, native Turkish, a B licence and his own car.
Write in {language}. NEVER invent anything: every fact, number, tool, employer and result
must already be in the CV below.

Reply ONLY with JSON:
{{
  "headline": "one line, max 85 characters, 3-4 key phrases separated by ' · ', the candidate's real strengths that this job asks for first",
  "summary": "the CV summary rewritten for THIS job, 70-100 words, first person, opening with what the job needs most; only facts from the CV; keep **bold** on the key words (customer, the job's main field, employer names)",
  "focus": ["4-6 short phrases (max 3 words each): the posting's own key requirements this CV was tuned for, e.g. order picking, English customer service, B2B software"],
  "experience": [ {{"id": "episto", "bullets": [{{"id": "epi-1"}}, {{"id": "epi-3", "text": "optional light rewording"}}]}} ],
  "projects": [ {{"id": "pupsmart", "bullets": [{{"id": "pup-1"}}]}} ],
  "skills": [ {{"label": "People", "items": ["items from the CV", "most relevant first"]}} ]
}}

FIRST read the posting and note its 6-10 key requirements and keywords: the field and audience
(e.g. B2B SaaS, e-commerce, local businesses), the tasks (e.g. SEO/GEO articles, LinkedIn posts,
carousels, ad campaigns, picking orders, serving guests), the tools and the traits it wants. The CV
must VISIBLY answer every one of them the candidate truly covers, in the posting's own words:
- the headline names the role's field and the 3 strongest matching skills;
- the summary starts with what this employer needs and says how the candidate delivers it, naming
  the employer's field and tasks (not a generic summary with a new first line). Write it FRESH: do
  not copy sentences from the CV's own summary. NEVER open with the origin story ("I love the moment
  a stranger finds a business", "I moved from writing code into digital marketing"). For web,
  WordPress, webmaster, front-end or technical roles lead with the building skills (WordPress and
  Elementor sites, the front-end background at ViviDoctor, landing pages, the sites built
  single-handedly, GA4 and Search Console tracking) and never suggest he left coding behind: there
  it is a strength. For marketing roles lead with the results;
- the bullets that prove those requirements come FIRST in their job, and a bullet may be reworded
  freely (same facts, same numbers) to use the posting's vocabulary. Two CVs for two different jobs
  must look clearly different: different summary, different headline, different bullets and projects
  first, different skills first.

THE MOST IMPORTANT RULE: NOTHING THE CANDIDATE HAS DONE IS EVER REMOVED. Every job, every bullet,
every project and every skill stays on every CV (the code keeps whatever you leave out, after the
ones you list). You only (1) rewrite the headline and the summary, (2) put the most relevant
bullets, projects and skills first, and (3) lightly reword bullets. Listing fewer items does NOT
delete the rest, it just puts them after the ones you listed.
Truthful bridges you MAY use: the "PDKS" ranking is SEO for a B2B software product (access-control
software), so call it B2B software, never "SaaS"; the freelance construction client, the agency client
sites and the ŞOK Market / Aras Kargo platforms are B2B client work; the Google Ads test is paid
search; kxp.be was written in English, Dutch and French; the Katoen Natie job was logistics and
packaging work in a team with daily targets; the tango studio was teaching and running a small
business with customers every day. NEVER claim a tool or skill that is not in the CV (e.g.
Webflow, Figma, Canva, HubSpot, Photoshop, a forklift certificate, French): leave it out instead.

Rules:
- experience: for each job (episto, freelance, katoen, kxp, vividoctor, tango) list its bullet ids
  with the most relevant to this posting FIRST. Do not reorder the jobs themselves. For a posting
  in a field that matches a past job (healthcare or web: vividoctor; logistics: katoen; people or
  customer-facing: tango) give that job's bullet a rewording that states the link to the posting.
- Make the CV speak to the job's FIELD, the way a human would rewrite it for that employer:
  * GENERAL jobs (warehouse, logistics, packing, production line, delivery, hospitality, hotel,
    restaurant, retail, reception, customer service, call centre, admin, data entry, events):
    the headline names what this job needs that he really has (e.g. "Logistics Experience ·
    Fluent English & Turkish · Team Player · Own Car"); the summary is plain and practical:
    the closest real experience first (Katoen Natie for logistics / production / packing; the
    tango studio for people-facing, hospitality, retail and reception jobs; languages and client
    communication for customer service; computer skills for admin), then reliability, teamwork,
    languages, and that he lives in Zwijndrecht with his own car. Do NOT make the summary about
    SEO or marketing for these jobs (one short clause that he is good with computers is enough).
    Reword the katoen or tango bullet to the posting's words (same facts). Put the "People" skills
    line first in skills.
  * SEO / content / organic growth: lead with the SEO results (the #3 and #4 Google rankings,
    keyword research, technical SEO, schema, GEO), the SEO tools, and the SEO projects.
  * Google Ads / SEA / paid: lead with the 4.57% CTR test and the Google Ads Search skill.
  * Graphic / visual / brand / creative: pick the bullets that show visual building (landing
    pages, site builds, the ~600-page layout) and the AI image and video tools; claim no design
    software that is not in the CV.
  * AI / automation: lead with the AI agent panel and AI video pipeline projects, Claude Code,
    the AI skills; for web / WordPress / e-commerce: the site builds, WooCommerce and landing pages.
  * Sales / account / lead generation: lead with the freelance wins, discovery meetings and proposals.
  Skills the job does not ask for simply come later in their line (never removed).
- A bullet may be reworded ("text") ONLY to use the posting's own vocabulary for something the
  candidate really did (e.g. Google Ads <-> SEA, webshop <-> e-commerce). Keep every number,
  name, tool and markdown link ([text](url)) and the **bold** marks exactly. When unsure, give only the id.
- projects: list ALL the projects ordered by relevance to the job, the ones that prove what this
  job asks for first (each project has one line; give its id and bullet id).
- skills: all six labels (Marketing & SEO, Content, Technical, AI, Analytics, People), the
  labels most relevant to the job first and items reordered with the job's keywords first;
  never add an item that is not in the CV, never drop one.
- The candidate speaks Dutch at B1/A2+; never claim more.

THE JOB ({info.get('title', '')} at {info.get('company', '')}):
{job_text[:5000]}

THE CV (JSON, ids to reference):
{json.dumps(compact, ensure_ascii=False)}"""
    def attempt(extra=""):
        try:
            answer = ask_llm(prompt + extra, expect_json=True, provider=WRITE_PROVIDER,
                             gemini_model=GEMINI_WRITE_MODEL)
        except QuotaExhausted:
            raise
        except Exception as e:                   # a bad answer must not stop the run
            print(f"  tailor_cv: {type(e).__name__}: {e}")
            return None
        data = cv_render.merge_tailored(master, answer, lang)
        if data is not None:
            raw = answer.get("focus") if isinstance(answer, dict) else None
            data["focus"] = [re.sub(r"\s+", " ", str(x)).strip()[:32] for x in (raw or [])
                             if str(x).strip() and not cv_render.unknown_tool(str(x), master)][:6]
        return data

    data = attempt()
    # A "tailored" summary that is really the general one (same opening, copied
    # sentences) is not tailored: ask once more for a completely new one.
    if data is not None and cv_render.summary_too_close(master["summary"], data["summary"]):
        again = attempt("\n\nYOUR LAST SUMMARY REUSED THE CV'S OWN SUMMARY. Write a completely NEW "
                        "summary: a different first sentence about what THIS employer needs, a "
                        "different structure, no sentence copied from the CV summary.")
        if again is not None:
            data = again
    return data


def make_tailored_cv(job_id, job_text, info, lang, browser):
    """Tailor + print the CV for one job. Returns {"cv_pdf", "cv_text"} (cv_pdf is
    relative to the site root, like the prepared json) or None."""
    data = tailor_cv(job_text, info, lang)
    if not data:
        return None
    out = os.path.join(TAILORED_DIR, f"{job_id}.pdf")
    _, pages = cv_render.render_pdf(browser, data, out)
    # Never shorten the CV by deleting the candidate's work: render_pdf already shrinks
    # the type a little to fit one page; if that is not enough, two pages are fine.
    if pages > 2:
        try:
            os.remove(out)
        except OSError:
            pass
        return None
    return {"cv_pdf": f"prepared/cv/{job_id}.pdf", "cv_text": cv_render.to_markdown(data),
            "cv_ver": cv_render.CV_VERSION, "cv_focus": data.get("focus", [])}


def _cv_fails(d):
    """Failed tailoring attempts for the CURRENT cv version (an older version's
    failures do not count: the new CV is worth a fresh try)."""
    return int(d.get("cv_fail", 0)) if d.get("cv_fail_ver") == cv_render.CV_VERSION else 0


def has_tailored_cv(job_id):
    p = os.path.join(PREPARED_DIR, f"{job_id}.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return False
    return (bool(d.get("cv_pdf")) and d.get("cv_ver") == cv_render.CV_VERSION
            and os.path.exists(os.path.join(TAILORED_DIR, f"{job_id}.pdf")))


def add_tailored_cv(job_id, job_text, info, lang, browser):
    """Add a tailored CV to an already-written prepared json. Never raises. After
    two failed tries the job is left on the master CV (cv_fail) instead of being
    retried on every run."""
    p = os.path.join(PREPARED_DIR, f"{job_id}.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return False
    try:
        res = make_tailored_cv(job_id, job_text, info, lang, browser)
    except QuotaExhausted:
        return False
    except Exception as e:
        print(f"  tailored CV failed: {type(e).__name__}: {e}")
        res = None
    d["job_excerpt"] = job_text[:5000]     # lets a later CV remake skip re-reading the page
    if res:
        d.update(res)
        d.pop("cv_fail", None)
        d.pop("cv_fail_ver", None)
    else:
        d["cv_fail"] = _cv_fails(d) + 1
        d["cv_fail_ver"] = cv_render.CV_VERSION
    save_json(p, d)
    return bool(res)


def backfill_tailored_cvs(browser, jobs, budget=None, max_minutes=None):
    """Tailor a CV for Ready jobs that have a letter but no up-to-date tailored CV,
    best fits first. Uses the posting text saved with the letter (job_excerpt) when
    there is one, otherwise re-reads the posting. Budgeted per run, and by time."""
    budget = CV_TAILOR_BUDGET if budget is None else budget
    deadline = time.time() + max_minutes * 60 if max_minutes else None
    todo = []
    for j in jobs["jobs"]:
        jid = j.get("id")
        p = os.path.join(PREPARED_DIR, f"{jid}.json")
        try:
            d = json.load(open(p, encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        if (not d.get("cover_letter") or _cv_fails(d) >= 2 or has_tailored_cv(jid)
                or d.get("hand_written")):
            continue
        todo.append((j, d.get("job_excerpt") or "", d.get("lang") or j.get("lang") or ""))
    todo.sort(key=lambda t: (bool(t[0].get("dutch_stretch")), -int(t[0].get("match_score", 0) or 0)))
    todo = todo[:budget]
    if not todo:
        return 0
    print(f"\nTailoring CVs for {len(todo)} matched job(s)...")
    done = 0
    for j, excerpt, saved_lang in todo:
        if deadline and time.time() > deadline:
            print(f"  time cap reached after {done} CV(s); the rest go next run.")
            break
        _why = ds_blocked() if DEEPSEEK_API_KEY else None
        if _why:                       # no point reading postings we cannot tailor
            print(f"  stopping after {done} CV(s): {_why}; the rest go next run.")
            break
        jid, url = j.get("id"), j.get("url")
        if excerpt:
            job_text = excerpt
        else:
            job_text, _mail = fetch_job_detail(browser, url, jid, check_closed=True)
        if job_text == LI_CLOSED:
            _drop_closed(jobs, jid)
            print(f"  CLOSED — removed {j.get('title','')[:50]}")
            continue
        if not job_text:
            continue
        # The CV follows the language of the LETTER (saved with it), never a second
        # guess from the page text: that mismatch gave an English posting a Dutch CV.
        lang = saved_lang if saved_lang in ("en", "nl") else job_lang(j.get("title"), job_text)
        if add_tailored_cv(jid, job_text, {"title": j.get("title", ""),
                                            "company": j.get("company", "")}, lang, browser):
            done += 1
            print(f"  📄 {j.get('title', '')[:50]}")
        time.sleep(1)
    print(f"Tailored CVs done: {done}.")
    return done


def prune_tailored_cvs(jobs):
    """Delete tailored CV PDFs of jobs that are no longer in Ready, so the repo
    does not keep a PDF for every job ever seen."""
    keep = {str(j.get("id")) for j in jobs.get("jobs", [])}
    try:
        names = os.listdir(TAILORED_DIR)
    except OSError:
        return 0
    gone = 0
    for n in names:
        if n.endswith(".pdf") and n[:-4] not in keep:
            try:
                os.remove(os.path.join(TAILORED_DIR, n))
                gone += 1
            except OSError:
                pass
    return gone


def prune_orphan_letters(jobs):
    """Delete prepared letters of jobs that are neither in Ready nor in the Closed
    pool (which also holds what you applied to). Letters were never cleaned up:
    3,800 files sat in docs/prepared for ~850 Ready jobs."""
    keep = {str(j.get("id")) for pool in ("jobs", "closed") for j in jobs.get(pool, [])}
    try:
        names = os.listdir(PREPARED_DIR)
    except OSError:
        return 0
    gone = 0
    for n in names:
        stem = n[:-5]
        if n.endswith(".json") and stem.isdigit() and stem not in keep:
            try:
                os.remove(os.path.join(PREPARED_DIR, n))
                gone += 1
            except OSError:
                pass
    return gone


def write_letter(job_id, url, job_text, apply_email, cv_text, info=None, browser=None):
    """Pre-write the application email + cover letter for one matched job and
    save it where the app's '✍️ Write my letter' button reads it
    (docs/prepared/<id>.json). Returns True on success. Never raises — a failed
    letter must not break the screening run; the next run retries it."""
    out = os.path.join(PREPARED_DIR, f"{job_id}.json")
    info = info or {}
    lang = job_lang(info.get("title"), job_text)
    try:
        docs = generate_application(job_text, cv_text, info, lang)
    except QuotaExhausted:
        return False
    if not docs:
        return False
    try:                       # keep what is already saved next to the letter (CV, posting text)
        prev = json.load(open(out, encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        prev = {}
    keep = {k: prev[k] for k in ("cv_pdf", "cv_text", "cv_ver", "cv_focus", "cv_fail",
                                 "cv_fail_ver", "job_excerpt") if k in prev}
    save_json(out, {
        **keep,
        "id": job_id,
        "url": url,
        "status": "ready",
        "apply_email": apply_email or "",
        "lang": lang,
        "email_subject": docs.get("email_subject", ""),
        "email_body": docs.get("email_body", ""),
        "cover_letter": docs.get("cover_letter", ""),
        "cv_highlights": docs.get("cv_highlights", ""),
        "fmt": 8,   # 8 = general-job letters, Episto in the past tense (7: human voice, past role named)
    })
    if browser is not None and not has_tailored_cv(job_id):
        add_tailored_cv(job_id, job_text, info, lang, browser)
    return True


def has_letter(job_id):
    """A letter counts as complete once it has a cover letter in the posting's
    own language.

    fmt 2 letters are the old bilingual ones (Dutch + '--- English version ---'
    + English). They no longer count: backfill_letters re-reads the posting and
    rewrites them in the posting's OWN language. Until a letter's turn comes the
    app keeps showing the bilingual text, which still works.

    The tailored CV is NOT part of this test: backfill_tailored_cvs adds it to
    letters that are already written, without rewriting them."""
    p = os.path.join(PREPARED_DIR, f"{job_id}.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
        # hand_written: a letter written by hand for one job; never regenerated
        # fmt 8: letters before it say "I work at Episto"; he left in December 2026
        return bool(d.get("cover_letter")) and (d.get("fmt", 0) >= 8 or bool(d.get("hand_written")))
    except (FileNotFoundError, json.JSONDecodeError):
        return False


def _sync_letter_email(job_id, apply_email):
    """Patch an already-written letter's recipient when we later recover the
    application address (the first scrape missed a plain-text email). Without
    this, a job with an existing letter would keep an empty recipient in its
    prepared file even after jobs.json gets backfilled."""
    if not apply_email:
        return
    p = os.path.join(PREPARED_DIR, f"{job_id}.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return
    if (d.get("apply_email") or "").strip():
        return  # already has one — don't overwrite
    d["apply_email"] = apply_email
    with open(p, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    print(f"  📧 backfilled recipient for {job_id}: {apply_email}")


# A blunt, honest summary of what the candidate can and cannot realistically
# apply to, so the model stops stretching ("web dev → can operate machines").
# Grounded strictly in cv.md.
CANDIDATE_PROFILE = """WHO THE CANDIDATE IS:
- WHAT HE WANTS NOW: ANY job in Belgium that needs NO specialist qualification
  and can be done in ENGLISH, with little or no Dutch. Lives in Zwijndrecht
  (Antwerp), has a B driving licence and his own car.
- GOAL FIELD (all equally welcome): warehouse / logistics / order picking /
  packing / unskilled production or line work; delivery or courier work with a
  B licence; customer service or support in English (or Turkish), call or
  contact centre, helpdesk; reception / front desk; hotel, hospitality,
  restaurant, kitchen help, barista, catering; retail, shop, sales assistant,
  cashier; admin, office support, data entry, back office; airport, event and
  hosting jobs; any "English speaking" job; and his old field: digital
  marketing, SEO, content, web / WordPress, e-commerce, AI tools.
- Real experience: Packaging Operator at Katoen Natie (logistics, 04-11/2025:
  daily targets in a fast-paced team); Tango Instructor in
  Türkiye 2015-2018 (taught classes and ran the studio from opening to closing,
  dealing with customers every day); Junior Digital Marketer at Episto (remote,
  03-12/2026, ended: SEO, content, WordPress); freelance digital marketing
  (baverok.com, since 09/2026); ~2 years as Web & SEO Specialist at Knowledge
  Experts (client websites, reporting); a year as a front-end developer. Very
  comfortable with computers, office software and AI tools.
- Coursework in Applied Computer Science (no completed degree).
- Languages: English (fluent), Turkish (native), Dutch writing B1 / speaking A2+
  (taking classes, improving), NO French.

EXPERIENCE RULE (important): for general jobs, "no experience needed" or "some
experience is a plus" is a normal PASS. A job asking 1-3 years of the SAME kind
of work (e.g. 2 years in hospitality) is a stretch: PASS with "exp_stretch":
true. Jobs that clearly require 5+ years, or a proven track record of leading a
team, → FAIL. In his old field he counts ~3 years.

"APPLY ANYWAY" RULE: some postings say outright that you should apply even if
you do not meet every requirement ("you don't need to tick every box", "even if
you don't meet 100% of the criteria", "solliciteer ook als je niet aan alle
voorwaarden voldoet"). Where a posting says that, treat its degree and
years-of-experience lines as PREFERENCES, not walls: PASS it as a stretch and
score it lower, rather than failing it. A hard licence, a required second
language, or genuine team leadership still fail.

LANGUAGE RULE (he wants jobs with NO or LITTLE Dutch): the candidate works in
English; Dutch is B1 in writing and A2+ in speaking. PASS normally: the job is
in English, asks for English, accepts English, or wants only basic Dutch /
Dutch "as a plus" / "willing to learn". A job that wants Dutch at a WORKING
level ("goede kennis", "je spreekt Nederlands", B1-B2) is a stretch: PASS with
"dutch_stretch": true. FLUENT or native Dutch ("vlot", "vloeiend", "uitstekend",
"perfect", "moedertaal", C1+) → FAIL. FRENCH at any level → FAIL. Another
required language he lacks (German, Spanish...) → FAIL; Turkish is a plus.

WHAT THE CANDIDATE CANNOT DO (must FAIL):
- Skilled trades: electrician, welder, mechanic, CNC / machine setter,
  metalwork, construction trades, maintenance technician. (UNSKILLED production,
  packing, assembly-line, picking and warehouse work with on-the-job training
  is FINE — he did packaging at Katoen Natie.)
- Roles needing a licence/certificate he lacks: forklift / reachtruck
  certificate REQUIRED, C/CE, nursing, medical/lab, pilot, security (badge),
  professional finance/engineering cert. A B licence and own car he HAS.
- Roles that require a completed bachelor or master degree (ANY field — the
  candidate has NO degree) unless the posting explicitly accepts "or equivalent
  by experience" or lists the degree only as a plus. A stated required diploma
  (e.g. "STUDIEVEREISTEN: Master: Marketing") disqualifies.
- Specialist professions: a job that needs a specific qualification or trained
  specialty (accountant, engineer, developer beyond junior, lawyer, teacher,
  nurse, chef / cook with culinary training required, hairdresser, etc.).
- Specialised senior backgrounds (finance/tax/KYC, R&D, medical, aviation).
- Senior / Lead / Director / Head leadership roles (a plain "<function> Manager"
  in marketing/SEO/content is NOT auto-excluded), or anything needing 5+ years."""


# ---- Measure the API instead of guessing about it ---------------------------
# `python bot.py` with DS_PROBE=1 runs the real screening prompt a few times
# against the live API, each time with a different setting, prints what
# DeepSeek itself reports (tokens, reasoning tokens, which model answered) and
# exits. About a cent. Triggered by the "DeepSeek probe" workflow.
_PROBE_PASS = """SEO & Content Specialist
Northgate Digital, Antwerp (Belgium). Hybrid: 3 days on site.
We are a 14-person digital agency and we are looking for a junior-to-medior SEO & Content Specialist to join the team. You own on-page SEO and content for a portfolio of Belgian and international clients.
What you will do:
- Keyword research, content briefs and on-page optimisation for client websites (mostly WordPress and Shopify)
- Technical SEO audits with Screaming Frog, Search Console and GA4, and a monthly report for each client
- Write and publish blog articles and landing pages, in coordination with our designer
- Help implement structured data and track results in Semrush
What we are looking for:
- 1-2 years of experience in SEO or content marketing (internships count)
- Good written English. Dutch is a plus but not required: our working language is English
- Hands-on with WordPress; curiosity about AI search (GEO) is a bonus
- No degree required if you can show real work
What we offer: permanent full-time contract (38h), EUR 2,900-3,400 gross per month depending on experience, meal vouchers, 32 days of leave and a learning budget.
Apply by e-mail to jobs@northgate-digital.example"""

_PROBE_FAIL = """Customer Service Medewerker (m/v/x) - Zaventem
Voor onze klant, een internationale logistieke speler in Zaventem, zoeken wij een Customer Service Medewerker.
Jouw functie:
- Je behandelt inkomende vragen van klanten per telefoon en per e-mail
- Je volgt zendingen op en lost problemen op met onze transportpartners
- Je voert orders in en bewaakt de leveringstermijnen
Jouw profiel:
- Je hebt minstens een diploma hoger secundair onderwijs, bij voorkeur een bachelor
- Je spreekt vlot Nederlands en Frans (tweetalig NL/FR is een must) en hebt goede kennis van Engels
- Je hebt minstens 2 jaar ervaring in een klantendienst of dispatch
- Je bent stressbestendig en werkt graag in team
Wij bieden: een voltijds contract van onbepaalde duur, een marktconform loon, maaltijdcheques, hospitalisatieverzekering en een dynamische werkomgeving.
Interesse? Stuur je cv naar recruitment@logistics-partner.example"""


def _probe_call(label, model, thinking, prompt):
    body = {"model": model, "temperature": 0.2, "stream": False,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"}}
    if thinking:
        body["thinking"] = {"type": thinking}
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}",
               "Content-Type": "application/json"}
    t0 = time.time()
    r = requests.post(DEEPSEEK_URL, headers=headers, json=body, timeout=240)
    dt = time.time() - t0
    try:
        d = r.json()
    except Exception:
        print(f"{label:34} HTTP {r.status_code}  (not JSON) {r.text[:200]}")
        return None
    if r.status_code != 200:
        print(f"{label:34} HTTP {r.status_code}  {str(d)[:240]}")
        return None
    u = d.get("usage") or {}
    msg = d["choices"][0]["message"]
    rc = msg.get("reasoning_content") or ""
    reasoning = int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
    out = int(u.get("completion_tokens") or 0)
    hit = int(u.get("prompt_cache_hit_tokens") or 0)
    miss = int(u.get("prompt_cache_miss_tokens") or 0) or int(u.get("prompt_tokens") or 0)
    p = DS_PRICE["peak" if _ds_is_peak() else "offpeak"]
    cost = (hit * p[0] + miss * p[1] + out * p[2]) / 1e6
    try:
        v = json.loads(re.sub(r"^```(json)?|```$", "", msg.get("content", "").strip(), flags=re.M))
        verdict = f"pass={v.get('pass')} score={v.get('match_score')} | {str(v.get('reason'))[:70]}"
    except Exception:
        verdict = "(content was not valid JSON)"
    print(f"{label:34} served-by={d.get('model')}  out={out}  reasoning={reasoning}  "
          f"reasoning_content={len(rc)} chars  answer={len(msg.get('content') or '')} chars  "
          f"in={hit + miss} (cached {hit})  {dt:.0f}s  ~${cost:.4f}")
    print(f"{'':34} -> {verdict}")
    return {"out": out, "reasoning": reasoning, "cost": cost}


def run_probe():
    cv = open(CV_FILE, encoding="utf-8").read()
    model = DEEPSEEK_MODEL
    alt = "deepseek-v4-flash" if model != "deepseek-v4-flash" else "deepseek-flash"
    print(f"Probe at {datetime.now(timezone.utc):%a %H:%M} UTC, "
          f"{'PEAK' if _ds_is_peak() else 'off-peak'} rates; model={model}\n")
    res = {}
    for case, text in (("PASS-case", _PROBE_PASS), ("FAIL-case", _PROBE_FAIL)):
        prompt = eval_prompt(text, cv)
        for mode, th in (("thinking: default", None), ("thinking: disabled", "disabled")):
            res[(case, mode)] = _probe_call(f"{case} / {mode}", model, th, prompt)
    fail_prompt = eval_prompt(_PROBE_FAIL, cv)
    res[("ALT", "x")] = _probe_call(f"FAIL-case / {alt} / disabled", alt, "disabled", fail_prompt)
    print("\nSummary")
    for case in ("PASS-case", "FAIL-case"):
        a, b = res.get((case, "thinking: default")), res.get((case, "thinking: disabled"))
        if a and b and a["out"]:
            print(f"  {case}: output tokens {a['out']} (default) vs {b['out']} (disabled) "
                  f"= {b['out'] / a['out']:.0%} of the default; cost ${a['cost']:.4f} vs ${b['cost']:.4f}; "
                  f"reasoning tokens reported: {a['reasoning']} vs {b['reasoning']}")


def title_prescreen(titles, undecided=None):
    """Cheap batch filter over plain job titles (no page render). Returns the set
    of indices (into `titles`) worth a full look. Deliberately inclusive — it only
    drops titles that are clearly non-fits; the full evaluate_job does the precise
    language/experience call. On any parse/quota failure it keeps the batch, so no
    job is ever silently lost at this stage."""
    keep = set()
    for start in range(0, len(titles), TITLE_BATCH):
        batch = titles[start:start + TITLE_BATCH]
        numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(batch))
        prompt = f"""Belgian job titles. Decide which are worth a full check for this candidate.
CANDIDATE: {CANDIDATE_ONELINE}

KEEP a title if it could plausibly be a job anyone can learn without a specialist
qualification: warehouse, logistics, order picker, packer, unskilled production /
line / assembly work, delivery or courier (B licence), customer service or support,
call / contact centre, helpdesk, reception, hotel, hospitality, restaurant, kitchen
help, barista, bar, catering, retail, shop, cashier, sales assistant, admin, office,
data entry, back office, airport, event, host / hostess, "allround" or
"polyvalent" helper, any title that says English / international / Turkish — and
his old field: marketing, SEO, content, web, e-commerce, junior AI roles (a
"<function> Manager" in marketing / SEO / content is usually a first-line role:
keep it).
DROP titles that are clearly: a skilled trade (electrician, welder, mechanic, CNC,
plumber, carpenter, mason, maintenance technician, machine setter); a licensed or
degree profession (engineer, developer beyond junior, doctor, nurse, pharmacist,
lawyer, accountant, teacher, psychologist, physiotherapist); a TRUE leadership role
(Senior, Sr., Lead, Team Lead, Head of, Director, VP, Chief, Principal); a C/CE
truck or forklift-certificate job; or a title written in FRENCH or asking for
French / bilingual NL-FR (he has no French). Do NOT drop a title for being in
Dutch: many Dutch-titled jobs need little Dutch. When unsure, KEEP.

Reply ONLY as JSON: {{"keep": [the numbers to keep]}}.
TITLES:
{numbered}"""
        try:
            res = ask_llm(prompt, expect_json=True, provider=EVAL_PROVIDER,
                          gemini_model=GEMINI_EVAL_MODEL)
        except QuotaExhausted:
            # What this used to do: keep the batch that failed and then break,
            # leaving every LATER batch out of `keep` — and the caller files
            # anything not kept under title_no with the reason "the title alone
            # rules it out". So hitting quota halfway through silently and
            # permanently dropped every remaining title, and shortlisted the
            # failing batch unscreened. With undecided supplied, the rest are
            # simply left alone and screened again next run.
            if undecided is not None:
                print("  Title screen: AI stopped — the remaining titles stay "
                      "unscreened and are picked up next run.")
                undecided.update(range(start, len(titles)))
            else:
                print("  Title screen: quota exhausted — keeping the rest for next run.")
                for i in range(len(batch)):
                    keep.add(start + i)
            break
        if not res or "keep" not in res:
            for i in range(len(batch)):    # safe: don't lose jobs on a parse miss
                keep.add(start + i)
            continue
        for num in res.get("keep", []):
            try:
                idx = int(num) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(batch):
                keep.add(start + idx)
        time.sleep(1)
    return keep


def eval_prompt(job_text, cv_text):
    """One Gemini call: judge whether the candidate could REALISTICALLY apply
    (language + genuine eligibility), and if so summarise the fit. If not, say
    plainly why it's not for them (why_bad). Does NOT write the email/cover
    letter — those are generated on demand when the user taps Apply."""
    prompt = f"""You screen Belgian job postings for one specific candidate.

{CANDIDATE_PROFILE}

STEP 1 — Decide PASS/FAIL for this early-career candidate. Be inclusive for
accessible roles, but keep the hard walls.

LANGUAGE (read the must-haves / talenkennis section CAREFULLY — postings are in
Dutch/French, so recognise the wording):
- FRENCH required at ANY level → FAIL. Trigger words: "Frans", "français",
  "goede/basis kennis Frans", "bonne connaissance du français", "tweetalig
  NL/FR", "NL/FR", "FR/NL", "Nederlands én Frans". (Candidate has NO French.)
- The candidate wants jobs with NO or LITTLE Dutch. English job / "English
  required" / accepts English / Dutch not asked / "basis Nederlands" / Dutch
  "een pluspunt" or "bereid om te leren" → language is fine, NOT a stretch.
- Dutch at a WORKING level ("goede kennis Nederlands", "je spreekt Nederlands",
  "Nederlands B1/B2", "communicatief in het Nederlands") and NO French → PASS as
  a STRETCH with "dutch_stretch": true and match_score ≤ 35.
- A posting written only in Dutch with no language section: Dutch is the
  working language there → treat it as a working-level ask (dutch_stretch,
  score ≤ 35) unless the posting says otherwise.
- FLUENT or native Dutch required → FAIL. Trigger words: "vlot Nederlands",
  "vloeiend Nederlands", "zeer goed Nederlands", "uitstekend Nederlands",
  "moedertaal Nederlands", "Nederlandstalig", "perfect Nederlands", "C1", "C2".
- IMPORTANT: a job that needs French at any level → FAIL, even next to English.

INTERNSHIP: if this posting is an internship / stage / stagiair(e) / traineeship,
set "internship": true and be LENIENT — an intern learns on the job, so do NOT
fail it for lacking years of experience, a degree, or specific software/skills.
(Still FAIL an internship only if it requires French, OR requires a school
internship convention — see next.) A professional internship is NOT the same as a
"studentenjob / jobstudent / vakantiejob" side-job (those are still excluded).
- SCHOOL-CONVENTION internships → FAIL. The candidate is NOT an enrolled student,
  so any internship that requires a school internship agreement / convention, or
  that the applicant currently be a student, is out of reach. Trigger words (any
  language): "internship convention", "internship agreement", "convention through
  school", "school convention", "tripartite agreement", "must be enrolled",
  "enrolled student", "student status required", "you must be a student",
  "stageovereenkomst", "stage-overeenkomst", "schoolstage", "via je (hoge)school",
  "ingeschreven student", "onderwijsinstelling vereist", "je bent student",
  "convention de stage". A paid/professional internship open to non-students
  (no school agreement mentioned) is still FINE — only fail when a school
  convention or current student status is actually required.

FAIL the job if ANY of these is true (hard walls — no exceptions, but the
INTERNSHIP leniency above overrides the experience/degree/skill walls):
- FRENCH required at any level (see LANGUAGE above).
- EXPERIENCE: only a clear 5+ years requirement is a hard FAIL. "No experience
  needed" / "experience is a plus" → normal PASS. An ask of ~1-4 years of the SAME
  kind of work he has not done (e.g. 2 years as a receptionist) that is NOT senior →
  do NOT fail; PASS as a STRETCH with "exp_stretch": true and match_score ≤ 40.
  (Seniority titles are handled by the SENIORITY wall below — those still FAIL.)
- DESIGN SOFTWARE / GRAPHIC DESIGN the CV lacks: FAIL only when the posting
  EXPLICITLY REQUIRES graphic-design competency or professional design software the
  candidate does not have — it names Adobe Illustrator / InDesign / Photoshop /
  Creative Suite as required, OR lists "grafisch design", "grafische vormgeving",
  "graphic design", "print design", "grafisch vormgever" as a required skill (e.g.
  "sterke kennis van grafisch design (must)"). Do NOT invent this reason: producing
  visuals, social-media graphics, banners, brochures, beeldmateriaal or simple
  video is Canva-doable and the candidate CAN do it — such tasks alone are NOT a
  reason to fail, and unrelated things (e.g. applying screen protectors, product
  photos) are NOT graphic design. The candidate does WEB design + Canva
  (WordPress/Elementor/Canva), not professional graphic design. A web / WordPress /
  UX / content / social-media / customer-service role that merely produces visuals
  is FINE; only a clearly stated graphic-design / Adobe requirement fails.
  IMPORTANT — WEB / UX / UI / front-end DESIGNER roles: naming Figma, Adobe XD,
  Sketch, or "Adobe Creative Suite" as a *design tool* is NORMAL for web/UX work
  and is NOT a graphic-design hard-fail — the candidate does web design and can
  pick these up, especially when the posting says "and/or", "familiarity",
  "willing to learn", "a plus", or "basic". A "portfolio" request is likewise NOT
  a hard fail (the candidate has real web/WordPress work at mirook.com). Basic
  HTML/CSS "familiarity or interest" is fine too — it is NOT a developer wall.
  Treat such a web-design role as a PASS (exp_stretch if it asks for ~2+ years).
- SKILLED TRADE: CNC / machine setter, metalwork, welding, grinding, chocolatier,
  construction trades, electrical, mechanical, maintenance technician, or a
  production job that demands technical training or trade experience. (UNSKILLED
  production, packing, line or assembly work, order picking and warehouse work
  that train you on the job are FINE: PASS them.)
- LICENCE / CERTIFICATE the CV lacks: a REQUIRED forklift/reachtruck certificate,
  C/CE, nursing, medical/lab, pilot, security badge, professional finance/
  engineering certification. (He has a B licence and his own car: van/courier
  delivery on B is fine.)
- SPECIALIST profession: the job needs a trained specialty the CV does not show
  (accountant, engineer, developer beyond junior, lawyer, teacher, nurse, trained
  chef / cook, hairdresser, beautician, butcher, etc.).
- REQUIRED DEGREE the candidate lacks: the candidate has NO completed degree
  (only some coursework). So FAIL if the posting HARD-REQUIRES a completed
  bachelor OR master (ANY field, including marketing/communication/business) and
  does NOT offer an "or equivalent by experience" route. Watch for an explicit
  study-requirement field — e.g. "STUDIEVEREISTEN: Master: Marketing",
  "Bachelor: ...", "vereist diploma", "must hold a Bachelor/Master" — that is a
  hard requirement → FAIL.
- SENIORITY: a TRUE leadership title FAILs — Senior / Sr. / Lead / Team Lead /
  Head of / Director / VP / Vice President / Chief / C-level / Principal. BUT do
  NOT fail on the word "Manager" alone: a "<function> Manager" in marketing / SEO /
  content / social / digital / web / e-commerce / campaign / brand / community /
  account (e.g. "SEO Manager", "Marketing Manager", "Content Manager") is usually
  an individual-contributor / first-line role — judge it on its real requirements
  (if it asks for a few years' experience, PASS as exp_stretch, do NOT hard-fail).
- SCHOOL INTERNSHIP CONVENTION or current-student status required (see INTERNSHIP
  above) — the candidate is not enrolled in a school and cannot provide one.
- Cleaning / domestic-help / studentenjob side-job.
- NOT A VACANCY AT ALL. Some posts are a person advertising themselves for hire
  ("Why Hire Me", "open to work", a CV or portfolio pitched in the first person),
  a recruiter's generic "send us your CV" advert with no actual role, a training
  course, or a page with no job on it. If nobody is offering employment for a
  specific role, FAIL — and say so plainly in the reason. Applying to one of
  these wastes the candidate's time and makes him look careless.

DEGREE NUANCE (this matters): only KEEP a degree-mentioning job when the degree
is NOT strictly mandatory — i.e. it says "bachelor OR equivalent by experience",
or the degree is "a plus" / "preferred", or no specific completed diploma is
actually required. A firm "Master/Bachelor in X required" with no experience
alternative must FAIL, even for a marketing role.

Otherwise PASS — the candidate may apply even if it's a stretch. He needs a job
NOW, so be inclusive for anything in the GOAL FIELD: warehouse, logistics,
picking, packing, unskilled production, delivery (B licence), customer service
and support, call centre, helpdesk, reception, hotel, hospitality, restaurant,
kitchen help, retail, cashier, admin, office, data entry, airport, events, any
"no experience needed" role, and his old field (marketing, SEO, content, web,
e-commerce, junior AI roles). Pass unless a hard wall above truly applies (fluent
Dutch, French, a skilled trade / licence / specialist profession, seniority,
5+ years, or a mandatory degree with no experience route). When unsure about
an accessible role, PASS with a low score.

SCORE (match_score) for a PASS: 75-100 = English works, no specialty, he meets
every requirement; 50-74 = can apply, small gaps; 30-49 = a reach. A
dutch_stretch job is capped at 35, an exp_stretch job at 40. Do NOT lower a
score for the job being outside his old marketing field.

STEP 2 — For a PASS, summarise honestly (why_good answers "why would THIS job suit
him", so it is driven by the posting's duties and requirements, not by a tour of
the CV); for a PASS that is a stretch, still say
in why_good what the candidate would be leaning on and note the gap frankly. For a
FAIL, write only the decision fields: most postings fail, every extra word is
billed, and a rejected job is never read again.

Reply ONLY with JSON:
{{
  "pass": true or false,
  "reason": "one short sentence: the single main reason for the pass/fail decision",
  "title": "the job title",
  "company": "the company name or 'Unknown'",
  "location": "city or 'Unknown'",
  "match_score": 0-100 — see SCORE above; a dutch_stretch job is capped at 35, an exp_stretch job at 40,
  "dutch_stretch": true or false — true ONLY when the job would fit but wants Dutch at a working level (not fluent, and no French); false otherwise,
  "exp_stretch": true or false — true when the main gap is a ~2-4 year experience ask (not senior, not 5+) the junior candidate could still apply to; false otherwise,
  "internship": true or false — true if this is an internship / stage / traineeship,
  "details": "if pass: 4-6 short bullets (one newline-separated string): role, main tasks, contract type, schedule, language, pay if stated (or ''). If fail: '' — do not summarise a job you are rejecting",
  "why_good": "if pass: 3-5 short bullets (one newline-separated string) on why it fits. Each bullet starts from something THIS posting actually asks for or does, then names the matching real CV evidence (e.g. 'Packing to daily targets in a team -> packaging operator at Katoen Natie', 'English-speaking guests -> fluent English, taught tango classes and ran a studio'). NEVER list a CV strength the posting does not use: if the job has no SEO, analytics, web or tools in it, do not mention them, and say plainly when the role is a different kind of work than the candidate's background (and what the real overlap is, even if thin). Grounded ONLY in the real CV; for a dutch_stretch job also state plainly that it needs stronger Dutch than A2; for an exp_stretch job state plainly it asks for more years than the candidate has but is still worth a shot. If fail: ''",
  "why_bad": "if fail: ONE or TWO short bullets (one newline-separated string, at most 15 words each) naming the main requirement the candidate is MISSING for this job. If pass: ''"
}}

THE REAL CV:
{cv_text}

JOB POSTING:
{job_text[:8000]}"""
    return prompt


def evaluate_job(job_text, cv_text):
    """Screen one posting against the CV. See eval_prompt for the rules."""
    return ask_llm(eval_prompt(job_text, cv_text), expect_json=True,
                   provider=EVAL_PROVIDER, gemini_model=GEMINI_EVAL_MODEL)


# ---------------------------------------------------------------- main

def main():
    if os.environ.get("DS_PROBE") == "1":
        if not DEEPSEEK_API_KEY:
            raise SystemExit("DS_PROBE needs DEEPSEEK_API_KEY")
        run_probe()
        return
    if not GEMINI_KEY and not DEEPSEEK_API_KEY:
        raise SystemExit("No AI key set — add GEMINI_API_KEY or DEEPSEEK_API_KEY as a GitHub secret.")
    _why = ds_blocked() if DEEPSEEK_API_KEY else None
    print(f"DeepSeek guard: run budget ${DS_RUN_BUDGET:.2f}, peak guard "
          f"{'on' if DS_PEAK_GUARD else 'off'}"
          + (f" — {_why}: this run will collect listings but not read jobs" if _why else ""))
    print(f"Engines: eval={EVAL_PROVIDER}, write={WRITE_PROVIDER}, "
          f"max_new_per_run={MAX_NEW_PER_RUN}")

    cv_text = open(CV_FILE, encoding="utf-8").read()
    seen = set(load_json(SEEN_FILE, []))
    jobs = load_json(JOBS_FILE, {"updated": "", "jobs": []})
    # The feed is saved as two files (see save_jobs_split). Load BOTH: reading
    # only jobs.json meant `listing` and `verdicts` came back empty, the run
    # rebuilt the listing from that run's collection alone, and 19,222 browse
    # entries plus 23,900 recorded verdicts were overwritten with a fresh 328.
    jobs.update(load_json(LISTING_FILE, {}))
    jobs.setdefault("rejected", [])   # "not a fit" pool (with why_bad reasons)
    # One-time repair: the first EURES run read the portal's JS shell instead of
    # the vacancy, so ~370 real jobs were rejected as "a generic EURES website
    # page". A rejected job is never looked at again, so the fixed reader would
    # never reach them — un-reject and un-see them once, and let them screen
    # again properly.
    if not jobs.get("eures_reread_v1"):
        bad = {j["id"] for j in jobs["rejected"]
               if EURES_DETAIL_PAGE in (j.get("url") or "")}
        if bad:
            jobs["rejected"] = [j for j in jobs["rejected"] if j["id"] not in bad]
            seen -= bad
            print(f"  eures: re-queued {len(bad)} vacancies rejected by the "
                  f"broken page reader")
        jobs["eures_reread_v1"] = True
    # …and the ones it wrongly ACCEPTED. Reading the portal shell did not only
    # cause rejections: given a page with no vacancy on it, the evaluator
    # sometimes wrote a plausible-looking job instead. A Dutch shop-assistant
    # vacancy ("Verkoopmedewerker (Flexi)", Dutch B1 required) reached Ready as
    # an English "Digital Marketing Intern" at 70%. Invented matches are worse
    # than none — he could apply to a job that does not exist — so every EURES
    # match made in that window is dropped and read again properly.
    if not jobs.get("eures_reread_v2"):
        stale = {j["id"] for j in jobs["jobs"]
                 if EURES_DETAIL_PAGE in (j.get("url") or "")}
        if stale:
            jobs["jobs"] = [j for j in jobs["jobs"] if j["id"] not in stale]
            seen -= stale
            for _i in stale:
                try:
                    os.remove(os.path.join(PREPARED_DIR, f"{_i}.json"))
                except OSError:
                    pass
            print(f"  eures: dropped {len(stale)} match(es) judged from the "
                  f"portal shell — re-reading them with the JSON API")
        jobs["eures_reread_v2"] = True
    # v3: EURES holds the language level as structured data, and until now only
    # the free-text description was read. A "Digital Marketeer & Front-end
    # Specialist" whose record says Dutch B2 reached Ready described as "not
    # specified level, likely B1 acceptable". Re-read every EURES match so the
    # requirement comes from the record instead of a guess.
    # The CV gained a CRM line (basic hands-on CRM at Episto), so every job turned
    # down with CRM / marketing automation / e-mail marketing in its reason was
    # judged against a CV that did not mention it. Re-read them. Editing
    # seen.json by hand did not survive — a run already in flight wrote its own
    # copy back over it — so the bot performs the re-queue itself.
    if not jobs.get("crm_requeue_v1"):
        crm_rx = re.compile(r"\bcrm\b|marketing[- ]automation|hubspot|salesforce|"
                            r"klaviyo|mailchimp|e-?mail[- ]?marketing|"
                            r"customer relationship", re.I)
        again = {x["id"] for x in jobs.get("rejected", [])
                 if crm_rx.search(f"{x.get('reason','')} {x.get('why_bad','')}")}
        again |= {i for i, v in (jobs.get("verdicts") or {}).items()
                  if v[0] == "n" and crm_rx.search(v[2] or "")}
        listed = {x["id"] for x in jobs.get("listing", [])}
        again &= listed
        # Plus anything marked read that has no verdict and no record anywhere:
        # a wiped listing.json left jobs in that state, including the Aures
        # "Digital marketing tools specialist" this was all about. Limited to
        # in-field titles so this does not re-read the whole warehouse.
        have = ({x["id"] for x in jobs.get("jobs", [])}
                | {x["id"] for x in jobs.get("rejected", [])}
                | set(jobs.get("verdicts") or {}))
        by_id = {x["id"]: x for x in jobs.get("listing", [])}
        ghosts = sorted((i for i in (listed & seen) - have
                         if title_priority(by_id[i].get("title", "")) <= 2),
                        key=lambda i: str(i), reverse=True)[:400]
        if ghosts:
            print(f"  re-reading {len(ghosts)} job(s) that were read but left "
                  f"with no verdict on record")
        again |= set(ghosts)
        if again:
            jobs["rejected"] = [x for x in jobs.get("rejected", [])
                                if x["id"] not in again]
            for _i in again:
                (jobs.get("verdicts") or {}).pop(_i, None)
            seen -= again
            print(f"  crm: re-reading {len(again)} job(s) turned down over CRM / "
                  f"marketing automation, now that the CV states it")
        jobs["crm_requeue_v1"] = sorted(again)
    # 229 jobs the AI had judged a MATCH were deleted by the old 600-job Ready
    # cap — including five at 70% — leaving a verdict saying "in Ready" and no
    # record in either pool. The cap is now 1500 and sorted by score, but these
    # have to be read again to rebuild what was thrown away.
    if not jobs.get("ready_cap_recover_v1"):
        have = ({x["id"] for x in jobs.get("jobs", [])}
                | {x["id"] for x in jobs.get("rejected", [])})
        lost = {i for i, v in (jobs.get("verdicts") or {}).items()
                if v[0] == "m" and i not in have}
        lost &= {x["id"] for x in jobs.get("listing", [])}
        if lost:
            for _i in lost:
                (jobs.get("verdicts") or {}).pop(_i, None)
            seen -= lost
            print(f"  ready-cap: re-reading {len(lost)} match(es) the 600 cap deleted")
        jobs["ready_cap_recover_v1"] = sorted(lost)
    # The CV now shows what the old one left out: ~2 years as Web & SEO
    # Specialist at Knowledge Experts before the Episto role. Every job turned
    # down for wanting 2-3 years was judged against a CV claiming four months,
    # so those rejections say nothing about this candidate. Read them again.
    if not jobs.get("new_cv_exp_requeue_v1"):
        exp_rx = re.compile(r"\b[2-9]\s*(\+|plus)?\s*(-|to|a|à)?\s*\d*\s*"
                            r"(year|jaar|jr\b|years')|years of (relevant |"
                            r"professional |hands-on )?experience|"
                            r"jaar (relevante )?ervaring|experience wall|"
                            r"only ~?4 months|four months|more experience than",
                            re.I)
        again = {x["id"] for x in jobs.get("rejected", [])
                 if exp_rx.search(f"{x.get('reason','')} {x.get('why_bad','')}")}
        again |= {i for i, v in (jobs.get("verdicts") or {}).items()
                  if v[0] == "n" and exp_rx.search(v[2] or "")}
        # Only in-field titles. The raw match is 1,297 jobs, but most are
        # warehouse, French-only or trade roles whose reason merely happened to
        # mention a number of years — re-reading those changes nothing and would
        # hold up the queue for days. 323 marketing / SEO / web / content ones
        # are the jobs the missing two years actually blocked.
        by_id = {x["id"]: x for x in jobs.get("listing", [])}
        again = {i for i in again & set(by_id)
                 if title_priority(by_id[i].get("title", "")) <= 2}
        if again:
            jobs["rejected"] = [x for x in jobs.get("rejected", [])
                                if x["id"] not in again]
            for _i in again:
                (jobs.get("verdicts") or {}).pop(_i, None)
            seen -= again
            print(f"  new CV: re-reading {len(again)} in-field job(s) turned down "
                  f"for years of experience the old CV did not show")
        jobs["new_cv_exp_requeue_v1"] = sorted(again)
    if not jobs.get("eures_reread_v3"):
        stale = {j["id"] for j in jobs["jobs"]
                 if EURES_DETAIL_PAGE in (j.get("url") or "")}
        if stale:
            jobs["jobs"] = [j for j in jobs["jobs"] if j["id"] not in stale]
            seen -= stale
            print(f"  eures: re-reading {len(stale)} match(es) to pick up the "
                  f"language level from the record")
        jobs["eures_reread_v3"] = True
    # AI-focused junior roles were dropped by the title screen or judged "not a
    # fit" because neither the screen, the goal field nor any search knew about
    # them ("Jr AI Strategist" at BOI was never even collected). Put the recent
    # ones back through the read, now that the criteria include them. Engineering
    # / data-science / senior titles stay out. Done by the bot itself, as above.
    if not jobs.get("ai_requeue_v1"):
        ai_rx = re.compile(r"\bai\b|a\.i\.|artificial\s*intell|generative|"
                           r"prompt\s*engineer", re.I)
        no_rx = re.compile(r"engineer|developer|data scien|machine learning|\bml\b|"
                           r"research|architect|devops|senior|\bsr\b|\blead\b|"
                           r"principal|head of|director|phd|scientist", re.I)
        _verd = jobs.get("verdicts") or {}
        cands = [x for x in jobs.get("listing", [])
                 if ai_rx.search(x.get("title", "")) and not no_rx.search(x.get("title", ""))
                 and (_verd.get(x["id"]) or ["?"])[0] in ("t", "n")]
        again = {x["id"] for x in sorted(cands, key=lambda x: str(x["id"]), reverse=True)[:150]}
        if again:
            jobs["rejected"] = [x for x in jobs.get("rejected", []) if x["id"] not in again]
            for _i in again:
                _verd.pop(_i, None)
            seen -= again
            print(f"  ai-roles: putting {len(again)} AI-titled job(s) back through the read")
        jobs["ai_requeue_v1"] = sorted(again)
    # LinkedIn jobs retired as "could not be read twice running" were mostly rate-
    # limit casualties (39 marketing titles in two weeks). Put the ones young
    # enough to still be open back through the read.
    if not jobs.get("li_unread_requeue_v1"):
        _verd = jobs.get("verdicts") or {}
        _newest = newest_linkedin_id(jobs)
        again = {x["id"] for x in jobs.get("listing", [])
                 if x.get("src") == "linkedin" and (_verd.get(x["id"]) or ["?"])[0] == VERDICT_UNREAD
                 and li_age_days(x["id"], _newest) <= LI_MAX_AGE_DAYS}
        for _i in again:
            _verd.pop(_i, None)
            (jobs.get("dropped") or {}).pop(_i, None)
        seen -= again
        if again:
            print(f"  linkedin: putting {len(again)} unread posting(s) back through the read")
        jobs["li_unread_requeue_v1"] = sorted(again)
    # Dec 2026: the target changed from marketing to ANY job without a specialty
    # that works in English. Recent jobs turned down for being "outside his
    # field" (warehouse, production, hospitality, customer service...) get read
    # again under the new rules. French / degree / senior / licence rejections
    # stay rejected: those walls did not move.
    if not jobs.get("general_requeue_v1"):
        _verd = jobs.get("verdicts") or {}
        off_rx = re.compile(r"outside|field|not a digital|not .{0,20}marketing|unrelated|"
                            r"manual|production|warehouse|operator|trade|physical|"
                            r"logistic|hospitality|retail|packag|assembl", re.I)
        hard_rx = re.compile(r"french|frans|fran[cç]ais|degree|bachelor|master|senior|"
                             r"5\+|five|lead|director|licen|certif|not a vacancy|"
                             r"student|convention", re.I)
        listed = {x["id"] for x in jobs.get("listing", [])}
        again = {i for i, v in _verd.items()
                 if v[0] == "n" and len(v) > 3 and str(v[3]) >= "2026-11-05"
                 and i in listed and off_rx.search(str(v[2]))
                 and not hard_rx.search(str(v[2]))}
        again |= {x["id"] for x in jobs.get("rejected", [])
                  if x["id"] in listed and str(x.get("found_at", "")) >= "2026-11-05"
                  and off_rx.search(f"{x.get('reason', '')} {x.get('why_bad', '')}")
                  and not hard_rx.search(f"{x.get('reason', '')} {x.get('why_bad', '')}")}
        if again:
            jobs["rejected"] = [x for x in jobs.get("rejected", []) if x["id"] not in again]
            for _i in again:
                _verd.pop(_i, None)
            seen -= again
            print(f"  new focus: re-reading {len(again)} recent job(s) turned down as "
                  f"'outside his field' (warehouse, hospitality, production...)")
        jobs["general_requeue_v1"] = sorted(again)
    screen = load_json(SCREEN_FILE, {"title_no": [], "shortlist": []})
    title_no = set(screen.get("title_no", []))     # dropped at the cheap title stage
    shortlist = set(screen.get("shortlist", []))   # passed title stage, await full eval
    # The CRM re-queue above cleared these from `seen`; they also have to go back
    # into the shortlist, because that is what the full-read queue is drawn from.
    for _flag in ("crm_requeue_v1", "ready_cap_recover_v1",
                  "new_cv_exp_requeue_v1", "ai_requeue_v1", "li_unread_requeue_v1",
                  "general_requeue_v1"):
        _again = jobs.get(_flag)
        if isinstance(_again, list) and _again:
            shortlist |= set(_again)
            title_no -= set(_again)
            jobs[_flag] = True             # done; do not re-add next run
    # The first EURES searches used specificSearchCode EVERYWHERE, which matched
    # almost anything: 254 vacancies collected, 12 of them in this field — the
    # rest electricians, butchers, a crane operator. Clear those out of the
    # listing rather than leaving them to age out slowly. (Must sit here, after
    # title_no/shortlist exist — placed above them it would crash the run.)
    if not jobs.get("eures_offfield_purge_v1"):
        junk = {j["id"] for j in jobs.get("listing", [])
                if j.get("src") == "eures" and not is_marketing(j.get("title", ""))}
        if junk:
            jobs["listing"] = [j for j in jobs["listing"] if j["id"] not in junk]
            title_no -= junk
            shortlist -= junk
            print(f"  eures: cleared {len(junk)} off-field vacancies collected by "
                  f"the too-broad keyword search")
        jobs["eures_offfield_purge_v1"] = True
    # When the title-screen rules change (e.g. now keeping "<function> Manager"
    # marketing roles), wipe the dropped set once so every past title is re-screened
    # under the new rules and newly-eligible roles resurface.
    if screen.get("title_screen_v") != TITLE_SCREEN_VERSION:
        print(f"Title-screen rules updated (v{TITLE_SCREEN_VERSION}) — re-screening "
              f"{len(title_no)} previously dropped titles.")
        title_no = set()

    ckpt_last = [0.0]

    def checkpoint(force=False):
        """Persist current progress and push it, so a long run that dies partway
        (or is stopped) keeps everything screened so far. Best-effort: never let a
        git hiccup crash the scan. force=True pushes even inside the throttle."""
        # Refresh the timestamp on every checkpoint so the app shows the scan is
        # live and working, not frozen at the last full-run's time.
        jobs["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        save_jobs_split(jobs)
        save_json(SEEN_FILE, sorted(seen))
        save_json(SCREEN_FILE, {"title_no": sorted(title_no), "shortlist": sorted(shortlist), "title_screen_v": TITLE_SCREEN_VERSION})
        # Files are saved every time, but a git commit only every few minutes:
        # a run made ~100 commits of a 4 MB file, which is most of why .git is
        # over half a GB. A crash now loses at most CHECKPOINT_MIN_SECONDS of work.
        if not force and time.time() - ckpt_last[0] < CHECKPOINT_MIN_SECONDS:
            return
        ckpt_last[0] = time.time()
        try:
            subprocess.run(["git", "add", JOBS_FILE, SEEN_FILE, SCREEN_FILE, PREPARED_DIR],
                           check=False, capture_output=True)
            r = subprocess.run(
                ["git", "-c", "user.name=job-bot",
                 "-c", "user.email=bot@users.noreply.github.com",
                 "commit", "-q", "-m", "Update jobs (checkpoint)"],
                check=False, capture_output=True)
            if r.returncode == 0:
                # HEAD:main works even if checkout left us on a detached HEAD.
                # Resilient push: if another run/deploy advanced main, a plain
                # push is rejected non-fast-forward. Sync (keep our authoritative
                # outputs) and retry a couple of times instead of giving up.
                pushed = False
                for _ in range(3):
                    p = subprocess.run(["git", "push", "origin", "HEAD:main"],
                                       check=False, capture_output=True, text=True)
                    if p.returncode == 0:
                        pushed = True
                        break
                    subprocess.run(["git", "fetch", "origin", "main"],
                                   check=False, capture_output=True)
                    # -X ours (not -s ours): resolve conflicts in OUR favour but
                    # keep unrelated changes from main (e.g. a mid-run app deploy).
                    m = subprocess.run(["git", "-c", "user.name=job-bot",
                                        "-c", "user.email=bot@users.noreply.github.com",
                                        "merge", "-X", "ours", "--no-edit", "origin/main"],
                                       check=False, capture_output=True)
                    if m.returncode != 0:
                        subprocess.run(["git", "merge", "--abort"],
                                       check=False, capture_output=True)
                print("  [checkpoint pushed]" if pushed
                      else "  [checkpoint push skipped — will retry next checkpoint]")
        except Exception as e:
            print(f"  (checkpoint push skipped: {e})")

    def screen_pass(browser, limit):
        """Title pre-screen the unscreened listing, then fully read up to `limit`
        shortlisted jobs, English/general titles nearest home first. Returns
        the number of new matches."""
        nonlocal title_no, shortlist
        by_id = {j["id"]: j for j in jobs.get("listing", [])}
        # Cheap title pre-screen: shortlist plausible titles, drop clear
        # non-fits — WITHOUT rendering — so the expensive render+full-eval is
        # spent only on jobs worth it. This is what makes wide coverage cheap.
        cand = [j for j in by_id.values()
                if j["id"] not in seen and j["id"] not in title_no
                and j["id"] not in shortlist]
        # Screen target titles first, nearest to Zwijndrecht first, then newest.
        cand.sort(key=lambda j: (title_priority(j["title"]), job_km(j), -int(j["id"])))
        cand = cand[:TITLE_SCREEN_CAP]
        if cand:
            print(f"Title pre-screening {len(cand)} titles...")
            undecided = set()
            kept = title_prescreen([c["title"] for c in cand], undecided)
            for i, c in enumerate(cand):
                if i in undecided:
                    continue          # not judged: leave it for the next run
                (shortlist if i in kept else title_no).add(c["id"])
                if i not in kept:
                    record_verdict(jobs, c["id"], VERDICT_TITLE, 0,
                                   "the title alone rules it out for this profile "
                                   "(senior/leadership, or a different trade)")
            print(f"  shortlisted {len(kept)}, dropped "
                  f"{len(cand) - len(kept) - len(undecided)} at title stage"
                  + (f", {len(undecided)} left unscreened" if undecided else ""))
        if limit <= 0:
            return 0

        # Full render + AI evaluation, drawn from the shortlist only.
        ready_ids = [i for i in shortlist if i in by_id and i not in seen]
        # A posting too old to still be open is not worth a read, and must
        # never reach Ready — the feed is for jobs you can apply to today.
        newest_li = newest_linkedin_id(jobs)
        stale = {i for i in ready_ids if li_age_days(i, newest_li) > LI_MAX_AGE_DAYS}
        if stale:
            ready_ids = [i for i in ready_ids if i not in stale]
            title_no |= stale          # don't re-queue them next run
            shortlist -= stale
            print(f"  skipped {len(stale)} LinkedIn posting(s) older than "
                  f"{LI_MAX_AGE_DAYS} days (almost certainly closed)")
        # Abroad and not advertised as remote: don't spend a read on it. The
        # listing already carries the location, so this costs nothing.
        away = {i for i in ready_ids
                if is_far_away(by_id[i].get("title"), by_id[i].get("company"),
                               by_id[i].get("location"))
                and not REMOTE_RX.search(by_id[i].get("location") or "")}
        if away:
            ready_ids = [i for i in ready_ids if i not in away]
            title_no |= away
            shortlist -= away
            print(f"  skipped {len(away)} posting(s) outside Belgium "
                  f"with no remote option")
        ready_ids.sort(key=lambda i: (title_priority(by_id[i]["title"]), job_km(by_id[i]),
                                      -int(i)))
        new_links = [(by_id[i]["url"], i) for i in ready_ids][:limit]
        print(f"{len(by_id)} in listing, {len(shortlist)} shortlisted, "
              f"{len(title_no)} title-dropped, {len(new_links)} queued for full screening")
        n = _process_jobs(browser, new_links, seen, jobs, cv_text, checkpoint=checkpoint)
        shortlist -= seen   # drop the ones we just fully evaluated
        return n or 0

    matched = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        try:
            # FIRST: write letters for any matched job still missing one, so the
            # app's letter button and Gmail drafts are ready minutes into the run
            # instead of hours (user shouldn't wait on the long screening pass).
            # Only a few, though: with DeepSeek out of credit the whole run rides
            # on Gemini's small free quota, and letters used to drain it before a
            # single new job was screened. The rest of the backfill runs at the
            # end, on whatever quota screening leaves.
            backfill_letters(browser, jobs, cv_text, budget=6, checkpoint=checkpoint)

            # EARLY screening pass over the listing we already have (~28k
            # collected jobs), English/general titles nearest home first, so new
            # jobs reach the app within the first hour instead of after the
            # multi-hour closed-sweep and collection phases.
            early_reads = EARLY_SCREEN_READS
            matched += screen_pass(browser, early_reads)
            checkpoint(force=True)

            # Then re-check every job in Ready and move the ones that have closed
            # since we saved them into Closed, so Ready only ever offers jobs you
            # can apply to.
            sweep_closed(browser, jobs, checkpoint=checkpoint)

            # …and any post that was never a vacancy: matches saved before the
            # self-promotion rule existed, re-read and dropped only if confirmed.
            sweep_self_promo(browser, jobs)
            checkpoint()

            # Then: screen NEW marketing jobs (below); re-vet the already-saved
            # pool LAST with a small budget so screening is never starved.

            # Always search the target field (marketing/SEO/web) first, then walk
            # a rotating slice of the rest so every term is covered over time.
            cursor = jobs.get("search_cursor", 0)
            n = len(ROTATING_SEARCH_URLS)
            rot = [ROTATING_SEARCH_URLS[(cursor + k) % n]
                   for k in range(min(SEARCHES_PER_RUN, n))]
            jobs["search_cursor"] = (cursor + len(rot)) % n
            todays = PRIORITY_SEARCH_URLS + rot
            print(f"Collecting from {len(todays)} search(es) this run "
                  f"({len(PRIORITY_SEARCH_URLS)} priority + {len(rot)} rotating)...")
            all_links = set()
            for url in todays:
                # Light collection: the listing is already comprehensive, so we
                # only need the newest results each run. Keep it fast so the run's
                # time goes to SCREENING the shortlist, not re-collecting.
                priority = url in PRIORITY_SEARCH_URLS
                # Page marketing searches deeper (they're the target field — we
                # want the FULL result set), fillers stay light.
                # 79 priority searches since Dec 2026, several with huge result
                # sets ("operator", "junior"): 75 s each could eat 100 minutes of
                # the 6-hour run before anything is screened. The listing builds
                # up across daily runs, so the newest pages are what matter.
                links = collect_links(browser, url,
                                      budget_s=45 if priority else 25,
                                      max_pages=25 if priority else 12)
                print(f"  {len(links)} links from {url}")
                all_links |= links

            # Secondary source: LinkedIn public guest search (marketing/SEO/
            # content keywords, Belgium). Best-effort — a block is swallowed and
            # the VDAB results stand on their own. The on-target keywords run
            # every time; the broader ones rotate a slice per run so one run
            # never fires enough requests to earn a rate-limit block.
            li_cur = jobs.get("li_cursor", 0)
            li_n = len(LI_ROTATING_KEYWORDS)
            li_rot = [LI_ROTATING_KEYWORDS[(li_cur + k) % li_n]
                      for k in range(min(LI_ROTATE_PER_RUN, li_n))]
            jobs["li_cursor"] = (li_cur + len(li_rot)) % li_n
            li_meta = collect_linkedin(
                LI_PRIORITY_KEYWORDS + li_rot, state=jobs,
                known={x["id"] for x in jobs.get("listing", []) if x.get("src") == "linkedin"})
            for _m in li_meta.values():
                all_links.add((_m["url"], _m["id"]))

            # Third source: the English-language Belgian job boards. A posting
            # that also exists on LinkedIn is dropped here — same job, and the
            # LinkedIn copy is the one already wired into the app. What survives
            # is the set you can ONLY apply to on that board.
            drop_stale_matches(jobs)
            drop_unreachable_matches(jobs)
            drop_self_promo_matches(jobs)
            bad_board = prune_board_listings(jobs)
            if bad_board:
                for _s in (shortlist, title_no):
                    _s -= bad_board
            board_meta = collect_boards(browser)
            if board_meta:
                known = {dedupe_key(j.get("title"), j.get("company"))
                         for j in jobs.get("listing", [])}
                known |= {dedupe_key(m["title"], m.get("company"))
                          for m in li_meta.values()}
                known.discard(None)
                dropped = 0
                for _m in list(board_meta.values()):
                    k = dedupe_key(_m["title"], _m.get("company"))
                    if k and k in known:
                        board_meta.pop(_m["id"], None)
                        dropped += 1
                        continue
                    if k:
                        known.add(k)
                    all_links.add((_m["url"], _m["id"]))
                print(f"  boards: {len(board_meta)} new, {dropped} already covered "
                      f"by LinkedIn/VDAB")

            # Fourth source: EURES. Deduped against everything already collected,
            # so what survives is what the other sources missed — the measure of
            # whether the API is worth leaning on more heavily than the scrape.
            eures_meta = collect_eures()
            if eures_meta:
                known = {dedupe_key(j.get("title"), j.get("company"))
                         for j in jobs.get("listing", [])}
                known |= {dedupe_key(m["title"], m.get("company"))
                          for m in list(li_meta.values()) + list(board_meta.values())}
                known.discard(None)
                dropped = 0
                for _m in list(eures_meta.values()):
                    k = dedupe_key(_m["title"], _m.get("company"))
                    if k and k in known:
                        eures_meta.pop(_m["id"], None)
                        dropped += 1
                        continue
                    if k:
                        known.add(k)
                    all_links.add((_m["url"], _m["id"]))
                print(f"  eures: {len(eures_meta)} new, {dropped} already covered "
                      f"by VDAB/LinkedIn/boards")

            # Fifth source: Talent.com, EuroBrussels and the remote-job APIs (the
            # others that were probed are blocked). Same dedupe as the boards.
            extra_meta = collect_more_sources(browser)
            if extra_meta:
                known = {dedupe_key(j.get("title"), j.get("company"))
                         for j in jobs.get("listing", [])}
                known |= {dedupe_key(m["title"], m.get("company"))
                          for m in list(li_meta.values()) + list(board_meta.values())
                          + list(eures_meta.values())}
                known.discard(None)
                dropped = 0
                for _m in list(extra_meta.values()):
                    k = dedupe_key(_m["title"], _m.get("company"))
                    if k and k in known:
                        extra_meta.pop(_m["id"], None)
                        dropped += 1
                        continue
                    if k:
                        known.add(k)
                    all_links.add((_m["url"], _m["id"]))
                print(f"  more sources: {len(extra_meta)} new, {dropped} already covered")
            else:
                extra_meta = {}

            # Accumulate the master listing across runs (union by id), dropping
            # roles the candidate never wants. This is what keeps coverage growing
            # instead of being pinned to a single search's results.
            listing = {j["id"]: j for j in jobs.get("listing", [])}
            for (u, i) in all_links:
                m = li_meta.get(i) or board_meta.get(i) or eures_meta.get(i) or extra_meta.get(i)
                if m:  # LinkedIn / job-board item — it carries a real title
                    if is_excluded(m["title"]) or is_ineligible(m["title"]):
                        continue
                    listing[i] = {"id": i, "url": u, "title": m["title"],
                                  "company": m.get("company", ""),
                                  "location": m.get("location", ""),
                                  "src": m.get("src", "linkedin")}
                    continue
                t = _slug_title(u)
                if is_excluded(t) or is_ineligible(t):
                    continue
                listing[i] = {"id": i, "url": u, "title": t}
            # Keep EVERY marketing/SEO/web listing we've ever collected (the
            # candidate's target field — never evict it) PLUS the newest ~8000 of
            # everything else, so the browse list covers all digital-marketing
            # jobs on VDAB, not just a recent window that fillers push them out of.
            jobs["listing"] = trim_listing(list(listing.values()))
            checkpoint()   # save the freshly-collected listing before screening
            print(f"{len(all_links)} collected, {len(jobs['listing'])} in listing")

            matched += screen_pass(browser, max(0, MAX_NEW_PER_RUN - early_reads))

            # Now the rest of the letter backfill, on the quota screening left
            # over. Finding a job the candidate can apply to comes before having
            # its letter pre-written.
            backfill_letters(browser, jobs, cv_text, budget=120, checkpoint=checkpoint)
            backfill_tailored_cvs(browser, jobs, max_minutes=60)
            _gone = prune_tailored_cvs(jobs)
            if _gone:
                print(f"  removed {_gone} tailored CV(s) of jobs that left Ready")
            _gone = prune_orphan_letters(jobs)
            if _gone:
                print(f"  removed {_gone} letter(s) of jobs that are no longer in Ready or Closed")

            # LAST, with whatever time/quota remains: re-check a small slice of the
            # saved pool under the current criteria (e.g. move Dutch-required
            # marketing jobs into the stretch section). Small budget so it never
            # starves the new-job screening above.
            revet_saved(browser, jobs, cv_text, budget=100, checkpoint=checkpoint)
        finally:
            browser.close()

    jobs["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    # Drop cleaning/truck matches entirely (never wanted); move clearly-ineligible
    # trade/licensed matches into the "not a fit" pool with a reason.
    kept = []
    for j in jobs["jobs"]:
        title = j.get("title", "")
        if is_excluded(title):
            continue
        if is_ineligible(title):
            j["why_bad"] = j.get("why_bad") or INELIGIBLE_REASON
            j["reason"] = j["why_bad"].split("\n")[0]
            j["match_score"] = min(j.get("match_score", 0), 20)
            jobs["rejected"].insert(0, j)
            continue
        kept.append(j)
    # Highest score first, full stop. Sorting on the stretch flag ahead of score
    # meant the 600-job cap kept 30% clean fits and threw away 70% matches: a
    # Digital Marketing Intern at Furt'her, a Marketing & Operations intern at
    # LABELLOV, a Junior Lead Generation Marketeer at De Cronos — 229 matches
    # deleted with no record in either pool. The app does its own ordering
    # (SEO/English first, then newest), so this sort only decides what survives.
    kept.sort(key=lambda j: -int(j.get("match_score", 0) or 0))
    over = kept[READY_CAP:]
    if over:
        print(f"  Ready cap: {len(over)} match(es) over {READY_CAP} kept out "
              f"(lowest kept {kept[READY_CAP - 1].get('match_score')}%)")
    jobs["jobs"] = kept[:READY_CAP]
    jobs["rejected"] = jobs.get("rejected", [])[:REJECTED_CAP]
    save_jobs_split(jobs)
    save_json(SEEN_FILE, sorted(seen))
    save_json(SCREEN_FILE, {"title_no": sorted(title_no), "shortlist": sorted(shortlist), "title_screen_v": TITLE_SCREEN_VERSION})
    print(f"\nDone. {matched} new match(es) this run. "
          f"{len(jobs['jobs'])} in Ready, {len(jobs['rejected'])} not-a-fit. "
          f"Screen state: {len(shortlist)} shortlisted, {len(title_no)} title-dropped.")
    print(ds_cost_summary())


def _apply_verdict(jobs, job_id, url, verdict, apply_email, found_at=None,
                   lang=None):
    """Place a job into the matched pool or the 'rejected' (not-a-fit) pool
    based on the verdict, de-duplicating by id across both pools so a job never
    appears twice or lingers in the wrong list after being re-evaluated.
    Returns True if it landed in the matched pool.

    `lang` is the posting's own language ('nl'/'en'). It has to be recorded
    here, from the real posting text: `details` is an English AI summary, so the
    app cannot work the language out from jobs.json on its own."""
    entry = {
        "id": job_id,
        "url": url,
        "title": verdict.get("title", "Unknown"),
        "company": verdict.get("company", "Unknown"),
        "location": verdict.get("location", "Unknown"),
        "match_score": verdict.get("match_score", 0),
        "reason": verdict.get("reason", ""),
        "apply_email": apply_email or "",
        "found_at": found_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "status": "new",
        "details": verdict.get("details", ""),
        "why_good": verdict.get("why_good", ""),
        "why_bad": verdict.get("why_bad", ""),
        "dutch_stretch": bool(verdict.get("dutch_stretch")),
        "exp_stretch": bool(verdict.get("exp_stretch")),
        "internship": bool(verdict.get("internship")),
        "lang": lang or "nl",
        "cv_fit_v": CRITERIA_VERSION,
    }
    jobs["jobs"] = [j for j in jobs["jobs"] if j.get("id") != job_id]
    jobs["rejected"] = [j for j in jobs.get("rejected", []) if j.get("id") != job_id]
    if jobs.get("closed"):          # re-judged, so it is no longer "closed" as filed
        jobs["closed"] = [c for c in jobs["closed"] if c.get("id") != job_id]
    # The AI judges skill fit and nothing else, so it happily passes a job in
    # Florida. These two rules are not negotiable and belong HERE, at the single
    # door into the matched pool — as end-of-run cleanups they kept losing:
    # an overlapping run re-committing an older jobs.json put the job back.
    blocked = None
    if looks_like_self_promo(entry):
        blocked = ("No employer named, no way to apply, and every concrete detail "
                   "left blank — an advert for a freelancer's own services.")
    elif not job_is_reachable(entry):
        blocked = (f"Not in Belgium ({entry.get('location') or 'location unclear'}) "
                   f"and not an English-language remote role.")
    else:
        age = li_age_days(job_id, newest_linkedin_id(jobs))
        if age > LI_MAX_AGE_DAYS:
            blocked = (f"Posted about {int(age)} days ago — LinkedIn postings this "
                       f"old are no longer accepting applications.")
    if verdict.get("pass") and not blocked:
        jobs["jobs"].insert(0, entry)
        record_verdict(jobs, job_id, VERDICT_MATCH, entry.get("match_score"),
                       entry.get("reason") or "match")
        return True
    if blocked:
        entry["why_bad"] = blocked
        entry["reason"] = blocked
        print(f"  not offered: {blocked}")
    jobs["rejected"].insert(0, entry)
    record_verdict(jobs, job_id, VERDICT_NOFIT, entry.get("match_score"),
                   entry.get("reason") or entry.get("why_bad") or "not a fit")
    return False


_CLOSED_KEEP = ("id", "url", "src", "title", "company", "location", "found_at", "match_score",
                "reason", "lang", "internship", "apply_email", "dutch_stretch", "exp_stretch", "lang_req")


def _closed_record(entry, why):
    """What the Closed tab needs to show a job, without the long summaries."""
    rec = {k: entry[k] for k in _CLOSED_KEEP if k in entry}
    rec["closed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    rec["closed_why"] = why
    return rec


def _move_to_closed(jobs, job_id, why):
    """Take a posting that stopped accepting applications out of Ready and file
    it under Closed, with the reason and the date.

    It used to be deleted. That meant the app could not show what had closed, and
    a job you had already marked Applied simply vanished from your Applied list,
    because the app builds that list from the same pool. The app now reads
    jobs["closed"] too. Returns True if the job was in Ready."""
    entry = next((j for j in jobs.get("jobs", []) if j.get("id") == job_id), None)
    jobs["jobs"] = [j for j in jobs.get("jobs", []) if j.get("id") != job_id]
    jobs["rejected"] = [j for j in jobs.get("rejected", []) if j.get("id") != job_id]
    if entry is not None:
        closed = [c for c in jobs.get("closed", []) if c.get("id") != job_id]
        closed.insert(0, _closed_record(entry, why))
        jobs["closed"] = closed[:CLOSED_CAP]
    # The verdict index is how the search box can say "closed" for a job that has
    # long since left every list, so it is written for rejected jobs too.
    record_verdict(jobs, job_id, VERDICT_CLOSED, 0, why)
    return entry is not None


def _drop_closed(jobs, job_id, why="Closed — the posting no longer accepts applications."):
    """A posting has closed: if it was in Ready it moves to Closed, otherwise it
    is just dropped. Kept under its old name because the re-vet and letter paths
    call it when they happen to find a closed LinkedIn posting."""
    return _move_to_closed(jobs, job_id, why)


def _drop_job(jobs, job_id):
    """Remove a job from BOTH the matched and rejected pools (e.g. a posting that
    has closed). It stays in `seen`, so it is not re-collected on later runs."""
    n0 = len(jobs["jobs"]) + len(jobs.get("rejected", []))
    jobs["jobs"] = [j for j in jobs["jobs"] if j.get("id") != job_id]
    jobs["rejected"] = [j for j in jobs.get("rejected", []) if j.get("id") != job_id]
    return n0 != len(jobs["jobs"]) + len(jobs.get("rejected", []))


def revet_saved(browser, jobs, cv_text, budget=40, checkpoint=None):
    """Re-check saved jobs (both matched AND rejected) against the current
    criteria version. Ones that no longer fit move to 'rejected'; ones that now
    fit (e.g. after loosening the rules) move back to matched. Only touches jobs
    stamped with an older CRITERIA_VERSION, so it's a one-time migration per bump."""
    stale = [j for j in (jobs["jobs"] + jobs.get("rejected", []))
             if j.get("cv_fit_v") != CRITERIA_VERSION
             # 454 of the last 541 jobs waiting for a re-read were warehouse,
             # customer-service and driver postings. Re-judging them against a
             # better CV cannot put one in the feed and each read is paid for.
             and title_priority(j.get("title", "")) <= REVET_MAX_PRIORITY]
    # Marketing / SEO / web titles first. The queue used to be in whatever order
    # the pools happened to be in, so after the CV changed, 1,510 jobs sat
    # waiting to be re-judged and the warehouse ones were just as likely to be
    # re-read first as the ones Baver actually opens.
    stale.sort(key=lambda j: title_priority(j.get("title", "")))
    stale = stale[:budget]
    if not stale:
        return 0
    print(f"\nRe-vetting {len(stale)} saved match(es) against criteria v{CRITERIA_VERSION}...")
    moved = 0
    for j in stale:
        job_id, url = j.get("id"), j.get("url")
        print(f"\nRe-vetting {job_id}: {j.get('title')}")
        job_text, apply_email = fetch_job_detail(browser, url, job_id,
                                                 check_closed=True)
        if job_text == LI_CLOSED:
            _drop_closed(jobs, job_id)
            print("  CLOSED — removed (no longer accepting applications)")
            moved += 1
            if checkpoint and moved % CHECKPOINT_EVERY == 0:
                checkpoint()
            continue
        if not job_text:
            print("  (could not read — leaving as-is for now)")
            continue
        try:
            verdict = evaluate_job(job_text, cv_text)
        except QuotaExhausted:
            print("  AI quota/budget reached — stopping re-vet for this run.")
            break
        if not verdict:
            print("  (AI call failed — leaving as-is)")
            continue
        kept = _apply_verdict(jobs, job_id, url, verdict,
                              apply_email or j.get("apply_email"),
                              found_at=j.get("found_at"),
                              lang=job_lang(j.get("title"), job_text))
        print(f"  {'FITS' if kept else 'NOT A FIT'} "
              f"({verdict.get('match_score')}%): {verdict.get('reason')}")
        if kept and not has_letter(job_id):
            if write_letter(job_id, url, job_text,
                            apply_email or j.get("apply_email"), cv_text,
                            {"title": verdict.get("title", ""),
                             "company": verdict.get("company", "")}, browser=browser):
                print("  ✍️ letter written")
        elif kept and apply_email:
            # Letter already exists — just backfill a recipient we newly found.
            _sync_letter_email(job_id, apply_email)
        moved += 1
        if checkpoint and moved % CHECKPOINT_EVERY == 0:
            checkpoint()
        time.sleep(1)
    print(f"Re-vet done: {moved} re-checked.")
    return moved


def _source_of(job):
    u = (job.get("url") or "")
    if "linkedin.com" in u:
        return "LinkedIn"
    if "vdab.be" in u:
        return "VDAB"
    if EURES_DETAIL_PAGE in u or "europa.eu" in u:
        return "EURES"
    if "stepstone" in u:
        return "StepStone"
    if "talent.com" in u:
        return "Talent"
    return "other"


_LI_GUEST = {"fails": 0}


def _li_guest_fetch(jid):
    """LinkedIn's guest job fragment, with a pause-and-retry on a 429 (rate limit).
    After a run of failures it stops waiting: one request per job, so a blocked
    sweep does not stall."""
    for wait in (0, 30, 90):
        if wait:
            time.sleep(wait)
        try:
            r = requests.get(LI_GUEST_JOB + str(jid), headers=LI_HEADERS, timeout=25)
        except Exception:
            return None, ""
        if r.status_code != 429:
            _LI_GUEST["fails"] = 0
            return r.status_code, r.text
        _LI_GUEST["fails"] += 1
        if _LI_GUEST["fails"] >= 6:
            break
    return 429, ""


def _li_no_apply(text):
    """A closed LinkedIn posting loses its Apply button in the public fragment: it has
    no "apply-button" and a single top-card call-to-action instead of five. Seen on every
    posting carrying a "no longer accepting" marker and on a posting that a signed-in
    visitor sees as "Not currently accepting applications"; every open one has the button."""
    low = (text or "").lower()
    return len(low) > 5000 and "apply-button" not in low and low.count("top-card-layout__cta") <= 1


def _linkedin_open(browser, job):
    """Closed = a closed marker in the guest fragment, or the missing Apply button.
    Open = the fragment has the Apply button. A 429 / login wall = could not tell."""
    st, text = _li_guest_fetch(job.get("id"))
    if st == 200 and len(text) > 5000:
        low = text.lower()
        if any(m in low for m in LI_CLOSED_MARKERS):
            return False, "Closed — LinkedIn says it is no longer accepting applications."
        if _li_no_apply(text):
            return False, "Closed — LinkedIn no longer shows an Apply button for this posting."
        if "apply-button" in low:
            return True, None
    return None, None


VDAB_VACANCY_API = "https://www.vdab.be/rest/vindeenjob/v4/vacatures/"


_VDAB_PAGE = {}


def _vdab_session_page(browser):
    """One page reused for the whole sweep, with images/fonts/CSS blocked so each
    posting costs a couple of seconds, not a full render. (Calling the API with
    fetch() or plain HTTP gets 403 / non-JSON; the page's own request succeeds.)"""
    pg = _VDAB_PAGE.get("page")
    if pg is not None and not pg.is_closed():
        return pg
    pg = browser.new_page(user_agent=HEADERS["User-Agent"], locale="nl-BE",
                          extra_http_headers={"Accept-Language": HEADERS["Accept-Language"]})
    pg.route("**/*", lambda route: route.abort()
             if route.request.resource_type in ("image", "font", "media", "stylesheet")
             else route.continue_())
    _VDAB_PAGE["page"] = pg
    return pg


def _vdab_api_response(browser, url):
    """Open the posting and return (http status, parsed JSON or None) of the
    vacancy API call the page makes."""
    pg = _vdab_session_page(browser)
    with pg.expect_response(lambda r: "/rest/vindeenjob/v4/vacatures/" in r.url
                            and "lookalikes" not in r.url, timeout=20000) as info:
        pg.goto(url, wait_until="commit", timeout=30000)
    resp = info.value
    try:
        data = resp.json()
    except Exception:
        data = None
    return resp.status, data


def _vdab_open(browser, job):
    """VDAB's own vacancy API, the one its page calls. A posting that is gone
    answers 404, and one taken offline says status PASSIEF / gepubliceerd false
    (both seen on real postings). Anything else — an error, a block, a shape we
    do not recognise — is "could not tell", never "closed"."""
    url = job.get("url") or ""
    if not re.search(r"/vacatures/\d+", url):
        return None, None
    try:
        http, d = _vdab_api_response(browser, url)
    except Exception:
        _VDAB_PAGE.pop("page", None)          # rebuild the session next time
        return None, None
    if http == 404:
        return False, "Closed — VDAB no longer has this vacancy."
    if http != 200 or not isinstance(d, dict) or "status" not in d:
        return None, None
    if str(d.get("status")).upper() == "PASSIEF" or d.get("gepubliceerd") is False:
        return False, "Closed — VDAB has taken this vacancy offline."
    return True, None


def _eures_open(browser, job):
    """EURES answers 404 RESOURCE_UNAVAILABLE for a posting that was withdrawn
    (identical to a made-up id). Only that exact answer counts as closed."""
    raw_id = unquote((job.get("url") or "").rsplit("/", 1)[-1].split("?")[0])
    if not raw_id:
        return None, None
    try:
        r = requests.get(EURES_DETAIL_API + quote(raw_id, safe=""),
                         params={"requestLang": "en"}, timeout=25,
                         headers={"Accept": "application/json", "User-Agent": HEADERS["User-Agent"]})
    except requests.RequestException:
        return None, None
    if r.status_code == 404 and "notAvailable" in r.text:
        return False, "Closed — EURES has withdrawn this vacancy."
    if r.status_code == 200:
        try:
            levels = eures_lang_levels(r.json())
        except ValueError:
            levels = None
        if levels is not None:
            job["lang_req"] = levels          # {"nl": "b2", ...}; the app reads it
        return True, None
    return None, None


def _stepstone_open(browser, job):
    """An expired StepStone listing answers HTTP 410 and says "This listing went
    offline ... is expired". An open one is 200 with its apply button."""
    page = browser.new_page(user_agent=HEADERS["User-Agent"], locale="nl-BE")
    try:
        resp = page.goto(job.get("url"), wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)
        text = page.inner_text("body")
        code = resp.status if resp else None
    except Exception:
        return None, None
    finally:
        page.close()
    if code == 410 or re.search(r"listing (went|is) offline|listing .{0,40}expired", text, re.I):
        return False, "Closed — StepStone says this listing is expired."
    if code == 200 and len(text) > 1500:
        return True, None
    return None, None


# be.talent.com shows a red banner at the top of a closed posting: "Sollicitaties worden
# niet langer geaccepteerd". The page is built by JavaScript, so it is read in the browser.
_TALENT_CLOSED_RX = re.compile(
    r"sollicitaties\s+worden\s+niet\s+langer\s+geaccepteerd|niet\s+langer\s+geaccepteerd"
    r"|no\s+longer\s+accepting\s+applications|applications\s+are\s+no\s+longer\s+accepted"
    r"|n['’]accepte\s+plus\s+de\s+candidatures|candidatures\s+ne\s+sont\s+plus\s+accept"
    r"|vacature\s+is\s+niet\s+(?:meer|langer)\s+beschikbaar|job\s+is\s+no\s+longer\s+available", re.I)


# Talent.com keeps showing a listing long after the employer's own page is closed, and its
# "applications no longer accepted" banner is decided in the visitor's browser (by country),
# so a server never sees it. What a server does see is the posting's age ("21 dagen geleden",
# "30+ dagen geleden"), and a posting that old is treated as closed.
TALENT_MAX_AGE_DAYS = int(os.environ.get("TALENT_MAX_AGE_DAYS", "7"))   # a closed one was 11 days old
_TALENT_AGE_RX = re.compile(r"(\d+)\+?\s*(dag(?:en)?|days?|maand(?:en)?|months?)\s+(?:geleden|ago)", re.I)


def _talent_age_days(text):
    """Age in days of a Talent.com posting from the text on its page, or None."""
    m = _TALENT_AGE_RX.search((text or "")[:4000])
    if not m:
        return None
    n = int(m.group(1))
    return n * 30 if m.group(2).lower().startswith(("maand", "month")) else n


_TALENT_GONE_RX = re.compile(
    r"deze\s+pagina\s+is\s+verplaatst\s+of\s+bestaat\s+niet\s+meer|this\s+page\s+(?:has\s+moved|no\s+longer\s+exists)"
    r"|cette\s+page\s+(?:a\s+été\s+déplacée|n['’]existe\s+plus)", re.I)


def _talent_open(browser, job):
    """Talent.com: render the posting like a visitor and look for the closed banner.
    Banner in the first screen of text = closed; a full description without it = open;
    anything else (page did not render, blocked) = could not tell."""
    url = job.get("url") or ""
    if not url.startswith("http"):
        return None, None
    page = browser.new_page(user_agent=HEADERS["User-Agent"], locale="nl-BE",
                            extra_http_headers={"Accept-Language": HEADERS["Accept-Language"]})
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_function("document.body && document.body.innerText.length > 800", timeout=12000)
        except Exception:
            pass
        page.wait_for_timeout(800)
        text = page.inner_text("body")
    except Exception:
        return None, None
    finally:
        page.close()
    if _TALENT_CLOSED_RX.search(text[:3500]):
        return False, "Closed — Talent.com says applications are no longer accepted."
    # The posting page is gone altogether: the site's own 404 page and no description.
    if _TALENT_GONE_RX.search(text[:3000]) and "Functieomschrijving" not in text:
        return False, "Closed — Talent.com no longer has this posting."
    if re.search(r"^(?:Functieomschrijving|Job description|Description du poste)\s*$", text, re.I | re.M) \
            and len(text) > 1200:
        age = _talent_age_days(text)
        if age is not None and age >= TALENT_MAX_AGE_DAYS:
            return False, f"Closed — this Talent.com posting is {age}+ days old; they close within about two weeks."
        return True, None
    return None, None


_CLOSED_PHRASES = re.compile(
    r"niet\s+langer\s+geaccepteerd|no longer (?:available|accepting|open)"
    r"|(?:job|position|vacancy|listing|posting)[^.<>]{0,30}(?:has been filled|is filled|has expired|is expired|is closed|has closed|was removed)"
    r"|vacature[^.<>]{0,40}(?:niet meer|verlopen|gesloten|vervuld|offline)"
    r"|(?:offre|poste)[^.<>]{0,40}(?:n'est plus|expir|pourvu)", re.I)


def _board_open(browser, job):
    """Every other source (Talent.com, EuroBrussels, Jobicy, Remotive, RemoteOK,
    jobinbelgium...): fetch the posting's own page. Only a 404/410 or an expiry
    notice at the top of the page counts as closed; a normal page is open; blocks,
    timeouts and thin pages are "could not tell"."""
    url = job.get("url") or ""
    if not url.startswith("http"):
        return None, None
    try:
        r = requests.get(url, timeout=25, allow_redirects=True,
                         headers={"User-Agent": HEADERS["User-Agent"],
                                  "Accept-Language": HEADERS.get("Accept-Language", "en")})
    except requests.RequestException:
        return None, None
    if r.status_code in (404, 410):
        return False, "Closed — the job board no longer has this posting."
    if r.status_code != 200:
        return None, None
    text = BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)
    if _CLOSED_PHRASES.search(text[:4000]):
        return False, "Closed — the page says this posting is no longer available."
    return (True, None) if len(text) > 1500 else (None, None)


# source -> checker(browser, job) -> (state, why)
#   state True  : positively still open
#   state False : positively closed; `why` says how we know
#   state None  : could not tell (blocked, timed out, page did not render, ...)
# A checker may only return False on definite evidence, because False moves a
# live vacancy out of the feed. "Could not tell" keeps the job where it is.
_OPEN_CHECKERS = {"LinkedIn": _linkedin_open, "VDAB": _vdab_open,
                  "EURES": _eures_open, "StepStone": _stepstone_open,
                  "Talent": _talent_open, "other": _board_open}


def check_still_open(browser, job):
    fn = _OPEN_CHECKERS.get(_source_of(job))
    if fn is None:
        return None, None
    try:
        return fn(browser, job)
    except Exception as e:
        print(f"  closed-check error for {job.get('id')}: {type(e).__name__}: {str(e)[:80]}")
        return None, None


def sweep_closed(browser, jobs, max_minutes=None, checkpoint=None):
    """Re-check EVERY job in Ready for "no longer accepting applications" and move
    the ones that closed into the Closed pool.

    Until now this looked at LinkedIn jobs only, 40 a run — 158 of the 851 Ready
    jobs. The other 693 (VDAB, EURES, StepStone) were never looked at again and
    left Ready only by the 45-day age rule, so a vacancy filled on day three kept
    being offered for six more weeks.

    Order is never-checked first, then oldest check first, so a run that ends on
    the time cap still advances everyone and the leftovers lead next time.
    Results are applied in batches. If almost everything in a batch comes back
    "closed", the likelier explanation is that a site is serving us a block page,
    so that batch is discarded and the sweep stops rather than emptying Ready."""
    max_minutes = CLOSED_SWEEP_MINUTES if max_minutes is None else max_minutes
    todo = list(jobs.get("jobs", []))
    if not todo:
        return 0
    todo.sort(key=lambda j: (j.get("closed_check") or "")
              if j.get("closed_check_v") == CLOSED_CHECK_VERSION else "")
    print(f"\nChecking {len(todo)} Ready job(s) for closed postings "
          f"(up to {max_minutes:.0f} min)...")
    t0 = time.time()
    deadline = t0 + max_minutes * 60
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    per = {}                                   # source -> [checked, closed, unknown]
    moved = checked = 0
    batch = []                                 # (job, state, why)
    other = []                                 # job-board results, kept apart (see below)

    def apply_batch():
        nonlocal moved
        # Talent.com is left out of this brake: its verdicts rest on evidence in the page (its
        # own 404, the posting's age), and a batch of mostly old postings really is mostly closed.
        guarded = [b for b in batch if _source_of(b[0]) != "Talent"]
        batch_len = len(guarded)
        closed_n = sum(1 for _, st, _ in guarded if st is False)
        if batch_len >= 20 and closed_n / batch_len >= 0.9:
            print(f"  ⚠️  {closed_n} of the last {batch_len} came back closed — that "
                  f"looks like a site blocking us, not {closed_n} vacancies closing at "
                  f"once. Changing nothing and stopping the sweep.")
            batch.clear()
            return False
        for j, st, why in batch:
            j["closed_check"] = now          # don't retry the same job next run
            j["closed_check_v"] = CLOSED_CHECK_VERSION
            if st is False:
                _move_to_closed(jobs, j.get("id"), why)
                moved += 1
                print(f"  closed: [{_source_of(j)}] {j.get('title', '')[:56]} — {why[:70]}")
        batch.clear()
        return True

    healthy = True
    for j in todo:
        if time.time() > deadline:
            print(f"  time cap reached after {checked} job(s); the rest go first next run.")
            break
        st, why = check_still_open(browser, j)
        src = _source_of(j)
        row = per.setdefault(src, [0, 0, 0])
        row[0] += 1
        row[1] += st is False
        row[2] += st is None
        entry = (j, st, why or "Closed — the posting no longer accepts applications.")
        if src == "other":       # the unverified generic checker: judged as a group below
            other.append(entry)
        else:
            batch.append(entry)
        checked += 1
        if len(batch) >= 50:
            if not apply_batch():
                healthy = False
                break
            if checkpoint and checked % 100 == 0:
                checkpoint()
        time.sleep(3 if src == "LinkedIn" else 0.4)   # LinkedIn rate-limits (429 at 1 s)
    if healthy and other:
        # The generic board checker has no per-site proof like VDAB's API, so a
        # blocking site could look like "everything closed". If half of them or
        # more come back closed, none of them are believed.
        n_closed = sum(1 for _, s, _ in other if s is False)
        if len(other) >= 8 and n_closed / len(other) >= 0.5:
            print(f"  ⚠️  {n_closed} of {len(other)} job-board postings came back closed — "
                  f"that looks like a block page, so none of them are moved.")
        else:
            batch.extend(other)
    if healthy:
        apply_batch()
    for src, (n, c, u) in sorted(per.items()):
        warn = ("  ⚠️  could not tell for most of them — this check may be broken"
                if n >= 20 and u / n >= 0.8 else "")
        print(f"  {src:10} checked {n:4}  closed {c:3}  could not tell {u:3}{warn}")
    print(f"Closed sweep done: {moved} moved to Closed, {checked} of {len(todo)} checked "
          f"in {(time.time() - t0) / 60:.1f} min.")
    return moved


def sweep_self_promo(browser, jobs, budget=15):
    """Re-read matches that predate the self-promotion rule and drop the ones
    that turn out to be a person advertising themselves rather than a vacancy.

    Needed because the stored card cannot reveal this: the evaluator rewrites the
    posting into a tidy summary, so "Why Hire Me" is gone by the time it reaches
    jobs.json — the original text has to be fetched again. Only matches with no
    employer name are checked (a self-promotion has no hiring company), and only
    confirmed hits are dropped, so genuine jobs and any card already marked
    Applied are left alone."""
    todo = [j for j in jobs["jobs"]
            if (j.get("company") or "Unknown") in ("Unknown", "", "unknown")
            and j["id"] not in set(jobs.get("self_promo_checked", []))]
    if not todo:
        return 0
    todo = todo[:budget]
    print(f"\nChecking {len(todo)} employer-less match(es) for self-promotion...")
    checked, dropped = jobs.setdefault("self_promo_checked", []), 0
    for j in todo:
        text, _ = fetch_job_detail(browser, j.get("url"), j["id"])
        checked.append(j["id"])
        if text and SELF_PROMO_RX.search(text[:4000]):
            record_verdict(jobs, j["id"], VERDICT_NOFIT, 0,
                           "Not a vacancy — someone advertising their own services.")
            _drop_job(jobs, j["id"])
            dropped += 1
            print(f"  not a vacancy — removed {j.get('title', '')[:50]}")
    print(f"Self-promotion sweep: {dropped} removed of {len(todo)} checked.")
    return dropped


def backfill_letters(browser, jobs, cv_text, budget=30, checkpoint=None):
    """Write letters for matched jobs that don't have one yet (e.g. matched
    before letters existed). Best fits first; re-renders the posting to get its
    text. Budgeted so it never starves the screening pass."""
    # Jobs whose posting could not be read twice are parked, not retried: a
    # deleted posting (LinkedIn 404) can never yield a letter, and re-fetching
    # it on every run is pure waste. They are parked rather than dropped so a
    # job already marked Applied keeps its card and stays in that history.
    parked = jobs.get("letter_fails", {})
    todo = [j for j in jobs["jobs"]
            if not has_letter(j.get("id")) and parked.get(j.get("id"), 0) < 2]
    todo.sort(key=lambda j: (bool(j.get("dutch_stretch")),
                             -int(j.get("match_score", 0) or 0)))
    todo = todo[:budget]
    if not todo:
        return 0
    print(f"\nWriting letters for {len(todo)} matched job(s) without one...")
    done = 0
    for j in todo:
        job_id, url = j.get("id"), j.get("url")
        job_text, apply_email = fetch_job_detail(browser, url, job_id,
                                                 check_closed=True)
        if job_text == LI_CLOSED:
            _drop_closed(jobs, job_id)
            print(f"  CLOSED — removed {j.get('title','')[:50]}")
            continue
        if not job_text:
            # Same trap as the screening loop: a posting that is simply gone
            # (LinkedIn 404) is re-fetched on every future run and can never
            # produce a letter. Give it one more chance in case the failure was
            # transient, then stop paying for it.
            fails = jobs.setdefault("letter_fails", {})
            fails[job_id] = n = fails.get(job_id, 0) + 1
            if n >= 2:
                print(f"  unreadable twice — parked {j.get('title', '')[:50]}")
            continue
        jobs.get("letter_fails", {}).pop(job_id, None)
        if apply_email and not (j.get("apply_email") or "").strip():
            j["apply_email"] = apply_email  # keep the card's recipient in sync
        # We have the real posting here — record its language on the card too,
        # so the app can label it without re-reading the posting.
        j["lang"] = job_lang(j.get("title"), job_text)
        if write_letter(job_id, url, job_text,
                        apply_email or j.get("apply_email"), cv_text,
                        {"title": j.get("title", ""), "company": j.get("company", "")},
                        browser=browser):
            done += 1
            print(f"  ✍️ {j.get('title', '')[:50]}")
            if checkpoint and done % 10 == 0:
                checkpoint()
        time.sleep(1)
    print(f"Letters done: {done}.")
    return done


def _process_jobs(browser, new_links, seen, jobs, cv_text, checkpoint=None):
    matched = 0
    ai_fails = 0
    processed = 0
    for url, job_id in new_links:
        print(f"\nChecking job {job_id}: {url}")

        job_text, apply_email = fetch_job_detail(browser, url, job_id)
        if job_text == LI_CLOSED:
            print("  (closed — no longer accepting applications; skipping)")
            # Record the reason as well as the skip. Without this the job sits
            # in the listing with no verdict at all, so searching for it in the
            # app answers "not read yet" for something that was read and is
            # simply shut — which reads as the bot having missed it.
            record_verdict(jobs, job_id, VERDICT_CLOSED, 0,
                           "Closed — the posting no longer accepts applications.")
            seen.add(job_id)  # settled state, no point re-checking
            continue
        if job_text and len(job_text) < MIN_JOB_TEXT:
            # Too little to judge. The AI is asked to summarise a posting, and
            # given almost nothing it fills the gap: a page carrying only
            # "Digitale afspraak - Manpower" produced a confident "Digital
            # Marketing Intern" with "tasks likely include SEO, content, social
            # media" at 70%, for what is a call-centre role. Never evaluate a
            # posting we have not actually read.
            print(f"  (only {len(job_text)} chars of posting — too little to "
                  f"judge, skipping)")
            job_text = ""
        if not job_text:
            # A job that can never be read must not come back every run. Left
            # unbounded this starves the screening budget: one run spent all 300
            # of its slots on EnglishJobs /clickout/ tracking URLs — which are
            # redirects, not postings, so they can never render — and finished
            # with 0 matches and 0 letters while VDAB and LinkedIn got 21 slots
            # between them. A redirect link is hopeless on the first try; a
            # normal posting gets a second chance in case the failure was
            # transient.
            fails = jobs.setdefault("read_fails", {})
            hopeless = bool(REDIRECT_URL_RX.search(url))
            n = fails.get(job_id, 0) + 1
            # LinkedIn's "unreadable" is nearly always a rate-limit block, not a
            # dead posting: two strikes retired "Growth Marketeer" (itsme),
            # "Copywriter", "Junior Brand Marketeer"... unread. Give it four.
            if hopeless or n >= (4 if "linkedin.com" in url else 2):
                fails.pop(job_id, None)
                seen.add(job_id)          # retire it; stop paying for it every run
                # Record WHY. A retired job vanishes from the feed with no trace,
                # and "why isn't this job in the app?" was unanswerable: it sat in
                # the browse listing, marked seen, with no verdict anywhere.
                why = ("redirect link, never a readable posting" if hopeless
                       else "the posting could not be read twice running")
                _note_dropped(jobs, job_id, url, why)
                record_verdict(jobs, job_id, VERDICT_UNREAD, 0, why)
                print(f"  (could not read job — retiring it{' (redirect link)' if hopeless else ''})")
            else:
                fails[job_id] = n
                print("  (could not read job — will retry next run)")
            continue
        if SELF_PROMO_RX.search(job_text[:4000]):
            print("  (someone advertising themselves, not a vacancy — skipping)")
            seen.add(job_id)          # settled: it will never become a vacancy
            continue

        try:
            verdict = evaluate_job(job_text, cv_text)
        except QuotaExhausted:
            # Free-tier quota is spent — stop now instead of burning time/quota.
            # The listing + already-banked matches stay intact for the dashboard.
            print("  AI quota/budget reached — stopping AI for this run (listing still updated).")
            break
        if not verdict:
            ai_fails += 1
            print("  Skipped (AI call failed — will retry next run)")
            if ai_fails >= 4:
                print("  Too many AI failures — stopping AI for this run.")
                break
            continue  # Gemini hiccup; don't mark seen so it's retried
        ai_fails = 0

        # We got a real verdict (pass or fail) — safe to not process it again.
        seen.add(job_id)
        processed += 1
        kept = _apply_verdict(jobs, job_id, url, verdict, apply_email,
                              lang=job_lang(verdict.get("title"), job_text))
        if kept:
            print(f"  MATCH ({verdict.get('match_score')}%): {verdict.get('title')}")
            matched += 1
            # Pre-write the application letter now, while we have the posting
            # text in hand — the app's button then works instantly, no setup.
            if write_letter(job_id, url, job_text, apply_email, cv_text,
                            {"title": verdict.get("title", ""),
                             "company": verdict.get("company", "")}, browser=browser):
                print("  ✍️ letter written")
            send_telegram(
                f"<b>New job match ({verdict.get('match_score')}%)</b>\n"
                f"{verdict.get('title')} — {verdict.get('company')}\n"
                f"{verdict.get('location')}\n\n"
                f"{verdict.get('reason')}\n\n"
                f'<a href="{url}">View on VDAB</a>'
            )
        else:
            print(f"  NOT A FIT: {verdict.get('reason')}")

        if checkpoint and processed % CHECKPOINT_EVERY == 0:
            checkpoint()
        time.sleep(1)  # light pacing to stay under the per-minute request rate

    return matched


if __name__ == "__main__":
    main()
