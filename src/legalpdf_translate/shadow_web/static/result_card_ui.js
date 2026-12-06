import {
  appendMultilineText,
  clearNode,
  createTextElement,
  setNodeTitle,
  setText,
} from "./safe_rendering.js";

export function createStatusChip(label, toneClass) {
  return createTextElement("span", label, `status-chip ${toneClass}`);
}

export function createResultHeader({ title = "", message = "", label = "", tone = "info" }) {
  const header = document.createElement("div");
  header.className = "result-header";
  const copy = document.createElement("div");
  copy.appendChild(createTextElement("strong", title));
  if (String(message ?? "")) {
    copy.appendChild(createTextElement("p", message));
  }
  header.appendChild(copy);
  header.appendChild(createStatusChip(label, tone));
  return header;
}

export function appendResultGridItem(container, title, value, { className = "", multiline = false, titleValue = null } = {}) {
  const item = document.createElement("div");
  item.appendChild(createTextElement("h3", title));
  const paragraph = document.createElement("p");
  if (className) {
    paragraph.className = className;
  }
  if (titleValue !== null && titleValue !== undefined) {
    setNodeTitle(paragraph, titleValue);
  }
  if (multiline) {
    appendMultilineText(paragraph, value);
  } else {
    setText(paragraph, value);
  }
  item.appendChild(paragraph);
  container.appendChild(item);
  return item;
}

export function renderResultHeaderCardInto(container, card = {}) {
  if (!container) {
    return undefined;
  }

  if (!card.available) {
    container.classList.add("empty-state");
    container.textContent = card.emptyText || "";
    return container;
  }

  container.classList.remove("empty-state");
  clearNode(container);

  const header = document.createElement("div");
  header.className = "result-header";
  const copy = document.createElement("div");
  copy.appendChild(createTextElement("strong", card.title || ""));

  const message = createTextElement("p", card.message || "");
  const detailLines = (Array.isArray(card.detailLines) ? card.detailLines : []).filter(Boolean);
  if (detailLines.length) {
    message.appendChild(document.createElement("br"));
    message.appendChild(document.createElement("br"));
    appendMultilineText(message, detailLines.join("\n"));
  }
  copy.appendChild(message);

  header.appendChild(copy);
  header.appendChild(createStatusChip(card.label || "", card.tone || "info"));
  container.appendChild(header);
  return container;
}

export function renderTranslationResultCardInto(container, card = {}) {
  if (!container) {
    return undefined;
  }

  if (card.empty) {
    container.classList.add("empty-state");
    container.textContent = card.emptyText || "";
    return container;
  }

  container.classList.remove("empty-state");
  clearNode(container);

  const header = document.createElement("div");
  header.className = "result-header";

  const copy = document.createElement("div");
  copy.appendChild(createTextElement("strong", card.title || ""));

  const summary = document.createElement("p");
  const summaryLines = (Array.isArray(card.summaryLines) ? card.summaryLines : []).map((line) => String(line ?? ""));
  appendMultilineText(summary, summaryLines.join("\n"));
  copy.appendChild(summary);

  const footer = String(card.footer || "");
  if (footer) {
    copy.appendChild(createTextElement("p", footer));
  }

  header.appendChild(copy);
  header.appendChild(createStatusChip(card.label || "", card.tone || "info"));
  container.appendChild(header);
  return container;
}

export function renderArabicReviewCardInto(nodes = {}, card = {}) {
  const {
    card: cardNode,
    title,
    copy,
    chip,
    docxLabel,
    docxPath,
    openButton,
    continueNowButton,
    continueWithoutChangesButton,
  } = nodes || {};
  if (
    !cardNode
    || !title
    || !copy
    || !chip
    || !docxLabel
    || !docxPath
    || !openButton
    || !continueNowButton
    || !continueWithoutChangesButton
  ) {
    return undefined;
  }

  cardNode.classList.toggle("hidden", !card.show);
  if (!card.show) {
    return cardNode;
  }

  setText(docxLabel, card.docxLabel || "");
  setText(title, card.title || "");
  setText(copy, card.copy || "");
  setText(docxPath, card.docxPath || "");
  setText(chip, card.chipLabel || "");
  chip.className = `status-chip ${card.chipTone || ""}`;
  setText(openButton, card.openLabel || "");
  setText(continueNowButton, card.continueNowLabel || "");
  setText(continueWithoutChangesButton, card.continueWithoutChangesLabel || "");
  openButton.disabled = Boolean(card.openDisabled);
  continueNowButton.disabled = Boolean(card.continueNowDisabled);
  continueWithoutChangesButton.disabled = Boolean(card.continueWithoutChangesDisabled);
  return cardNode;
}

export function renderQualityReviewCardInto(nodes = {}, card = {}) {
  const {
    card: cardNode,
    title,
    copy,
    chip,
    list,
    approveButton,
  } = nodes || {};
  if (!cardNode || !title || !copy || !chip || !list || !approveButton) {
    return undefined;
  }

  const visible = Boolean(card.visible);
  cardNode.classList.toggle("hidden", !visible);
  clearNode(list);
  if (!visible) {
    approveButton.classList.add("hidden");
    approveButton.disabled = true;
    return cardNode;
  }

  setText(title, card.title || "Translation quality verification");
  setText(copy, card.copy || "");
  setText(chip, card.chipLabel || "Verified");
  chip.className = `status-chip ${card.chipTone || "info"}`;

  const warnings = Array.isArray(card.warnings) ? card.warnings : [];
  for (const item of warnings) {
    if (!item || typeof item !== "object") {
      continue;
    }
    const li = document.createElement("li");
    const sev = String(item.severity || "info").toUpperCase();
    const pagePrefix = item.page_number ? `Page ${item.page_number}` : "Run";
    const heading = String(item.title || item.category || "Warning").trim();
    const message = String(item.message || "").trim();
    const action = String(item.action_needed || "").trim();
    li.appendChild(createTextElement("strong", `[${sev}] ${pagePrefix}: ${heading}`));
    if (message) {
      li.appendChild(createTextElement("p", message));
    }
    if (item.source_excerpt || item.translation_excerpt) {
      const excerpts = [
        item.source_excerpt ? `Source: ${item.source_excerpt}` : "",
        item.translation_excerpt ? `Translation: ${item.translation_excerpt}` : "",
      ].filter(Boolean).join(" | ");
      li.appendChild(createTextElement("p", excerpts));
    }
    if (action) {
      li.appendChild(createTextElement("p", `Next step: ${action}`));
    }
    list.appendChild(li);
  }

  const showApprove = Boolean(card.requiresApproval && !card.approved);
  approveButton.classList.toggle("hidden", !showApprove);
  approveButton.disabled = !showApprove;
  setText(approveButton, card.approveLabel || "I reviewed the document and approve delivery");
  return cardNode;
}
