#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "requests>=2.31.0",
#     "python-dotenv>=1.0.0",
#     "truststore>=0.9.0",
# ]
# ///
"""
DACH Job-Signal Module (ERP / Dynamics 365 Business Central / BI)
=================================================================
Finds companies that ANNOUNCE ERP/BC hiring on DACH job portals — a
high-intent buying signal for an ERP implementer like Dignet. A company
posting for an in-house Business Central consultant/developer, a Power BI
analyst, or a BC/Shopify integrator is either running BC (needs support) or
mid-implementation (needs a partner).

Two functions, mirroring news.py:

  scan(countries, keywords, industry)
      Search job portals via Serper (Google Search) and return job signals,
      each with a best-guess hiring company + the posting as evidence.
      Consultancies and recruiters are filtered out — they hire BC people to
      resell, so they are not leads.

  lookup(company_name, country_iso, signals)
      Return job signals matching a specific company (evidence enrichment).

Requires SERPER_API_KEY (~$0.001/query). Without it the module no-ops.

Standalone:
  uv run jobs.py --scan --countries Austria --max 10
  uv run jobs.py --scan --countries Germany Austria Switzerland
"""

import os
import re
import sys
import json
import time
import argparse
from pathlib import Path

try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

import requests
from dotenv import load_dotenv

MODULE_DIR  = Path(__file__).parent
PROJECT_DIR = MODULE_DIR.parent.parent.parent.parent          # business-os/
SHARED_BASE = PROJECT_DIR / "workspace" / "_shared"
JOBS_CACHE_MAX_AGE_HOURS = 12

load_dotenv(PROJECT_DIR / ".env")
SERPER_KEY = os.getenv("SERPER_API_KEY", "")

# ── Country → portals + Google locale ─────────────────────────────────────────
# Tier 1–2 generalist + tech-specialist portals with the strongest BC/ERP
# end-user hiring volume (per DACH job-portal research, 2026-07).

# LinkedIn Jobs is listed first for every country: its /jobs/view/{id} pages embed
# schema.org/JobPosting JSON-LD reliably AND its Serper result titles follow the
# parseable "Company hiring Role in City" format — so it is the strongest single
# end-user hiring source cross-border, and the standard Dignet LinkedIn-via-Serper
# channel. For portals that expose NO JobPosting schema (most Croatian/Adriatic
# ones), scan() falls back to extract_company() on the Serper title/snippet.
_LINKEDIN = "linkedin.com/jobs"

PORTALS = {
    "DE": [_LINKEDIN, "stepstone.de", "xing.com/jobs", "germantechjobs.de",
           "de.indeed.com", "arbeitsagentur.de", "jobriver.de"],
    "AT": [_LINKEDIN, "karriere.at", "devjobs.at", "stepstone.at", "xing.com/jobs"],
    "CH": [_LINKEDIN, "jobs.ch", "stepstone.ch", "xing.com/jobs"],
    # ── Adriatic (added 2026-07-15; LinkedIn + snippet fallback added 2026-07-20) ──
    # Most Adriatic portals return category pages with NO JobPosting schema, so the
    # title/snippet fallback in scan() is what makes them productive here.
    #   RS: helloworld.rs + poslovi.infostud.com also parse JSON-LD well.
    #   HR: moj-posao.net / posao.hr expose no schema -> snippet fallback (guarded to
    #       require a legal-entity suffix). njuskalo.hr is a general classifieds
    #       MARKETPLACE (product ads, not jobs) -> excluded. LinkedIn Jobs is the
    #       primary reliable source for Croatian end-user BC hires.
    "HR": [_LINKEDIN, "hr.indeed.com", "posao.hr", "moj-posao.net", "mojposao.hr"],
    "SI": [_LINKEDIN, "mojedelo.com", "optius.com", "zaposlitev.net", "si.indeed.com"],
    "RS": [_LINKEDIN, "helloworld.rs", "poslovi.infostud.com", "poslovi.rs"],
    "BA": [_LINKEDIN, "posao.ba", "kolektiv.ba", "boljiposao.com"],
}
GL = {"DE": "de", "AT": "at", "CH": "ch",
      "HR": "hr", "SI": "si", "RS": "rs", "BA": "ba"}
