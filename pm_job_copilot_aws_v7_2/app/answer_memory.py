import json
import re
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from app.config import get_user_answer_memory_file

# Profile field -> canonical application question label
PROFILE_TO_QUESTION_MAP = [
    ("first_name", "First Name"),
    ("last_name", "Last Name"),
    ("full_name", "Full Legal Name"),
    ("email", "Email Address"),
    ("phone", "Phone Number"),
    ("location", "Current City / Location"),
    ("city", "City"),
    ("state", "State / Province"),
    ("zip_code", "Postal / Zip Code"),
    ("country", "Which country are you currently based in?"),
    ("linkedin", "LinkedIn Profile URL"),
    ("portfolio", "Website / Portfolio URL"),
    ("github", "GitHub URL"),
    ("current_company", "Current Company / Employer"),
    ("current_title", "Current Job Title"),
    ("years_experience", "How many years of experience do you have?"),
    ("authorized_to_work", "Are you legally authorized to work in the United States?"),
    ("require_sponsorship", "Will you now or in the future require sponsorship for employment visa status?"),
    ("visa_status", "What sponsorship or visa status do you currently have or require?"),
    ("relocate_or_onsite", "Are you willing to relocate or work in-person / hybrid?"),
    ("desired_salary", "What are your desired salary / compensation expectations?"),
    ("notice_period", "When can you start / what is your notice period?"),
    ("education_school", "University / School Name"),
    ("education_degree", "Highest Degree / Education"),
    ("education_grad_year", "Graduation Year"),
    ("pronouns", "Pronouns"),
    ("how_did_you_hear", "How did you hear about this position?"),
    ("gender", "Gender"),
    ("hispanic_latino", "Are you Hispanic/Latino?"),
    ("race_ethnicity", "Race / Ethnicity"),
    ("veteran_status", "Veteran Status"),
    ("disability_status", "Disability Status"),
]


def normalize_q(text: str) -> str:
    s = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    return re.sub(r"\s+", " ", s).strip()


def load_answer_memory(user_id: Optional[str] = "default") -> List[Dict[str, Any]]:
    mem_file = get_user_answer_memory_file(user_id)
    if not mem_file.exists():
        save_answer_memory([], user_id=user_id)
        return []
    try:
        data = json.loads(mem_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def save_answer_memory(items: List[Dict[str, Any]], user_id: Optional[str] = "default") -> List[Dict[str, Any]]:
    mem_file = get_user_answer_memory_file(user_id)
    mem_file.write_text(json.dumps(items, indent=2), encoding="utf-8")
    return items


def record_learned_answers(
    pairs: List[Dict[str, str]],
    user_id: Optional[str] = "default",
    source: str = "learned",
) -> Dict[str, Any]:
    items = load_answer_memory(user_id=user_id)
    now = datetime.now(timezone.utc).isoformat()
    added = 0
    updated = 0
    for p in pairs:
        q = (p.get("question") or "").strip()
        a = (p.get("answer") or "").strip()
        ft = (p.get("field_type") or "text").strip()
        if not q or not a or len(q) < 2:
            continue
        q_norm = normalize_q(q)
        if not q_norm or q_norm in ("search", "filter", "password", "confirm password"):
            continue
        found = False
        for item in items:
            if normalize_q(item.get("question", "")) == q_norm:
                if item.get("answer") != a:
                    item["answer"] = a
                    item["updated_at"] = now
                    item["source"] = source
                    updated += 1
                found = True
                break
        if not found:
            items.insert(0, {
                "question": q[:220],
                "answer": a[:1500],
                "field_type": ft,
                "source": source,
                "updated_at": now,
            })
            added += 1
    save_answer_memory(items, user_id=user_id)
    return {"added": added, "updated": updated, "total": len(items), "items": items}


def sync_profile_to_answer_memory(profile: Dict[str, Any], user_id: Optional[str] = "default") -> Dict[str, Any]:
    pairs: List[Dict[str, str]] = []
    for field_key, q_label in PROFILE_TO_QUESTION_MAP:
        val = str(profile.get(field_key) or "").strip()
        if val:
            pairs.append({"question": q_label, "answer": val, "field_type": "profile"})
    return record_learned_answers(pairs, user_id=user_id, source="profile_form")


def delete_answer_memory_item(question: str, user_id: Optional[str] = "default") -> Dict[str, Any]:
    target = normalize_q(question)
    items = load_answer_memory(user_id=user_id)
    kept = [it for it in items if normalize_q(it.get("question", "")) != target]
    save_answer_memory(kept, user_id=user_id)
    return {"deleted": len(items) - len(kept), "total": len(kept), "items": kept}


def match_saved_answer_for_question(
    question_text: str,
    user_id: Optional[str] = "default",
    options: Optional[List[str]] = None,
) -> Optional[str]:
    q_norm = normalize_q(question_text)
    if not q_norm:
        return None
    items = load_answer_memory(user_id=user_id)
    # 1. Exact normalized match
    for it in items:
        if normalize_q(it.get("question", "")) == q_norm:
            return it.get("answer")
    # 2. Substring or high token overlap match
    q_tokens = set(q_norm.split())
    best_ans = None
    best_score = 0.0
    for it in items:
        k_norm = normalize_q(it.get("question", ""))
        if not k_norm:
            continue
        if len(q_norm) > 10 and (k_norm in q_norm or q_norm in k_norm):
            return it.get("answer")
        k_tokens = set(k_norm.split())
        if not k_tokens or not q_tokens:
            continue
        overlap = len(q_tokens & k_tokens) / max(1, min(len(q_tokens), len(k_tokens)))
        if overlap > best_score:
            best_score = overlap
            best_ans = it.get("answer")
    ans = best_ans if best_score >= 0.72 else None
    if ans and options:
        s_norm = normalize_q(ans)
        for opt in options:
            if normalize_q(opt) == s_norm:
                return opt
        for opt in options:
            o_norm = normalize_q(opt)
            if o_norm and (s_norm in o_norm or o_norm in s_norm):
                return opt
    return ans


def choose_best_option_for_question(
    question_text: str,
    options: Optional[List[str]] = None,
    user_id: Optional[str] = "default",
) -> Optional[str]:
    if not options:
        return None
    saved = match_saved_answer_for_question(question_text, user_id=user_id, options=None)
    if not saved:
        return None
    s_norm = normalize_q(saved)
    if not s_norm:
        return None
    for opt in options:
        if normalize_q(opt) == s_norm:
            return opt
    for opt in options:
        o_norm = normalize_q(opt)
        if o_norm and (s_norm in o_norm or o_norm in s_norm):
            return opt
    s_tokens = set(s_norm.split())
    best_opt = None
    best_score = 0.0
    for opt in options:
        o_tokens = set(normalize_q(opt).split())
        if not o_tokens:
            continue
        score = len(s_tokens & o_tokens) / max(1, min(len(s_tokens), len(o_tokens)))
        if score > best_score:
            best_score = score
            best_opt = opt
    return best_opt if best_score >= 0.6 else None
