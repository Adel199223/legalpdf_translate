(function () {
  if (window.__legalPdfGmailIntakeLoaded === true) {
    return;
  }
  window.__legalPdfGmailIntakeLoaded = true;

  const BANNER_ID = "legalpdf-gmail-intake-banner";
  const PICKER_ID = "legalpdf-gmail-message-picker";
  const DEBUG_TRIGGER_EVENT = "legalpdf-gmail-intake-debug-trigger";
  const DEBUG_RESULT_EVENT = "legalpdf-gmail-intake-debug-result";

  function showBanner(message, kind) {
    const existing = document.getElementById(BANNER_ID);
    if (existing) {
      existing.remove();
    }

    const banner = document.createElement("div");
    banner.id = BANNER_ID;
    banner.textContent = message;
    banner.style.position = "fixed";
    banner.style.top = "20px";
    banner.style.right = "20px";
    banner.style.zIndex = "2147483647";
    banner.style.maxWidth = "360px";
    banner.style.padding = "12px 16px";
    banner.style.borderRadius = "12px";
    banner.style.boxShadow = "0 10px 32px rgba(0, 0, 0, 0.25)";
    banner.style.font = "500 13px/1.4 Arial, sans-serif";
    banner.style.color = "#101828";
    if (kind === "success") {
      banner.style.background = "#D1FADF";
      banner.style.border = "1px solid #6CE9A6";
    } else if (kind === "info") {
      banner.style.background = "#D9F0FF";
      banner.style.border = "1px solid #84CAFF";
    } else {
      banner.style.background = "#FEE4E2";
      banner.style.border = "1px solid #FDA29B";
    }
    document.documentElement.appendChild(banner);
    window.setTimeout(() => banner.remove(), 4500);
  }

  function visibleElements(selector) {
    return Array.from(document.querySelectorAll(selector)).filter((node) => {
      return node instanceof HTMLElement && node.offsetParent !== null;
    });
  }

  function extractAccountEmail() {
    const candidates = [
      'a[aria-label*="@"][href*="SignOutOptions"]',
      'a[aria-label*="@"][role="button"]',
      'div[aria-label*="@"][role="button"]',
      'button[aria-label*="@"]'
    ];
    const emailPattern = /[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/i;
    for (const selector of candidates) {
      const node = document.querySelector(selector);
      if (!(node instanceof HTMLElement)) {
        continue;
      }
      const label = String(node.getAttribute("aria-label") ?? "").trim();
      const match = label.match(emailPattern);
      if (match) {
        return match[0];
      }
    }
    return null;
  }

  function extractThreadId(candidate) {
    const nearest = candidate.closest("[data-legacy-thread-id]");
    const nearestThreadId = nearest?.getAttribute("data-legacy-thread-id")?.trim();
    if (nearestThreadId) {
      return nearestThreadId;
    }

    const visibleThreadIds = new Set(
      visibleElements("[data-legacy-thread-id]")
        .map((node) => node.getAttribute("data-legacy-thread-id")?.trim() ?? "")
        .filter((value) => value !== "")
    );
    if (visibleThreadIds.size === 1) {
      return Array.from(visibleThreadIds)[0];
    }
    throw new Error("The open Gmail thread is not identifiable exactly.");
  }

  function buildMailContextFromNode(candidate) {
    const messageId = candidate.getAttribute("data-legacy-message-id")?.trim() ?? "";
    if (messageId === "") {
      throw new Error("The Gmail message id is unavailable for the open message.");
    }
    const threadId = extractThreadId(candidate);
    const subject = document.querySelector("h2.hP")?.textContent?.trim() ?? "";
    return {
      message_id: messageId,
      thread_id: threadId,
      subject,
      account_email: extractAccountEmail(),
      source_gmail_url: window.location.href
    };
  }

  function parseDownloadUrlFilename(downloadUrl) {
    const raw = String(downloadUrl || "").trim();
    if (!raw) {
      return "";
    }
    const firstColon = raw.indexOf(":");
    const httpIdx = raw.indexOf(":https://");
    const altHttpIdx = httpIdx >= 0 ? httpIdx : raw.indexOf(":http://");
    if (firstColon > 0 && altHttpIdx > firstColon) {
      const encodedName = raw.slice(firstColon + 1, altHttpIdx).trim();
      if (encodedName) {
        try {
          return decodeURIComponent(encodedName).trim();
        } catch {
          return encodedName;
        }
      }
    }
    return "";
  }

  function cleanAttachmentLabel(raw) {
    let text = String(raw || "").replace(/\s+/g, " ").trim();
    if (!text) {
      return "";
    }
    text = text
      .replace(/^Preview attachment\s+/i, "")
      .replace(/^Download attachment\s+/i, "")
      .replace(/\s*(?:Edit with Google Docs|Open with [^]+?Download|Save to Drive|Organize in Drive|Add to Drive|Scanned by Gmail|Preview)\b.*$/i, "")
      .replace(/\s*\b(?:Download|Add to Drive|Save to Drive)\b\s*$/i, "")
      .replace(/\s*\(\s*\d+(?:[.,]\d+)?\s*(?:B|KB|MB|GB)\s*\)\s*$/i, "")
      .replace(/\s+\d+(?:[.,]\d+)?\s*(?:B|KB|MB|GB)\s*$/i, "")
      .trim();
    if (
      !text ||
      /^(?:Download|Add to Drive|Save to Drive|Organize in Drive|Edit with Google Docs|Preview|Open with)$/i.test(text)
    ) {
      return "";
    }
    return text;
  }

  function extractAttachmentNamesFromCandidate(candidate) {
    const names = [];
    const seen = new Set();
    const pushName = (rawName) => {
      const cleaned = cleanAttachmentLabel(rawName);
      if (!cleaned) {
        return;
      }
      const key = cleaned.toLowerCase();
      if (seen.has(key)) {
        return;
      }
      seen.add(key);
      names.push(cleaned);
    };

    const downloadNodes = Array.from(candidate.querySelectorAll("[download_url]"));
    for (const node of downloadNodes) {
      const fromUrl = parseDownloadUrlFilename(node.getAttribute?.("download_url"));
      if (fromUrl) {
        pushName(fromUrl);
        continue;
      }
      const labelNode = node.querySelector?.(".aV3");
      pushName(labelNode ? labelNode.textContent : node.textContent);
    }

    if (names.length === 0) {
      const fallbackNodes = Array.from(candidate.querySelectorAll(".aZo .aV3, a[aria-label*='Download']"));
      for (const node of fallbackNodes) {
        pushName(node.textContent || node.getAttribute?.("aria-label") || "");
      }
    }

    return names.slice(0, 6);
  }

  function summarizeCandidateNode(candidate, index) {
    const messageId = candidate.getAttribute("data-legacy-message-id")?.trim() ?? "";
    const senderNode = candidate.querySelector("span.gD[email], .gD");
    const senderName = senderNode?.getAttribute("name")?.trim() || senderNode?.textContent?.trim() || "Unknown sender";
    const senderEmail = senderNode?.getAttribute("email")?.trim() || "";
    const senderLabel = senderEmail && senderEmail !== senderName ? `${senderName} <${senderEmail}>` : senderName;
    const dateNode = candidate.querySelector("span.g3[title], span.g3");
    const dateLabel = dateNode?.getAttribute("title")?.trim() || dateNode?.textContent?.trim() || "";
    const attachmentNames = extractAttachmentNamesFromCandidate(candidate);
    const bodyText = (candidate.querySelector("div.a3s")?.textContent || "").replace(/\s+/g, " ").trim();
    const snippet = bodyText.length > 120 ? `${bodyText.slice(0, 117)}...` : bodyText;
    return {
      index,
      messageId,
      senderLabel,
      dateLabel,
      attachmentNames,
      snippet,
      context: buildMailContextFromNode(candidate)
    };
  }

  function promptCandidatePicker(candidates, onDone) {
    const existing = document.getElementById(PICKER_ID);
    if (existing) {
      existing.remove();
    }
    const summaries = candidates.map((node, idx) => summarizeCandidateNode(node, idx));
    const backdrop = document.createElement("div");
    backdrop.id = PICKER_ID;
    backdrop.setAttribute("role", "dialog");
    backdrop.setAttribute("aria-modal", "true");
    backdrop.style.cssText = "position:fixed;inset:0;z-index:2147483647;background:rgba(15,23,42,0.58);display:flex;align-items:center;justify-content:center;padding:20px;font:14px/1.4 Arial,sans-serif;";

    const card = document.createElement("div");
    card.style.cssText = "background:#0f172a;color:#f8fafc;border:1px solid #334155;border-radius:14px;max-width:560px;width:100%;max-height:80vh;display:flex;flex-direction:column;box-shadow:0 20px 50px rgba(0,0,0,0.45);overflow:hidden;";

    const header = document.createElement("div");
    header.style.cssText = "padding:16px 18px;border-bottom:1px solid #1e293b;display:flex;justify-content:space-between;align-items:center;gap:12px;";
    const title = document.createElement("strong");
    title.textContent = `Multiple expanded messages (${summaries.length}) — choose which message to import`;
    title.style.fontSize = "15px";
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.textContent = "Cancel";
    cancelBtn.style.cssText = "background:#1e293b;color:#e2e8f0;border:1px solid #475569;border-radius:8px;padding:6px 12px;cursor:pointer;";
    header.append(title, cancelBtn);

    const list = document.createElement("div");
    list.style.cssText = "padding:12px 18px;overflow-y:auto;display:flex;flex-direction:column;gap:10px;";

    const cleanup = () => {
      document.removeEventListener("keydown", onKeyDown, true);
      backdrop.remove();
    };
    const finish = (result) => {
      cleanup();
      onDone(result);
    };
    const onKeyDown = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        finish({ ok: false, cancelled: true, message: "Gmail intake selection cancelled." });
      }
    };
    cancelBtn.addEventListener("click", () => finish({ ok: false, cancelled: true, message: "Gmail intake selection cancelled." }));
    backdrop.addEventListener("click", (event) => {
      if (event.target === backdrop) {
        finish({ ok: false, cancelled: true, message: "Gmail intake selection cancelled." });
      }
    });
    document.addEventListener("keydown", onKeyDown, true);

    summaries.forEach((item, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.style.cssText = "text-align:left;background:#1e293b;color:#f8fafc;border:1px solid #334155;border-radius:10px;padding:12px;cursor:pointer;display:flex;flex-direction:column;gap:4px;";
      const topRow = document.createElement("div");
      topRow.style.cssText = "display:flex;justify-content:space-between;gap:8px;font-weight:600;";
      const senderSpan = document.createElement("span");
      senderSpan.textContent = `${idx + 1}. ${item.senderLabel}`;
      const dateSpan = document.createElement("span");
      dateSpan.textContent = item.dateLabel;
      dateSpan.style.cssText = "font-weight:400;color:#94a3b8;font-size:12px;white-space:nowrap;";
      topRow.append(senderSpan, dateSpan);
      btn.appendChild(topRow);

      if (item.attachmentNames.length > 0) {
        const attEl = document.createElement("div");
        attEl.textContent = `Attachments (${item.attachmentNames.length}): ${item.attachmentNames.join(", ")}`;
        attEl.style.cssText = "font-size:12px;color:#38bdf8;";
        btn.appendChild(attEl);
      }
      if (item.snippet) {
        const snipEl = document.createElement("div");
        snipEl.textContent = item.snippet;
        snipEl.style.cssText = "font-size:12px;color:#cbd5e1;";
        btn.appendChild(snipEl);
      }
      btn.addEventListener("click", () => finish({ ok: true, context: item.context }));
      list.appendChild(btn);
    });

    card.append(header, list);
    backdrop.appendChild(card);
    document.documentElement.appendChild(backdrop);
  }

  function extractExactMailContext() {
    const candidates = visibleElements("[data-message-id][data-legacy-message-id]");
    if (candidates.length === 0) {
      throw new Error("Open an expanded Gmail message before sending intake.");
    }
    if (candidates.length > 1) {
      throw new Error("Multiple expanded Gmail messages found.");
    }
    return buildMailContextFromNode(candidates[0]);
  }

  function dispatchDebugResult(detail) {
    window.dispatchEvent(new CustomEvent(DEBUG_RESULT_EVENT, {
      detail: detail && typeof detail === "object" ? detail : {}
    }));
  }

  function triggerDebugClick(detail) {
    chrome.runtime.sendMessage({
      type: "gmail-intake-debug-click",
      detail: detail && typeof detail === "object" ? detail : {}
    }, (response) => {
      const runtimeError = chrome.runtime?.lastError;
      if (runtimeError) {
        dispatchDebugResult({
          ok: false,
          message: String(runtimeError.message || "debug_click_failed")
        });
        return;
      }
      dispatchDebugResult(response && typeof response === "object"
        ? response
        : { ok: true });
    });
  }

  window.addEventListener(DEBUG_TRIGGER_EVENT, (event) => {
    triggerDebugClick(event instanceof CustomEvent ? event.detail : {});
  });

  window.addEventListener("message", (event) => {
    if (event.source !== window) {
      return;
    }
    const payload = event.data;
    if (!payload || typeof payload !== "object") {
      return;
    }
    if (payload.type !== DEBUG_TRIGGER_EVENT) {
      return;
    }
    triggerDebugClick(payload.detail);
  });

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message || typeof message !== "object") {
      return false;
    }

    if (message.type === "gmail-intake-ping") {
      sendResponse({ ok: true, type: "gmail-intake-ready" });
      return false;
    }

    if (message.type === "gmail-intake-status") {
      const kind =
        message.kind === "success"
          ? "success"
          : message.kind === "info"
            ? "info"
            : "error";
      const text =
        typeof message.message === "string" && message.message.trim() !== ""
          ? message.message.trim()
          : kind === "success"
            ? "Gmail intake accepted."
            : kind === "info"
              ? "Gmail intake is still in progress."
            : "Gmail intake failed.";
      showBanner(text, kind);
      return false;
    }

    if (message.type === "gmail-intake-extract") {
      try {
        const candidates = visibleElements("[data-message-id][data-legacy-message-id]");
        if (candidates.length > 1) {
          promptCandidatePicker(candidates, (result) => {
            if (!result.ok && !result.cancelled) {
              showBanner(result.message || "Could not select Gmail message.", "error");
            }
            sendResponse(result);
          });
          return true;
        }
        const context = extractExactMailContext();
        sendResponse({ ok: true, context });
      } catch (error) {
        const failure =
          error instanceof Error && error.message.trim() !== ""
            ? error.message.trim()
            : "The open Gmail message is not identifiable exactly.";
        showBanner(failure, "error");
        sendResponse({ ok: false, message: failure });
      }
      return false;
    }

    return false;
  });
})();