ISO_TO_NAME = {"DE": "Germany", "AT": "Austria", "CH": "Switzerland",
               "HR": "Croatia", "SI": "Slovenia", "RS": "Serbia",
               "BA": "Bosnia and Herzegovina"}
NAME_TO_ISO = {"germany": "DE", "austria": "AT", "switzerland": "CH",
               "croatia": "HR", "slovenia": "SI", "serbia": "RS",
               "bosnia and herzegovina": "BA", "bosnia": "BA"}

# ── Default hiring-signal keywords (end-user ERP/BC/BI/e-com) ──────────────────

# Order matters: scan()'s primary OR-query uses the first 6 terms, so the Dignet
# product core (Business Central / Dynamics 365 / NAV / ERP) leads. "Power BI" is
# demoted below the cut — on its own it surfaces generic freelance BI gigs and
# training courses rather than ERP end-user buying signals.
DEFAULT_KEYWORDS = [
    "Microsoft Dynamics 365 Business Central",
    "Dynamics 365 Business Central",
    "Microsoft Dynamics NAV",
    "Inhouse Consultant Business Central",
    "Anwendungsbetreuer Business Central",
    "ERP-Berater Dynamics 365",
    "Power BI",
    "Business Central Shopify",
    "DynamicWeb",
]

# Titles that signal an END-USER role (company runs ERP in-house) — boosts confidence.
INHOUSE_HINTS = [
    "inhouse", "in-house", "intern", "interner", "interne",
    "anwendungsbetreuer", "anwendungsentwickler", "key user", "keyuser",
    "erp-koordinator", "erp koordinator", "erp-manager", "systembetreuer",
    "fachbereich", "it-abteilung",
]

