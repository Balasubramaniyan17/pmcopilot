import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Optional
import yaml

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
USERS_DIR = DATA_DIR / "users"
ARTIFACTS_DIR = BASE_DIR / "artifacts"
RESUMES_DIR = ARTIFACTS_DIR / "resumes"
PACKETS_DIR = ARTIFACTS_DIR / "packets"
CONFIG_DIR = BASE_DIR / "config"
DB_PATH = DATA_DIR / "copilot_state.sqlite3"
BOARDS_FILE = CONFIG_DIR / "job_boards.yaml"

for _d in (DATA_DIR, USERS_DIR, ARTIFACTS_DIR, RESUMES_DIR, PACKETS_DIR, CONFIG_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def sanitize_user_id(user_id: Optional[str]) -> str:
    raw = str(user_id or "default").strip().lower()
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", raw).strip("_")
    return (cleaned[:64] or "default")


def get_user_dir(user_id: Optional[str] = "default") -> Path:
    d = USERS_DIR / sanitize_user_id(user_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_user_resumes_dir(user_id: Optional[str] = "default") -> Path:
    d = get_user_dir(user_id) / "resumes"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_user_packets_dir(user_id: Optional[str] = "default") -> Path:
    d = get_user_dir(user_id) / "packets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_user_settings_file(user_id: Optional[str] = "default") -> Path:
    return get_user_dir(user_id) / "runtime_settings.json"


def get_user_resume_state_file(user_id: Optional[str] = "default") -> Path:
    return get_user_dir(user_id) / "parsed_uploaded_resume.json"


def get_user_profile_file(user_id: Optional[str] = "default") -> Path:
    return get_user_dir(user_id) / "candidate_profile.json"


def get_user_answer_memory_file(user_id: Optional[str] = "default") -> Path:
    return get_user_dir(user_id) / "answer_memory.json"


def get_user_tailored_cache_file(user_id: Optional[str] = "default") -> Path:
    return get_user_dir(user_id) / "tailored_jobs.json"


DEFAULT_SETTINGS: Dict[str, Any] = {
    "llm_provider": "openai",
    "llm_model": "gpt-4o-mini",
    "openai_api_key": "",
    "anthropic_api_key": "",
    "poll_interval_minutes": 10,
    "freshness_window_hours": 72,
    "telegram_bot_token": "",
    "telegram_chat_id": "",
}

DEFAULT_CANDIDATE_PROFILE: Dict[str, Any] = {
    "first_name": "",
    "last_name": "",
    "full_name": "",
    "email": "",
    "phone": "",
    "location": "",
    "city": "",
    "state": "",
    "zip_code": "",
    "country": "United States",
    "linkedin": "",
    "portfolio": "",
    "github": "",
    "current_company": "",
    "current_title": "",
    "years_experience": "",
    "authorized_to_work": "",
    "require_sponsorship": "",
    "visa_status": "",
    "relocate_or_onsite": "",
    "desired_salary": "",
    "notice_period": "",
    "education_school": "",
    "education_degree": "",
    "education_grad_year": "",
    "pronouns": "",
    "how_did_you_hear": "LinkedIn",
    "gender": "",
    "hispanic_latino": "",
    "race_ethnicity": "",
    "veteran_status": "",
    "disability_status": "",
}


def load_runtime_settings(user_id: Optional[str] = "default") -> Dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    settings_file = get_user_settings_file(user_id)
    if settings_file.exists():
        try:
            saved = json.loads(settings_file.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                settings.update(saved)
        except Exception:
            pass
    # Optional server-level environment fallback (never overwrites a user's own key)
    if not settings.get("openai_api_key"):
        settings["openai_api_key"] = os.environ.get("OPENAI_API_KEY", "")
    if not settings.get("anthropic_api_key"):
        settings["anthropic_api_key"] = os.environ.get("ANTHROPIC_API_KEY", "")
    if not settings.get("telegram_bot_token"):
        settings["telegram_bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not settings.get("telegram_chat_id"):
        settings["telegram_chat_id"] = os.environ.get("TELEGRAM_CHAT_ID", "")
    return settings


def save_runtime_settings(updates: Dict[str, Any], user_id: Optional[str] = "default") -> Dict[str, Any]:
    current = load_runtime_settings(user_id)
    current.update({k: v for k, v in updates.items() if v is not None})
    get_user_settings_file(user_id).write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current


def mask_runtime_settings_for_client(settings: Dict[str, Any]) -> Dict[str, Any]:
    def _hint(val: str) -> str:
        s = str(val or "").strip()
        if not s:
            return ""
        if len(s) <= 8:
            return "••••"
        return f"{s[:4]}••••{s[-4:]}"

    return {
        "llm_provider": settings.get("llm_provider", "openai"),
        "llm_model": settings.get("llm_model", "gpt-4o-mini"),
        "has_openai_key": bool(str(settings.get("openai_api_key") or "").strip()),
        "openai_key_hint": _hint(settings.get("openai_api_key", "")),
        "has_anthropic_key": bool(str(settings.get("anthropic_api_key") or "").strip()),
        "anthropic_key_hint": _hint(settings.get("anthropic_api_key", "")),
        "poll_interval_minutes": settings.get("poll_interval_minutes", 10),
        "freshness_window_hours": settings.get("freshness_window_hours", 72),
        "has_telegram_token": bool(str(settings.get("telegram_bot_token") or "").strip()),
        "telegram_chat_id": settings.get("telegram_chat_id", ""),
    }


def load_candidate_profile(user_id: Optional[str] = "default") -> Dict[str, Any]:
    profile = dict(DEFAULT_CANDIDATE_PROFILE)
    pf = get_user_profile_file(user_id)
    if pf.exists():
        try:
            saved = json.loads(pf.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                profile.update({k: str(v or "").strip() for k, v in saved.items() if k in DEFAULT_CANDIDATE_PROFILE})
        except Exception:
            pass
    if not profile["full_name"] and (profile["first_name"] or profile["last_name"]):
        profile["full_name"] = f"{profile['first_name']} {profile['last_name']}".strip()
    if profile["full_name"] and not profile["first_name"]:
        parts = profile["full_name"].split()
        profile["first_name"] = parts[0]
        profile["last_name"] = " ".join(parts[1:]) if len(parts) > 1 else ""
    if not profile["location"] and (profile["city"] or profile["state"]):
        profile["location"] = ", ".join(p for p in [profile["city"], profile["state"]] if p)
    return profile


def save_candidate_profile(updates: Dict[str, Any], user_id: Optional[str] = "default") -> Dict[str, Any]:
    current = load_candidate_profile(user_id)
    for k, v in (updates or {}).items():
        if k in DEFAULT_CANDIDATE_PROFILE and v is not None:
            current[k] = str(v).strip()
    if current["first_name"] or current["last_name"]:
        current["full_name"] = f"{current['first_name']} {current['last_name']}".strip()
    elif current["full_name"]:
        parts = current["full_name"].split()
        current["first_name"] = parts[0]
        current["last_name"] = " ".join(parts[1:]) if len(parts) > 1 else ""
    if current["city"] or current["state"]:
        current["location"] = ", ".join(p for p in [current["city"], current["state"]] if p)
    get_user_profile_file(user_id).write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current


def load_uploaded_resume_state(user_id: Optional[str] = "default") -> Dict[str, Any]:
    rf = get_user_resume_state_file(user_id)
    if rf.exists():
        try:
            data = json.loads(rf.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("raw_text"):
                return data
        except Exception:
            pass
    return {
        "has_resume": False,
        "filename": "",
        "saved_path": "",
        "raw_text": "",
        "contact": {},
        "sections": [],
    }


def save_uploaded_resume_state(state: Dict[str, Any], user_id: Optional[str] = "default") -> Dict[str, Any]:
    get_user_resume_state_file(user_id).write_text(json.dumps(state, indent=2), encoding="utf-8")
    return state


def load_user_tailored_cache(user_id: Optional[str] = "default") -> Dict[str, Any]:
    cf = get_user_tailored_cache_file(user_id)
    if cf.exists():
        try:
            data = json.loads(cf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_user_tailored_entry(job_id: int, entry: Dict[str, Any], user_id: Optional[str] = "default") -> None:
    cache = load_user_tailored_cache(user_id)
    cache[str(job_id)] = entry
    get_user_tailored_cache_file(user_id).write_text(json.dumps(cache, indent=2), encoding="utf-8")


def clear_user_tailored_cache(user_id: Optional[str] = "default") -> int:
    cache = load_user_tailored_cache(user_id)
    count = len(cache)
    get_user_tailored_cache_file(user_id).write_text("{}", encoding="utf-8")
    return count


def load_boards() -> Dict[str, Any]:
    if not BOARDS_FILE.exists():
        return {"greenhouse": [], "lever": [], "ashby": []}
    with open(BOARDS_FILE, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}
