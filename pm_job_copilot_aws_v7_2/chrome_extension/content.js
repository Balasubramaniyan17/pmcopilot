(function () {
  if (window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost" || window.location.hostname === "pmcopilot.duckdns.org" || document.title.includes("PM Job Copilot")) {
    return;
  }

  let hasAutoStartedOnUrl = "";
  let lastFilledFieldCount = 0;
  let isCurrentlyFilling = false;
  let listenersAttached = false;
  let lastFocusedQuestionLabel = "";
  const learnedSnapshotMap = new Map();
  let recentLearnedLog = [];
  let mainIntervalId = null;

  const sleep = ms => new Promise(r => setTimeout(r, ms));

  function isExtensionContextValid() {
    try {
      return Boolean(typeof chrome !== "undefined" && chrome.runtime && chrome.runtime.id);
    } catch (e) {
      return false;
    }
  }
  function safeStorageGet(keys, cb) {
    if (!isExtensionContextValid()) return;
    try {
      chrome.storage.local.get(keys, res => {
        if (!isExtensionContextValid()) return;
        cb(res || {});
      });
    } catch (e) {}
  }
  function safeStorageSet(obj) {
    if (!isExtensionContextValid()) return;
    try {
      chrome.storage.local.set(obj);
    } catch (e) {}
  }
  function safeSendMessage(msg, cb) {
    if (!isExtensionContextValid()) return;
    try {
      chrome.runtime.sendMessage(msg, resp => {
        if (chrome.runtime.lastError) return;
        if (cb) cb(resp);
      });
    } catch (e) {}
  }

  function querySelectorAllDeep(selector, root = document) {
    const results = [];
    try {
      results.push(...Array.from(root.querySelectorAll(selector)));
      const allNodes = root.querySelectorAll("*");
      for (const node of allNodes) {
        if (node.shadowRoot && node.id !== "pm-copilot-shadow-host") {
          results.push(...querySelectorAllDeep(selector, node.shadowRoot));
        }
      }
    } catch (e) {}
    return results;
  }

  // ============================================================================
  // ISOLATED SHADOW-DOM FLOATING HUD (Zero CSS Collisions, Shows on Every Form!)
  // ============================================================================
  function createOrUpdateHud(statusText, subText, badgeColor = "#10b981", extraLogItem = null) {
    if (window !== window.top) return;
    if (extraLogItem && !recentLearnedLog.includes(extraLogItem)) {
      recentLearnedLog.unshift(extraLogItem);
      recentLearnedLog = recentLearnedLog.slice(0, 8);
    }

    // Remove any legacy non-shadow HUD if present
    const legacyHud = document.getElementById("pm-copilot-hud");
    if (legacyHud) legacyHud.remove();

    let host = document.getElementById("pm-copilot-shadow-host");
    if (!host) {
      host = document.createElement("div");
      host.id = "pm-copilot-shadow-host";
      host.style.cssText = "position:fixed !important;bottom:16px !important;right:16px !important;z-index:2147483647 !important;pointer-events:auto !important;";
      document.documentElement.appendChild(host);
      host.attachShadow({ mode: "open" });
    }

    const shadow = host.shadowRoot;
    const logHtml = recentLearnedLog.length > 0
      ? `<div class="log-box">
          <div class="log-title">📋 Live Questions &amp; Learned Storage Feed:</div>
          ${recentLearnedLog.map(item => `<div class="log-row">• ${item}</div>`).join("")}
        </div>`
      : "";

    shadow.innerHTML = `
      <style>
        * { box-sizing: border-box !important; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif !important; line-height: 1.35 !important; letter-spacing: normal !important; }
        .hud-card { width: 390px; background: #0f172a; color: #f8fafc; border: 1px solid #334155; border-radius: 14px; padding: 12px 14px; box-shadow: 0 20px 25px -5px rgba(0,0,0,0.8); font-size: 12px; }
        .hud-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 6px; }
        .hud-brand { display: flex; align-items: center; gap: 6px; font-weight: 700; font-size: 12.5px; color: #ffffff; white-space: nowrap; }
        .dot { width: 8px; height: 8px; border-radius: 50%; background: ${badgeColor}; display: inline-block; flex-shrink: 0; }
        .btn-group { display: flex; gap: 5px; flex-shrink: 0; }
        .btn { border: none; border-radius: 7px; padding: 4px 8px; font-size: 11px; font-weight: 600; cursor: pointer; color: #ffffff; transition: opacity 0.15s; white-space: nowrap; }
        .btn:hover { opacity: 0.9; }
        .btn-save { background: #059669; }
        .btn-fill { background: #2563eb; }
        .status { color: #f1f5f9; font-weight: 600; font-size: 12px; margin-bottom: 2px; }
        .sub { color: #94a3b8; font-size: 11px; }
        .log-box { margin-top: 8px; padding-top: 6px; border-top: 1px solid #1e293b; max-height: 120px; overflow-y: auto; font-size: 10.5px; color: #cbd5e1; }
        .log-title { color: #34d399; font-weight: 700; margin-bottom: 3px; }
        .log-row { margin-bottom: 3px; }
      </style>
      <div class="hud-card">
        <div class="hud-top">
          <div class="hud-brand">
            <span class="dot"></span>
            <span>PM Job Copilot v6.4 (Auto-Pilot)</span>
          </div>
          <div class="btn-group">
            <button id="pm-hud-save-ans-btn" class="btn btn-save" title="Save all current answers on this page to Storage">💾 Save Answers</button>
            <button id="pm-hud-run-btn" class="btn btn-fill">⚡ Tailor &amp; Fill</button>
          </div>
        </div>
        <div class="status">${statusText}</div>
        <div class="sub">${subText || ""}</div>
        ${logHtml}
      </div>
    `;
    const runBtn = shadow.getElementById("pm-hud-run-btn");
    if (runBtn) runBtn.onclick = () => executeApplicationTailorAndFill(true);
    const saveBtn = shadow.getElementById("pm-hud-save-ans-btn");
    if (saveBtn) saveBtn.onclick = () => harvestAndSaveUserAnswers(true);
  }

  chrome.runtime.onMessage.addListener(msg => {
    if (!msg) return;
    if (msg.type === "FORCE_TAILOR_AND_FILL_ALL_FRAMES") {
      if (getAllFillableFields().length >= 1) {
        executeApplicationTailorAndFill(true);
      }
      return;
    }
    if (msg.type === "SHOW_LEARNED_HUD_ACK" && window === window.top) {
      const qShort = (msg.question || "").slice(0, 50);
      const aShort = (msg.answer || "").slice(0, 42);
      createOrUpdateHud(
        `🧠 Learned Your Choice (${msg.total} in Storage)`,
        `Saved to data/answer_memory.json for automatic future fills!`,
        "#10b981",
        `<span style="color:#38bdf8;">[Saved]</span> <b>${qShort}</b> &rarr; <span style="color:#34d399;">${aShort}</span>`
      );
    }
  });

  function isSearchOrNavInput(el) {
    if (!el) return true;
    const t = (el.type || "").toLowerCase();
    if (t === "search") return true;
    if (el.closest("header, nav, [role='navigation'], [role='search'], .global-nav, .jobs-search-box")) return true;
    const desc = `${el.name || ""} ${el.id || ""} ${el.placeholder || ""} ${el.getAttribute("aria-label") || ""} ${el.className || ""}`.toLowerCase();
    if (desc.includes("search") || desc.includes("keyword") || desc.includes("nav-") || desc.includes("filter")) return true;
    return false;
  }

  function getAllFillableFields() {
    // On LinkedIn job view pages (unless Easy Apply modal is open), return [] so it always clicks Apply first!
    if (window.location.hostname.includes("linkedin.com") && !document.querySelector(".jobs-easy-apply-modal, .jobs-easy-apply-content")) {
      return [];
    }
    return querySelectorAllDeep(
      "input:not([type='hidden']):not([type='submit']):not([type='button']):not([type='reset']):not([type='image']), textarea, select, [role='combobox']"
    ).filter(el => {
      if (isSearchOrNavInput(el)) return false;
      const rect = el.getBoundingClientRect();
      return el.type === "file" || rect.width > 0 || rect.height > 0;
    });
  }

  function cleanLabelString(raw) {
    if (!raw) return "";
    return raw
      .replace(/\bSelect\.\.\.\b/gi, "")
      .replace(/\bType here\.\.\.\b/gi, "")
      .replace(/\*/g, "")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 220);
  }

  function simulateRealMouseClick(el) {
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const opts = { bubbles: true, cancelable: true, view: window, button: 0, buttons: 1, clientX: cx, clientY: cy };
    el.dispatchEvent(new PointerEvent("pointerdown", opts));
    el.dispatchEvent(new MouseEvent("mousedown", opts));
    el.dispatchEvent(new PointerEvent("pointerup", opts));
    el.dispatchEvent(new MouseEvent("mouseup", opts));
    el.click();
  }

  function getQuestionHeadingFromContainer(container, excludeElements = []) {
    if (!container) return "";
    const candidates = Array.from(container.querySelectorAll("label, legend, [class*='heading'], [class*='label'], [class*='Label'], [class*='question'], h3, h4, p"));
    for (const c of candidates) {
      if (excludeElements.some(ex => ex === c || c.contains(ex) || (c.htmlFor && ex.id && c.htmlFor === ex.id))) {
        continue;
      }
      if (c.closest("[class*='option'], [class*='radioOption'], [role='radio']")) {
        continue;
      }
      const txt = cleanLabelString(c.innerText);
      if (txt.length > 2 && !/^(yes|no|select\.\.\.)$/i.test(txt)) {
        return txt;
      }
    }
    const firstLine = cleanLabelString((container.innerText || "").split("\n")[0]);
    if (firstLine.length > 2 && !/^(yes|no)$/i.test(firstLine)) {
      return firstLine;
    }
    return "";
  }

  function scoreOptionForQuestion(qLabel, optionText, preferredAnswer) {
    const qLow = (qLabel || "").toLowerCase();
    const oLow = (optionText || "").trim().toLowerCase();
    const prefLow = (preferredAnswer || "").trim().toLowerCase();
    if (!oLow) return -999;

    let score = 0;
    if (prefLow) {
      if (oLow === prefLow) score += 120;
      else if (oLow.startsWith(prefLow) || prefLow.startsWith(oLow)) score += 55;
      else if (oLow.includes(prefLow) || prefLow.includes(oLow)) score += 35;
    }

    if (qLow.includes("sponsorship") || qLow.includes("work permit") || qLow.includes("visa")) {
      if (oLow.includes("yes") && oLow.includes("require")) score += 55;
      else if (oLow.startsWith("yes")) score += 40;
      else if (oLow.startsWith("no") || oLow.includes("do not require")) score -= 60;
      if (oLow.includes("united states") || oLow.includes("u.s.")) score += 40;
      if (oLow.includes("canada") || oLow.includes("toronto") || oLow.includes("uk")) score -= 50;
    } else if (qLow.includes("in-person") || qLow.includes("office hub") || qLow.includes("days a week") || qLow.includes("relocate") || qLow.includes("live in") || qLow.includes("hybrid")) {
      if (oLow.startsWith("yes") || (oLow.includes("able to") && !oLow.includes("not able"))) score += 45;
      if (oLow.includes("san francisco") || oLow.includes("bay area") || oLow.includes("california") || oLow.includes("united states")) score += 55;
      if (oLow.includes("toronto") || oLow.includes("canada") || oLow.includes("london")) score -= 40;
      if (oLow.startsWith("no") || oLow.includes("not able")) score -= 65;
    } else if (qLow.includes("ever been employed") || qLow.includes("previously employed") || qLow.includes("previously worked") || qLow.includes("affiliate") || qLow.includes("former employee") || qLow.includes("government") || qLow.includes("conflict")) {
      if (oLow === "no" || oLow.startsWith("no")) score += 90;
      else if (oLow === "yes" || oLow.startsWith("yes")) score -= 90;
    } else if (qLow.includes("authorized to work") || qLow.includes("legally authorized") || qLow.includes("eligible to work")) {
      if (oLow.startsWith("yes") || oLow.includes("authorized")) score += 85;
      if (oLow.includes("united states")) score += 25;
      if (oLow.startsWith("no")) score -= 85;
    } else if (qLow.includes("which country") || qLow.includes("what country") || qLow.includes("country are you based") || qLow.includes("country will you be based")) {
      if (oLow === "united states" || oLow === "united states of america" || oLow === "usa" || oLow === "us") score += 95;
      else if (oLow.includes("united states")) score += 80;
      else if (oLow.includes("san francisco") && oLow.includes("us")) score += 60;
      else if (oLow.includes("canada") || oLow.includes("united kingdom")) score -= 50;
    } else if (qLow.includes("consent") || qLow.includes("privacy policy") || qLow.includes("acknowledge") || qLow.includes("terms")) {
      if (oLow.startswith("yes") || oLow.includes("consent") || oLow.includes("agree")) score += 85;
      else if (oLow.startswith("no")) score -= 85;
    } else if (qLow.includes("how did you hear")) {
      if (/linkedin|job board|online|social|website|careers/i.test(oLow)) score += 75;
    } else if (qLow.includes("gender") && !qLow.includes("pronoun")) {
      if (/^male\b|^man\b/i.test(oLow)) score += 85;
    } else if (qLow.includes("hispanic") || qLow.includes("latino")) {
      if (/^no\b/i.test(oLow)) score += 85;
    } else if (qLow.includes("race") || qLow.includes("ethnicity")) {
      if (/asian/i.test(oLow)) score += 85;
    } else if (qLow.includes("veteran")) {
      if (/not a protected veteran|^no\b/i.test(oLow)) score += 85;
    } else if (qLow.includes("disability")) {
      if (/do not have a disability|^no\b/i.test(oLow)) score += 85;
    }

    return score;
  }

  function getQuestionLabelForElement(el) {
    if (!el) return "";
    if (el.id) {
      try {
        const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"], #${CSS.escape(el.id)}-label`);
        if (lbl && lbl.innerText.trim()) return cleanLabelString(lbl.innerText);
      } catch (e) {}
      if (el.id.includes("-input")) {
        const prefix = el.id.replace("-input", "");
        try {
          const lbl2 = document.querySelector(`label[for="${CSS.escape(prefix)}"], #${CSS.escape(prefix)}-label`);
          if (lbl2 && lbl2.innerText.trim()) return cleanLabelString(lbl2.innerText);
        } catch (e) {}
      }
    }

    if (el.getAttribute("aria-labelledby")) {
      const ids = el.getAttribute("aria-labelledby").split(/\s+/);
      const parts = ids.map(id => {
        const node = document.getElementById(id);
        return node ? node.innerText : "";
      }).filter(Boolean);
      if (parts.length) return cleanLabelString(parts.join(" "));
    }

    let curr = el.parentElement;
    for (let depth = 0; depth < 7 && curr && curr !== document.body; depth++) {
      const formInputsInside = curr.querySelectorAll(
        "input:not([type='hidden']):not([type='file']):not([type='submit']):not([type='button']):not([type='radio']), textarea, select"
      );
      if (formInputsInside.length <= 2) {
        const lblNode = curr.querySelector("label, legend, [class*='label'], [class*='Label'], [class*='heading'], [id*='label']");
        if (lblNode && lblNode !== el && !lblNode.contains(el) && cleanLabelString(lblNode.innerText).length > 1) {
          return cleanLabelString(lblNode.innerText);
        }
        const prev = curr.previousElementSibling;
        if (prev && prev.tagName && /^(LABEL|DIV|P|SPAN|H3|H4)$/i.test(prev.tagName)) {
          if (prev.querySelectorAll("input, textarea, select").length === 0) {
            const pTxt = cleanLabelString(prev.innerText);
            if (pTxt.length > 1 && pTxt.length < 220) return pTxt;
          }
        }
      }
      curr = curr.parentElement;
    }

    const autoId = el.getAttribute("data-automation-id") || "";
    if (autoId) {
      if (autoId.includes("firstName")) return "First Name";
      if (autoId.includes("lastName")) return "Last Name";
      if (autoId.includes("email")) return "Email";
      if (autoId.includes("password")) return "Password";
      if (autoId.includes("phone")) return "Phone";
      if (autoId.includes("addressSection_city")) return "City";
      if (autoId.includes("country")) return "Country";
    }
    const nameAttr = (el.name || "").toLowerCase();
    if (nameAttr === "org") return "Current Company";
    if (nameAttr.includes("urls[linkedin]")) return "LinkedIn";
    if (nameAttr.includes("urls[github]") || nameAttr.includes("urls[portfolio]")) return "GitHub";
    if (nameAttr === "comments") return "Additional Information / Cover Letter";
    if (el.type === "password") return "Password";
    if (el.type === "email") return "Email";
    if (el.type === "tel") return "Phone";

    const fallback = el.getAttribute("aria-label") || el.placeholder || el.name || "";
    if (/^(select\.\.\.|select|choose|type here\.\.\.|type here|start typing\.\.\.)$/i.test(fallback.trim())) return "";
    return cleanLabelString(fallback);
  }

  function normKey(s) {
    return (s || "").toLowerCase().replace(/[^a-z0-9\s]/g, " ").replace(/\s+/g, " ").trim();
  }

  function resolveAnswerForQuestion(qLabel, contact, fieldAnswers, memoryList, companyName, jobTitle) {
    const qLow = (qLabel || "").toLowerCase();
    const qNorm = normKey(qLabel);
    const customMap = (fieldAnswers && fieldAnswers.custom_qna) || {};

    // 1. User-learned answers in memoryList FIRST
    if (Array.isArray(memoryList)) {
      const stopWords = new Set(["what", "is", "your", "are", "you", "do", "the", "in", "to", "for", "of", "a", "an", "please", "select", "this", "at", "or"]);
      const qTokens = qNorm.split(" ").filter(w => w.length > 2 && !stopWords.has(w));
      let bestScore = 0;
      let bestAns = null;
      for (const item of memoryList) {
        const itemQNorm = normKey(item.question || "");
        if (itemQNorm && itemQNorm === qNorm) {
          return item.answer;
        }
        const itemTokens = normKey((item.question || "") + " " + (item.keywords || "")).split(" ").filter(w => w.length > 2 && !stopWords.has(w));
        if (!itemTokens.length || !qTokens.length) continue;
        const overlap = qTokens.filter(t => itemTokens.includes(t)).length;
        const score = overlap / Math.min(qTokens.length, itemTokens.length);
        if (overlap >= 2 && score > bestScore) {
          bestScore = score;
          bestAns = item.answer;
        }
      }
      if (bestScore >= 0.65 && bestAns) return bestAns;
    }

    // 2. LLM custom_qna exact or fuzzy match
    if (customMap[qLabel]) return customMap[qLabel];
    for (const [k, v] of Object.entries(customMap)) {
      if (v && (normKey(k) === qNorm || (qNorm.length > 10 && (normKey(k).includes(qNorm) || qNorm.includes(normKey(k)))))) {
        return v;
      }
    }

    // 3. Identity & Profile Fields (100% driven by user's saved Profile Setup Form & Resume — zero hardcoded personal data)
    if (qLow.includes("password")) return null;
    if (qLow.includes("first name") || qLow === "first" || qLow === "given name") return contact.first_name || null;
    if (qLow.includes("last name") || qLow === "last" || qLow === "family name" || qLow === "surname") return contact.last_name || null;
    if (qLow.includes("full name") || qLow === "name" || qLow.includes("preferred name") || qLow.includes("legal name")) return contact.name || null;
    if (qLow.includes("email") || qLow.includes("username")) return contact.email || null;
    if (qLow.includes("phone") || qLow.includes("mobile")) return contact.phone || null;
    if (qLow.includes("linkedin")) return contact.linkedin || null;
    if (qLow.includes("github")) return contact.github || null;
    if (qLow.includes("website") || qLow.includes("portfolio")) return contact.portfolio || contact.github || null;
    if (qLow.includes("current company") || qLow.includes("employer")) return contact.current_company || null;
    if (qLow.includes("postal") || qLow.includes("zip")) return contact.zip_code || null;
    if (qLow === "state" || qLow === "province") return contact.state || null;
    if ((qLow === "location" || qLow === "city" || qLow === "current city" || qLow.includes("your city")) && !qLow.includes("country") && !qLow.includes("authorized") && !qLow.includes("relocate") && !qLow.includes("sponsorship")) {
      return contact.location || contact.city || null;
    }
    if (qLow.includes("which country") || qLow.includes("what country") || qLow.includes("country are you based") || qLow.includes("country will you be based")) {
      return contact.country || null;
    }

    // 4. Open-Ended Prompts (only from LLM fieldAnswers generated from the user's own uploaded resume)
    if (qLow.includes("cover letter") || qLow.includes("additional information") || qLow.includes("anything else")) {
      return (fieldAnswers && fieldAnswers.cover_letter) || null;
    }
    if (qLow.includes("project") || qLow.includes("built") || qLow.includes("proud") || qLow.includes("accomplish") || qLow.includes("challenge")) {
      return (fieldAnswers && fieldAnswers.most_impressive_project) || null;
    }
    if (qLow.includes("why") || qLow.includes("interest") || qLow.includes("motivat") || qLow.includes("excite") || qLow.includes("attract")) {
      return (fieldAnswers && fieldAnswers.why_company) || null;
    }
    return null;
  }

  async function fillRadioGroupsAndButtonGroupsOnPage(fieldAnswers, memoryList, companyName, jobTitle) {
    let filledGroups = 0;

    const radios = querySelectorAllDeep("input[type='radio']");
    const radioGroups = new Map();
    radios.forEach(r => {
      const groupKey = r.name || (r.closest("fieldset, [class*='fieldEntry'], [class*='field'], [role='radiogroup']") ? r.closest("fieldset, [class*='fieldEntry'], [class*='field'], [role='radiogroup']").innerText.slice(0, 60) : "default");
      if (!radioGroups.has(groupKey)) radioGroups.set(groupKey, []);
      radioGroups.get(groupKey).push(r);
    });

    for (const [, groupRadios] of radioGroups.entries()) {
      if (groupRadios.length === 0) continue;
      let container = groupRadios[0].parentElement;
      for (let d = 0; d < 6 && container && container !== document.body; d++) {
        if (groupRadios.every(r => container.contains(r))) {
          const headingTry = getQuestionHeadingFromContainer(container, groupRadios);
          if (headingTry && headingTry.length > 5) break;
        }
        container = container.parentElement;
      }
      const qLabel = getQuestionHeadingFromContainer(container, groupRadios);
      if (!qLabel) continue;

      const preferred = resolveAnswerForQuestion(qLabel, {}, fieldAnswers, memoryList, companyName, jobTitle) || "";
      let bestRadio = null;
      let bestLabelEl = null;
      let bestScore = -999;

      for (const r of groupRadios) {
        let optLabelEl = null;
        if (r.id) {
          try {
            optLabelEl = document.querySelector(`label[for="${CSS.escape(r.id)}"]`);
          } catch (e) {}
        }
        if (!optLabelEl) optLabelEl = r.closest("label") || r.parentElement;
        const optText = cleanLabelString(optLabelEl ? optLabelEl.innerText : r.value);
        const sc = scoreOptionForQuestion(qLabel, optText, preferred);
        if (sc > bestScore) {
          bestScore = sc;
          bestRadio = r;
          bestLabelEl = optLabelEl;
        }
      }

      if (bestRadio && bestScore > 0 && !bestRadio.checked) {
        if (bestLabelEl) simulateRealMouseClick(bestLabelEl);
        simulateRealMouseClick(bestRadio);
        bestRadio.checked = true;
        bestRadio.dispatchEvent(new Event("change", { bubbles: true }));
        bestRadio.dispatchEvent(new Event("input", { bubbles: true }));
        filledGroups++;
        await sleep(60);
      }
    }

    const allButtons = querySelectorAllDeep("button");
    const yesButtons = allButtons.filter(b => /^(yes|true)$/i.test((b.innerText || "").trim()));
    for (const yesBtn of yesButtons) {
      const parent = yesBtn.parentElement;
      if (!parent) continue;
      const siblingButtons = Array.from(parent.querySelectorAll("button"));
      const noBtn = siblingButtons.find(b => /^(no|false)$/i.test((b.innerText || "").trim()));
      if (!noBtn) continue;

      let qContainer = parent.parentElement;
      let qLabel = "";
      for (let d = 0; d < 5 && qContainer && qContainer !== document.body; d++) {
        qLabel = getQuestionHeadingFromContainer(qContainer, siblingButtons);
        if (qLabel && qLabel.length > 5) break;
        qContainer = qContainer.parentElement;
      }
      if (!qLabel) continue;

      const preferred = resolveAnswerForQuestion(qLabel, {}, fieldAnswers, memoryList, companyName, jobTitle) || "";
      const yesScore = scoreOptionForQuestion(qLabel, "Yes", preferred);
      const noScore = scoreOptionForQuestion(qLabel, "No", preferred);
      const winnerBtn = noScore > yesScore ? noBtn : (yesScore > 0 ? yesBtn : null);
      if (winnerBtn) {
        simulateRealMouseClick(winnerBtn);
        filledGroups++;
        await sleep(60);
      }
    }

    return filledGroups;
  }

  function isReactSelectOrCustomCombobox(el) {
    if (!el) return false;
    if (el.getAttribute("role") === "combobox") return true;
    if (el.getAttribute("aria-autocomplete") === "list") return true;
    if (el.getAttribute("aria-haspopup") === "listbox") return true;
    if (el.id && el.id.includes("react-select")) return true;
    const parent = el.parentElement;
    if (parent && el.tagName === "INPUT" && parent.querySelector("button, svg")) {
      return true;
    }
    const ctrl = el.closest("[class*='select__control'], [class*='Select-control'], [class*='select-shell'], .select, [class*='combobox']");
    return Boolean(ctrl && el.tagName === "INPUT");
  }

  async function selectReactComboboxOption(inputEl, targetValue, qLabel) {
    if (!inputEl || !targetValue) return false;
    try {
      const wrapper = inputEl.closest(".select, .select-shell, [class*='container'], [class*='fieldEntry']") || inputEl.parentElement;
      const toggleBtn = (wrapper ? wrapper.querySelector("button, [class*='indicator'], svg") : null) || inputEl;
      simulateRealMouseClick(toggleBtn);
      inputEl.focus();
      inputEl.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", code: "ArrowDown", keyCode: 40, which: 40, bubbles: true }));
      await sleep(180);

      let options = Array.from(document.querySelectorAll(
        "[role='option'], [class*='select__option'], [id*='-option-'], [role='listbox'] li, [role='listbox'] div, [class*='menu'] [class*='option']"
      ));

      let bestOpt = null;
      let bestScore = -999;
      for (const o of options) {
        const txt = (o.innerText || o.textContent || "").trim();
        if (!txt || txt.length > 180) continue;
        const sc = scoreOptionForQuestion(qLabel, txt, targetValue);
        if (sc > bestScore) {
          bestScore = sc;
          bestOpt = o;
        }
      }

      if (bestOpt && bestScore > 0) {
        bestOpt.scrollIntoView({ block: "nearest" });
        simulateRealMouseClick(bestOpt);
        await sleep(100);
        return true;
      }

      const proto = window.HTMLInputElement.prototype;
      const desc = Object.getOwnPropertyDescriptor(proto, "value");
      if (desc && desc.set) desc.set.call(inputEl, targetValue);
      inputEl.dispatchEvent(new Event("input", { bubbles: true }));
      await sleep(220);

      options = Array.from(document.querySelectorAll(
        "[role='option'], [class*='select__option'], [id*='-option-'], [role='listbox'] li, [role='listbox'] div, [class*='option']"
      ));
      bestOpt = null;
      bestScore = -999;
      for (const o of options) {
        if (o === inputEl || o.contains(inputEl)) continue;
        const txt = (o.innerText || o.textContent || "").trim();
        if (!txt || txt.length > 180) continue;
        const sc = scoreOptionForQuestion(qLabel, txt, targetValue);
        if (sc > bestScore) {
          bestScore = sc;
          bestOpt = o;
        }
      }
      if (bestOpt) {
        bestOpt.scrollIntoView({ block: "nearest" });
        simulateRealMouseClick(bestOpt);
        await sleep(100);
        return true;
      }

      inputEl.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", code: "ArrowDown", keyCode: 40, which: 40, bubbles: true }));
      await sleep(60);
      inputEl.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }));
      return true;
    } catch (e) {
      return false;
    }
  }

  function formatValueForInputType(element, rawStr, qLabel = "") {
    const t = (element.type || "").toLowerCase();
    const ql = (qLabel || "").toLowerCase();
    if (t === "date") {
      if (/^\d{4}-\d{2}-\d{2}$/.test(rawStr)) return rawStr;
      const d = new Date();
      if (ql.includes("start") || ql.includes("available")) {
        d.setDate(d.getDate() + 14);
      }
      return d.toISOString().slice(0, 10);
    }
    if (t === "month") {
      if (/^\d{4}-\d{2}$/.test(rawStr)) return rawStr;
      if (ql.includes("graduat") || ql.includes("degree") || ql.includes("education")) {
        return "2025-08";
      }
      return new Date().toISOString().slice(0, 7);
    }
    if (t === "number") {
      const m = rawStr.replace(/,/g, "").match(/\d+/);
      if (m) return m[0];
      return ql.includes("salary") || ql.includes("compensation") ? "170000" : "5";
    }
    return rawStr;
  }

  function setNativeValue(element, value, qLabel = "") {
    if (!element || value === undefined || value === null) return false;
    const rawStr = String(value).trim();
    if (!rawStr) return false;
    const strVal = formatValueForInputType(element, rawStr, qLabel);

    if (element.tagName === "SELECT") {
      const optList = Array.from(element.options);
      let bestOpt = null;
      let bestSc = -999;
      for (const o of optList) {
        const sc = scoreOptionForQuestion(qLabel, o.text || o.value, strVal);
        if (sc > bestSc) {
          bestSc = sc;
          bestOpt = o;
        }
      }
      if (bestOpt && bestSc > 0) {
        const selectProto = window.HTMLSelectElement.prototype;
        const selectDesc = Object.getOwnPropertyDescriptor(selectProto, "value");
        if (selectDesc && selectDesc.set) {
          selectDesc.set.call(element, bestOpt.value);
        } else {
          element.value = bestOpt.value;
        }
        element.selectedIndex = optList.indexOf(bestOpt);
        element.dispatchEvent(new Event("input", { bubbles: true }));
        element.dispatchEvent(new Event("change", { bubbles: true }));
        element.dispatchEvent(new Event("blur", { bubbles: true }));
        return true;
      }
      return false;
    }

    try {
      const proto = element.tagName === "TEXTAREA"
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
      const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
      if (descriptor && descriptor.set) {
        descriptor.set.call(element, strVal);
      } else {
        element.value = strVal;
      }
      element.dispatchEvent(new Event("input", { bubbles: true }));
      element.dispatchEvent(new Event("change", { bubbles: true }));
      element.dispatchEvent(new Event("blur", { bubbles: true }));
      return true;
    } catch (e) {
      element.value = strVal;
      return true;
    }
  }

  function attachBase64PdfToFileInputsAndDropzones(base64Pdf, filename) {
    if (!base64Pdf) return 0;
    const byteChars = atob(base64Pdf);
    const byteNumbers = new Array(byteChars.length);
    for (let i = 0; i < byteChars.length; i++) {
      byteNumbers[i] = byteChars.charCodeAt(i);
    }
    const byteArray = new Uint8Array(byteNumbers);
    const file = new File([byteArray], filename || "tailored_resume.pdf", { type: "application/pdf" });
    const dt = new DataTransfer();
    dt.items.add(file);

    let attachedCount = 0;
    // 1. Standard & Hidden <input type="file">
    querySelectorAllDeep("input[type='file']").forEach(input => {
      const nameAttr = ((input.name || "") + " " + (input.id || "") + " " + (input.getAttribute("aria-label") || "")).toLowerCase();
      if (attachedCount === 0 || nameAttr.includes("resume") || nameAttr.includes("cv")) {
        try {
          input.files = dt.files;
          input.dispatchEvent(new Event("change", { bubbles: true }));
          input.dispatchEvent(new Event("input", { bubbles: true }));
          attachedCount++;
        } catch (e) {}
      }
    });

    // 2. Drag-and-Drop Dropzones ("...and drop here" boxes)
    const dropzones = Array.from(document.querySelectorAll("[class*='dropzone'], [class*='Dropzone'], [class*='upload'], [data-testid*='upload'], div")).filter(el => {
      const t = (el.innerText || "").toLowerCase();
      return (t.includes("drop here") || t.includes("drag and drop")) && el.children.length <= 5;
    });
    dropzones.slice(0, 2).forEach(dz => {
      try {
        dz.dispatchEvent(new DragEvent("dragenter", { bubbles: true, cancelable: true, dataTransfer: dt }));
        dz.dispatchEvent(new DragEvent("dragover", { bubbles: true, cancelable: true, dataTransfer: dt }));
        dz.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
        attachedCount++;
      } catch (e) {}
    });

    return attachedCount;
  }

  async function fillApplicationFieldsAsync(contact, fieldAnswers, memoryList, companyName, jobTitle) {
    let filled = await fillRadioGroupsAndButtonGroupsOnPage(fieldAnswers, memoryList, companyName, jobTitle);

    const elements = querySelectorAllDeep(
      "input:not([type='hidden']):not([type='file']):not([type='submit']):not([type='button']):not([type='reset']):not([type='image']):not([type='radio']), textarea, select"
    );

    for (const el of elements) {
      if (el.type === "checkbox") {
        const qLabel = getQuestionLabelForElement(el).toLowerCase();
        if (!el.checked && (qLabel.includes("consent") || qLabel.includes("agree") || qLabel.includes("privacy") || qLabel.includes("terms") || qLabel.includes("acknowledge"))) {
          simulateRealMouseClick(el);
          filled++;
        }
        continue;
      }

      const qLabel = getQuestionLabelForElement(el);
      if (!qLabel) continue;
      const qLow = qLabel.toLowerCase();

      if (
        (qLow.includes("which country") || qLow.includes("what country") || qLow.includes("authorized") || qLow.includes("sponsorship") || qLow.includes("relocate")) &&
        (el.value || "").toLowerCase().includes("san francisco")
      ) {
        setNativeValue(el, "");
      }

      let targetAns = resolveAnswerForQuestion(qLabel, contact, fieldAnswers, memoryList, companyName, jobTitle);

      if (isReactSelectOrCustomCombobox(el)) {
        if (targetAns) {
          const ok = await selectReactComboboxOption(el, targetAns, qLabel);
          if (ok) {
            learnedSnapshotMap.set(qLow, targetAns);
            filled++;
          }
        }
        continue;
      }

      if (el.tagName === "SELECT") {
        if (targetAns && setNativeValue(el, targetAns, qLabel)) {
          learnedSnapshotMap.set(qLow, targetAns);
          filled++;
        }
        continue;
      }

      if (el.value && el.value.trim().length > 0) {
        continue;
      }

      if (targetAns && setNativeValue(el, targetAns, qLabel)) {
        learnedSnapshotMap.set(qLow, targetAns);
        filled++;
      }
    }
    return filled;
  }

  function sendLearnedPairsToBackend(pairs, showFeedback = false) {
    const valid = (pairs || []).filter(p => {
      if (!p.question || !p.answer) return false;
      if (p.question.length < 2 || p.answer.length < 1) return false;
      if (/^(select|choose|--|please select|search|type here)/i.test(p.answer.trim())) return false;
      if (p.question.toLowerCase() === p.answer.toLowerCase()) return false;
      if (!showFeedback && learnedSnapshotMap.get(p.question.toLowerCase()) === p.answer) {
        return false;
      }
      learnedSnapshotMap.set(p.question.toLowerCase(), p.answer);
      return true;
    });

    if (valid.length === 0) return;
    safeSendMessage({ type: "LEARN_USER_ANSWERS", pairs: valid }, resp => {
      if (showFeedback && resp && resp.ok && window === window.top) {
        const last = valid[valid.length - 1];
        createOrUpdateHud(
          `🧠 Saved ${valid.length} Answer(s) to Storage!`,
          `Total stored Q&As: ${resp.data.total}. Future pages will auto-fill these automatically.`,
          "#10b981",
          `<span style="color:#38bdf8;">[Saved]</span> <b>${last.question.slice(0, 48)}</b> &rarr; <span style="color:#34d399;">${last.answer.slice(0, 40)}</span>`
        );
      }
    });
  }

  function harvestAndSaveUserAnswers(showFeedback = false) {
    const pairs = [];
    const fields = querySelectorAllDeep("input:not([type='hidden']):not([type='file']):not([type='password']):not([type='submit']):not([type='button']), textarea, select");
    fields.forEach(el => {
      if (el.type === "radio") {
        if (!el.checked) return;
        let container = el.parentElement;
        for (let d = 0; d < 6 && container && container !== document.body; d++) {
          const qTry = getQuestionHeadingFromContainer(container, [el]);
          if (qTry && qTry.length > 4) {
            const optLbl = (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`)) || el.closest("label") || el.parentElement;
            const ansTxt = cleanLabelString(optLbl ? optLbl.innerText : el.value);
            if (ansTxt) pairs.push({ question: qTry, answer: ansTxt, field_type: "radio" });
            break;
          }
          container = container.parentElement;
        }
        return;
      }
      const q = getQuestionLabelForElement(el);
      if (!q || q.length < 2) return;
      if (el.tagName === "SELECT") {
        const selectedOpt = el.options[el.selectedIndex];
        const val = selectedOpt ? (selectedOpt.text || selectedOpt.value).trim() : "";
        if (val && !/^(select|choose|--|please)/i.test(val)) {
          pairs.push({ question: q, answer: val, field_type: "select" });
        }
      } else {
        const val = (el.value || "").trim();
        if (val && val.length >= 1 && val.length < 1500) {
          pairs.push({ question: q, answer: val, field_type: el.tagName.toLowerCase() });
        }
      }
    });

    sendLearnedPairsToBackend(pairs, showFeedback);
  }

  function attachLiveAnswerLearnerListeners() {
    if (listenersAttached) return;
    listenersAttached = true;

    document.addEventListener("mousedown", e => {
      const target = e.target;
      if (!target) return;
      const optionEl = target.closest("[role='option'], [class*='option'], [id*='-option-']");
      if (optionEl) {
        const chosenText = (optionEl.innerText || "").trim();
        if (lastFocusedQuestionLabel && chosenText && chosenText.length < 160) {
          const qToSave = lastFocusedQuestionLabel;
          setTimeout(() => {
            sendLearnedPairsToBackend([{ question: qToSave, answer: chosenText, field_type: "select" }], true);
          }, 120);
        }
        return;
      }
      const q = getQuestionLabelForElement(target);
      if (q && q.length >= 2) {
        lastFocusedQuestionLabel = q;
      }
    }, true);

    document.addEventListener("change", e => {
      const el = e.target;
      if (!el) return;
      if (el.type === "radio" && el.checked) {
        harvestAndSaveUserAnswers(true);
        return;
      }
      if (!["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName)) return;
      if (el.type === "file" || el.type === "password" || isReactSelectOrCustomCombobox(el)) return;
      const q = getQuestionLabelForElement(el) || lastFocusedQuestionLabel;
      let ans = (el.value || "").trim();
      if (el.tagName === "SELECT" && el.options[el.selectedIndex]) {
        ans = (el.options[el.selectedIndex].text || el.value).trim();
      }
      if (q && ans) {
        sendLearnedPairsToBackend([{ question: q, answer: ans, field_type: el.tagName.toLowerCase() }], true);
      }
    }, true);
  }

  function isGarbageHeading(txt) {
    if (!txt) return true;
    return /are you still with us|session timeout|candidate experience|sign in|log in|create account|welcome|workday|apply now|greenhouse|lever|ashby|smartrecruiters|bamboohr|icims|workable|rippling|dover|job-boards|^boards$|^jobs$|^careers$|^company$|^linkedin$/i.test(txt.trim());
  }

  function extractCompanyFromUrl(rawUrl) {
    try {
      const u = new URL(rawUrl || window.location.href);
      const host = u.hostname.toLowerCase();
      const parts = u.pathname.split("/").filter(Boolean);
      const reserved = new Set(["embed", "job_app", "view", "jobs", "job", "en-us", "en", "external", "apply", "application", "careers", "career", "boards", "job-boards", "search"]);

      const forParam = u.searchParams.get("for");
      if (forParam && !reserved.has(forParam.toLowerCase())) {
        return forParam.replace(/[-_]+/g, " ").replace(/\b\w/g, c => c.toUpperCase());
      }
      if (/greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|rippling\.com|smartrecruiters\.com|dover\.com/.test(host)) {
        for (const seg of parts) {
          if (!reserved.has(seg.toLowerCase()) && !/^\d+$/.test(seg)) {
            return seg.replace(/[-_]+/g, " ").replace(/\b\w/g, c => c.toUpperCase());
          }
        }
      }
      if (host.includes("myworkdayjobs.com")) {
        const sub = host.split(".")[0];
        if (sub && !/^(www|myworkdayjobs|wd\d+)$/i.test(sub)) {
          return sub.replace(/[-_]+/g, " ").replace(/\b\w/g, c => c.toUpperCase());
        }
        for (const seg of parts) {
          if (!reserved.has(seg.toLowerCase()) && !/^[a-z]{2}-[a-z]{2}$/i.test(seg)) {
            return seg.replace(/[-_]+/g, " ").replace(/\b\w/g, c => c.toUpperCase());
          }
        }
      }
      if (host.includes("bamboohr.com") || host.includes("icims.com")) {
        const sub = host.split(".")[0].replace(/^(careers-|jobs-|recruiting-)/i, "");
        if (sub && !reserved.has(sub.toLowerCase())) {
          return sub.replace(/[-_]+/g, " ").replace(/\b\w/g, c => c.toUpperCase());
        }
      }
      if (host.includes("linkedin.com") && parts.length > 0) {
        const last = parts[parts.length - 1];
        const m = last.match(/-at-([a-z0-9-]+?)(?:-\d{5,})?$/i);
        if (m && m[1]) {
          return m[1].replace(/-/g, " ").replace(/\b\w/g, c => c.toUpperCase());
        }
      }
      const cleanHost = host.replace(/^(www|jobs|careers|boards|job-boards|apply|ats|recruiting|talent)\./i, "");
      const root = cleanHost.split(".")[0];
      if (root && !/^(greenhouse|ashbyhq|lever|myworkdayjobs|workable|rippling|smartrecruiters|bamboohr|icims|dover|linkedin|builtin|wellfound|localhost)$/i.test(root)) {
        return root.replace(/-/g, " ").replace(/\b\w/g, c => c.toUpperCase());
      }
    } catch (e) {}
    return "";
  }

  function extractPageJobMetadataAndStructuredFields() {
    // 1. Extract job title from real visible job heading selectors (ignoring modal popups)
    const headingCandidates = Array.from(document.querySelectorAll(
      ".job-details-jobs-unified-top-card__job-title, h1.app-title, h2.app-title, .job-title, .posting-headline h2, [data-automation-id='jobPostingHeader'], h1"
    )).filter(el => (el.offsetWidth > 0 || el.offsetHeight > 0) && !isGarbageHeading(el.innerText));

    let title = headingCandidates.length > 0 ? headingCandidates[0].innerText.trim() : document.title;
    if (isGarbageHeading(title)) title = "Data Scientist";
    // Strip " at Company" or " - Company" from title using word-boundary \bat\b (NEVER character class [at]!)
    title = title.split(/\s+(?:\||-|\bat\b|@|—|–)\s+/i)[0].trim() || "Data Scientist";

    // 2. Extract company name: URL slug first, then explicit DOM company selectors, then document.title split with \bat\b
    let company = extractCompanyFromUrl(window.location.href);
    if (!company) {
      const compEl = document.querySelector(
        ".job-details-jobs-unified-top-card__company-name, .company-name, [data-automation-id='companyName'], .main-header-logo img[alt]"
      );
      if (compEl) {
        const cTxt = (compEl.innerText || compEl.getAttribute("alt") || "").replace(/\s+logo$/i, "").trim();
        if (cTxt && !isGarbageHeading(cTxt)) company = cTxt;
      }
    }
    if (!company) {
      const metaOg = document.querySelector("meta[property='og:site_name']");
      if (metaOg && metaOg.content && !isGarbageHeading(metaOg.content)) {
        company = metaOg.content.trim();
      }
    }
    if (!company) {
      const titleParts = (document.title || "")
        .split(/\s+(?:\||-|\bat\b|@|—|–)\s+/i)
        .map(s => s.trim())
        .filter(s => s && !isGarbageHeading(s));
      if (titleParts.length > 1) {
        company = titleParts[titleParts.length - 1];
      }
    }
    if (!company || isGarbageHeading(company)) {
      company = "Target Company";
    }

    const bodyText = (document.body ? document.body.innerText : "").slice(0, 6500);
    const questions = [];
    const formFields = [];

    querySelectorAllDeep(
      "input:not([type='hidden']):not([type='file']):not([type='submit']):not([type='button']):not([type='reset']):not([type='image']):not([type='radio']), textarea, select"
    ).forEach((el, idx) => {
      const q = getQuestionLabelForElement(el);
      if (q && q.length > 2 && !questions.includes(q)) {
        questions.push(q);
        let opts = [];
        if (el.tagName === "SELECT") {
          opts = Array.from(el.options).map(o => (o.text || o.value || "").trim()).filter(s => s && !/^(select|choose|--)/i.test(s));
        }
        formFields.push({
          id: `field_${idx}`,
          question: q,
          field_type: isReactSelectOrCustomCombobox(el) ? "combobox" : el.tagName.toLowerCase(),
          options: opts.slice(0, 25),
        });
      }
    });

    const radios = querySelectorAllDeep("input[type='radio']");
    const radioGroups = new Map();
    radios.forEach(r => {
      const groupKey = r.name || "rg";
      if (!radioGroups.has(groupKey)) radioGroups.set(groupKey, []);
      radioGroups.get(groupKey).push(r);
    });
    for (const [, groupRadios] of radioGroups.entries()) {
      let container = groupRadios[0].parentElement;
      for (let d = 0; d < 6 && container && container !== document.body; d++) {
        if (groupRadios.every(r => container.contains(r))) {
          const h = getQuestionHeadingFromContainer(container, groupRadios);
          if (h && h.length > 4) break;
        }
        container = container.parentElement;
      }
      const qLabel = getQuestionHeadingFromContainer(container, groupRadios);
      if (qLabel && !questions.includes(qLabel)) {
        const opts = groupRadios.map(r => {
          const lbl = (r.id && document.querySelector(`label[for="${CSS.escape(r.id)}"]`)) || r.closest("label") || r.parentElement;
          return cleanLabelString(lbl ? lbl.innerText : r.value);
        }).filter(Boolean);
        questions.push(qLabel);
        formFields.push({
          id: `rg_${questions.length}`,
          question: qLabel,
          field_type: "radio_group",
          options: opts,
        });
      }
    }

    return {
      url: window.location.href,
      title,
      company,
      description: bodyText,
      form_questions: questions.slice(0, 40),
      form_fields: formFields.slice(0, 40),
    };
  }

  function executeApplicationTailorAndFill(manualTrigger = false) {
    if (isCurrentlyFilling && !manualTrigger) return;
    const allFields = getAllFillableFields();
    if (!manualTrigger && hasAutoStartedOnUrl === window.location.href && allFields.length <= lastFilledFieldCount) {
      return;
    }
    isCurrentlyFilling = true;
    hasAutoStartedOnUrl = window.location.href;
    lastFilledFieldCount = allFields.length;
    attachLiveAnswerLearnerListeners();

    const meta = extractPageJobMetadataAndStructuredFields();
    safeStorageGet(["cachedLandingMeta", "autoSubmitFinal"], stored => {
      const cached = stored.cachedLandingMeta;
      // Only use cached landing-page JD/company if it was cached within the last 3 minutes AND matches or fills missing company
      if (cached && cached.ts && (Date.now() - cached.ts < 180000)) {
        const sameComp = cached.company && meta.company && cached.company.toLowerCase() === meta.company.toLowerCase();
        if (meta.company === "Target Company" && cached.company && !isGarbageHeading(cached.company)) {
          meta.company = cached.company;
        }
        if (meta.title === "Product Manager" && cached.title && !isGarbageHeading(cached.title)) {
          meta.title = cached.title;
        }
        if ((sameComp || meta.description.length < 400) && cached.jd && cached.jd.length > meta.description.length) {
          meta.description = cached.jd;
        }
      }

      createOrUpdateHud(
        `Auto-Filling ${allFields.length} Fields (${meta.company})...`,
        `Tailoring resume for <b>${meta.company}</b> &amp; querying LLM + Storage...`,
        "#3b82f6"
      );

      safeSendMessage({ type: "TAILOR_AND_FILL_PAGE", payload: meta }, async resp => {
        if (!resp || !resp.ok) {
          isCurrentlyFilling = false;
          createOrUpdateHud(
            "Action Needed",
            (resp && resp.error) || "Check Server URL & Sync Key in the PM Job Copilot extension popup!",
            "#f59e0b"
          );
          return;
        }
        const data = resp.data;
        const resolvedCompany = data.company || meta.company;
        const resolvedTitle = data.title || meta.title;
        const contactObj = Object.assign({}, data.contact || {});
        if (Array.isArray(data.employers) && data.employers.length > 0) {
          contactObj.current_company = data.employers[0];
        }

        attachBase64PdfToFileInputsAndDropzones(data.pdf_base64, data.pdf_filename);

        let filled = await fillApplicationFieldsAsync(
          contactObj,
          data.field_answers || {},
          data.answer_memory || [],
          resolvedCompany,
          resolvedTitle
        );

        setTimeout(async () => {
          const extraFilled = await fillApplicationFieldsAsync(
            contactObj,
            data.field_answers || {},
            data.answer_memory || [],
            resolvedCompany,
            resolvedTitle
          );
          isCurrentlyFilling = false;
          const totalFilled = filled + extraFilled;
          const memCount = (data.answer_memory || []).length;
          const kwsShow = ((data.llm_steps || {}).extracted_keywords || []).slice(0, 5).join(", ");
          const engShow = (data.llm_provider_used || "tailored").split("(")[0].trim();
          createOrUpdateHud(
            `✓ Attached ${data.pdf_filename} &amp; Filled ${totalFilled} Fields!`,
            `Target: <b>${resolvedCompany}</b> · Engine: <b>${engShow}</b> · Keywords: ${kwsShow || "JD-aligned"} · 🧠 ${memCount} Q&amp;As`,
            "#10b981"
          );
        }, 1800);

        setTimeout(() => {
          harvestAndSaveUserAnswers(false);
          if (stored.autoSubmitFinal === true) {
            const subBtn = findSubmitOrNextButton();
            if (subBtn) {
              createOrUpdateHud(
                `🚀 Auto-Pilot Submitting to ${resolvedCompany}!`,
                `Clicked "${(subBtn.innerText || subBtn.value || "Submit").trim().slice(0, 28)}" automatically.`,
                "#10b981"
              );
              simulateRealMouseClick(subBtn);
            }
          }
        }, 2300);
      });
    });
  }

  function findApplyLandingButton() {
    const explicitSelectors = [
      "button.jobs-apply-button",
      "a.jobs-apply-button",
      ".jobs-apply-button--top-card button",
      "a.apply-button",
      "button[aria-label*='Apply' i]",
      "a[aria-label*='Apply' i]",
      "a.postings-btn",
      "a[href*='/apply']"
    ];
    for (const sel of explicitSelectors) {
      const el = document.querySelector(sel);
      if (el && (el.offsetWidth > 0 || el.offsetHeight > 0)) return el;
    }
    const candidates = Array.from(document.querySelectorAll("a, button, input[type='button'], [role='button']"));
    for (const el of candidates) {
      if (el.closest("#pm-copilot-shadow-host")) continue;
      const txt = (el.innerText || el.value || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
      if (/^(apply|apply now|apply for this job|apply on company site|apply on company website|easy apply|apply externally)$/i.test(txt)) {
        return el;
      }
    }
    return null;
  }

  function findSubmitOrNextButton() {
    const candidates = querySelectorAllDeep("button[type='submit'], input[type='submit'], button, a[role='button']");
    for (const el of candidates) {
      const txt = (el.innerText || el.value || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
      if (/^(submit application|submit|send application|finish|apply|continue|next|review|save and continue)$/i.test(txt)) {
        const rect = el.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0) return el;
      }
    }
    return null;
  }

  function inspectPageAndAct() {
    if (!isExtensionContextValid()) {
      if (mainIntervalId) clearInterval(mainIntervalId);
      return;
    }
    attachLiveAnswerLearnerListeners();

    const fillableFields = getAllFillableFields();
    if (fillableFields.length >= 2 || (querySelectorAllDeep("input[type='file']").length > 0 && fillableFields.length >= 1)) {
      if (hasAutoStartedOnUrl !== window.location.href || fillableFields.length > lastFilledFieldCount) {
        executeApplicationTailorAndFill(false);
      }
      return;
    }

    const applyBtn = findApplyLandingButton();
    if (applyBtn) {
      const landingMeta = extractPageJobMetadataAndStructuredFields();
      safeStorageSet({
        cachedLandingMeta: {
          jd: landingMeta.description,
          company: landingMeta.company,
          title: landingMeta.title,
          ts: Date.now(),
        }
      });
      createOrUpdateHud(
        `Job Page Detected (${landingMeta.company})`,
        `Caching JD for <b>${landingMeta.company}</b> &amp; auto-clicking 'Apply'...`,
        "#3b82f6"
      );
      if (!window._pmClickedApplyOnce) {
        window._pmClickedApplyOnce = true;
        setTimeout(() => {
          simulateRealMouseClick(applyBtn);
          if (applyBtn.tagName === "A" && applyBtn.href && applyBtn.href.startsWith("http")) {
            window.location.href = applyBtn.href;
          }
        }, 500);
      }
    }
  }

  setTimeout(inspectPageAndAct, 600);
  setTimeout(inspectPageAndAct, 1600);
  mainIntervalId = setInterval(inspectPageAndAct, 2400);
})();