# ── Filter lists ──────────────────────────────────────────────────────────────
# Consultancies / MS partners / VARs: they hire BC people to resell — NOT leads.
CONSULTANCY_BLOCKLIST = {
    "adesso", "bearingpoint", "prodware", "cosmo consult", "cosmoconsult",
    "kpmg", "accenture", "deloitte", "ey", "pwc", "bdo", "msg", "all for one",
    "allforone", "gob", "navax", "kumavision", "hso", "sabis", "prisma",
    "velixo", "syskoplan", "reply", "arvato", "materna", "computacenter",
    "dxc", "atos", "capgemini", "sopra", "agiles", "tso", "b4b", "dc.ag",
    "dynamics software", "1clickfactory", "companial", "vesterling",
    "spot on you", "oproma", "tiemann", "cegeka", "nttdata", "ntt data",
    "avanade", "infosys", "tcs", "wipro", "endava", "objectivity",
    "proalpha", "sci-network", "nagarro", "zenkraft", "aptean",
    "network dimensions", "nd projects", "megabau",
    # ── Adriatic BC/ERP partners & ISVs (they hire BC to resell) ──
    "span d.d", "span plc", "adacta", "combis", "king ict", "in2 grupa",
    "in2 d.o.o", "mstart", "comping", "infodom", "comtrade", "saga d.o.o",
    "asseco", "b4b adria", "storm computers", "perpetuum", "hsm informatika",
    "be-terna", "beterna", "krajnik", "bizconpro", "softnice",
    # ── DE consultancies / ISVs / portal artifacts ──
    "jupiter software", "jupiter consulting", "huth elektronik", "huth software",
    "jobriver", "jobbörse", "jobboerse", "firmenlauf",
}
# Recruiters / staffing agencies.
RECRUITER_BLOCKLIST = {
    "hays", "michael page", "robert half", "gulp", "randstad", "amoria",
    "darwin", "harvey nash", "experis", "manpower", "adecco", "huntress",
    "austro personal", "epunkt", "iventa", "trenkwalder", "talents", "instaffo",
    "amadeus fire", "hays ", "brunel", "ferchau", "gulp", "dis ag", "page personnel",
    "kern engineering", "kern-partner", "careers gmbh", "personalberatung",
    "rocken", "rockstar recruiting", "coopers group", "joker personal", "universal job",
    # ── Adriatic staffing / recruiting ──
    "selectio", "dekra arbeit", "profil hr", "styria digital media",
    # ── DE executive search / recruiting ──
    "primepeople", "prime people", "headsahead",
    # ── International IT staffing / freelance-contract agencies (LinkedIn) ──
    "next ventures", "recruitment", "staffing", "hr advisory", "hr solutions",
    "hr partner", "supreme hr", "allatra", "agra hr", "it works recruitment",
}
# Portal / brand tokens to strip from titles.
PORTAL_TOKENS = {
    "stepstone", "xing", "indeed", "germantechjobs", "devjobs", "karriere.at",
    "karriere", "jobs.ch", "jobup", "arbeitsagentur", "jobriver", "kununu",
    "linkedin", "wearedevelopers", "workwise", "jobs", "stellenangebot",
    "stellenangebote", "job", "m/w/d", "m/w/d)", "all genders", "gn",
}
# Job-title tokens — a title segment containing these is the ROLE, not the company.
ROLE_TOKENS = [
    "consultant", "berater", "developer", "entwickler", "spezialist", "specialist",
    "architect", "architekt", "analyst", "manager", "administrator", "support",
    "engineer", "ingenieur", "betreuer", "koordinator", "senior", "junior",
    "business central", "dynamics", "power bi", "erp", "software", "inhouse",
    "solution", "application", "anwendungs", "solutions",
    # ── Croatian / Adriatic role words (so a HR job title isn't read as a company) ──
    "voditelj", "razvojni", "razvoj", "inženjer", "inzenjer", "referent",
    "programer", "savjetnik", "konzultant", "suradnik", "stručnjak", "strucnjak",
    "prodaje", "prodaja", "nabave", "administrator", "specijalist", "tehničar",
    "tehnicar", "posao", "oglas", "m/ž", "m/z",
]


def get_jobs_cache(industry="it"):
    path = SHARED_BASE / industry
    path.mkdir(parents=True, exist_ok=True)
    return path / "jobs_cache.json"


# ── Serper search ─────────────────────────────────────────────────────────────

def _serper_search(query, gl="de", hl="de", num=20, retries=3):
    """Serper Google Search with backoff on rate limits (429) — a silent empty
    return here would zero out the whole job stage, so retry rather than swallow."""
    if not SERPER_KEY:
        return []
    for attempt in range(retries):
        try:
            r = requests.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": SERPER_KEY, "Content-Type": "application/json"},
                json={"q": query, "gl": gl, "hl": hl, "num": num},
                timeout=20,
            )
            if r.status_code == 403:
                print("    Serper: invalid SERPER_API_KEY")
                return []
            if r.status_code == 429:
                wait = 2 * (attempt + 1)
                print(f"    Serper: rate limited (429) — retry in {wait}s")
                time.sleep(wait)
                continue
            if r.status_code != 200:
                print(f"    Serper: HTTP {r.status_code}")
                return []
            return r.json().get("organic", [])
        except Exception as e:
            print(f"    Serper jobs error (attempt {attempt+1}): {e}")
            time.sleep(1.5 * (attempt + 1))
    print("    Serper: exhausted retries")
    return []


# ── Company extraction from a job-posting title/snippet ───────────────────────

_CITY_RE = re.compile(r"\b\d{4,5}\b")  # postal codes


def _clean_segment(seg):
    seg = seg.strip(" \t|·—–-•")
    return seg


