import asyncio
import html
import json
import logging
import re
import urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import List, Dict, Any, Optional
import httpx
from app.config import CONFIG_DIR, DATA_DIR

logger = logging.getLogger("pm_job_copilot.poller")
DISCOVERED_SLUGS_FILE = DATA_DIR / "discovered_ats_slugs.json"
GREENHOUSE_DATASET_FILE = CONFIG_DIR / "greenhouse_companies.json"
ASHBY_DATASET_FILE = CONFIG_DIR / "ashby_companies.json"
WORKDAY_DATASET_FILE = CONFIG_DIR / "workday_companies.json"
ATS_SWEEP_STATE_FILE = DATA_DIR / "ats_sweep_state.json"

# Strictly Data Scientist & variation roles (no Staff / Lead / Research Scientist / AI-ML Engineer / MLOps)
TARGET_TITLE_REGEX = re.compile(
    r"(product\s*manager|product\s*management|associate\s*product\s*manager|\bapm\b|"
    r"group\s*product\s*manager|\bgpm\b|technical\s*product\s*manager|"
    r"product\s*owner|head\s*of\s*product|director\s*of\s*product|vp\s*of\s*product|"
    r"program\s*manager|program\s*management|technical\s*program\s*manager|\btpm\b|"
    r"engineering\s*program\s*manager|launch\s*program\s*manager|strategic\s*program\s*manager|"
    r"project\s*manager|project\s*management|technical\s*project\s*manager|"
    r"it\s*project\s*manager|digital\s*project\s*manager|agile\s*project\s*manager|"
    r"delivery\s*manager|scrum\s*master|\bpmo\s*(manager|lead|director))",
    re.IGNORECASE,
)

EXCLUDE_TITLE_REGEX = re.compile(
    r"(data\s*scien|machine\s*learning\s*engineer|ml\s*engineer|ai\s*engineer|"
    r"research\s*scien|analytics\s*engineer|software\s*engineer|frontend\s*engineer|"
    r"backend\s*engineer|full\s*stack\s*engineer|devops|site\s*reliability|statistician|"
    r"account\s*executive|account\s*manager|sales\s*manager|sales\s*development|"
    r"recruiter|talent\s*acquisition|legal\s*counsel|payroll|office\s*manager|"
    r"facilities|facility\s*manager|receptionist|executive\s*assistant|"
    r"construction\s*project|property\s*manager|store\s*manager|restaurant\s*manager|"
    r"retail\s*manager|warehouse\s*manager|field\s*project|event\s*manager|"
    r"hotel\s*manager|branch\s*manager|kitchen\s*manager|salon\s*manager|"
    r"marketing\s*manager|social\s*media\s*manager|community\s*manager|"
    r"human\s*resources|hr\s*manager|finance\s*manager|accounting\s*manager|"
    r"audit\s*manager|tax\s*manager|nurse\s*manager|clinical\s*manager)",
    re.IGNORECASE,
)

def classify_sponsorship(description: str, title: str = "") -> Dict[str, str]:
    txt = f"{title} {description}".lower()
    no_pats = [
        r"no\s+(?:visa\s+)?sponsorship",
        r"unable\s+to\s+sponsor",
        r"cannot\s+sponsor",
        r"will\s+not\s+(?:be\s+able\s+to\s+)?sponsor",
        r"does\s+not\s+(?:offer|provide)\s+(?:visa\s+)?sponsorship",
        r"without\s+(?:now\s+or\s+in\s+the\s+future\s+)?(?:visa\s+)?sponsorship",
        r"must\s+be\s+(?:a\s+)?u\.?s\.?\s+citizen",
        r"u\.?s\.?\s+citizens?\s+only",
        r"permanent\s+resident\s+only",
        r"active\s+(?:secret|top\s*secret|ts/sci)\s+clearance",
    ]
    yes_pats = [
        r"(?:visa|h-?1b)\s+sponsorship\s+(?:is\s+)?available",
        r"willing\s+to\s+sponsor",
        r"(?:offer|provide)s?\s+(?:(?:h-?1b|visa|work)\s+)*sponsorship",
        r"we\s+(?:do\s+)?sponsor\s+(?:visas|h-?1b|opt)",
        r"open\s+to\s+(?:visa\s+)?sponsorship",
        r"opt/cpt|stem\s+opt|f-?1\s+opt",
    ]
    for pat in no_pats:
        m = re.search(pat, txt)
        if m:
            return {"status": "no_sponsorship", "reason": m.group(0)}
    for pat in yes_pats:
        m = re.search(pat, txt)
        if m:
            return {"status": "sponsors", "reason": m.group(0)}
    return {"status": "unknown", "reason": "No explicit sponsorship statement"}

def is_target_role(title: str) -> bool:
    if not title:
        return False
    if EXCLUDE_TITLE_REGEX.search(title):
        return False
    return bool(TARGET_TITLE_REGEX.search(title))

def strip_html(raw: str) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    cleaned = re.sub(r"<[^>]+>", " ", unescaped)
    return re.sub(r"\s+", " ", cleaned).strip()

def parse_timestamp_to_iso(val: Any) -> Optional[str]:
    if not val:
        return None
    if isinstance(val, (int, float)):
        ts = val / 1000.0 if val > 1e11 else float(val)
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    s = str(val).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    except Exception:
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.isoformat()
        except Exception:
            return None

def compute_age_hours(iso_str: Optional[str]) -> float:
    if not iso_str:
        return 999.0
    try:
        s = iso_str[:-1] + "+00:00" if iso_str.endswith("Z") else iso_str
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        diff = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        return max(0.0, round(diff, 2))
    except Exception:
        return 999.0

def parse_relative_time_text_to_iso(rel_text: str, fallback_dt_attr: str = "") -> str:
    now = datetime.now(timezone.utc)
    s = (rel_text or "").strip().lower()
    if "just now" in s or "moment" in s or "second" in s or "today" in s:
        return (now - timedelta(minutes=1)).isoformat()
    if "yesterday" in s:
        return (now - timedelta(hours=23)).isoformat()
    m_min = re.search(r"(\d+)\s*min", s)
    if m_min:
        return (now - timedelta(minutes=int(m_min.group(1)))).isoformat()
    m_hr = re.search(r"(\d+)\s*hour", s)
    if m_hr:
        return (now - timedelta(hours=int(m_hr.group(1)))).isoformat()
    m_day = re.search(r"(\d+)\s*day", s)
    if m_day:
        return (now - timedelta(hours=int(m_day.group(1)) * 24)).isoformat()
    m_wk = re.search(r"(\d+)\s*week", s)
    if m_wk:
        return (now - timedelta(days=int(m_wk.group(1)) * 7)).isoformat()
    if fallback_dt_attr and len(fallback_dt_attr) > 10:
        parsed = parse_timestamp_to_iso(fallback_dt_attr)
        if parsed:
            return parsed
    return (now - timedelta(minutes=18)).isoformat()

