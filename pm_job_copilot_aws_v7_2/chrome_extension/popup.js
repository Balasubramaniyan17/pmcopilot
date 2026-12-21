document.addEventListener("DOMContentLoaded", () => {
  const statusEl = document.getElementById("backendStatus");
  const backendUrlInput = document.getElementById("backendUrlInput");
  const userIdInput = document.getElementById("userIdInput");
  const chkAuto = document.getElementById("chkAutoApply");
  const chkSub = document.getElementById("chkAutoSubmit");

  function checkConnection() {
    statusEl.innerHTML = "Checking connection...";
    chrome.runtime.sendMessage({ type: "CHECK_BACKEND_STATUS" }, (res) => {
      if (res && res.ok) {
        statusEl.innerHTML = `<span class="status-ok">✓ Connected</span> (${res.data.total_in_db || 0} PM jobs · ${res.data.memory_count || 0} saved answers)`;
      } else {
        statusEl.innerHTML = `<span class="status-err">✗ Not Reachable</span> (${(res && res.backendUrl) || "check URL"})`;
      }
    });
  }

  chrome.storage.local.get(
    ["backendUrl", "userId", "autoApplyEnabled", "autoSubmitFinal"],
    (res) => {
      backendUrlInput.value = res.backendUrl || "https://pmcopilot.duckdns.org";
      userIdInput.value = res.userId || "default";
      chkAuto.checked = res.autoApplyEnabled !== false;
      chkSub.checked = res.autoSubmitFinal === true;
      checkConnection();
    }
  );

  document.getElementById("btnSaveConnection").addEventListener("click", () => {
    const cleanUrl = (backendUrlInput.value || "https://pmcopilot.duckdns.org").trim().replace(/\/+$/, "");
    const cleanUser = (userIdInput.value || "default").trim() || "default";
    backendUrlInput.value = cleanUrl;
    userIdInput.value = cleanUser;
    chrome.storage.local.set({ backendUrl: cleanUrl, userId: cleanUser }, () => {
      checkConnection();
    });
  });

  chkAuto.addEventListener("change", () => {
    chrome.storage.local.set({ autoApplyEnabled: chkAuto.checked });
  });

  chkSub.addEventListener("change", () => {
    chrome.storage.local.set({ autoSubmitFinal: chkSub.checked });
  });

  document.getElementById("btnRunNow").addEventListener("click", async () => {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.id) {
      chrome.tabs.sendMessage(tab.id, { type: "FORCE_TAILOR_AND_FILL_ALL_FRAMES" });
      window.close();
    }
  });

  document.getElementById("btnOpenDash").addEventListener("click", () => {
    const url = (backendUrlInput.value || "https://pmcopilot.duckdns.org").trim().replace(/\/+$/, "");
    chrome.tabs.create({ url });
  });
});