def _looks_like_role(seg):
    s = seg.lower()
    return any(tok in s for tok in ROLE_TOKENS)


def _looks_like_portal(seg):
    s = seg.lower()
    return any(tok in s for tok in PORTAL_TOKENS) or _CITY_RE.search(seg) is not None


def extract_company(title, snippet=""):
    """Best-effort hiring-company extraction from a portal result title.

    Handles the common formats:
      'Company hiring Role in City'  (LinkedIn Jobs)
      'Role - Company - City'        (StepStone, XING, Indeed)
      'Company sucht Role'           (German phrasing)
      'Role bei Company'             ('at Company')
      'Role | Company | City'
      'Tvrtka Company d.o.o. traži'  (Croatian phrasing)
    Returns '' if no confident company could be parsed.
    """
    t = re.sub(r"\s+", " ", title or "").strip()

    # 'Company hiring Role in City' (LinkedIn) — company is everything before 'hiring'
    m = re.match(r"^(.{2,60}?)\s+hiring\b", t, re.I)
    if m:
        cand = _clean_segment(m.group(1))
        if cand and not _looks_like_role(cand):
            return cand

    # 'Tvrtka Company traži/zapošljava ...' / 'Company traži ...' (Croatian)
    m = re.search(r"(?:^|\btvrtka\s+)([A-ZÄÖÜŠĐČĆŽ][\wÄÖÜäöüßŠĐČĆŽšđčćž.&\- ]{2,60}?)\s+(?:traži|trazi|zapošljava|zaposljava)\b", t, re.I)
    if m:
        cand = _clean_segment(m.group(1))
        if cand and not _looks_like_role(cand):
            return cand

    # 'Role bei Company' / 'Role at Company'
    m = re.search(r"\b(?:bei|at)\s+([A-ZÄÖÜ][\wÄÖÜäöüß.&\- ]{2,60})$", t)
    if m:
        cand = _clean_segment(m.group(1))
        if cand and not _looks_like_role(cand):
            return cand

    # 'Company sucht ...' / 'Company sucht Verstärkung'
    m = re.match(r"^([A-ZÄÖÜ][\wÄÖÜäöüß.&\- ]{2,60}?)\s+sucht\b", t)
    if m:
        cand = _clean_segment(m.group(1))
        if cand and not _looks_like_role(cand):
            return cand

    # Separator-delimited: pick the segment that is neither role nor portal/city.
    parts = [p for p in re.split(r"\s[|\-–—·•]\s", t) if p.strip()]
    candidates = []
    for seg in parts:
        seg = _clean_segment(seg)
        if not seg or len(seg) < 3:
            continue
        if _looks_like_role(seg) or _looks_like_portal(seg):
            continue
        # Company-ish: has a legal suffix or is short & capitalized
        candidates.append(seg)
    # Prefer a segment with a corporate suffix (DACH + Croatian/Adriatic forms)
    for c in candidates:
        if re.search(r"\b(GmbH|AG|KG|SE|GesmbH|Gesm\.b\.H|OG|e\.?K|Holding|Group|Gruppe|"
                     r"d\.?o\.?o|j\.?d\.?o\.?o|d\.?d|obrt)\b", c, re.I):
            return c
    return candidates[0] if candidates else ""


def _is_blocked(company):
    c = (company or "").lower()
    if not c:
        return True
    for bad in CONSULTANCY_BLOCKLIST | RECRUITER_BLOCKLIST:
        if bad in c:
            return True
    return False


def _confidence(title, snippet):
    text = f"{title} {snippet}".lower()
    return "high" if any(h in text for h in INHOUSE_HINTS) else "medium"


# ── JobPosting structured-data fetch (reliable hiring-company source) ──────────

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
_LD_RE = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def _walk_jobpostings(obj):
    """Yield JobPosting dicts from a parsed JSON-LD object (handles @graph/lists)."""
    if isinstance(obj, list):
        for x in obj:
            yield from _walk_jobpostings(x)
    elif isinstance(obj, dict):
        t = obj.get("@type")
        if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
            yield obj
        if "@graph" in obj:
            yield from _walk_jobpostings(obj["@graph"])


