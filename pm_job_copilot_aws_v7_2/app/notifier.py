import html
import logging
import subprocess
import sys
from typing import Dict, Any, List, Optional
import httpx
from app.config import save_runtime_settings

logger = logging.getLogger("bala_job_copilot.notifier")
NL = chr(10)

def send_macos_notification(title: str, subtitle: str, message: str) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        safe_title = title.replace('"', "'")
        safe_sub = subtitle.replace('"', "'")
        safe_msg = message.replace('"', "'")
        script = f'display notification "{safe_msg}" with title "{safe_title}" subtitle "{safe_sub}" sound name "Glass"'
        subprocess.run(["osascript", "-e", script], check=False, timeout=4)
        return True
    except Exception:
        return False

async def resolve_telegram_chat_id(client: httpx.AsyncClient, token: str, configured_chat_id: str) -> Optional[str]:
    cid = (configured_chat_id or "").strip()
    if cid and cid.lstrip("-").isdigit():
        return cid
    try:
        resp = await client.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=8.0)
        if resp.status_code == 200:
            for upd in reversed(resp.json().get("result") or []):
                msg = upd.get("message") or upd.get("channel_post") or upd.get("my_chat_member") or {}
                chat = msg.get("chat") or {}
                if chat.get("id"):
                    detected = str(chat["id"])
                    save_runtime_settings({"telegram_chat_id": detected})
                    return detected
    except Exception:
        pass
    return cid if cid else None

async def send_telegram_html(client: httpx.AsyncClient, token: str, chat_id: str, html_text: str, plain_fallback: str) -> Dict[str, Any]:
    resolved_id = await resolve_telegram_chat_id(client, token, chat_id)
    if not resolved_id:
        return {
            "ok": False,
            "detail": "Send '/start' to your bot in Telegram first, then click Test Telegram Alert!",
            "detected_chat_id": "",
        }
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        resp = await client.post(
            url,
            json={"chat_id": resolved_id, "text": html_text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=10.0,
        )
        if resp.status_code == 200:
            return {"ok": True, "detail": f"Delivered (HTTP 200) to chat_id {resolved_id}", "detected_chat_id": resolved_id}
        resp2 = await client.post(
            url,
            json={"chat_id": resolved_id, "text": plain_fallback, "disable_web_page_preview": True},
            timeout=10.0,
        )
        if resp2.status_code == 200:
            return {"ok": True, "detail": f"Delivered plain text (HTTP 200) to chat_id {resolved_id}", "detected_chat_id": resolved_id}
        return {"ok": False, "detail": f"Telegram HTTP {resp2.status_code}: {resp2.text[:120]}", "detected_chat_id": resolved_id}
    except Exception as e:
        return {"ok": False, "detail": f"Telegram error: {e}", "detected_chat_id": resolved_id}

async def notify_new_tailored_jobs(jobs: List[Dict[str, Any]], settings: Dict[str, Any]) -> Dict[str, Any]:
    if not jobs:
        return {"desktop_sent": False, "telegram_sent": False, "telegram_detail": "No new jobs"}
    top = jobs[0]
    desktop_sent = False
    if settings.get("Desktop_Notify", True):
        desktop_sent = send_macos_notification(
            f"Bala Job Copilot: {len(jobs)} Fresh <=24h Job(s)",
            f"{top.get('company')} — {top.get('title')}",
            "Listed on your dashboard and ready for 4-Step LLM tailoring.",
        )

    html_lines = [f"<b>🚀 Bala Job Copilot — {len(jobs)} Fresh &le;24h Job(s) Discovered</b>"]
    plain_lines = [f"Bala Job Copilot — {len(jobs)} Fresh <=24h Job(s) Discovered"]
    for j in jobs[:6]:
        comp_e = html.escape(str(j.get("company", "")))
        title_e = html.escape(str(j.get("title", "")))
        prov_e = html.escape(str(j.get("provider", "")).upper())
        url_e = html.escape(str(j.get("url", "")))
        html_lines.append(f"• <b>{comp_e}</b> ({prov_e}): {title_e}" + NL + f"  🔗 {url_e}")
        plain_lines.append(f"- {j.get('company')} ({j.get('provider')}): {j.get('title')} | {j.get('url')}")

    tg_token = (settings.get("telegram_bot_token") or "").strip()
    tg_chat = (settings.get("telegram_chat_id") or "").strip()
    telegram_sent = False
    telegram_detail = "Not configured"
    detected_chat_id = ""

    if tg_token:
        async with httpx.AsyncClient(timeout=10.0) as client:
            tg_res = await send_telegram_html(client, tg_token, tg_chat, (NL + NL).join(html_lines), NL.join(plain_lines))
            telegram_sent = tg_res["ok"]
            telegram_detail = tg_res["detail"]
            detected_chat_id = tg_res.get("detected_chat_id", "")

    return {
        "desktop_sent": desktop_sent,
        "telegram_sent": telegram_sent,
        "telegram_detail": telegram_detail,
        "detected_chat_id": detected_chat_id,
    }
