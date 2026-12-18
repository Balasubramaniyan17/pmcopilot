import sqlite3
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
from app.config import DATA_DIR
from app.ats_poller import compute_age_hours

DB_PATH = DATA_DIR / "copilot_state.sqlite3"

def get_conn(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db(db_path: Path = DB_PATH) -> None:
    conn = get_conn(db_path)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            external_id TEXT UNIQUE NOT NULL,
            provider TEXT NOT NULL,
            company TEXT NOT NULL,
            title TEXT NOT NULL,
            location TEXT,
            url TEXT NOT NULL,
            description TEXT,
            fit_score INTEGER DEFAULT 88,
            status TEXT DEFAULT 'discovered',
            pdf_path TEXT DEFAULT '',
            packet_path TEXT DEFAULT '',
            tailored_summary TEXT DEFAULT '',
            tailored_bullets_json TEXT DEFAULT '[]',
            custom_answers_json TEXT DEFAULT '{}',
            llm_steps_json TEXT DEFAULT '{}',
            llm_provider_used TEXT DEFAULT '',
            posted_at TEXT DEFAULT '',
            discovered_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS purged_jobs_log (
            external_id TEXT PRIMARY KEY,
            purged_at TEXT NOT NULL
        )
    """)
    existing_cols = {row["name"] for row in cur.execute("PRAGMA table_info(jobs)").fetchall()}
    for col_name, col_def in [
        ("posted_at", "TEXT DEFAULT ''"),
        ("tailored_summary", "TEXT DEFAULT ''"),
        ("tailored_bullets_json", "TEXT DEFAULT '[]'"),
        ("custom_answers_json", "TEXT DEFAULT '{}'"),
        ("llm_steps_json", "TEXT DEFAULT '{}'"),
        ("llm_provider_used", "TEXT DEFAULT ''"),
    ]:
        if col_name not in existing_cols:
            cur.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")

    cur.execute("""
        UPDATE jobs
        SET posted_at = discovered_at
        WHERE posted_at > discovered_at AND discovered_at != ''
    """)
    conn.commit()
    conn.close()

def purge_expired_jobs(max_age_hours: float = 24.0, db_path: Path = DB_PATH) -> int:
    """
    Deletes jobs that have been in the database for more than 24 hours (or whose posted_at is >24h AND discovered_at > 1h)
    and logs their external_id in purged_jobs_log so they never re-trigger false 'new job' notifications.
    """
    conn = get_conn(db_path)
    cur = conn.cursor()
    rows = cur.execute("SELECT id, external_id, posted_at, discovered_at FROM jobs").fetchall()
    expired_ids = []
    now_iso = datetime.now(timezone.utc).isoformat()
    for r in rows:
        age_disc = compute_age_hours(r["discovered_at"] or r["posted_at"])
        age_posted = compute_age_hours(r["posted_at"] or r["discovered_at"])
        # Delete if it was posted >24h ago or discovered >24h ago
        if age_disc > max_age_hours or age_posted > max_age_hours:
            expired_ids.append((int(r["id"]),))
            cur.execute(
                "INSERT OR REPLACE INTO purged_jobs_log (external_id, purged_at) VALUES (?, ?)",
                (r["external_id"], now_iso),
            )
    if expired_ids:
        cur.executemany("DELETE FROM jobs WHERE id = ?", expired_ids)
    conn.commit()
    conn.close()
    return len(expired_ids)

def upsert_job(job: Dict[str, Any], db_path: Path = DB_PATH) -> Tuple[int, bool]:
    conn = get_conn(db_path)
    cur = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    posted_at = job.get("posted_at") or now

    # Never re-insert a job that was already purged as >24h old
    cur.execute("SELECT 1 FROM purged_jobs_log WHERE external_id = ?", (job["external_id"],))
    if cur.fetchone():
        conn.close()
        return 0, False

    cur.execute("SELECT id, posted_at, discovered_at FROM jobs WHERE external_id = ?", (job["external_id"],))
    row = cur.fetchone()
    if row:
        job_id = int(row["id"])
        cur.execute("""
            UPDATE jobs
            SET title = ?, location = ?, url = ?, description = ?,
                fit_score = ?, updated_at = ?
            WHERE id = ?
        """, (
            job["title"], job.get("location", ""), job["url"], job.get("description", ""),
            int(job.get("fit_score", 88)), now, job_id
        ))
        conn.commit()
        conn.close()
        return job_id, False
    else:
        cur.execute("""
            INSERT INTO jobs (
                external_id, provider, company, title, location, url, description,
                fit_score, status, posted_at, discovered_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            job["external_id"], job["provider"], job["company"], job["title"],
            job.get("location", ""), job["url"], job.get("description", ""),
            int(job.get("fit_score", 88)), "discovered", posted_at, now, now
        ))
        job_id = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return job_id, True