def _extract_country(jp):
    """Pull an ISO-ish country code from a JobPosting jobLocation (best effort)."""
    loc = jp.get("jobLocation")
    locs = loc if isinstance(loc, list) else [loc]
    for l in locs:
        if not isinstance(l, dict):
            continue
        addr = l.get("address")
        if isinstance(addr, dict):
            ctry = addr.get("addressCountry")
            if isinstance(ctry, dict):
                ctry = ctry.get("name") or ctry.get("addressCountry")
            if isinstance(ctry, str) and ctry.strip():
                c = ctry.strip().lower()
                return {"at": "AT", "österreich": "AT", "austria": "AT",
                        "de": "DE", "deutschland": "DE", "germany": "DE",
                        "ch": "CH", "schweiz": "CH", "switzerland": "CH",
                        "hr": "HR", "hrvatska": "HR", "croatia": "HR",
                        "si": "SI", "slovenija": "SI", "slovenia": "SI",
                        "rs": "RS", "srbija": "RS", "serbia": "RS",
                        "ba": "BA", "bosna": "BA", "bosnia": "BA",
                        "bosnia and herzegovina": "BA"}.get(c, ctry.strip().upper()[:2])
    return ""


def fetch_jobposting(url):
    """Fetch a posting page and parse schema.org JobPosting.
    Returns {title, company, date, country} or None (blocked / not a posting)."""
    try:
        html = requests.get(url, headers=_UA, timeout=15).text
    except Exception:
        return None
    for m in _LD_RE.finditer(html):
        raw = m.group(1).strip()
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for jp in _walk_jobpostings(data):
            ho = jp.get("hiringOrganization")
            name = ho.get("name") if isinstance(ho, dict) else (ho if isinstance(ho, str) else "")
            if name:
                return {"title": jp.get("title", ""), "company": name.strip(),
                        "date": jp.get("datePosted", ""), "country": _extract_country(jp)}
    return None


def _is_category_page(url):
    """Portal listing/category pages have slug-only paths (no numeric posting id)."""
    path = url.split("?")[0].rstrip("/")
    tail = path.split("/")[-1]
    return not re.search(r"\d{4,}", tail) and "-" in tail and tail.replace("-", "").isalpha()


# Training/course-catalog and non-job sections that pollute keyword searches on the
# Croatian/Adriatic job boards (e.g. edukacija.posao.hr Power BI courses, search
# result and institution listing pages) — these are never hiring companies.
_NOISE_URL_TOKENS = (
    "edukacija.", "/tecaj/", "/tecajevi", "/trazilica/", "/kategorije/",
    "/ustanova/", "/programi", "/pretraga", "/rezultati", "/edukacija",
)


def _is_noise_url(url):
    u = (url or "").lower()
    return any(tok in u for tok in _NOISE_URL_TOKENS)


# Legal-entity suffixes across DACH + Adriatic — required to accept a snippet-derived
# (non-JSON-LD) hiring company, which keeps classifieds/course noise out.
_LEGAL_SUFFIX_RE = re.compile(
    r"\b(GmbH|AG|KG|SE|GesmbH|Gesm\.b\.H|OG|e\.?K|Holding|Group|Gruppe|"
    r"d\.?o\.?o|j\.?d\.?o\.?o|d\.?d|obrt|Ltd|Inc|B\.?V|S\.?A|S\.?p\.?A)\b", re.I)


def _has_legal_suffix(name):
    return bool(_LEGAL_SUFFIX_RE.search(name or ""))


# ── Public API ────────────────────────────────────────────────────────────────

