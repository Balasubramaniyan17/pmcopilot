const DEFAULT_BACKEND_URL = "https://pmcopilot.duckdns.org";
const DEFAULT_USER_ID = "default";

async function getConnectionConfig() {
  const stored = await chrome.storage.local.get(["backendUrl", "userId"]);
  const backendUrl = String(stored.backendUrl || DEFAULT_BACKEND_URL).trim().replace(/\/+$/, "");
  const userId = String(stored.userId || DEFAULT_USER_ID).trim() || DEFAULT_USER_ID;
  return { backendUrl, userId };
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || !message.type) return;

  if (message.type === "TAILOR_AND_FILL_PAGE" || message.type === "TAILOR_AND_FILL_REQUEST") {
    (async () => {
      try {
        const { backendUrl, userId } = await getConnectionConfig();
        const resp = await fetch(`${backendUrl}/api/extension/tailor-and-fill`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-User-Id": userId
          },
          body: JSON.stringify(message.payload || {})
        });
        const data = await resp.json();
        if (!resp.ok) {
          sendResponse({ ok: false, error: data.detail || `Server returned ${resp.status}` });
        } else {
          sendResponse({ ok: true, data });
        }
      } catch (err) {
        sendResponse({ ok: false, error: `Cannot reach server. Check Server URL in extension popup (${err.message})` });
      }
    })();
    return true;
  }

  if (message.type === "LEARN_USER_ANSWERS" || message.type === "LEARN_ANSWERS_REQUEST") {
    (async () => {
      try {
        const { backendUrl, userId } = await getConnectionConfig();
        const resp = await fetch(`${backendUrl}/api/extension/learn-answers`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-User-Id": userId
          },
          body: JSON.stringify({ pairs: message.pairs || [] })
        });
        const data = await resp.json();
        sendResponse({ ok: resp.ok, data });
      } catch (err) {
        sendResponse({ ok: false, error: err.message });
      }
    })();
    return true;
  }

  if (message.type === "CHECK_BACKEND_STATUS") {
    (async () => {
      try {
        const { backendUrl, userId } = await getConnectionConfig();
        const resp = await fetch(`${backendUrl}/api/poll/status`, {
          headers: { "X-User-Id": userId }
        });
        const data = await resp.json();
        sendResponse({ ok: resp.ok, data, backendUrl, userId });
      } catch (err) {
        const cfg = await getConnectionConfig();
        sendResponse({ ok: false, error: err.message, backendUrl: cfg.backendUrl, userId: cfg.userId });
      }
    })();
    return true;
  }
});