def update_job_tailored_data(
    job_id: int,
    pdf_path: str,
    packet_path: str,
    tailored_summary: str,
    tailored_bullets: List[str],
    custom_answers: Dict[str, str],
    llm_steps: Dict[str, Any],
    llm_provider_used: str,
    status: str = "tailored",
    db_path: Path = DB_PATH,
) -> None:
    conn = get_conn(db_path)
    cur = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    cur.execute("""
        UPDATE jobs
        SET pdf_path = ?, packet_path = ?, tailored_summary = ?,
            tailored_bullets_json = ?, custom_answers_json = ?, llm_steps_json = ?,
            llm_provider_used = ?, status = ?, updated_at = ?
        WHERE id = ?
    """, (
        pdf_path,
        packet_path,
        tailored_summary,
        json.dumps(tailored_bullets or []),
        json.dumps(custom_answers or {}),
        json.dumps(llm_steps or {}),
        llm_provider_used,
        status,
        now,
        job_id,
    ))
    conn.commit()
    conn.close()

def _hydrate_row(r: sqlite3.Row) -> Dict[str, Any]:
    d = dict(r)
    comp = d.get("company") or "Employer"
    d["company_name"] = comp
    d["description_text"] = d.get("description") or ""
    d["age_hours"] = compute_age_hours(d.get("posted_at") or d.get("discovered_at"))
    d["discovered_age_hours"] = compute_age_hours(d.get("discovered_at") or d.get("posted_at"))
    for k, target, default in [
        ("tailored_bullets_json", "tailored_bullets", []),
        ("custom_answers_json", "custom_answers", {}),
        ("llm_steps_json", "llm_steps", {}),
    ]:
        try:
            d[target] = json.loads(d.get(k) or "")
        except Exception:
            d[target] = default
    return d

def list_jobs(db_path: Path = DB_PATH) -> List[Dict[str, Any]]:
    conn = get_conn(db_path)
    cur = conn.cursor()
    cur.execute("SELECT * FROM jobs ORDER BY posted_at DESC, discovered_at DESC, id DESC")
    rows = [_hydrate_row(r) for r in cur.fetchall()]
    conn.close()
    return rows

def get_job(job_id: int, db_path: Path = DB_PATH) -> Optional[Dict[str, Any]]:
    conn = get_conn(db_path)
    cur = conn.cursor()
    cur.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
    row = cur.fetchone()
    conn.close()
    return _hydrate_row(row) if row else None


def clear_all_tailored_pdf_caches() -> int:
    init_db()
    conn = get_conn()
    try:
        cur = conn.execute(
            """
            UPDATE jobs
               SET pdf_path = '',
                   packet_path = '',
                   tailored_summary = '',
                   tailored_bullets = '[]',
                   custom_answers = '{}',
                   llm_steps = '{}',
                   status = 'discovered'
            """
        )
        conn.commit()
        return cur.rowcount
    except Exception:
        return 0
    finally:
        conn.close()
