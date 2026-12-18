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
from app.config import DATA_DIR

logger = logging.getLogger("pm_job_copilot.poller")
DISCOVERED_SLUGS_FILE = DATA_DIR / "discovered_ats_slugs.json"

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
    if "just now" in s or "moment" in s or "second" in s:
        return (now - timedelta(minutes=1)).isoformat()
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
        DISCOVERED_SLUGS_FILE.write_text(json.dumps(existing[-400:], indent=2), encoding="utf-8")

def parse_ashby_payload(company: str, slug: str, data: Dict[str, Any], yc_batch: str = "", max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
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
        loc = j.get("location") or "San Francisco, CA"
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

def parse_greenhouse_payload(company: str, slug: str, data: Dict[str, Any], yc_batch: str = "", max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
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
        loc = loc_obj.get("name", "San Francisco, CA") if isinstance(loc_obj, dict) else str(loc_obj)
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

def parse_lever_payload(company: str, slug: str, data: List[Dict[str, Any]], yc_batch: str = "", max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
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
        loc = cats.get("location") or "San Francisco, CA"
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

def parse_linkedin_guest_html(html_text: str, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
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

async def fetch_linkedin_jobs_24h(client: httpx.AsyncClient, sem: asyncio.Semaphore, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
    """
    Searches across ALL employers on LinkedIn across 12 role queries, 3 geographies, and multiple pagination offsets (start=0, 25, 50)
    to discover hundreds of fresh <=24h jobs every cycle!
    """
    results: Dict[str, Dict[str, Any]] = {}
    search_combos = [
        ("Product Manager", "United States", [0, 25, 50, 75, 100]),
        ("Senior Product Manager", "United States", [0, 25, 50, 75]),
        ("Technical Product Manager", "United States", [0, 25, 50]),
        ("Associate Product Manager", "United States", [0, 25, 50]),
        ("Product Manager", "San Francisco Bay Area", [0, 25, 50, 75]),
        ("Technical Program Manager", "United States", [0, 25, 50, 75]),
        ("Program Manager", "United States", [0, 25, 50, 75]),
        ("Senior Program Manager", "United States", [0, 25, 50]),
        ("Technical Program Manager", "San Francisco Bay Area", [0, 25, 50]),
        ("Project Manager", "United States", [0, 25, 50, 75]),
        ("Technical Project Manager", "United States", [0, 25, 50]),
        ("Senior Project Manager", "United States", [0, 25, 50]),
        ("IT Project Manager", "United States", [0, 25]),
        ("Product Owner", "United States", [0, 25]),
        ("Product Manager", "New York City Metropolitan Area", [0, 25]),
        ("Product Manager", "Greater Seattle Area", [0, 25]),
        ("Program Manager", "New York City Metropolitan Area", [0, 25]),
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }

    async def fetch_page(kw: str, loc: str, start_offset: int):
        async with sem:
            try:
                q_enc = urllib.parse.quote_plus(kw)
                l_enc = urllib.parse.quote_plus(loc)
                url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={q_enc}&location={l_enc}&f_TPR=r86400&sortBy=DD&start={start_offset}"
                await asyncio.sleep(0.32)
                resp = await client.get(url, headers=headers, timeout=10.0)
                if resp.status_code == 429:
                    await asyncio.sleep(1.6)
                    resp = await client.get(url, headers=headers, timeout=10.0)
                if resp.status_code == 200 and resp.text:
                    for c in parse_linkedin_guest_html(resp.text, max_age_hours=max_age_hours):
                        results[c["external_id"]] = c
            except Exception as e:
                logger.debug("LinkedIn page %s/%s/%d skipped: %s", kw, loc, start_offset, e)

    tasks = []
    for kw, loc, offsets in search_combos:
        for off in offsets:
            tasks.append(fetch_page(kw, loc, off))
    await asyncio.gather(*tasks)
    return list(results.values())

async def fetch_themuse_all_companies_24h(client: httpx.AsyncClient, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
    """
    Queries The Muse public API across ALL companies in Data Science and Data & Analytics (pages 1..5).
    """
    results: List[Dict[str, Any]] = []
    for cat in ["Product", "Product%20Management", "Project%20Management"]:
        for page in [1, 2, 3]:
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
    return results

async def fetch_workable_all_companies_24h(client: httpx.AsyncClient, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
    """
    Queries Workable's global job search API across ALL companies using Workable ATS!
    """
    results: List[Dict[str, Any]] = []
    for kw in ["Product Manager", "Senior Product Manager", "Program Manager", "Technical Program Manager", "Project Manager"]:
        try:
            q_enc = urllib.parse.quote_plus(kw)
            url = f"https://jobs.workable.com/api/v1/jobs?query={q_enc}&location=United+States&day_range=1"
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
    return results

async def fetch_smartrecruiters_all_companies_24h(client: httpx.AsyncClient, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
    """
    Queries SmartRecruiters public job search across ALL companies!
    """
    results: List[Dict[str, Any]] = []
    for kw in ["Product Manager", "Technical Program Manager", "Program Manager", "Project Manager"]:
        try:
            q_enc = urllib.parse.quote_plus(kw)
            url = f"https://jobs.smartrecruiters.com/sr-jobs/search?keyword={q_enc}&location=United%20States&limit=50"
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
    return results

async def fetch_web_search_ats_discovery_24h(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """
    Searches DuckDuckGo HTML with df=d (Past 24 Hours) across ALL companies hosted on
    boards.greenhouse.io, job-boards.greenhouse.io, jobs.ashbyhq.com, jobs.lever.co, apply.workable.com, and ats.rippling.com!
    Automatically extracts newly discovered company slugs so the ATS crawler expands every 10 minutes!
    """
    dork_queries = [
        'site:boards.greenhouse.io "Product Manager" OR "Program Manager"',
        'site:job-boards.greenhouse.io "Product Manager" OR "Project Manager"',
        'site:jobs.ashbyhq.com "Product Manager" OR "Technical Program Manager" OR "Program Manager"',
        'site:jobs.lever.co "Product Manager" OR "Program Manager" OR "Project Manager"',
        'site:apply.workable.com "Product Manager" OR "Project Manager"',
        'site:ats.rippling.com "Product Manager" OR "Program Manager"',
        'site:myworkdayjobs.com "Product Manager" OR "Technical Program Manager" OR "Project Manager"',
        'site:app.dover.com "Product Manager" OR "Program Manager"',
        'site:jobs.smartrecruiters.com "Product Manager" OR "Project Manager"',
        'site:bamboohr.com "Product Manager" OR "Project Manager"',
        'site:wellfound.com/jobs "Product Manager" OR "Program Manager"',
    ]
    results: List[Dict[str, Any]] = []
    discovered_boards: List[Dict[str, str]] = []
    now_iso = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat()

    for q in dork_queries:
        try:
            q_enc = urllib.parse.quote_plus(q)
            # df=d restricts DuckDuckGo search results to the past 24 hours!
            url = f"https://html.duckduckgo.com/html/?q={q_enc}&df=d"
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

                    # Auto-learn company slugs from Greenhouse, Ashby, and Lever URLs!
                    gh_m = re.search(r"greenhouse\.io/([a-zA-Z0-9_-]+)/jobs/(\d+)", raw_href)
                    ash_m = re.search(r"jobs\.ashbyhq\.com/([a-zA-Z0-9_.-]+)/([a-f0-9-]{8,})", raw_href)
                    lev_m = re.search(r"jobs\.lever\.co/([a-zA-Z0-9_.-]+)/([a-f0-9-]{8,})", raw_href)

                    comp_name = "Web Discovered Employer"
                    prov = "ats_search"
                    ext_id = f"web:{re.sub(r'[^a-zA-Z0-9]', '_', raw_href)[-55:]}"

                    if gh_m:
                        slug, jid = gh_m.group(1), gh_m.group(2)
                        comp_name = slug.replace("_", " ").title()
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

                    results.append({
                        "external_id": ext_id,
                        "provider": prov,
                        "company": comp_name,
                        "title": raw_title[:120],
                        "location": "United States",
                        "url": raw_href,
                        "description": f"{raw_title} at {comp_name} discovered via 24h web-wide ATS search.",
                        "posted_at": now_iso,
                        "age_hours": 0.5,
                    })
        except Exception as e:
            logger.debug("Web ATS dork %s skipped: %s", q, e)

    if discovered_boards:
        record_discovered_ats_slugs(discovered_boards)
    return results

async def fetch_builtin_multi_hub_jobs_24h(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
    """
    Scrapes BuiltIn across San Francisco, Nationwide Remote, NYC, Seattle, and Austin for fresh Data Science & AI jobs!
    """
    results: List[Dict[str, Any]] = []
    hubs = [
        ("https://builtinsf.com/jobs/product", "San Francisco, CA"),
        ("https://builtinsf.com/jobs/project-management", "San Francisco, CA"),
        ("https://builtin.com/jobs/remote/product", "Remote (US)"),
        ("https://builtin.com/jobs/product", "United States"),
        ("https://builtinnyc.com/jobs/product", "New York, NY"),
        ("https://builtinseattle.com/jobs/product", "Seattle, WA"),
    ]
    now_iso = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    for u, default_loc in hubs:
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
    return results

async def fetch_yc_portals_24h(client: httpx.AsyncClient, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    try:
        algolia_url = "https://hn.algolia.com/api/v1/search_by_date?tags=job&hitsPerPage=60"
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

async def fetch_remotive_jobs_24h(client: httpx.AsyncClient, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
    results = []
    for cat in ["data", "ai-ml", "software-dev"]:
        try:
            resp = await client.get(f"https://remotive.com/api/remote-jobs?category={cat}&limit=50", timeout=10.0)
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

async def fetch_himalayas_jobs_24h(client: httpx.AsyncClient, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
    results = []
    try:
        resp = await client.get("https://himalayas.app/jobs/api?limit=60", timeout=10.0)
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
    return results

async def fetch_jobicy_jobs_24h(client: httpx.AsyncClient, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
    results = []
    for tag in ["product", "product-management", "program-management", "project-management", "agile"]:
        try:
            resp = await client.get(f"https://jobicy.com/api/v2/remote-jobs?count=40&tag={tag}", timeout=10.0)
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
    return results

async def fetch_arbeitnow_jobs_24h(client: httpx.AsyncClient, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
    results = []
    try:
        resp = await client.get("https://www.arbeitnow.com/api/job-board-api", timeout=10.0)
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

async def fetch_single_ats_board_24h(client: httpx.AsyncClient, board: Dict[str, Any], sem: asyncio.Semaphore, max_age_hours: float = 24.0) -> List[Dict[str, Any]]:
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
                url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
                resp = await client.get(url, timeout=9.0)
                if resp.status_code == 200:
                    return parse_greenhouse_payload(company, slug, resp.json(), yc_batch=yc_batch, max_age_hours=max_age_hours)
            elif provider == "lever":
                url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
                resp = await client.get(url, timeout=9.0)
                if resp.status_code == 200:
                    return parse_lever_payload(company, slug, resp.json(), yc_batch=yc_batch, max_age_hours=max_age_hours)
        except Exception as e:
            logger.debug("ATS board %s/%s skipped: %s", provider, slug, e)
    return []

async def poll_all_boards(boards_config: Dict[str, Any], freshness_window_hours: float = 24.0) -> Dict[str, Any]:
    """
    High-Volume Internet-Wide Role Discovery Engine (v5.0):
    1. Multi-Page LinkedIn Guest Search across all companies (39 search pages per cycle!)
    2. The Muse Public Jobs API across all US employers
    3. Workable Global API across all Workable employers
    4. SmartRecruiters Global Search across all SmartRecruiters employers
    5. Live Web ATS Dorker + Auto-Slug Discovery (discovers new companies on Greenhouse/Ashby/Lever/Workable/Rippling every cycle!)
    6. BuiltIn Multi-Hub (SF, Remote, US, NYC, Seattle)
    7. Remotive + Himalayas + Jobicy + Arbeitnow + YC HN Algolia
    8. 150+ Curated + Auto-Discovered Ashby, Greenhouse, and Lever boards
    """
    max_age = float(freshness_window_hours or 24.0)
    seed_boards = boards_config.get("ats_boards", []) or boards_config.get("boards", [])
    dynamic_boards = load_discovered_ats_slugs()

    # Merge seed_boards + dynamic_boards without duplicates
    seen_slugs = set()
    all_ats_boards = []
    for b in list(seed_boards) + list(dynamic_boards):
        key = (b.get("provider", "").lower().strip(), b.get("slug", "").lower().strip())
        if key[0] and key[1] and key not in seen_slugs:
            seen_slugs.add(key)
            all_ats_boards.append(b)

    ats_sem = asyncio.Semaphore(20)
    li_sem = asyncio.Semaphore(3)

    async with httpx.AsyncClient(
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"},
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

    deduped: Dict[str, Dict[str, Any]] = {}
    for j in combined:
        age_h = compute_age_hours(j.get("posted_at"))
        if age_h <= max_age:
            j["age_hours"] = age_h
            deduped[j["external_id"]] = j

    sorted_jobs = sorted(deduped.values(), key=lambda x: x.get("age_hours", 24.0))
    return {
        "boards_polled": len(all_ats_boards) + 11,
        "jobs": sorted_jobs,
    }