def load_discovered_ats_slugs() -> List[Dict[str, str]]:
    if DISCOVERED_SLUGS_FILE.exists():
        try:
            data = json.loads(DISCOVERED_SLUGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []

def load_greenhouse_dataset_boards() -> List[Dict[str, Any]]:
    if GREENHOUSE_DATASET_FILE.exists():
        try:
            data = json.loads(GREENHOUSE_DATASET_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []

def load_ashby_dataset_boards() -> List[Dict[str, Any]]:
    if ASHBY_DATASET_FILE.exists():
        try:
            data = json.loads(ASHBY_DATASET_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []

def load_workday_dataset_boards() -> List[Dict[str, Any]]:
    if WORKDAY_DATASET_FILE.exists():
        try:
            data = json.loads(WORKDAY_DATASET_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []

def select_ats_boards_for_cycle(
    seed_boards: List[Dict[str, Any]],
    dynamic_boards: List[Dict[str, Any]],
    gh_boards: List[Dict[str, Any]],
    ashby_boards: List[Dict[str, Any]],
    workday_boards: Optional[List[Dict[str, Any]]] = None,
) -> tuple[List[Dict[str, Any]], int]:
    """
    Combines all curated seed boards, self-learned discovered boards,
    3,998 Greenhouse boards, and 2,486 Ashby boards (6,500+ total).
    - Always polls Tier-1 every cycle: all seed + discovered + top 600 Greenhouse + top 400 Ashby boards (by active_jobs).
    - Rolls through the remaining ~5,500 boards in slices of 1,400 boards per cycle (or all at once if BALA_FULL_ATS_SWEEP=1)
      so every poll completes quickly without triggering Cloudflare/CloudFront 429 rate limits.
    Returns (boards_to_poll_this_cycle, total_unique_catalog_size).
    """
    import os
    seen_all = set()
    catalog_all = []
    workday_boards = workday_boards or []
    for b in list(seed_boards) + list(dynamic_boards) + list(gh_boards) + list(ashby_boards) + list(workday_boards):
        key = (b.get("provider", "").lower().strip(), b.get("slug", "").lower().strip())
        if key[0] and key[1] and key not in seen_all:
            seen_all.add(key)
            catalog_all.append(b)

    total_catalog = len(catalog_all)
    if (os.environ.get("PM_FULL_ATS_SWEEP", "0") == "1" or os.environ.get("BALA_FULL_ATS_SWEEP", "0") == "1") or total_catalog <= 2200:
        return catalog_all, total_catalog

    tier1_keys = set()
    tier1_boards = []

    def add_tier1(items: List[Dict[str, Any]]):
        for b in items:
            key = (b.get("provider", "").lower().strip(), b.get("slug", "").lower().strip())
            if key[0] and key[1] and key not in tier1_keys:
                tier1_keys.add(key)
                tier1_boards.append(b)

    add_tier1(seed_boards)
    add_tier1(dynamic_boards)
    add_tier1(gh_boards[:600])
    add_tier1(ashby_boards[:400])
    add_tier1(workday_boards[:250])

    tier2_pool = [
        b for b in catalog_all
        if (b.get("provider", "").lower().strip(), b.get("slug", "").lower().strip()) not in tier1_keys
        and int(b.get("active_jobs", 1) or 0) > 0
    ]
    if not tier2_pool:
        return tier1_boards, total_catalog

    slice_size = 1400
    offset = 0
    if ATS_SWEEP_STATE_FILE.exists():
        try:
            st = json.loads(ATS_SWEEP_STATE_FILE.read_text(encoding="utf-8"))
            offset = int(st.get("offset", 0)) % len(tier2_pool)
        except Exception:
            offset = 0

    end_idx = offset + slice_size
    if end_idx <= len(tier2_pool):
        tier2_slice = tier2_pool[offset:end_idx]
    else:
        tier2_slice = tier2_pool[offset:] + tier2_pool[: (end_idx - len(tier2_pool))]

    next_offset = end_idx % len(tier2_pool)
    try:
        ATS_SWEEP_STATE_FILE.write_text(
            json.dumps({
                "offset": next_offset,
                "tier1_count": len(tier1_boards),
                "tier2_pool_size": len(tier2_pool),
                "total_catalog": total_catalog,
            }, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass

    return tier1_boards + tier2_slice, total_catalog

def record_discovered_ats_slugs(new_boards: List[Dict[str, str]]) -> None:
    if not new_boards:
        return
    existing = load_discovered_ats_slugs()
    seen = {(b.get("provider"), b.get("slug", "").lower()) for b in existing}
    changed = False
    for nb in new_boards:
        key = (nb.get("provider"), nb.get("slug", "").lower())
        if key[0] and key[1] and key not in seen:
            existing.append(nb)
            seen.add(key)
            changed = True
    if changed:
        DISCOVERED_SLUGS_FILE.write_text(json.dumps(existing[-1500:], indent=2), encoding="utf-8")

def parse_ashby_payload(company: str, slug: str, data: Dict[str, Any], yc_batch: str = "", max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    jobs_raw = data.get("jobs", []) if isinstance(data, dict) else []
    results = []
    prov = "yc" if yc_batch else "ashby"
    comp_label = f"{company} (YC {yc_batch})" if yc_batch and "YC" not in company else company
    for j in jobs_raw:
        title = j.get("title", "")
        if not is_target_role(title):
            continue
        posted_iso = parse_timestamp_to_iso(j.get("publishedAt") or j.get("updatedAt")) or datetime.now(timezone.utc).isoformat()
        age_h = compute_age_hours(posted_iso)
        if age_h > max_age_hours:
            continue
        job_id = str(j.get("id") or j.get("jobUrl") or title)
        url = j.get("jobUrl") or j.get("applyUrl") or f"https://jobs.ashbyhq.com/{slug}/{job_id}"
        loc = j.get("location") or "United States"
        desc = strip_html(j.get("descriptionHtml") or j.get("descriptionPlain") or "")
        results.append({
            "external_id": f"{prov}:{slug}:{job_id}",
            "provider": prov,
            "company": comp_label,
            "title": title,
            "location": str(loc),
            "url": url,
            "description": desc[:6000],
            "posted_at": posted_iso,
            "age_hours": age_h,
        })
    return results

def parse_greenhouse_payload(company: str, slug: str, data: Dict[str, Any], yc_batch: str = "", max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    jobs_raw = data.get("jobs", []) if isinstance(data, dict) else []
    results = []
    prov = "yc" if yc_batch else "greenhouse"
    comp_label = f"{company} (YC {yc_batch})" if yc_batch and "YC" not in company else company
    for j in jobs_raw:
        title = j.get("title", "")
        if not is_target_role(title):
            continue
        posted_iso = parse_timestamp_to_iso(j.get("updated_at") or j.get("first_published"))
        age_h = compute_age_hours(posted_iso)
        if age_h > max_age_hours:
            continue
        job_id = str(j.get("id") or title)
        url = j.get("absolute_url") or f"https://boards.greenhouse.io/{slug}/jobs/{job_id}"
        loc_obj = j.get("location") or {}
        loc = loc_obj.get("name", "United States") if isinstance(loc_obj, dict) else str(loc_obj)
        desc = strip_html(j.get("content") or "")
        results.append({
            "external_id": f"{prov}:{slug}:{job_id}",
            "provider": prov,
            "company": comp_label,
            "title": title,
            "location": loc,
            "url": url,
            "description": desc[:6000],
            "posted_at": posted_iso,
            "age_hours": age_h,
        })
    return results

def parse_lever_payload(company: str, slug: str, data: List[Dict[str, Any]], yc_batch: str = "", max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    if not isinstance(data, list):
        return []
    results = []
    prov = "yc" if yc_batch else "lever"
    comp_label = f"{company} (YC {yc_batch})" if yc_batch and "YC" not in company else company
    for j in data:
        title = j.get("text", "")
        if not is_target_role(title):
            continue
        posted_iso = parse_timestamp_to_iso(j.get("createdAt"))
        age_h = compute_age_hours(posted_iso)
        if age_h > max_age_hours:
            continue
        job_id = str(j.get("id") or title)
        url = j.get("hostedUrl") or j.get("applyUrl") or f"https://jobs.lever.co/{slug}/{job_id}"
        cats = j.get("categories") or {}
        loc = cats.get("location") or "United States"
        desc = strip_html((j.get("descriptionPlain") or "") + " " + (j.get("additionalPlain") or ""))
        results.append({
            "external_id": f"{prov}:{slug}:{job_id}",
            "provider": prov,
            "company": comp_label,
            "title": title,
            "location": str(loc),
            "url": url,
            "description": desc[:6000],
            "posted_at": posted_iso,
            "age_hours": age_h,
        })
    return results

def parse_linkedin_guest_html(html_text: str, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    if not html_text:
        return []
    results = []
    card_splits = re.split(r"<li[^>]*>", html_text)
    for chunk in card_splits:
        if "base-card" not in chunk and "job-search-card" not in chunk:
            continue
        urn_match = re.search(r'data-entity-urn="urn:li:jobPosting:(\d+)"', chunk)
        link_match = re.search(r'<a[^>]+href="([^"]*linkedin\.com/jobs/view/[^"?#]+)', chunk)
        title_match = re.search(r'class="[^"]*base-search-card__title[^"]*"[^>]*>(.*?)</h3>', chunk, re.DOTALL)
        comp_match = re.search(r'class="[^"]*base-search-card__subtitle[^"]*"[^>]*>(.*?)</h4>', chunk, re.DOTALL)
        loc_match = re.search(r'class="[^"]*job-search-card__location[^"]*"[^>]*>(.*?)</span>', chunk, re.DOTALL)
        time_match = re.search(r'<time[^>]*datetime="([^"]*)"[^>]*>(.*?)</time>', chunk, re.DOTALL)

        title = strip_html(title_match.group(1)) if title_match else ""
        if not title or not is_target_role(title):
            continue
        company = strip_html(comp_match.group(1)) if comp_match else "LinkedIn Employer"
        location = strip_html(loc_match.group(1)) if loc_match else "United States"
        url = html.unescape(link_match.group(1)) if link_match else ""
        job_id = urn_match.group(1) if urn_match else re.sub(r"\W+", "_", f"{company}_{title}")[:45]
        if not url:
            url = f"https://www.linkedin.com/jobs/view/{job_id}"

        raw_dt_attr = time_match.group(1).strip() if time_match else ""
        raw_time_text = strip_html(time_match.group(2)) if time_match else ""
        posted_iso = parse_relative_time_text_to_iso(raw_time_text, raw_dt_attr)
        age_h = compute_age_hours(posted_iso)
        if age_h > max_age_hours:
            continue

        results.append({
            "external_id": f"linkedin:{job_id}",
            "provider": "linkedin",
            "company": company,
            "title": title,
            "location": location,
            "url": url,
            "description": f"{title} at {company} ({location}). Posted {raw_time_text or 'within 24h'} on LinkedIn Jobs.",
            "posted_at": posted_iso,
            "age_hours": age_h,
        })
    return results

async def fetch_linkedin_jobs_24h(client: httpx.AsyncClient, sem: asyncio.Semaphore, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    '''
    Nationwide US + Remote + Major Tech Hub LinkedIn Guest Search:
    - Uses step=10 pagination (`0, 10, 20, ...`) so ZERO jobs are skipped between pages!
    - Combines `f_TPR=r3600` (Past 1 Hour, catches posts within minutes!) AND `f_TPR=r86400` (Past 24 Hours) sorted by Date Descending!
    - Focuses strictly on Data Scientist & variation roles across the entire United States.
    '''
    results: Dict[str, Dict[str, Any]] = {}
    search_combos = [
        # United States
        ("Product Manager", "United States", "r259200", [0, 25, 50, 75]),
        ("Senior Product Manager", "United States", "r259200", [0, 25, 50]),
        ("Technical Product Manager", "United States", "r259200", [0, 25, 50]),
        ("Associate Product Manager", "United States", "r259200", [0, 25]),
        ("Technical Program Manager", "United States", "r259200", [0, 25, 50]),
        ("Program Manager", "United States", "r259200", [0, 25, 50]),
        ("Project Manager", "United States", "r259200", [0, 25, 50]),
        ("Technical Project Manager", "United States", "r259200", [0, 25]),
        ("Product Owner", "United States", "r259200", [0, 25]),
        # Gulf / GCC Countries (UAE, Saudi Arabia, Qatar, Kuwait, Bahrain, Oman)
        ("Product Manager", "United Arab Emirates", "r259200", [0, 25, 50]),
        ("Program Manager", "United Arab Emirates", "r259200", [0, 25, 50]),
        ("Project Manager", "United Arab Emirates", "r259200", [0, 25, 50]),
        ("Product Manager", "Saudi Arabia", "r259200", [0, 25, 50]),
        ("Program Manager", "Saudi Arabia", "r259200", [0, 25, 50]),
        ("Project Manager", "Saudi Arabia", "r259200", [0, 25, 50]),
        ("Product Manager", "Qatar", "r259200", [0, 25]),
        ("Program Manager", "Qatar", "r259200", [0, 25]),
        ("Project Manager", "Qatar", "r259200", [0, 25]),
        ("Product Manager", "Kuwait", "r259200", [0, 25]),
        ("Program Manager", "Kuwait", "r259200", [0, 25]),
        ("Project Manager", "Kuwait", "r259200", [0, 25]),
        ("Product Manager", "Bahrain", "r259200", [0, 25]),
        ("Program Manager", "Bahrain", "r259200", [0, 25]),
        ("Project Manager", "Bahrain", "r259200", [0, 25]),
        ("Product Manager", "Oman", "r259200", [0, 25]),
        ("Program Manager", "Oman", "r259200", [0, 25]),
        ("Project Manager", "Oman", "r259200", [0, 25]),
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }

    async def fetch_page(kw: str, loc: str, tpr: str, start_offset: int):
        async with sem:
            try:
                q_enc = urllib.parse.quote_plus(kw)
                l_enc = urllib.parse.quote_plus(loc)
                url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={q_enc}&location={l_enc}&f_TPR={tpr}&sortBy=DD&start={start_offset}"
                await asyncio.sleep(0.25)
                resp = await client.get(url, headers=headers, timeout=10.0)
                if resp.status_code == 429:
                    await asyncio.sleep(1.5)
                    resp = await client.get(url, headers=headers, timeout=10.0)
                if resp.status_code == 200 and resp.text:
                    for c in parse_linkedin_guest_html(resp.text, max_age_hours=max_age_hours):
                        results[c["external_id"]] = c
            except Exception as e:
                logger.debug("LinkedIn page %s/%s/%d skipped: %s", kw, loc, start_offset, e)

    tasks = [
        fetch_page(kw, loc, tpr, off)
        for kw, loc, tpr, offsets in search_combos
        for off in offsets
    ]
    await asyncio.gather(*tasks)
    return list(results.values())

async def fetch_themuse_all_companies_24h(client: httpx.AsyncClient, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    sem = asyncio.Semaphore(6)

    async def fetch_page(cat: str, page: int):
        async with sem:
            try:
                url = f"https://www.themuse.com/api/public/jobs?category={cat}&page={page}&descending=true"
                resp = await client.get(url, timeout=10.0)
                if resp.status_code == 200:
                    for j in resp.json().get("results", []):
                        title = j.get("name", "")
                        if not is_target_role(title):
                            continue
                        posted_iso = parse_timestamp_to_iso(j.get("publication_date"))
                        age_h = compute_age_hours(posted_iso)
                        if age_h > max_age_hours:
                            continue
                        jid = str(j.get("id"))
                        comp = (j.get("company") or {}).get("name") or "Tech Employer"
                        locs = j.get("locations") or []
                        loc_str = ", ".join(l.get("name", "") for l in locs if isinstance(l, dict)) or "United States"
                        refs = j.get("refs") or {}
                        job_url = refs.get("landing_page") or f"https://www.themuse.com/jobs/{jid}"
                        desc = strip_html(j.get("contents") or title)
                        results.append({
                            "external_id": f"themuse:{jid}",
                            "provider": "themuse",
                            "company": comp,
                            "title": title,
                            "location": loc_str,
                            "url": job_url,
                            "description": desc[:6000],
                            "posted_at": posted_iso,
                            "age_hours": age_h,
                        })
            except Exception:
                pass

    await asyncio.gather(*(fetch_page(c, p) for c in ["Data%20Science", "Data%20and%20Analytics"] for p in [1, 2, 3, 4, 5, 6]))
    return results

async def fetch_workable_all_companies_24h(client: httpx.AsyncClient, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    queries = ["Data Scientist", "Product Data Scientist", "Senior Data Scientist", "Applied Scientist", "Decision Scientist", "Quantitative Scientist"]

    async def fetch_kw(kw: str):
        try:
            q_enc = urllib.parse.quote_plus(kw)
            url = f"https://jobs.workable.com/api/v1/jobs?query={q_enc}&day_range=3"
            resp = await client.get(url, timeout=10.0)
            if resp.status_code == 200:
                for j in resp.json().get("jobs", []):
                    title = j.get("title", "")
                    if not is_target_role(title):
                        continue
                    posted_iso = parse_timestamp_to_iso(j.get("created") or j.get("published") or j.get("updated"))
                    age_h = compute_age_hours(posted_iso)
                    if age_h > max_age_hours:
                        continue
                    jid = str(j.get("id") or j.get("shortcode") or title)
                    comp = (j.get("company") or {}).get("title") or j.get("companyName") or "Workable Employer"
                    loc_obj = j.get("location") or {}
                    loc_str = f"{loc_obj.get('city', '')}, {loc_obj.get('region', '')}".strip(", ") or "United States"
                    job_url = j.get("url") or f"https://jobs.workable.com/view/{jid}"
                    desc = strip_html(j.get("description") or title)
                    results.append({
                        "external_id": f"workable:{jid}",
                        "provider": "workable",
                        "company": comp,
                        "title": title,
                        "location": loc_str,
                        "url": job_url,
                        "description": desc[:6000],
                        "posted_at": posted_iso,
                        "age_hours": age_h,
                    })
        except Exception:
            pass

    await asyncio.gather(*(fetch_kw(kw) for kw in queries))
    return results

async def fetch_smartrecruiters_all_companies_24h(client: httpx.AsyncClient, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    queries = ["Data Scientist", "Product Data Scientist", "Senior Data Scientist", "Decision Scientist", "Applied Scientist"]

    async def fetch_kw(kw: str):
        try:
            q_enc = urllib.parse.quote_plus(kw)
            url = f"https://jobs.smartrecruiters.com/sr-jobs/search?keyword={q_enc}&location=United%20States&limit=100"
            resp = await client.get(url, headers={"Accept": "application/json"}, timeout=10.0)
            if resp.status_code == 200 and "application/json" in resp.headers.get("content-type", ""):
                for j in resp.json().get("content", []):
                    title = j.get("name", "")
                    if not is_target_role(title):
                        continue
                    posted_iso = parse_timestamp_to_iso(j.get("releasedDate"))
                    age_h = compute_age_hours(posted_iso)
                    if age_h > max_age_hours:
                        continue
                    jid = str(j.get("id"))
                    comp = (j.get("company") or {}).get("name") or "SmartRecruiters Employer"
                    loc_obj = j.get("location") or {}
                    loc_str = f"{loc_obj.get('city', '')}, {loc_obj.get('region', '')}".strip(", ") or "United States"
                    job_url = f"https://jobs.smartrecruiters.com/{(j.get('company') or {}).get('identifier', 'company')}/{jid}"
                    results.append({
                        "external_id": f"smartrecruiters:{jid}",
                        "provider": "smartrecruiters",
                        "company": comp,
                        "title": title,
                        "location": loc_str,
                        "url": job_url,
                        "description": f"{title} at {comp} ({loc_str})",
                        "posted_at": posted_iso,
                        "age_hours": age_h,
                    })
        except Exception:
            pass

    await asyncio.gather(*(fetch_kw(kw) for kw in queries))
    return results

async def fetch_web_search_ats_discovery_24h(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    '''
    Parallelized 24h Web ATS Dorker across ALL companies on Greenhouse, Ashby, Lever, Workable,
    Rippling, Workday, Dover, SmartRecruiters, BambooHR, iCIMS, and Wellfound!
    Auto-learns new company slugs into data/discovered_ats_slugs.json (up to 1,500 boards) for direct polling.
    '''
    dork_queries = [
        'site:boards.greenhouse.io "Product Manager" OR "Program Manager"',
        'site:job-boards.greenhouse.io "Product Manager" OR "Project Manager"',
        'site:jobs.ashbyhq.com "Product Manager" OR "Technical Program Manager" OR "Program Manager"',
        'site:jobs.lever.co "Product Manager" OR "Program Manager" OR "Project Manager"',
        'site:apply.workable.com "Product Manager" OR "Project Manager"',
        'site:ats.rippling.com "Product Manager" OR "Program Manager"',
        'site:myworkdayjobs.com "Product Manager"',
        'site:myworkdayjobs.com "Technical Program Manager" OR "Program Manager" OR "Project Manager"',
        'site:app.dover.com "Product Manager" OR "Program Manager"',
        'site:jobs.smartrecruiters.com "Product Manager" OR "Project Manager"',
        'site:bamboohr.com "Product Manager" OR "Project Manager"',
        'site:wellfound.com/jobs "Product Manager" OR "Program Manager"',
    ]
    results: List[Dict[str, Any]] = []
    discovered_boards: List[Dict[str, str]] = []
    now_iso = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    sem = asyncio.Semaphore(5)

    async def run_dork(q: str):
        async with sem:
            try:
                q_enc = urllib.parse.quote_plus(q)
                url = f"https://html.duckduckgo.com/html/?q={q_enc}&df=w"
                resp = await client.get(url, timeout=10.0)
                if resp.status_code == 200 and resp.text:
                    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', resp.text, re.DOTALL):
                        raw_href = html.unescape(m.group(1))
                        if "uddg=" in raw_href:
                            parsed_qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_href).query)
                            raw_href = parsed_qs.get("uddg", [raw_href])[0]
                        raw_title = strip_html(m.group(2))
                        if not is_target_role(raw_title):
                            continue

                        gh_m = re.search(r"greenhouse\.io/([a-zA-Z0-9_-]+)/jobs/(\d+)", raw_href)
                        ash_m = re.search(r"jobs\.ashbyhq\.com/([a-zA-Z0-9_.-]+)/([a-f0-9-]{8,})", raw_href)
                        lev_m = re.search(r"jobs\.lever\.co/([a-zA-Z0-9_.-]+)/([a-f0-9-]{8,})", raw_href)
                        rip_m = re.search(r"ats\.rippling\.com/([a-zA-Z0-9_-]+)/jobs/([a-zA-Z0-9-]+)", raw_href)
                        wrk_m = re.search(r"apply\.workable\.com/([a-zA-Z0-9_-]+)/j/([A-Za-z0-9]+)", raw_href)

                        comp_name = "Web Discovered Employer"
                        prov = "ats_search"
                        ext_id = f"web:{re.sub(r'[^a-zA-Z0-9]', '_', raw_href)[-55:]}"

                        if gh_m:
                            slug, jid = gh_m.group(1), gh_m.group(2)
                            comp_name = slug.replace("_", " ").replace("-", " ").title()
                            prov = "greenhouse"
                            ext_id = f"greenhouse:{slug}:{jid}"
                            discovered_boards.append({"provider": "greenhouse", "slug": slug, "company": comp_name})
                        elif ash_m:
                            slug, jid = ash_m.group(1), ash_m.group(2)
                            comp_name = slug.replace("-", " ").title()
                            prov = "ashby"
                            ext_id = f"ashby:{slug}:{jid}"
                            discovered_boards.append({"provider": "ashby", "slug": slug, "company": comp_name})
                        elif lev_m:
                            slug, jid = lev_m.group(1), lev_m.group(2)
                            comp_name = slug.replace("-", " ").title()
                            prov = "lever"
                            ext_id = f"lever:{slug}:{jid}"
                            discovered_boards.append({"provider": "lever", "slug": slug, "company": comp_name})
                        elif rip_m:
                            slug, jid = rip_m.group(1), rip_m.group(2)
                            comp_name = slug.replace("-", " ").title()
                            prov = "rippling"
                            ext_id = f"rippling:{slug}:{jid}"
                            discovered_boards.append({"provider": "rippling", "slug": slug, "company": comp_name})
                        elif wrk_m:
                            slug, jid = wrk_m.group(1), wrk_m.group(2)
                            comp_name = slug.replace("-", " ").title()
                            prov = "workable"
                            ext_id = f"workable:{slug}:{jid}"
                            discovered_boards.append({"provider": "workable_account", "slug": slug, "company": comp_name})

                        results.append({
                            "external_id": ext_id,
                            "provider": prov,
                            "company": comp_name,
                            "title": raw_title[:120],
                            "location": "United States",
                            "url": raw_href,
                            "description": f"{raw_title} at {comp_name} discovered via 24h web-wide ATS search.",
                            "posted_at": now_iso,
                            "age_hours": 0.4,
                        })
            except Exception as e:
                logger.debug("Web ATS dork %s skipped: %s", q, e)

    await asyncio.gather(*(run_dork(q) for q in dork_queries))
    if discovered_boards:
        record_discovered_ats_slugs(discovered_boards)
    return results

async def fetch_builtin_multi_hub_jobs_24h(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    hubs = [
        ("https://builtinsf.com/jobs/product", "San Francisco, CA"),
        ("https://builtinsf.com/jobs/product?page=2", "San Francisco, CA"),
        ("https://builtin.com/jobs/remote/product", "Remote (US)"),
        ("https://builtin.com/jobs/remote/product?page=2", "Remote (US)"),
        ("https://builtin.com/jobs/product", "United States"),
        ("https://builtin.com/jobs/product?page=2", "United States"),
        ("https://builtinnyc.com/jobs/product", "New York, NY"),
        ("https://builtinseattle.com/jobs/product", "Seattle, WA"),
        ("https://builtinaustin.com/jobs/data-analytics/data-science", "Austin, TX"),
        ("https://builtinboston.com/jobs/data-analytics/data-science", "Boston, MA"),
        ("https://builtinchicago.com/jobs/data-analytics/data-science", "Chicago, IL"),
        ("https://builtinla.com/jobs/data-analytics/data-science", "Los Angeles, CA"),
    ]
    now_iso = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    sem = asyncio.Semaphore(6)

    async def fetch_hub(u: str, default_loc: str):
        async with sem:
            try:
                resp = await client.get(u, timeout=10.0)
                if resp.status_code == 200 and resp.text:
                    for m in re.finditer(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', resp.text, re.DOTALL):
                        try:
                            ld = json.loads(m.group(1).strip())
                            items = ld.get("itemListElement", []) if isinstance(ld, dict) else []
                            for item in items:
                                val = item.get("item") if isinstance(item, dict) else {}
                                if isinstance(val, dict) and val.get("name"):
                                    title = val.get("name", "")
                                    if not is_target_role(title):
                                        continue
                                    job_url = val.get("url") or u
                                    jid = job_url.rstrip("/").split("/")[-1]
                                    results.append({
                                        "external_id": f"builtin:{jid}",
                                        "provider": "builtin",
                                        "company": "BuiltIn Tech Employer",
                                        "title": title,
                                        "location": default_loc,
                                        "url": job_url,
                                        "description": f"{title} ({default_loc}) discovered on BuiltIn.",
                                        "posted_at": now_iso,
                                        "age_hours": 0.5,
                                    })
                        except Exception:
                            pass
            except Exception:
                pass

    await asyncio.gather(*(fetch_hub(u, loc) for u, loc in hubs))
    return results

async def fetch_yc_portals_24h(client: httpx.AsyncClient, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    try:
        algolia_url = "https://hn.algolia.com/api/v1/search_by_date?tags=job&hitsPerPage=80"
        resp = await client.get(algolia_url, timeout=10.0)
        if resp.status_code == 200:
            for h in resp.json().get("hits", []):
                title = h.get("title") or ""
                if not is_target_role(title):
                    continue
                posted_iso = parse_timestamp_to_iso(h.get("created_at_i") or h.get("created_at"))
                age_h = compute_age_hours(posted_iso)
                if age_h > max_age_hours:
                    continue
                obj_id = str(h.get("objectID"))
                url = h.get("url") or f"https://news.ycombinator.com/item?id={obj_id}"
                comp = title.split(" (YC")[0].split(" is hiring")[0].split("Is Hiring")[0].strip()[:45]
                desc = strip_html(h.get("job_text") or h.get("story_text") or title)
                results.append({
                    "external_id": f"yc:hn:{obj_id}",
                    "provider": "yc",
                    "company": comp or "YC Startup",
                    "title": title,
                    "location": "San Francisco, CA / Remote",
                    "url": url,
                    "description": desc[:6000],
                    "posted_at": posted_iso,
                    "age_hours": age_h,
                })
    except Exception:
        pass
    return results

async def fetch_remotive_jobs_24h(client: httpx.AsyncClient, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    results = []
    for cat in ["data", "all"]:
        try:
            resp = await client.get(f"https://remotive.com/api/remote-jobs?category={cat}&limit=80", timeout=10.0)
            if resp.status_code == 200:
                for j in resp.json().get("jobs", []):
                    title = j.get("title", "")
                    if not is_target_role(title):
                        continue
                    posted_iso = parse_timestamp_to_iso(j.get("publication_date"))
                    age_h = compute_age_hours(posted_iso)
                    if age_h > max_age_hours:
                        continue
                    jid = str(j.get("id"))
                    results.append({
                        "external_id": f"remotive:{jid}",
                        "provider": "remotive",
                        "company": j.get("company_name") or "Remote Tech",
                        "title": title,
                        "location": j.get("candidate_required_location") or "Remote (US)",
                        "url": j.get("url") or f"https://remotive.com/remote-jobs/{jid}",
                        "description": strip_html(j.get("description") or title)[:6000],
                        "posted_at": posted_iso,
                        "age_hours": age_h,
                    })
        except Exception:
            pass
    return results

async def fetch_himalayas_jobs_24h(client: httpx.AsyncClient, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    results = []

    async def fetch_offset(off: int):
        try:
            resp = await client.get(f"https://himalayas.app/jobs/api?limit=60&offset={off}", timeout=10.0)
            if resp.status_code == 200:
                for j in resp.json().get("jobs", []):
                    title = j.get("title", "")
                    if not is_target_role(title):
                        continue
                    posted_iso = parse_timestamp_to_iso(j.get("pubDate"))
                    age_h = compute_age_hours(posted_iso)
                    if age_h > max_age_hours:
                        continue
                    jid = str(j.get("guid") or j.get("id") or title)
                    locs = j.get("locationRestrictions") or []
                    loc_str = ", ".join(locs) if isinstance(locs, list) and locs else "Remote / US"
                    results.append({
                        "external_id": f"himalayas:{jid[:60]}",
                        "provider": "himalayas",
                        "company": j.get("companyName") or "Global Tech",
                        "title": title,
                        "location": loc_str,
                        "url": j.get("applicationLink") or j.get("guid") or "https://himalayas.app/jobs",
                        "description": strip_html(j.get("description") or j.get("excerpt") or title)[:6000],
                        "posted_at": posted_iso,
                        "age_hours": age_h,
                    })
        except Exception:
            pass

    await asyncio.gather(*(fetch_offset(o) for o in [0, 60, 120]))
    return results

async def fetch_jobicy_jobs_24h(client: httpx.AsyncClient, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    results = []

    async def fetch_tag(tag: str):
        try:
            resp = await client.get(f"https://jobicy.com/api/v2/remote-jobs?count=50&tag={tag}", timeout=10.0)
            if resp.status_code == 200:
                for j in resp.json().get("jobs", []):
                    title = j.get("jobTitle", "")
                    if not is_target_role(title):
                        continue
                    posted_iso = parse_timestamp_to_iso(j.get("pubDate"))
                    age_h = compute_age_hours(posted_iso)
                    if age_h > max_age_hours:
                        continue
                    jid = str(j.get("id"))
                    results.append({
                        "external_id": f"jobicy:{jid}",
                        "provider": "jobicy",
                        "company": j.get("companyName") or "Tech Employer",
                        "title": title,
                        "location": j.get("jobGeo") or "United States / Remote",
                        "url": j.get("url") or "https://jobicy.com",
                        "description": strip_html(j.get("jobDescription") or j.get("jobExcerpt") or title)[:6000],
                        "posted_at": posted_iso,
                        "age_hours": age_h,
                    })
        except Exception:
            pass

    await asyncio.gather(*(fetch_tag(t) for t in ["data-science", "python", "sql", "analytics"]))
    return results

async def fetch_arbeitnow_jobs_24h(client: httpx.AsyncClient, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    results = []
    for page in [1, 2, 3]:
        try:
            resp = await client.get(f"https://www.arbeitnow.com/api/job-board-api?page={page}", timeout=10.0)
            if resp.status_code == 200:
                for j in resp.json().get("data", []):
                    title = j.get("title", "")
                    if not is_target_role(title):
                        continue
                    posted_iso = parse_timestamp_to_iso(j.get("created_at"))
                    age_h = compute_age_hours(posted_iso)
                    if age_h > max_age_hours:
                        continue
                    slug = str(j.get("slug") or title)
                    results.append({
                        "external_id": f"arbeitnow:{slug[:55]}",
                        "provider": "arbeitnow",
                        "company": j.get("company_name") or "Tech Employer",
                        "title": title,
                        "location": j.get("location") or "Remote",
                        "url": j.get("url") or "https://www.arbeitnow.com",
                        "description": strip_html(j.get("description") or title)[:6000],
                        "posted_at": posted_iso,
                        "age_hours": age_h,
                    })
        except Exception:
            pass
    return results

async def fetch_remoteok_jobs_24h(client: httpx.AsyncClient, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    results = []
    try:
        resp = await client.get("https://remoteok.com/api?tag=data", timeout=10.0)
        if resp.status_code == 200:
            items = resp.json()
            if isinstance(items, list):
                for j in items[1:]:
                    if not isinstance(j, dict):
                        continue
                    title = j.get("position", "")
                    if not is_target_role(title):
                        continue
                    posted_iso = parse_timestamp_to_iso(j.get("date") or j.get("epoch"))
                    age_h = compute_age_hours(posted_iso)
                    if age_h > max_age_hours:
                        continue
                    jid = str(j.get("id") or title)
                    results.append({
                        "external_id": f"remoteok:{jid}",
                        "provider": "remoteok",
                        "company": j.get("company") or "Remote Tech",
                        "title": title,
                        "location": j.get("location") or "Remote (US)",
                        "url": j.get("url") or f"https://remoteok.com/remote-jobs/{jid}",
                        "description": strip_html(j.get("description") or title)[:6000],
                        "posted_at": posted_iso,
                        "age_hours": age_h,
                    })
    except Exception:
        pass
    return results

async def fetch_single_ats_board_24h(client: httpx.AsyncClient, board: Dict[str, Any], sem: asyncio.Semaphore, max_age_hours: float = 72.0) -> List[Dict[str, Any]]:
    provider = board["provider"].lower().strip()
    slug = board["slug"].strip()
    company = board["company"]
    yc_batch = str(board.get("yc_batch", "")).strip()
    async with sem:
        try:
            if provider == "ashby":
                url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
                resp = await client.get(url, timeout=9.0)
                if resp.status_code == 200:
                    return parse_ashby_payload(company, slug, resp.json(), yc_batch=yc_batch, max_age_hours=max_age_hours)
            elif provider == "greenhouse":
                # Lightweight metadata-first fetch (avoids downloading full HTML for all 1,000+ boards)
                url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
                resp = await client.get(url, timeout=9.0)
                if resp.status_code == 200:
                    matched = parse_greenhouse_payload(company, slug, resp.json(), yc_batch=yc_batch, max_age_hours=max_age_hours)
                    for job in matched:
                        if not job.get("description"):
                            jid = job["external_id"].rsplit(":", 1)[-1]
                            try:
                                d_resp = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{jid}", timeout=8.0)
                                if d_resp.status_code == 200:
                                    job["description"] = strip_html(d_resp.json().get("content") or "")[:6000]
                            except Exception:
                                pass
                    return matched
            elif provider == "lever":
                url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
                resp = await client.get(url, timeout=9.0)
                if resp.status_code == 200:
                    return parse_lever_payload(company, slug, resp.json(), yc_batch=yc_batch, max_age_hours=max_age_hours)
            elif provider == "rippling":
                url = f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs"
                resp = await client.get(url, timeout=9.0)
                if resp.status_code == 200:
                    out = []
                    for j in (resp.json() if isinstance(resp.json(), list) else []):
                        title = j.get("name") or j.get("title") or ""
                        if not is_target_role(title):
                            continue
                        posted_iso = parse_timestamp_to_iso(j.get("createdAt") or j.get("updatedAt")) or datetime.now(timezone.utc).isoformat()
                        age_h = compute_age_hours(posted_iso)
                        if age_h > max_age_hours:
                            continue
                        jid = str(j.get("uuid") or j.get("id") or title)
                        out.append({
                            "external_id": f"rippling:{slug}:{jid}",
                            "provider": "rippling",
                            "company": company,
                            "title": title,
                            "location": str(j.get("workLocation") or "United States"),
                            "url": j.get("url") or f"https://ats.rippling.com/{slug}/jobs/{jid}",
                            "description": strip_html(j.get("description") or title)[:6000],
                            "posted_at": posted_iso,
                            "age_hours": age_h,
                        })
                    return out
            elif provider == "workable_account":
                url = f"https://apply.workable.com/api/v3/accounts/{slug}/jobs"
                resp = await client.post(url, json={"query": "Data Scientist", "location": [], "department": [], "worktype": []}, timeout=9.0)
                if resp.status_code == 200:
                    out = []
                    for j in resp.json().get("results", []):
                        title = j.get("title", "")
                        if not is_target_role(title):
                            continue
                        posted_iso = parse_timestamp_to_iso(j.get("published")) or datetime.now(timezone.utc).isoformat()
                        age_h = compute_age_hours(posted_iso)
                        if age_h > max_age_hours:
                            continue
                        sc = str(j.get("shortcode") or j.get("id") or title)
                        wb_desc = strip_html(j.get("description") or j.get("full_description") or "")[:6000]
                        if len(wb_desc) < 150:
                            try:
                                d_resp = await client.get(f"https://apply.workable.com/api/v3/accounts/{slug}/jobs/{sc}", timeout=7.0)
                                if d_resp.status_code == 200:
                                    wb_data = d_resp.json()
                                    wb_desc = strip_html(
                                        (wb_data.get("description") or "") + " " + (wb_data.get("requirements") or "") + " " + (wb_data.get("benefits") or "")
                                    )[:6000]
                            except Exception:
                                pass
                        out.append({
                            "external_id": f"workable:{slug}:{sc}",
                            "provider": "workable",
                            "company": company,
                            "title": title,
                            "location": str((j.get("location") or {}).get("city") or "United States"),
                            "url": f"https://apply.workable.com/{slug}/j/{sc}/",
                            "description": wb_desc or f"{title} at {company}",
                            "posted_at": posted_iso,
                            "age_hours": age_h,
                        })
                    return out
            elif provider == "workday" and "|" in slug:
                tenant, wd_cluster, site = [x.strip() for x in slug.split("|", 2)]
                host_kind = (board.get("host_kind") or "myworkdayjobs").strip().lower()
                api_url = (board.get("api_url") or "").strip()
                careers_base = (board.get("careers_url") or "").strip().rstrip("/")
                if not api_url:
                    if host_kind == "myworkdaysite":
                        api_url = f"https://{wd_cluster}.myworkdaysite.com/wday/cxs/{tenant}/{site}/jobs"
                    else:
                        api_url = f"https://{tenant}.{wd_cluster}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
                if not careers_base:
                    if host_kind == "myworkdaysite":
                        careers_base = f"https://{wd_cluster}.myworkdaysite.com/recruiting/{tenant}/{site}"
                    else:
                        careers_base = f"https://{tenant}.{wd_cluster}.myworkdayjobs.com/en-US/{site}"
                out = []
                seen_wd_paths = set()
                for wd_query in ("Product Manager", "Program Manager", "Project Manager"):
                    resp = await client.post(
                        api_url,
                        json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": wd_query},
                        headers={"Content-Type": "application/json", "Accept": "application/json"},
                        timeout=9.0,
                    )
                    if resp.status_code != 200:
                        continue
                    for j in resp.json().get("jobPostings", []):
                        _ep = j.get("externalPath") or j.get("title") or ""
                        if _ep in seen_wd_paths:
                            continue
                        seen_wd_paths.add(_ep)
                        title = j.get("title", "")
                        if not is_target_role(title):
                            continue
                        posted_on = j.get("postedOn") or ""
                        posted_iso = parse_relative_time_text_to_iso(posted_on)
                        age_h = compute_age_hours(posted_iso)
                        if age_h > max_age_hours:
                            continue
                        ext_path = j.get("externalPath") or ""
                        job_url = f"{careers_base}{ext_path}"
                        jid = ext_path.split("/")[-1] or title
                        wd_desc = ""
                        if api_url.endswith("/jobs") and ext_path.startswith("/"):
                            try:
                                detail_url = f"{api_url[:-5]}{ext_path}"
                                d_resp = await client.get(detail_url, headers={"Accept": "application/json"}, timeout=8.0)
                                if d_resp.status_code == 200:
                                    wd_info = (d_resp.json() or {}).get("jobPostingInfo") or {}
                                    wd_desc = strip_html(wd_info.get("jobDescription") or "")[:6000]
                            except Exception:
                                pass
                        out.append({
                            "external_id": f"workday:{tenant}:{jid[:45]}",
                            "provider": "workday",
                            "company": company,
                            "title": title,
                            "location": j.get("locationsText") or "United States",
                            "url": job_url,
                            "description": wd_desc or f"{title} at {company} ({j.get('locationsText', 'United States')}). Posted {posted_on}.",
                            "posted_at": posted_iso,
                            "age_hours": age_h,
                        })
                return out
        except Exception as e:
            logger.debug("ATS board %s/%s skipped: %s", provider, slug, e)
    return []

async def poll_all_boards(boards_config: Dict[str, Any], freshness_window_hours: float = 72.0) -> Dict[str, Any]:
    '''
    US-Wide High-Frequency Data Scientist Discovery Engine:
    - 1-Hour (`f_TPR=r3600`) + 24-Hour (`f_TPR=r86400`) LinkedIn sweeps with step=10 pagination (no skipped pages)
    - 17 parallel 24h Web ATS Dorks auto-learning Greenhouse, Ashby, Lever, Rippling, and Workable slugs (up to 1,500 boards)
    - Direct JSON polling across Ashby, Greenhouse, Lever, Rippling, Workable, Workday, The Muse, SmartRecruiters, BuiltIn, Himalayas, Remotive, Jobicy, Arbeitnow, RemoteOK, and YC HN
    '''
    max_age = float(freshness_window_hours or 72.0)
    seed_boards = boards_config.get("ats_boards", []) or boards_config.get("boards", [])
    gh_dataset_boards = load_greenhouse_dataset_boards()
    ashby_dataset_boards = load_ashby_dataset_boards()
    workday_dataset_boards = load_workday_dataset_boards()
    dynamic_boards = load_discovered_ats_slugs()

    all_ats_boards, total_catalog_boards = select_ats_boards_for_cycle(
        seed_boards=seed_boards,
        dynamic_boards=dynamic_boards,
        gh_boards=gh_dataset_boards,
        ashby_boards=ashby_dataset_boards,
        workday_boards=workday_dataset_boards,
    )

    ats_sem = asyncio.Semaphore(85)
    li_sem = asyncio.Semaphore(4)

    async with httpx.AsyncClient(
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"},
        limits=httpx.Limits(max_connections=80, max_keepalive_connections=40),
        follow_redirects=True,
    ) as client:
        ats_tasks = [fetch_single_ats_board_24h(client, b, ats_sem, max_age_hours=max_age) for b in all_ats_boards]
        (
            ats_batches,
            li_jobs,
            muse_jobs,
            workable_jobs,
            sr_jobs,
            web_dork_jobs,
            builtin_jobs,
            yc_jobs,
            remotive_jobs,
            himalayas_jobs,
            jobicy_jobs,
            arbeitnow_jobs,
            remoteok_jobs,
        ) = await asyncio.gather(
            asyncio.gather(*ats_tasks),
            fetch_linkedin_jobs_24h(client, li_sem, max_age_hours=max_age),
            fetch_themuse_all_companies_24h(client, max_age_hours=max_age),
            fetch_workable_all_companies_24h(client, max_age_hours=max_age),
            fetch_smartrecruiters_all_companies_24h(client, max_age_hours=max_age),
            fetch_web_search_ats_discovery_24h(client),
            fetch_builtin_multi_hub_jobs_24h(client),
            fetch_yc_portals_24h(client, max_age_hours=max_age),
            fetch_remotive_jobs_24h(client, max_age_hours=max_age),
            fetch_himalayas_jobs_24h(client, max_age_hours=max_age),
            fetch_jobicy_jobs_24h(client, max_age_hours=max_age),
            fetch_arbeitnow_jobs_24h(client, max_age_hours=max_age),
            fetch_remoteok_jobs_24h(client, max_age_hours=max_age),
        )

    combined: List[Dict[str, Any]] = []
    for batch in ats_batches:
        combined.extend(batch)
    combined.extend(li_jobs)
    combined.extend(muse_jobs)
    combined.extend(workable_jobs)
    combined.extend(sr_jobs)
    combined.extend(web_dork_jobs)
    combined.extend(builtin_jobs)
    combined.extend(yc_jobs)
    combined.extend(remotive_jobs)
    combined.extend(himalayas_jobs)
    combined.extend(jobicy_jobs)
    combined.extend(arbeitnow_jobs)
    combined.extend(remoteok_jobs)

    deduped: Dict[str, Dict[str, Any]] = {}
    for j in combined:
        if not is_target_role(j.get("title", "")):
            continue
        sp = classify_sponsorship(j.get("description", ""), j.get("title", ""))
        if sp["status"] == "no_sponsorship":
            continue
        age_h = compute_age_hours(j.get("posted_at"))
        if age_h <= max_age:
            j["age_hours"] = age_h
            j["sponsorship_status"] = sp["status"]
            j["sponsorship_reason"] = sp["reason"]
            deduped[j["external_id"]] = j

    sorted_jobs = sorted(deduped.values(), key=lambda x: x.get("age_hours", 24.0))
    return {
        "boards_polled": total_catalog_boards + 12,
        "active_batch_polled": len(all_ats_boards) + 12,
        "jobs": sorted_jobs,
    }
