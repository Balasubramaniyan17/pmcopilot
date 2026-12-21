import asyncio
import base64
import logging
import re
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, Optional, List
import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel

from app.config import (
    sanitize_user_id,
    get_user_resumes_dir,
    get_user_packets_dir,
    load_boards,
    load_runtime_settings,
    save_runtime_settings,
    mask_runtime_settings_for_client,
    load_candidate_profile,
    save_candidate_profile,
    load_uploaded_resume_state,
    save_uploaded_resume_state,
    load_user_tailored_cache,
    save_user_tailored_entry,
    clear_user_tailored_cache,
)
from app.database import (
    init_db,
    purge_expired_jobs,
    upsert_job,
    list_jobs,
    get_job,
)
from app.ats_poller import poll_all_boards, strip_html
from app.llm_tailor import (
    LLMTailorEngine,
    extract_jd_keywords_from_text,
    sanitize_company_and_title,
    extract_candidate_employers_from_sections,
)
from app.pdf_compiler import compile_modified_uploaded_resume, save_step_trace_packet
from app.notifier import notify_new_tailored_jobs
from app.resume_parser import extract_text_from_bytes, parse_uploaded_resume_structure
from app.answer_memory import (
    load_answer_memory,
    record_learned_answers,
    sync_profile_to_answer_memory,
    delete_answer_memory_item,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("pm_job_copilot")

POLL_LOCK = asyncio.Lock()

LAST_POLL: Dict[str, Any] = {
    "last_run_at": None,
    "boards_polled": 0,
    "matching_found": 0,
    "new_discovered": 0,
    "purged_expired": 0,
    "total_in_db": 0,
    "is_running": False,
}


def get_request_user_id(request: Request, user_id: Optional[str] = None) -> str:
    raw = user_id or request.headers.get("X-User-Id") or request.query_params.get("user_id") or "default"
    return sanitize_user_id(raw)


def auto_repair_existing_uploaded_resume(user_id: str = "default") -> None:
    resumes_dir = get_user_resumes_dir(user_id)
    uploaded_files = [
        f for f in resumes_dir.glob("uploaded_*")
        if f.is_file() and f.suffix.lower() in (".pdf", ".docx", ".txt", ".md")
    ]
    uploaded_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    state = load_uploaded_resume_state(user_id)
    if uploaded_files:
        newest_file = uploaded_files[0]
        if state.get("saved_path") != str(newest_file) or not state.get("raw_text"):
            raw_bytes = newest_file.read_bytes()
            text = extract_text_from_bytes(newest_file.name, raw_bytes)
            if text:
                parsed = parse_uploaded_resume_structure(newest_file.name, text, str(newest_file))
                save_uploaded_resume_state(parsed, user_id)
                return

    if state.get("raw_text"):
        re_parsed = parse_uploaded_resume_structure(
            state.get("filename") or "uploaded_resume.pdf",
            state["raw_text"],
            state.get("saved_path") or "",
        )
        save_uploaded_resume_state(re_parsed, user_id)


def compute_jd_fit_score(title: str, description: str, uploaded_resume: Dict[str, Any]) -> int:
    kws = extract_jd_keywords_from_text(title, description)
    resume_lower = (uploaded_resume.get("raw_text") or "").lower()
    if not resume_lower:
        return min(96, 80 + len(kws))
    matched = sum(1 for k in kws if k.lower() in resume_lower)
    return max(75, min(98, 78 + matched * 3))


async def fetch_jd_from_job_page_if_missing(url: str, current_desc: str) -> str:
    if current_desc and len(current_desc) > 900 and "first name" not in current_desc[:300].lower():
        return current_desc
    base_url = re.sub(r"/(application|apply)/?(\?.*)?$", "", url or "")
    if not base_url.startswith("http"):
        return current_desc
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            resp = await client.get(base_url, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200 and resp.text:
                txt = strip_html(resp.text)
                if len(txt) > 400:
                    return txt[:6000]
    except Exception:
        pass
    return current_desc


async def enrich_linkedin_description_if_needed(job_record: Dict[str, Any]) -> Dict[str, Any]:
    if job_record.get("provider") == "linkedin" and len(job_record.get("description") or "") < 200:
        ext = str(job_record.get("external_id") or "")
        jid = ext.split(":", 1)[-1]
        if jid.isdigit():
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    resp = await client.get(f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}")
                    if resp.status_code == 200 and resp.text:
                        m = re.search(r'class="[^"]*show-more-less-html__markup[^"]*"[^>]*>(.*?)</div>', resp.text, re.DOTALL)
                        if m:
                            job_record["description"] = strip_html(m.group(1))[:6000]
            except Exception:
                pass
    return job_record


def merge_user_tailored_overlay(job: Dict[str, Any], user_cache: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(job)
    overlay = user_cache.get(str(job.get("id")))
    if isinstance(overlay, dict):
        merged["pdf_path"] = overlay.get("pdf_path") or ""
        merged["packet_path"] = overlay.get("packet_path") or ""
        merged["tailored_summary"] = overlay.get("tailored_summary") or ""
        merged["tailored_bullets"] = overlay.get("tailored_bullets") or []
        merged["custom_answers"] = overlay.get("custom_answers") or {}
        merged["llm_steps"] = overlay.get("llm_steps") or {}
        merged["llm_provider_used"] = overlay.get("llm_provider_used") or ""
        merged["status"] = overlay.get("status") or merged.get("status") or "discovered"
    else:
        # Never leak another user's tailored fields from the shared DB row
        merged["pdf_path"] = ""
        merged["packet_path"] = ""
        merged["tailored_summary"] = ""
        merged["tailored_bullets"] = []
        merged["custom_answers"] = {}
        merged["llm_steps"] = {}
        merged["llm_provider_used"] = ""
    return merged


async def run_four_step_tailor_on_job(
    job_record: Dict[str, Any],
    user_id: str = "default",
    form_questions: Optional[List[str]] = None,
    form_fields: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    auto_repair_existing_uploaded_resume(user_id)
    uploaded_resume = load_uploaded_resume_state(user_id)
    candidate_profile = load_candidate_profile(user_id)
    if not uploaded_resume.get("has_resume"):
        raise HTTPException(
            status_code=400,
            detail="Please upload your base resume in Tab 2 ('2. My Profile & Base Resume') first!",
        )
    settings = load_runtime_settings(user_id)
    job_record = await enrich_linkedin_description_if_needed(dict(job_record))

    engine = LLMTailorEngine(settings)
    mod_res = await engine.modify_uploaded_resume_four_steps(
        uploaded_resume,
        job_record,
        form_questions=form_questions,
        form_fields=form_fields,
        candidate_profile=candidate_profile,
        user_id=user_id,
    )
    user_resumes_dir = get_user_resumes_dir(user_id)
    user_packets_dir = get_user_packets_dir(user_id)
    tex_path, pdf_path, page_count = compile_modified_uploaded_resume(
        job_record, mod_res, out_dir=user_resumes_dir
    )
    packet_path = save_step_trace_packet(
        job_record, mod_res, pdf_path, packets_dir=user_packets_dir
    )

    llm_steps = {
        "jd_scope": mod_res.get("jd_scope", ""),
        "extracted_keywords": mod_res.get("extracted_keywords", []),
        "modified_sections": mod_res.get("modified_sections", []),
        "employers": mod_res.get("employers", []),
    }

    entry = {
        "pdf_path": str(pdf_path),
        "packet_path": str(packet_path),
        "tailored_summary": mod_res.get("jd_scope", ""),
        "tailored_bullets": mod_res.get("tailored_bullets", []),
        "custom_answers": mod_res.get("field_answers", {}),
        "llm_steps": llm_steps,
        "llm_provider_used": mod_res.get("llm_provider_used", "uploaded_resume"),
        "status": "tailored",
    }

    updated = dict(job_record)
    updated.update(entry)
    if job_record.get("id"):
        save_user_tailored_entry(int(job_record["id"]), entry, user_id=user_id)

    updated["page_count"] = page_count
    updated["contact"] = mod_res.get("contact", uploaded_resume.get("contact", {}))
    updated["employers"] = mod_res.get("employers", [])
    return updated


async def run_poll_24h_cycle(freshness_hours: float = 72.0) -> Dict[str, Any]:
    if POLL_LOCK.locked():
        return LAST_POLL
    async with POLL_LOCK:
        LAST_POLL["is_running"] = True
        try:
            purged = purge_expired_jobs(max_age_hours=72.0)
            boards_cfg = load_boards()
            poll_res = await poll_all_boards(boards_cfg, freshness_window_hours=72.0)
            discovered = poll_res.get("jobs", [])

            new_jobs: List[Dict[str, Any]] = []
            for raw_job in reversed(discovered):
                raw_job["fit_score"] = compute_jd_fit_score(raw_job["title"], raw_job.get("description", ""), {})
                job_id, is_new = upsert_job(raw_job)
                if is_new and job_id > 0:
                    rec = get_job(job_id)
                    if rec:
                        new_jobs.append(rec)

            settings = load_runtime_settings("default")
            if new_jobs:
                await notify_new_tailored_jobs(new_jobs, settings)

            all_active = list_jobs()
            now_iso = datetime.now(timezone.utc).isoformat()
            LAST_POLL.update({
                "last_run_at": now_iso,
                "boards_polled": poll_res.get("boards_polled", 0),
                "matching_found": len(discovered),
                "new_discovered": len(new_jobs),
                "purged_expired": purged,
                "total_in_db": len(all_active),
                "is_running": False,
            })
            return LAST_POLL
        except Exception as e:
            LAST_POLL["is_running"] = False
            logger.exception("24h poll error: %s", e)
            return LAST_POLL


async def background_poller_daemon():
    await asyncio.sleep(1.5)
    while True:
        await run_poll_24h_cycle(72.0)
        settings = load_runtime_settings("default")
        interval_sec = max(60, int(settings.get("poll_interval_minutes", 10)) * 60)
        await asyncio.sleep(interval_sec)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    purge_expired_jobs(max_age_hours=72.0)
    task = asyncio.create_task(background_poller_daemon())
    yield
    task.cancel()


app = FastAPI(title="PM Job Copilot v7.0 (AWS Multi-User)", version="7.2.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
async def api_health():
    return {"status": "ok", "version": "7.2.0", "roles": ["Product Manager", "Program Manager", "Project Manager"]}


@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    dash_path = Path(__file__).resolve().parent / "dashboard.html"
    if dash_path.exists():
        return HTMLResponse(dash_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>PM Job Copilot v7.0 Running</h1>")


@app.get("/api/jobs")
async def api_list_jobs(request: Request):
    user_id = get_request_user_id(request)
    purge_expired_jobs(max_age_hours=72.0)
    user_cache = load_user_tailored_cache(user_id)
    uploaded_resume = load_uploaded_resume_state(user_id)
    jobs = []
    for j in list_jobs():
        merged = merge_user_tailored_overlay(j, user_cache)
        if uploaded_resume.get("has_resume"):
            merged["fit_score"] = compute_jd_fit_score(merged["title"], merged.get("description", ""), uploaded_resume)
        jobs.append(merged)
    return jobs


@app.get("/api/poll/status")
async def api_poll_status(request: Request):
    user_id = get_request_user_id(request)
    settings = load_runtime_settings(user_id)
    purged = purge_expired_jobs(max_age_hours=72.0)
    total_db = len(list_jobs())
    return {
        **LAST_POLL,
        "user_id": user_id,
        "purged_expired": LAST_POLL.get("purged_expired", 0) + purged,
        "total_in_db": total_db,
        "memory_count": len(load_answer_memory(user_id)),
        "poll_interval_minutes": settings.get("poll_interval_minutes", 10),
        "freshness_window_hours": 72,
        "llm_configured": LLMTailorEngine(settings).is_configured(),
        "llm_provider": settings.get("llm_provider", "openai"),
        "llm_model": settings.get("llm_model", "gpt-4o-mini"),
    }


@app.post("/api/poll")
async def api_trigger_poll(freshness_hours: float = Query(default=72.0)):
    return await run_poll_24h_cycle(freshness_hours=72.0)


@app.post("/api/jobs/{job_id}/retailor")
async def api_retailor_job(job_id: int, request: Request):
    user_id = get_request_user_id(request)
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
    updated = await run_four_step_tailor_on_job(job, user_id=user_id)
    return {"status": "tailored", "job": updated}


@app.post("/api/jobs/{job_id}/open-for-extension")
async def api_open_job_in_normal_chrome(job_id: int, request: Request):
    user_id = get_request_user_id(request)
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job #{job_id} not found.")
    uploaded_resume = load_uploaded_resume_state(user_id)
    if uploaded_resume.get("has_resume"):
        try:
            job = await run_four_step_tailor_on_job(job, user_id=user_id)
        except Exception as e:
            logger.warning("Pre-open tailor note: %s", e)

    host = (request.url.hostname or "").lower()
    if sys.platform == "darwin" and host in ("127.0.0.1", "localhost"):
        subprocess.Popen(["open", "-a", "Google Chrome", job["url"]])
    return {"status": "ready", "url": job["url"], "job": job}


@app.get("/api/jobs/{job_id}/pdf")
async def api_get_job_pdf(job_id: int, request: Request, user_id: Optional[str] = Query(default=None)):
    uid = get_request_user_id(request, user_id=user_id)
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    user_cache = load_user_tailored_cache(uid)
    job = merge_user_tailored_overlay(job, user_cache)
    uploaded_state = load_uploaded_resume_state(uid)
    resume_saved_path = Path(uploaded_state.get("saved_path") or "")
    pdf_p = Path(job["pdf_path"]) if job.get("pdf_path") else None
    needs_retailor = (
        not pdf_p
        or not pdf_p.exists()
        or (resume_saved_path.exists() and pdf_p.stat().st_mtime < resume_saved_path.stat().st_mtime)
    )
    if needs_retailor:
        job = await run_four_step_tailor_on_job(job, user_id=uid)
    return FileResponse(job["pdf_path"], media_type="application/pdf", filename=Path(job["pdf_path"]).name)


class ResumeUploadPayload(BaseModel):
    filename: str
    content_base64: str


@app.post("/api/profile/upload-resume")
async def api_upload_resume(payload: ResumeUploadPayload, request: Request):
    user_id = get_request_user_id(request)
    raw_bytes = base64.b64decode(payload.content_base64)
    safe_name = Path(payload.filename).name
    user_resumes_dir = get_user_resumes_dir(user_id)

    for old_f in user_resumes_dir.glob("*"):
        if old_f.is_file():
            try:
                old_f.unlink()
            except Exception:
                pass

    dest_path = user_resumes_dir / f"uploaded_base_{safe_name}"
    dest_path.write_bytes(raw_bytes)

    extracted_text = extract_text_from_bytes(safe_name, raw_bytes)
    parsed_state = parse_uploaded_resume_structure(safe_name, extracted_text, str(dest_path))
    save_uploaded_resume_state(parsed_state, user_id)

    # Pre-populate empty fields in candidate_profile from parsed resume contact header
    parsed_contact = parsed_state.get("contact") or {}
    current_prof = load_candidate_profile(user_id)
    autofill_updates = {}
    for pk, ck in [
        ("full_name", "name"),
        ("first_name", "first_name"),
        ("last_name", "last_name"),
        ("email", "email"),
        ("phone", "phone"),
        ("location", "location"),
        ("linkedin", "linkedin"),
        ("github", "github"),
    ]:
        if not current_prof.get(pk) and parsed_contact.get(ck):
            autofill_updates[pk] = parsed_contact[ck]
    if autofill_updates:
        saved_prof = save_candidate_profile(autofill_updates, user_id)
        sync_profile_to_answer_memory(saved_prof, user_id)

    invalidated_jobs = clear_user_tailored_cache(user_id)
    employers = extract_candidate_employers_from_sections(parsed_state.get("sections") or [])
    logger.info("📄 [USER %s RESUME UPLOADED] %s | Employers: %s | Cleared %d cached PDFs", user_id, safe_name, employers, invalidated_jobs)

    return {
        "status": "uploaded",
        "user_id": user_id,
        "extracted_chars": len(parsed_state.get("raw_text", "")),
        "detected_employers": employers,
        "invalidated_cached_pdfs": invalidated_jobs,
        "uploaded_resume": parsed_state,
        "candidate_profile": load_candidate_profile(user_id),
    }


@app.get("/api/profile/details")
async def api_get_profile_details(request: Request):
    user_id = get_request_user_id(request)
    return {"user_id": user_id, "profile": load_candidate_profile(user_id)}


@app.post("/api/profile/details")
async def api_save_profile_details(payload: Dict[str, Any], request: Request):
    user_id = get_request_user_id(request)
    saved = save_candidate_profile(payload, user_id)
    sync_res = sync_profile_to_answer_memory(saved, user_id)
    return {
        "status": "saved",
        "user_id": user_id,
        "profile": saved,
        "memory_synced": sync_res.get("total", 0),
    }


@app.get("/api/profile")
async def api_get_profile(request: Request):
    user_id = get_request_user_id(request)
    auto_repair_existing_uploaded_resume(user_id)
    state = load_uploaded_resume_state(user_id)
    return {
        "user_id": user_id,
        "candidate_profile": load_candidate_profile(user_id),
        "uploaded_resume": state,
        "detected_employers": extract_candidate_employers_from_sections(state.get("sections") or []),
        "answer_memory": load_answer_memory(user_id),
    }


@app.get("/api/memory")
async def api_get_memory(request: Request):
    user_id = get_request_user_id(request)
    return {"user_id": user_id, "items": load_answer_memory(user_id)}


class DeleteMemoryPayload(BaseModel):
    question: str


@app.post("/api/memory/delete")
async def api_delete_memory(payload: DeleteMemoryPayload, request: Request):
    user_id = get_request_user_id(request)
    return delete_answer_memory_item(payload.question, user_id=user_id)


class LearnAnswersPayload(BaseModel):
    pairs: List[Dict[str, str]]


@app.post("/api/extension/learn-answers")
async def api_extension_learn_answers(payload: LearnAnswersPayload, request: Request):
    user_id = get_request_user_id(request)
    res = record_learned_answers(payload.pairs, user_id=user_id, source="learned")
    for p in payload.pairs:
        logger.info("🧠 [USER %s LEARNED] Q: %r -> A: %r", user_id, p.get("question"), p.get("answer"))
    return res


@app.get("/api/settings")
async def api_get_settings(request: Request):
    user_id = get_request_user_id(request)
    return mask_runtime_settings_for_client(load_runtime_settings(user_id))


@app.post("/api/settings")
async def api_update_settings(payload: Dict[str, Any], request: Request):
    user_id = get_request_user_id(request)
    cleaned = {}
    for k, v in payload.items():
        if k in ("openai_api_key", "anthropic_api_key", "telegram_bot_token") and not str(v or "").strip():
            continue
        cleaned[k] = v
    saved = save_runtime_settings(cleaned, user_id)
    return {
        "status": "saved",
        "user_id": user_id,
        "llm_configured": LLMTailorEngine(saved).is_configured(),
        "settings": mask_runtime_settings_for_client(saved),
    }


@app.post("/api/notify/test")
async def api_test_notification(request: Request):
    user_id = get_request_user_id(request)
    settings = load_runtime_settings(user_id)
    sample = [{
        "company": "Stripe",
        "title": "Senior Product Manager (24h Feed Test)",
        "provider": "linkedin",
        "url": "https://www.linkedin.com/jobs",
    }]
    return await notify_new_tailored_jobs(sample, settings)


class ExtensionTailorRequest(BaseModel):
    url: str
    title: str = ""
    company: str = ""
    description: str = ""
    form_questions: List[str] = []
    form_fields: List[Dict[str, Any]] = []


@app.post("/api/extension/tailor-and-fill")
async def api_extension_tailor_and_fill(req: ExtensionTailorRequest, request: Request):
    user_id = get_request_user_id(request)
    auto_repair_existing_uploaded_resume(user_id)
    uploaded_resume = load_uploaded_resume_state(user_id)
    candidate_profile = load_candidate_profile(user_id)

    live_company, live_title = sanitize_company_and_title(req.company, req.title, req.url, req.description)

    matched_job = None
    req_url_clean = (req.url or "").split("?")[0].rstrip("/")
    if req_url_clean:
        for j in list_jobs():
            j_url_clean = (j.get("url") or "").split("?")[0].rstrip("/")
            if j_url_clean and j_url_clean == req_url_clean:
                matched_job = dict(j)
                break

    if not matched_job:
        matched_job = {
            "id": 0,
            "provider": "chrome_extension",
            "company": live_company,
            "title": live_title,
            "location": candidate_profile.get("location") or uploaded_resume.get("contact", {}).get("location") or "United States",
            "url": req.url,
            "description": req.description or f"{live_title} at {live_company}",
        }
    else:
        if live_company and live_company != "Target Company":
            matched_job["company"] = live_company
        if live_title and live_title != "Product Manager":
            matched_job["title"] = live_title
        if req.description and len(req.description) > len(matched_job.get("description") or ""):
            matched_job["description"] = req.description

    # If user hasn't uploaded a resume yet, still return their Profile + Learned Answer Memory so form auto-fill works!
    if not uploaded_resume.get("has_resume"):
        return {
            "status": "profile_only",
            "company": matched_job["company"],
            "title": matched_job["title"],
            "pdf_filename": "",
            "pdf_base64": "",
            "contact": {
                "name": candidate_profile.get("full_name", ""),
                "first_name": candidate_profile.get("first_name", ""),
                "last_name": candidate_profile.get("last_name", ""),
                "email": candidate_profile.get("email", ""),
                "phone": candidate_profile.get("phone", ""),
                "location": candidate_profile.get("location", ""),
                "city": candidate_profile.get("city", ""),
                "state": candidate_profile.get("state", ""),
                "zip_code": candidate_profile.get("zip_code", ""),
                "country": candidate_profile.get("country", ""),
                "linkedin": candidate_profile.get("linkedin", ""),
                "portfolio": candidate_profile.get("portfolio", ""),
                "github": candidate_profile.get("github", ""),
                "current_company": candidate_profile.get("current_company", ""),
            },
            "candidate_profile": candidate_profile,
            "employers": [candidate_profile["current_company"]] if candidate_profile.get("current_company") else [],
            "field_answers": {},
            "answer_memory": load_answer_memory(user_id),
            "llm_steps": {},
            "tailored_summary": "",
            "llm_provider_used": "profile_memory_only",
        }

    logger.info("📋 [USER %s EXTENSION SCAN] Company=%r | Title=%r | Questions=%d", user_id, matched_job["company"], matched_job["title"], len(req.form_questions))
    matched_job["description"] = await fetch_jd_from_job_page_if_missing(req.url, matched_job.get("description") or "")
    tailored_job = await run_four_step_tailor_on_job(
        matched_job,
        user_id=user_id,
        form_questions=req.form_questions,
        form_fields=req.form_fields,
    )
    pdf_path = Path(tailored_job["pdf_path"])
    pdf_b64 = base64.b64encode(pdf_path.read_bytes()).decode("ascii") if pdf_path.exists() else ""

    merged_contact = dict(tailored_job.get("contact", uploaded_resume.get("contact", {})))
    for ck, pk in [
        ("name", "full_name"),
        ("first_name", "first_name"),
        ("last_name", "last_name"),
        ("email", "email"),
        ("phone", "phone"),
        ("location", "location"),
        ("city", "city"),
        ("state", "state"),
        ("zip_code", "zip_code"),
        ("country", "country"),
        ("linkedin", "linkedin"),
        ("portfolio", "portfolio"),
        ("github", "github"),
        ("current_company", "current_company"),
    ]:
        if candidate_profile.get(pk):
            merged_contact[ck] = candidate_profile[pk]

    return {
        "status": "ok",
        "company": matched_job["company"],
        "title": matched_job["title"],
        "pdf_filename": pdf_path.name,
        "pdf_base64": pdf_b64,
        "contact": merged_contact,
        "candidate_profile": candidate_profile,
        "employers": tailored_job.get("employers", []),
        "field_answers": tailored_job.get("custom_answers", {}),
        "answer_memory": load_answer_memory(user_id),
        "llm_steps": tailored_job.get("llm_steps", {}),
        "tailored_summary": tailored_job.get("tailored_summary", ""),
        "llm_provider_used": tailored_job.get("llm_provider_used", ""),
    }


@app.get("/api/resumes")
async def api_list_saved_resumes(request: Request):
    user_id = get_request_user_id(request)
    resumes_dir = get_user_resumes_dir(user_id)
    packets_dir = get_user_packets_dir(user_id)
    tailored_cache = load_user_tailored_cache(user_id)

    # Index cached job metadata by PDF filename
    meta_by_filename: Dict[str, Dict[str, Any]] = {}
    for jid_str, entry in (tailored_cache or {}).items():
        if not isinstance(entry, dict):
            continue
        p_str = entry.get("pdf_path") or ""
        if p_str:
            fname = Path(p_str).name
            job_rec = get_job(int(jid_str)) if jid_str.isdigit() else None
            meta_by_filename[fname] = {
                "job_id": int(jid_str) if jid_str.isdigit() else 0,
                "company": (job_rec or {}).get("company") or "",
                "title": (job_rec or {}).get("title") or "",
                "extracted_keywords": ((entry.get("llm_steps") or {}).get("extracted_keywords") or [])[:8],
                "llm_provider_used": entry.get("llm_provider_used") or "",
            }

    items: List[Dict[str, Any]] = []
    pdfs = [
        f for f in resumes_dir.glob("*.pdf")
        if f.is_file() and not f.name.startswith("uploaded_base_")
    ]
    pdfs.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    for pdf_file in pdfs:
        st = pdf_file.stat()
        meta = dict(meta_by_filename.get(pdf_file.name) or {})
        # Fallback: parse trace packet if generated via extension (id=0)
        if not meta.get("company"):
            trace_file = packets_dir / f"{pdf_file.stem}_trace.md"
            if trace_file.exists():
                txt = trace_file.read_text(encoding="utf-8", errors="ignore")
                m_c = re.search(r"\*\*Company\*\*:\s*(.+)", txt)
                m_r = re.search(r"\*\*Role\*\*:\s*(.+)", txt)
                m_k = re.search(r"\*\*Step 2 \(Extracted Keywords\)\*\*:\s*(.+)", txt)
                if m_c:
                    meta["company"] = m_c.group(1).strip()
                if m_r:
                    meta["title"] = m_r.group(1).strip()
                if m_k:
                    meta["extracted_keywords"] = [k.strip() for k in m_k.group(1).split(",") if k.strip()][:8]

        items.append({
            "filename": pdf_file.name,
            "company": meta.get("company") or "Tailored Resume",
            "title": meta.get("title") or pdf_file.stem.replace("_", " ").title(),
            "extracted_keywords": meta.get("extracted_keywords") or [],
            "size_kb": round(st.st_size / 1024.0, 1),
            "created_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            "view_url": f"/api/resumes/{pdf_file.name}?user_id={user_id}",
            "download_url": f"/api/resumes/{pdf_file.name}?user_id={user_id}&download=1",
        })

    return {"user_id": user_id, "count": len(items), "resumes": items}


@app.get("/api/resumes/{filename}")
async def api_get_saved_resume(
    filename: str,
    request: Request,
    user_id: Optional[str] = Query(default=None),
    download: int = Query(default=0),
):
    uid = get_request_user_id(request, user_id=user_id)
    safe_name = Path(filename).name
    if not safe_name.lower().endswith(".pdf") or safe_name.startswith("uploaded_base_"):
        raise HTTPException(status_code=400, detail="Invalid resume filename.")
    target = get_user_resumes_dir(uid) / safe_name
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Saved resume not found.")
    headers = {}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    else:
        headers["Content-Disposition"] = f'inline; filename="{safe_name}"'
    return FileResponse(str(target), media_type="application/pdf", headers=headers)


@app.delete("/api/resumes/{filename}")
async def api_delete_saved_resume(filename: str, request: Request):
    uid = get_request_user_id(request)
    safe_name = Path(filename).name
    if not safe_name.lower().endswith(".pdf") or safe_name.startswith("uploaded_base_"):
        raise HTTPException(status_code=400, detail="Invalid resume filename.")
    target = get_user_resumes_dir(uid) / safe_name
    if target.exists() and target.is_file():
        target.unlink()
    trace_file = get_user_packets_dir(uid) / f"{target.stem}_trace.md"
    if trace_file.exists():
        trace_file.unlink()
    return {"status": "deleted", "filename": safe_name}