def scan(countries, keywords=None, industry="it", max_per_country=25, use_cache=True):
    """Search DACH portals for ERP/BC hiring ads. Returns list of job signals."""
    if not SERPER_KEY:
        print("    jobs: SERPER_API_KEY missing — skipping job-signal scan")
        return []

    isos = []
    for c in countries:
        iso = c if c in GL else NAME_TO_ISO.get(str(c).lower())
        if iso in GL and iso not in isos:
            isos.append(iso)
    if not isos:
        return []

    cache_path = get_jobs_cache(industry)
    if use_cache and cache_path.exists():
        age_h = (time.time() - cache_path.stat().st_mtime) / 3600
        if age_h < JOBS_CACHE_MAX_AGE_HOURS:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            wanted = set(isos)
            # Re-apply the blocklist on read: entries cached before a company was
            # blocklisted must not resurface (blocklist changes are retroactive).
            hits = [s for s in cached
                    if s.get("country_iso") in wanted and not _is_blocked(s.get("company"))]
            if hits:
                print(f"    jobs: using cache ({len(hits)} signals, {age_h:.1f}h old)")
                return hits

    # Two query forms, tried in order per portal:
    #  1. precise — quotes + site: operator. Best results (individual postings),
    #     but Serper FREE accounts reject this pattern (HTTP 400 "not allowed for
    #     free accounts").
    #  2. plain fallback — no quotes/OR/site:; keywords + the portal domain as an
    #     ordinary term. Free-tier-safe. The JobPosting JSON-LD parse + country
    #     check + blocklist keep precision either way.
    # A COMPACT OR of the money terms outperforms a long German-heavy OR-chain,
    # which on LinkedIn/Adriatic boards just returns generic worldwide category
    # pages. When custom --keywords are given, honour them; otherwise use the core.
    if keywords:
        kw_or = " OR ".join(f'"{k}"' for k in keywords[:6])
    else:
        kw_or = '"Business Central" OR "Dynamics 365" OR "Dynamics NAV"'
    kw_plain  = " ".join((keywords or ["Business Central", "Dynamics 365", "ERP"])[:3])

    signals, seen = [], set()
    for iso in isos:
        portals = PORTALS.get(iso, [])
        posting_urls = []
        cname = ISO_TO_NAME.get(iso, "")
        for portal in portals:
            # LinkedIn and the Adriatic boards return worldwide/US postings unless the
            # country is named in the query — anchor those to the target market.
            loc = cname if (portal == _LINKEDIN or iso in {"HR", "SI", "RS", "BA"}) else ""
            results = _serper_search(f"({kw_or}) site:{portal} {loc}".strip(),
                                     gl=GL.get(iso, "de"), num=max_per_country)
            if not results:                       # precise blocked/empty -> fallback
                results = _serper_search(f"{kw_plain} {portal} {loc}".strip(),
                                         gl=GL.get(iso, "de"), num=max_per_country)
            # The free-tier plain fallback (portal as an ordinary term) can return
            # pages OFF the portal — e.g. a consultancy's own homepage. Require the
            # portal's registrable domain to appear in the result URL.
            portal_domain = portal.split("/")[0]
            for item in results:
                link = item.get("link", "")
                if not link or portal_domain not in link.lower():
                    continue
                if not _is_category_page(link) and not _is_noise_url(link):
                    posting_urls.append((link, item.get("title", ""),
                                         item.get("snippet", ""), portal))
            time.sleep(0.3)

        # Dedup URLs, cap fetches to control latency/cost
        seen_urls, uniq = set(), []
        for tup in posting_urls:
            if tup[0] not in seen_urls:
                seen_urls.add(tup[0])
                uniq.append(tup)
        cap = max_per_country * 2
        print(f"    jobs: {ISO_TO_NAME.get(iso, iso)} — {len(uniq)} postings found, "
              f"resolving hiring companies (cap {cap})...")

        for link, title, snippet, portal in uniq[:cap]:
            jp = fetch_jobposting(link)
            if jp and jp.get("company"):
                company = jp["company"]
                role    = jp["title"] or title
                source  = "jsonld"
            else:
                # Fallback: portals without schema.org/JobPosting (most Croatian /
                # Adriatic ones, and LinkedIn result rows) still expose the hiring
                # company in the Serper title/snippet — parse it there.
                company = extract_company(title, snippet)
                role    = title
                source  = "snippet"
                # Precision gate: a snippet-derived company is only trusted when it
                # carries a legal-entity suffix (d.o.o., GmbH, Ltd, …) OR came from
                # LinkedIn's high-precision "Company hiring Role" format. This keeps
                # classifieds ads, course titles and bare city names out.
                if company and not _has_legal_suffix(company) \
                        and not re.match(r"^.{2,60}?\s+hiring\b", title, re.I):
                    company = ""
            if not company:
                continue                          # no resolvable hiring company
            if _is_blocked(company):
                continue
            # Verify the posting is actually in the target country when JSON-LD
            # told us; snippet-derived hits rely on the country-scoped portal search.
            if jp and jp.get("country") and jp["country"] != iso:
                continue
            key = (company.lower(), iso)
            if key in seen:
                continue
            seen.add(key)
            # Snippet-derived companies are inherently less certain than JSON-LD ones.
            conf = _confidence(f"{role} {title}", snippet)
            if source == "snippet" and conf == "medium":
                conf = "low"
            signals.append({
                "company":     company,
                "country_iso": iso,
                "country":     ISO_TO_NAME.get(iso, ""),
                "title":       role,
                "url":         link,
                "snippet":     snippet[:300],
                "portal":      portal,
                "confidence":  conf,
                "source":      source,
            })
            time.sleep(0.2)

    print(f"    jobs: {len(signals)} hiring companies extracted")
    # Merge into cache
    if signals:
        existing = []
        if cache_path.exists():
            try:
                existing = json.loads(cache_path.read_text(encoding="utf-8"))
            except Exception:
                existing = []
        merged = {(s["company"].lower(), s["country_iso"]): s for s in existing}
        for s in signals:
            merged[(s["company"].lower(), s["country_iso"])] = s
        cache_path.write_text(json.dumps(list(merged.values()), ensure_ascii=False, indent=2),
                              encoding="utf-8")
    return signals


def lookup(company_name, country_iso=None, signals=None):
    """Return job signals mentioning a specific company (evidence enrichment)."""
    if not company_name:
        return []
    if signals is None:
        cache_path = get_jobs_cache("it")
        if not cache_path.exists():
            return []
        signals = json.loads(cache_path.read_text(encoding="utf-8"))
    cn = company_name.lower()
    # Compare on a simplified core (drop legal suffix) for robustness
    core = re.sub(r"\b(gmbh|ag|kg|se|gesmbh|og|holding|group|gruppe)\b", "", cn).strip()
    out = []
    for s in signals:
        sc = s.get("company", "").lower()
        if not sc:
            continue
        if core and (core in sc or sc in cn):
            if country_iso and s.get("country_iso") and s["country_iso"] != country_iso:
                continue
            out.append(s)
    return out


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="DACH ERP/BC job-signal scanner")
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--countries", nargs="+", default=["Germany", "Austria", "Switzerland"])
    ap.add_argument("--lookup", metavar="COMPANY")
    ap.add_argument("--max", type=int, default=25)
    ap.add_argument("--no-cache", action="store_true")
    args = ap.parse_args()

    if args.lookup:
        for s in lookup(args.lookup):
            print(f"  [{s['confidence']}] {s['title']}\n     {s['url']}")
        return

    signals = scan(args.countries, max_per_country=args.max, use_cache=not args.no_cache)
    for s in signals:
        print(f"  [{s['confidence']}] {s['company']}  ({s['country']}, {s['portal']})")
        print(f"       {s['title']}")
        print(f"       {s['url']}")


if __name__ == "__main__":
    main()
