from __future__ import annotations

from .browser_esm_probe import run_browser_esm_json_probe


def _run_review_state_probe() -> dict[str, object]:
    script = """
const reviewModule = await import(__GMAIL_REVIEW_MODULE_URL__);
const stageModule = await import(__GMAIL_STAGE_PRESENTATION_MODULE_URL__);

const memory = new Map();
const storage = {{
  getItem(key) {{
    return memory.has(key) ? memory.get(key) : null;
  }},
  setItem(key, value) {{
    memory.set(key, String(value));
  }},
  removeItem(key) {{
    memory.delete(key);
  }},
}};

const context = {{ runtimeMode: "live", workspaceId: "gmail-intake" }};
const results = {{}};

results.initial = reviewModule.readConsumedReviewState(storage, context);
reviewModule.writeConsumedReviewState(storage, context, {{ reviewEventId: 5, messageSignature: "sig-5" }});
results.afterWrite = reviewModule.readConsumedReviewState(storage, context);

results.openFresh = reviewModule.shouldAutoOpenReview({{
  reviewEventId: 5,
  messageSignature: "sig-5",
  consumedReviewEventId: 0,
  consumedMessageSignature: "",
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: null,
}});

results.noReopenSame = reviewModule.shouldAutoOpenReview({{
  reviewEventId: 5,
  messageSignature: "sig-5",
  consumedReviewEventId: 5,
  consumedMessageSignature: "sig-5",
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: null,
}});

results.noOpenWithSession = reviewModule.shouldAutoOpenReview({{
  reviewEventId: 6,
  messageSignature: "sig-6",
  consumedReviewEventId: 5,
  consumedMessageSignature: "sig-5",
  loadResult: {{ ok: true, message: {{ message_id: "msg-2" }} }},
  activeSession: {{ kind: "translation" }},
}});

results.openOnNewerEvent = reviewModule.shouldAutoOpenReview({{
  reviewEventId: 6,
  messageSignature: "sig-6",
  consumedReviewEventId: 5,
  consumedMessageSignature: "sig-5",
  loadResult: {{ ok: true, message: {{ message_id: "msg-2" }} }},
  activeSession: null,
}});

results.openOnResetEpoch = reviewModule.shouldAutoOpenReview({{
  reviewEventId: 1,
  messageSignature: "sig-reset",
  consumedReviewEventId: 5,
  consumedMessageSignature: "sig-5",
  loadResult: {{ ok: true, message: {{ message_id: "msg-reset" }} }},
  activeSession: null,
}});

results.stageIdle = reviewModule.deriveGmailStage({{
  loadResult: null,
  activeSession: null,
}});
results.stageReview = reviewModule.deriveGmailStage({{
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: null,
}});
results.stageTranslationRunning = reviewModule.deriveGmailStage({{
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: {{ kind: "translation", completed: false, current_item_number: 1, total_items: 2 }},
  translationUi: {{ currentJobStatus: "running", hasCompletionSurface: false, completionDrawerOpen: false }},
}});
results.stageTranslationRecovery = reviewModule.deriveGmailStage({{
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: {{
    kind: "translation",
    completed: false,
    current_item_number: 1,
    total_items: 2,
    session_id: "batch-a", selected_target_lang: "AR",
    message: {{message_id: "msg-1", thread_id: "thread-1"}},
    current_attachment: {{ attachment: {{ filename: "sentença 305.pdf", attachment_id: "att-1" }}, saved_path: "C:/tmp/source.pdf", start_page: 1 }},
  }},
  translationUi: {{
    currentJobStatus: "failed",
    currentJobKind: "translate",
    currentJobHasSaveSeed: false,
    currentJobRecoveryRequired: true,
    currentJobId: "tx-retained",
    runtimeJobs: [{{job_id: "tx-retained", job_kind: "translate", status: "failed", config: {{source_path: "C:/tmp/source.pdf", target_lang: "AR", start_page: 1,
      gmail_batch_context: {{session_id: "batch-a", message_id: "msg-1", thread_id: "thread-1", attachment_id: "att-1"}}
    }}}}],
    hasCompletionSurface: false,
    completionDrawerOpen: false,
  }},
}});
results.stageTranslationSave = reviewModule.deriveGmailStage({{
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: {{ kind: "translation", completed: false, current_item_number: 1, total_items: 2 }},
  translationUi: {{ currentJobStatus: "completed", hasCompletionSurface: true, completionDrawerOpen: false }},
}});
results.stageTranslationFinalize = reviewModule.deriveGmailStage({{
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: {{ kind: "translation", completed: true, current_item_number: 2, total_items: 2 }},
}});
results.stageInterpretationReview = reviewModule.deriveGmailStage({{
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: {{ kind: "interpretation", completed: false }},
  interpretationUi: {{ exportReady: false }},
}});
results.stageInterpretationFinalize = reviewModule.deriveGmailStage({{
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: {{ kind: "interpretation", completed: false }},
  interpretationUi: {{ exportReady: true }},
}});
results.workflowTranslation = reviewModule.deriveGmailWorkflowPresentation({{
  workflowKind: "translation",
}});
results.workflowInterpretation = reviewModule.deriveGmailWorkflowPresentation({{
  workflowKind: "interpretation",
}});
results.kindPdf = reviewModule.deriveGmailAttachmentKindLabel("application/pdf");
results.kindImage = reviewModule.deriveGmailAttachmentKindLabel("image/png");
results.kindUnknown = reviewModule.deriveGmailAttachmentKindLabel("application/octet-stream");
results.startEditablePdfTranslation = reviewModule.deriveGmailAttachmentStartEditable({{
  workflowKind: "translation",
  mimeType: "application/pdf",
}});
results.startEditablePdfInterpretation = reviewModule.deriveGmailAttachmentStartEditable({{
  workflowKind: "interpretation",
  mimeType: "application/pdf",
}});
results.startEditableImageTranslation = reviewModule.deriveGmailAttachmentStartEditable({{
  workflowKind: "translation",
  mimeType: "image/png",
}});
results.startEditableAttachmentObject = reviewModule.deriveGmailAttachmentStartEditable({{
  workflowKind: "translation",
  attachment: {{ mime_type: " APPLICATION/PDF " }},
}});
results.startEditableParameterizedPdf = reviewModule.deriveGmailAttachmentStartEditable({{
  workflowKind: "translation",
  mimeType: "application/pdf; name=demo.pdf",
}});
results.startEditableXPdf = reviewModule.deriveGmailAttachmentStartEditable({{
  workflowKind: "translation",
  mimeType: "application/x-pdf",
}});
results.clampPdfHigh = reviewModule.clampGmailAttachmentStartPage({{
  editable: true,
  rawValue: "8",
  pageCount: 5,
}});
results.clampPdfInvalid = reviewModule.clampGmailAttachmentStartPage({{
  editable: true,
  rawValue: "<script>bad()</script>",
  pageCount: 5,
}});
results.clampPdfNoPageCount = reviewModule.clampGmailAttachmentStartPage({{
  editable: true,
  rawValue: "12",
  pageCount: 0,
}});
results.clampNonEditable = reviewModule.clampGmailAttachmentStartPage({{
  editable: false,
  rawValue: "8",
  pageCount: 5,
}});
results.normalizedSelectionBad = reviewModule.normalizeGmailAttachmentSelectionState({{
  selected: 1,
  startPage: "not-a-number",
  pageCount: -7,
}});
results.normalizedSelectionNull = reviewModule.normalizeGmailAttachmentSelectionState();
const pdfAttachment = {{ attachment_id: "att-pdf", mime_type: "application/pdf", filename: "doc.pdf" }};
const imageAttachment = {{ attachment_id: "att-image", mime_type: "image/png", filename: "image.png" }};
const otherAttachment = {{ attachment_id: "att-other", mime_type: "application/octet-stream", filename: "other.bin" }};
const mapEntries = (map) => Object.fromEntries(Array.from(map.entries()));
const baseSelection = reviewModule.buildGmailSelectionStateMap({{
  attachments: [pdfAttachment, imageAttachment],
  existingSelectionState: new Map([
    ["att-pdf", {{ selected: true, startPage: "9", pageCount: 5 }}],
    ["att-image", {{ selected: true, startPage: "4", pageCount: 0 }}],
  ]),
  workflowKind: "translation",
}});
results.selectionBase = mapEntries(baseSelection);
const translationSelection = reviewModule.buildGmailSelectionStateMap({{
  attachments: [pdfAttachment, imageAttachment],
  existingSelectionState: new Map(),
  activeSession: {{
    kind: "translation",
    attachments: [
      {{ attachment: pdfAttachment, start_page: 7, page_count: 5 }},
      {{ attachment: imageAttachment, start_page: 4, page_count: 0 }},
    ],
  }},
  workflowKind: "translation",
}});
results.selectionTranslationSession = mapEntries(translationSelection);
const interpretationSelection = reviewModule.buildGmailSelectionStateMap({{
  attachments: [pdfAttachment, imageAttachment, otherAttachment],
  existingSelectionState: new Map([
    ["att-pdf", {{ selected: true, startPage: 3, pageCount: 5 }}],
    ["att-other", {{ selected: true, startPage: 2, pageCount: 0 }}],
  ]),
  activeSession: {{
    kind: "interpretation",
    attachment: {{
      attachment: imageAttachment,
      page_count: 3,
    }},
  }},
  workflowKind: "interpretation",
}});
results.selectionInterpretationSession = mapEntries(interpretationSelection);
results.selectionNull = mapEntries(reviewModule.buildGmailSelectionStateMap());
results.defaultTranslationSelection = mapEntries(reviewModule.applyGmailWorkflowSelectionDefaults({{
  attachments: [pdfAttachment, imageAttachment],
  selectionState: new Map([
    ["att-pdf", {{ selected: true, startPage: "9", pageCount: 5 }}],
    ["att-image", {{ selected: true, startPage: "4", pageCount: 0 }}],
    ["stale-att", {{ selected: true, startPage: 8, pageCount: 0 }}],
  ]),
  workflowKind: "translation",
}}));
results.defaultInterpretationSelection = mapEntries(reviewModule.applyGmailWorkflowSelectionDefaults({{
  attachments: [pdfAttachment, imageAttachment, otherAttachment],
  selectionState: new Map([
    ["att-pdf", {{ selected: true, startPage: 5, pageCount: 7 }}],
    ["att-image", {{ selected: true, startPage: 4, pageCount: 2 }}],
    ["stale-att", {{ selected: true, startPage: 8, pageCount: 0 }}],
  ]),
  workflowKind: "interpretation",
}}));
results.defaultObjectInterpretationSelection = mapEntries(reviewModule.applyGmailWorkflowSelectionDefaults({{
  attachments: [pdfAttachment, imageAttachment],
  selectionState: {{
    "att-pdf": {{ selected: false, startPage: "<script>bad()</script>", pageCount: "bad" }},
    "att-image": {{ selected: 1, startPage: "7", pageCount: 4 }},
  }},
  workflowKind: "interpretation",
}}));
results.defaultNullSelection = mapEntries(reviewModule.applyGmailWorkflowSelectionDefaults());
results.updateTranslationSelection = mapEntries(reviewModule.buildGmailAttachmentSelectionUpdate({{
  attachments: [pdfAttachment, imageAttachment],
  selectionState: new Map([
    ["att-pdf", {{ selected: false, startPage: "<script>bad()</script>", pageCount: 4 }}],
    ["att-image", {{ selected: true, startPage: 3, pageCount: 0 }}],
    ["stale-att", {{ selected: true, startPage: 8, pageCount: 0 }}],
  ]),
  attachmentId: "att-pdf",
  selected: true,
  workflowKind: "translation",
}}));
results.updateInterpretationSelection = mapEntries(reviewModule.buildGmailAttachmentSelectionUpdate({{
  attachments: [pdfAttachment, imageAttachment, otherAttachment],
  selectionState: new Map([
    ["att-pdf", {{ selected: true, startPage: 5, pageCount: 7 }}],
    ["att-image", {{ selected: false, startPage: 3, pageCount: 2 }}],
    ["att-other", {{ selected: true, startPage: 2, pageCount: 0 }}],
    ["stale-att", {{ selected: true, startPage: 8, pageCount: 0 }}],
  ]),
  attachmentId: "att-image",
  selected: true,
  workflowKind: "interpretation",
}}));
results.updateInterpretationDeselect = mapEntries(reviewModule.buildGmailAttachmentSelectionUpdate({{
  attachments: [pdfAttachment, imageAttachment],
  selectionState: new Map([
    ["att-pdf", {{ selected: true, startPage: 5, pageCount: 7 }}],
    ["att-image", {{ selected: true, startPage: 3, pageCount: 2 }}],
  ]),
  attachmentId: "att-image",
  selected: false,
  workflowKind: "interpretation",
}}));
results.updateMissingSelection = mapEntries(reviewModule.buildGmailAttachmentSelectionUpdate({{
  attachments: [pdfAttachment],
  selectionState: new Map([
    ["att-pdf", {{ selected: true, startPage: 2, pageCount: 3 }}],
  ]),
  attachmentId: "missing",
  selected: true,
  workflowKind: "translation",
}}));
results.updateObjectSelection = mapEntries(reviewModule.buildGmailAttachmentSelectionUpdate({{
  attachments: [pdfAttachment],
  selectionState: {{
    "att-pdf": {{ selected: 1, startPage: "99", pageCount: 2 }},
  }},
  attachmentId: "att-pdf",
  selected: true,
  workflowKind: "translation",
}}));
results.startPageUpdatePdfHigh = reviewModule.buildGmailAttachmentStartPageUpdate({{
  attachment: pdfAttachment,
  state: {{ selected: true, startPage: 2, pageCount: 5 }},
  value: "8",
  workflowKind: "translation",
}});
results.startPageUpdatePdfInvalid = reviewModule.buildGmailAttachmentStartPageUpdate({{
  attachment: pdfAttachment,
  state: {{ selected: false, startPage: 4, pageCount: 5 }},
  value: "<script>bad()</script>",
  workflowKind: "translation",
}});
results.startPageUpdateImage = reviewModule.buildGmailAttachmentStartPageUpdate({{
  attachment: imageAttachment,
  state: {{ selected: true, startPage: 4, pageCount: 3 }},
  value: "7",
  workflowKind: "translation",
}});
results.startPageUpdateInterpretationPdf = reviewModule.buildGmailAttachmentStartPageUpdate({{
  attachment: pdfAttachment,
  state: {{ selected: true, startPage: 5, pageCount: 7 }},
  value: "6",
  workflowKind: "interpretation",
}});
results.startPageUpdateNull = reviewModule.buildGmailAttachmentStartPageUpdate();
results.pageCountUpdatePdfClamp = reviewModule.buildGmailAttachmentPageCountUpdate({{
  attachment: pdfAttachment,
  state: {{ selected: true, startPage: 9, pageCount: 9 }},
  pageCount: "4",
  workflowKind: "translation",
}});
results.pageCountUpdatePdfInvalid = reviewModule.buildGmailAttachmentPageCountUpdate({{
  attachment: pdfAttachment,
  state: {{ selected: true, startPage: 9, pageCount: 9 }},
  pageCount: "<script>bad()</script>",
  workflowKind: "translation",
}});
results.pageCountUpdateImage = reviewModule.buildGmailAttachmentPageCountUpdate({{
  attachment: imageAttachment,
  state: {{ selected: true, startPage: 4, pageCount: 0 }},
  pageCount: 3,
  workflowKind: "translation",
}});
results.pageCountUpdateInterpretationPdf = reviewModule.buildGmailAttachmentPageCountUpdate({{
  attachment: pdfAttachment,
  state: {{ selected: true, startPage: 5, pageCount: 7 }},
  pageCount: 2,
  workflowKind: "interpretation",
}});
results.pageCountUpdateNull = reviewModule.buildGmailAttachmentPageCountUpdate();
const prepareSelections = reviewModule.buildGmailPrepareSelectionsPayload({{
  attachments: [pdfAttachment, imageAttachment, otherAttachment],
  selectionState: new Map([
    ["stale-att", {{ selected: true, startPage: 9, pageCount: 9 }}],
    ["att-pdf", {{ selected: true, startPage: "9", pageCount: 4 }}],
    ["att-image", {{ selected: true, startPage: "7", pageCount: 0 }}],
    ["att-other", {{ selected: false, startPage: 3, pageCount: 0 }}],
  ]),
  workflowKind: "translation",
}});
results.prepareSelections = prepareSelections;
results.prepareSelectionOrder = prepareSelections.map((item) => item.attachment_id);
results.prepareImageHasPageCount = Object.prototype.hasOwnProperty.call(prepareSelections[1] || {{}}, "page_count");
const objectPrepareSelections = reviewModule.buildGmailPrepareSelectionsPayload({{
  attachments: [pdfAttachment, otherAttachment],
  selectionState: {{
    "att-pdf": {{ selected: true, startPage: "<script>bad()</script>", pageCount: "bad" }},
    "att-other": {{ selected: true, startPage: 6, pageCount: -2 }},
    "att-missing": {{ selected: true, startPage: 2, pageCount: 3 }},
  }},
  workflowKind: "translation",
}});
results.prepareObjectSelections = objectPrepareSelections;
results.prepareObjectPdfHasPageCount = Object.prototype.hasOwnProperty.call(objectPrepareSelections[0] || {{}}, "page_count");
results.prepareObjectOtherHasPageCount = Object.prototype.hasOwnProperty.call(objectPrepareSelections[1] || {{}}, "page_count");
results.prepareInterpretationSelections = reviewModule.buildGmailPrepareSelectionsPayload({{
  attachments: [pdfAttachment, imageAttachment],
  selectionState: new Map([
    ["att-pdf", {{ selected: true, startPage: 5, pageCount: 5 }}],
    ["att-image", {{ selected: true, startPage: 4, pageCount: 3 }}],
  ]),
  workflowKind: "interpretation",
}});
results.prepareNullSelections = reviewModule.buildGmailPrepareSelectionsPayload();
results.activeAttachmentTranslation = reviewModule.deriveGmailActiveSessionAttachmentId({{
  kind: "translation",
  current_attachment: {{ attachment: {{ attachment_id: "att-pdf" }} }},
}});
results.activeAttachmentInterpretation = reviewModule.deriveGmailActiveSessionAttachmentId({{
  kind: "interpretation",
  attachment: {{ attachment: {{ attachment_id: "att-image" }} }},
}});
results.activeAttachmentMissing = reviewModule.deriveGmailActiveSessionAttachmentId(null);
const focusSelection = new Map([
  ["att-image", {{ selected: true, startPage: 1, pageCount: 0 }}],
]);
results.focusValidExisting = reviewModule.deriveGmailFocusedAttachmentId({{
  attachments: [pdfAttachment, imageAttachment, otherAttachment],
  selectionState: focusSelection,
  currentFocusedAttachmentId: "att-pdf",
  activeSession: {{ kind: "translation", current_attachment: {{ attachment: {{ attachment_id: "att-other" }} }} }},
}});
results.focusSelectedFallback = reviewModule.deriveGmailFocusedAttachmentId({{
  attachments: [pdfAttachment, imageAttachment, otherAttachment],
  selectionState: focusSelection,
  currentFocusedAttachmentId: "missing",
  activeSession: {{ kind: "translation", current_attachment: {{ attachment: {{ attachment_id: "att-other" }} }} }},
}});
results.focusActiveSessionFallback = reviewModule.deriveGmailFocusedAttachmentId({{
  attachments: [pdfAttachment, imageAttachment, otherAttachment],
  selectionState: new Map(),
  currentFocusedAttachmentId: "",
  activeSession: {{ kind: "translation", current_attachment: {{ attachment: {{ attachment_id: "att-other" }} }} }},
}});
results.focusFirstFallback = reviewModule.deriveGmailFocusedAttachmentId({{
  attachments: [pdfAttachment, imageAttachment],
  selectionState: new Map(),
  currentFocusedAttachmentId: "missing",
  activeSession: {{ kind: "translation", current_attachment: {{ attachment: {{ attachment_id: "missing" }} }} }},
}});
results.focusEmpty = reviewModule.deriveGmailFocusedAttachmentId({{
  attachments: [],
  selectionState: focusSelection,
  currentFocusedAttachmentId: "att-image",
  activeSession: {{ kind: "interpretation", attachment: {{ attachment: {{ attachment_id: "att-image" }} }} }},
}});
results.stagePresentationIdle = stageModule.buildGmailStagePresentation({{
  stage: "idle",
  activeSession: null,
}});
results.stagePresentationReview = stageModule.buildGmailStagePresentation({{
  stage: "review",
  activeSession: null,
}});
results.stagePresentationPrepared = stageModule.buildGmailStagePresentation({{
  stage: "translation_prepared",
  activeSession: {{
    kind: "translation",
    current_attachment: {{ attachment: {{ filename: "sentença 305.pdf" }} }},
  }},
}});
results.stagePresentationRunning = stageModule.buildGmailStagePresentation({{
  stage: "translation_running",
  activeSession: {{
    kind: "translation",
    current_attachment: {{ attachment: {{ filename: "sentença 305.pdf" }} }},
  }},
}});
results.stagePresentationSave = stageModule.buildGmailStagePresentation({{
  stage: "translation_save",
  activeSession: {{ kind: "translation" }},
}});
results.stagePresentationFinalize = stageModule.buildGmailStagePresentation({{
  stage: "translation_finalize",
  activeSession: {{
    kind: "translation",
    finalization_state: "draft_ready",
  }},
}});
results.stagePresentationInterpretationReview = stageModule.buildGmailStagePresentation({{
  stage: "interpretation_review",
  activeSession: {{ kind: "interpretation" }},
}});
results.stagePresentationInterpretationFinalize = stageModule.buildGmailStagePresentation({{
  stage: "interpretation_finalize",
  activeSession: {{ kind: "interpretation" }},
}});
results.ctaHidden = stageModule.buildGmailHomeCtaPresentation({{
  stage: "review",
  activeSession: null,
}});
results.ctaTranslationSave = stageModule.buildGmailHomeCtaPresentation({{
  stage: "translation_save",
  activeSession: {{ kind: "translation", current_item_number: 1, total_items: 2 }},
}});
results.ctaTranslationRecovery = stageModule.buildGmailHomeCtaPresentation({{
  stage: "translation_recovery",
  activeSession: {{
    kind: "translation",
    current_item_number: 1,
    total_items: 2,
    current_attachment: {{ attachment: {{ filename: "sentença 305.pdf" }} }},
  }},
}});
results.ctaTranslationFinalize = stageModule.buildGmailHomeCtaPresentation({{
  stage: "translation_finalize",
  activeSession: {{ kind: "translation", current_item_number: 2, total_items: 2 }},
}});
results.panelStatusDefaultReview = stageModule.buildGmailPanelStatusPresentation({{
  stage: "review",
  activeSession: null,
  loadResult: {{ ok: true }},
}});
results.panelStatusActiveStage = stageModule.buildGmailPanelStatusPresentation({{
  stage: "translation_running",
  activeSession: {{
    kind: "translation",
    current_attachment: {{ attachment: {{ filename: "sentença 305.pdf" }} }},
  }},
  loadResult: {{ ok: true }},
}});
results.panelStatusRecovered = stageModule.buildGmailPanelStatusPresentation({{
  stage: "idle",
  activeSession: null,
  loadResult: null,
  recoveredAction: {{ visible: true }},
}});
results.panelStatusClickDiagnostic = stageModule.buildGmailPanelStatusPresentation({{
  stage: "idle",
  activeSession: null,
  loadResult: null,
  clickDiagnostics: {{
    click_phase: "same_tab_redirect_started",
    bridge_context_posted: false,
  }},
}});
results.panelStatusNull = stageModule.buildGmailPanelStatusPresentation();
results.redoHidden = reviewModule.deriveGmailRedoAction({{
  activeSession: null,
  translationUi: {{}},
}});
results.redoFresh = reviewModule.deriveGmailRedoAction({{
  activeSession: {{
    kind: "translation",
    completed: false,
    session_id: "gmail_batch_1",
    selected_target_lang: "AR",
    current_item_number: 1,
    total_items: 2,
    message: {{ message_id: "msg-1", thread_id: "thr-1" }},
    current_attachment: {{
      attachment: {{ attachment_id: "att-1", filename: "sentença 305.pdf" }},
      saved_path: "C:/tmp/sentenca_305.pdf",
      start_page: 1,
      page_count: 5,
    }},
  }},
  translationUi: {{ runtimeJobs: [] }},
}});
results.redoMatchingCompleted = reviewModule.deriveGmailRedoAction({{
  activeSession: {{
    kind: "translation",
    completed: false,
    session_id: "gmail_batch_1",
    selected_target_lang: "AR",
    current_item_number: 1,
    total_items: 2,
    message: {{ message_id: "msg-1", thread_id: "thr-1" }},
    current_attachment: {{
      attachment: {{ attachment_id: "att-1", filename: "sentença 305.pdf" }},
      saved_path: "C:/tmp/sentenca_305.pdf",
      start_page: 1,
      page_count: 5,
    }},
  }},
  translationUi: {{
    runtimeJobs: [{{
      job_id: "tx-1",
      job_kind: "translate",
      status: "completed",
      config: {{
        source_path: "C:/tmp/sentenca_305.pdf",
        gmail_batch_context: {{
          source: "gmail_intake",
          session_id: "gmail_batch_1",
          message_id: "msg-1",
          thread_id: "thr-1",
          attachment_id: "att-1",
          selected_attachment_filename: "sentença 305.pdf",
          selected_attachment_count: 2,
          selected_target_lang: "AR",
          selected_start_page: 1,
          gmail_batch_session_report_path: "C:/tmp/session.json",
        }},
      }},
    }}],
  }},
}});
results.redoMatchingRunning = reviewModule.deriveGmailRedoAction({{
  activeSession: {{
    kind: "translation",
    completed: false,
    session_id: "gmail_batch_1",
    selected_target_lang: "AR",
    current_item_number: 1,
    total_items: 2,
    message: {{ message_id: "msg-1", thread_id: "thr-1" }},
    current_attachment: {{
      attachment: {{ attachment_id: "att-1", filename: "sentença 305.pdf" }},
      saved_path: "C:/tmp/sentenca_305.pdf",
      start_page: 1,
      page_count: 5,
    }},
  }},
  translationUi: {{
    runtimeJobs: [{{
      job_id: "tx-2",
      job_kind: "translate",
      status: "running",
      config: {{
        source_path: "C:/tmp/sentenca_305.pdf",
        gmail_batch_context: {{
          source: "gmail_intake",
          session_id: "gmail_batch_1",
          message_id: "msg-1",
          thread_id: "thr-1",
          attachment_id: "att-1",
          selected_attachment_filename: "sentença 305.pdf",
          selected_attachment_count: 2,
          selected_target_lang: "AR",
          selected_start_page: 1,
          gmail_batch_session_report_path: "C:/tmp/session.json",
        }},
      }},
    }}],
  }},
}});
results.ctaInterpretationFinalize = stageModule.buildGmailHomeCtaPresentation({{
  stage: "interpretation_finalize",
  activeSession: {{ kind: "interpretation" }},
}});
results.recoveredHidden = reviewModule.deriveRecoveredFinalizationAction({{
  restoredCompletedSession: null,
}});
results.recoveredVisible = reviewModule.deriveRecoveredFinalizationAction({{
  restoredCompletedSession: {{
    kind: "translation",
    completed: true,
    restored_from_report: true,
    finalization_state: "draft_ready",
    message: {{ subject: "Recovered batch" }},
  }},
}});
results.stableRecoveredOnly = reviewModule.shouldTreatGmailWorkspaceAsStable({{
  activeView: "gmail-intake",
  loadResult: null,
  activeSession: null,
  restoredCompletedSession: {{
    kind: "translation",
    completed: true,
    restored_from_report: true,
  }},
  pendingStatus: "",
  pendingReviewOpen: false,
}});
results.stableLoadedMessage = reviewModule.shouldTreatGmailWorkspaceAsStable({{
  activeView: "gmail-intake",
  loadResult: {{ ok: true, message: {{ message_id: "msg-1" }} }},
  activeSession: null,
  restoredCompletedSession: null,
  pendingStatus: "",
  pendingReviewOpen: false,
}});
results.stableWarmupPending = reviewModule.shouldTreatGmailWorkspaceAsStable({{
  activeView: "gmail-intake",
  loadResult: null,
  activeSession: null,
  restoredCompletedSession: null,
  pendingStatus: "warming",
  pendingReviewOpen: true,
}});

results.previewInitial = reviewModule.createClosedPreviewState();
results.previewOpened = reviewModule.openPreviewState({{
  attachmentId: "att-1",
  previewHref: "/api/gmail/attachment/att-1",
  previewMimeType: "application/pdf",
  pageCount: 5,
  currentStartPage: 2,
  editable: true,
}});
results.previewMoved = reviewModule.setPreviewStatePage(results.previewOpened, 4);
results.previewMinimized = reviewModule.minimizePreviewState(results.previewMoved);
results.previewRestored = reviewModule.restorePreviewState(results.previewMinimized);
results.previewApplied = reviewModule.applyPreviewStateStartPage(results.previewMoved, 2);
results.previewClosed = reviewModule.createClosedPreviewState();
results.previewUnchangedOnClose = 2;
results.previewInspectOnly = reviewModule.openPreviewState({{
  attachmentId: "att-2",
  previewHref: "/api/gmail/attachment/att-2",
  previewMimeType: "application/pdf",
  pageCount: 7,
  currentStartPage: 3,
  editable: false,
}});
results.previewInspectOnlyMoved = reviewModule.setPreviewStatePage(results.previewInspectOnly, 6);
results.previewInspectOnlyApplied = reviewModule.applyPreviewStateStartPage(results.previewInspectOnlyMoved, 3);
results.previewIsOpen = reviewModule.isPreviewStateOpen(results.previewOpened);
results.previewClosedIsOpen = reviewModule.isPreviewStateOpen(results.previewClosed);
const previewContextAttachments = [
  {{ attachment_id: "att-1", mime_type: "application/pdf", filename: "doc.pdf" }},
  {{ attachment_id: "att-2", mime_type: "application/pdf", filename: "inspect.pdf" }},
  {{ attachment_id: "att-image", mime_type: "image/png", filename: "photo.png" }},
  {{ attachment_id: "att-other", mime_type: "application/octet-stream", filename: "other.bin" }},
];
results.previewContextClosed = reviewModule.buildGmailPreviewPanelContext({{
  attachments: previewContextAttachments,
  previewState: results.previewClosed,
  workflowKind: "translation",
}});
results.previewContextPdf = reviewModule.buildGmailPreviewPanelContext({{
  attachments: previewContextAttachments,
  previewState: results.previewMoved,
  workflowKind: "translation",
}});
results.previewContextInspectPdf = reviewModule.buildGmailPreviewPanelContext({{
  attachments: previewContextAttachments,
  previewState: results.previewInspectOnlyMoved,
  workflowKind: "interpretation",
}});
results.previewContextImage = reviewModule.buildGmailPreviewPanelContext({{
  attachments: previewContextAttachments,
  previewState: {{
    open: true,
    attachmentId: "att-image",
    previewHref: " /api/gmail/attachment/att-image ",
    page: 7,
    pageCount: 0,
  }},
  workflowKind: "translation",
}});
results.previewContextFallback = reviewModule.buildGmailPreviewPanelContext({{
  attachments: previewContextAttachments,
  previewState: {{
    open: true,
    attachmentId: "att-other",
    previewHref: "/api/gmail/attachment/att-other",
    page: 2,
    pageCount: 0,
  }},
  workflowKind: "translation",
}});
results.previewContextMissingAttachment = reviewModule.buildGmailPreviewPanelContext({{
  attachments: previewContextAttachments,
  previewState: {{
    open: true,
    attachmentId: "missing",
    previewHref: "/api/gmail/attachment/missing",
    page: 2,
    pageCount: 3,
  }},
  workflowKind: "translation",
}});
results.previewContextMissingHref = reviewModule.buildGmailPreviewPanelContext({{
  attachments: previewContextAttachments,
  previewState: {{
    open: true,
    attachmentId: "att-1",
    previewHref: "   ",
    page: 2,
    pageCount: 3,
  }},
  workflowKind: "translation",
}});
results.previewContextInvalidPage = reviewModule.buildGmailPreviewPanelContext({{
  attachments: previewContextAttachments,
  previewState: {{
    open: true,
    attachmentId: "att-1",
    previewHref: " /api/gmail/attachment/att-1 ",
    page: "<script>bad()</script>",
    pageCount: "bad",
  }},
  workflowKind: "translation",
}});
results.previewContextNull = reviewModule.buildGmailPreviewPanelContext();
results.reviewRestoreZero = reviewModule.deriveGmailReviewRestoreLabel({{ selectedCount: 0 }});
results.reviewRestoreOne = reviewModule.deriveGmailReviewRestoreLabel({{ selectedCount: 1 }});
results.reviewRestoreTwo = reviewModule.deriveGmailReviewRestoreLabel({{ selectedCount: 2 }});
results.previewRestoreClosed = reviewModule.deriveGmailPreviewRestoreLabel(results.previewClosed);
results.previewRestorePage = reviewModule.deriveGmailPreviewRestoreLabel(results.previewMoved);
results.dismissBackdrop = reviewModule.deriveGmailOverlayDismissalAction("backdrop");
results.dismissOutside = reviewModule.deriveGmailOverlayDismissalAction("outside");
results.dismissEscape = reviewModule.deriveGmailOverlayDismissalAction("escape");
results.dismissClose = reviewModule.deriveGmailOverlayDismissalAction("close");
const makeTarget = (matches) => ({{
  closest(selector) {{
    return matches.includes(selector) ? {{ selector }} : null;
  }},
}});
results.ignoreRowFocusForSelection = reviewModule.shouldIgnoreReviewRowFocusTarget(makeTarget([".gmail-review-select"]));
results.ignoreRowFocusForStartPage = reviewModule.shouldIgnoreReviewRowFocusTarget(makeTarget([".attachment-start-page"]));
results.ignoreRowFocusForButton = reviewModule.shouldIgnoreReviewRowFocusTarget(makeTarget(["button"]));
results.keepRowFocusForPlainCell = reviewModule.shouldIgnoreReviewRowFocusTarget(makeTarget([]));

reviewModule.clearConsumedReviewState(storage, context);
results.afterClear = reviewModule.readConsumedReviewState(storage, context);

console.log(JSON.stringify(results));
""".replace("{{", "{").replace("}}", "}")
    return run_browser_esm_json_probe(
        script,
        {
            "__GMAIL_REVIEW_MODULE_URL__": "gmail_review_state.js",
            "__GMAIL_STAGE_PRESENTATION_MODULE_URL__": "gmail_stage_presentation.js",
        },
        timeout_seconds=20,
    )


def test_gmail_review_state_storage_and_auto_open_rules() -> None:
    results = _run_review_state_probe()

    assert results["initial"] == {"reviewEventId": 0, "messageSignature": ""}
    assert results["afterWrite"] == {"reviewEventId": 5, "messageSignature": "sig-5"}
    assert results["openFresh"] is True
    assert results["noReopenSame"] is False
    assert results["noOpenWithSession"] is False
    assert results["openOnNewerEvent"] is True
    assert results["openOnResetEpoch"] is True
    assert results["stageIdle"] == "idle"
    assert results["stageReview"] == "review"
    assert results["stageTranslationRunning"] == "translation_running"
    assert results["stageTranslationRecovery"] == "translation_recovery"
    assert results["stageTranslationSave"] == "translation_save"
    assert results["stageTranslationFinalize"] == "translation_finalize"
    assert results["stageInterpretationReview"] == "interpretation_review"
    assert results["stageInterpretationFinalize"] == "interpretation_finalize"
    assert results["workflowTranslation"]["label"] == "Translation"
    assert results["workflowTranslation"]["prepareLabel"] == "Continue with selected attachments"
    assert results["workflowInterpretation"]["label"] == "Interpretation"
    assert results["workflowInterpretation"]["prepareLabel"] == "Continue with selected notice"
    assert results["kindPdf"] == "PDF"
    assert results["kindImage"] == "Image"
    assert results["kindUnknown"] == "Unknown"
    assert results["startEditablePdfTranslation"] is True
    assert results["startEditablePdfInterpretation"] is False
    assert results["startEditableImageTranslation"] is False
    assert results["startEditableAttachmentObject"] is True
    assert results["startEditableParameterizedPdf"] is False
    assert results["startEditableXPdf"] is False
    assert results["clampPdfHigh"] == 5
    assert results["clampPdfInvalid"] == 1
    assert results["clampPdfNoPageCount"] == 12
    assert results["clampNonEditable"] == 1
    assert results["normalizedSelectionBad"] == {"selected": True, "startPage": 1, "pageCount": 0}
    assert results["normalizedSelectionNull"] == {"selected": False, "startPage": 1, "pageCount": 0}
    assert results["selectionBase"] == {
        "att-pdf": {"selected": True, "startPage": 5, "pageCount": 5},
        "att-image": {"selected": True, "startPage": 1, "pageCount": 0},
    }
    assert results["selectionTranslationSession"] == {
        "att-pdf": {"selected": True, "startPage": 5, "pageCount": 5},
        "att-image": {"selected": True, "startPage": 1, "pageCount": 0},
    }
    assert results["selectionInterpretationSession"] == {
        "att-pdf": {"selected": True, "startPage": 1, "pageCount": 5},
        "att-image": {"selected": True, "startPage": 1, "pageCount": 3},
        "att-other": {"selected": True, "startPage": 1, "pageCount": 0},
    }
    assert results["selectionNull"] == {}
    assert results["defaultTranslationSelection"] == {
        "att-pdf": {"selected": True, "startPage": 9, "pageCount": 5},
        "att-image": {"selected": True, "startPage": 4, "pageCount": 0},
        "stale-att": {"selected": True, "startPage": 8, "pageCount": 0},
    }
    assert results["defaultInterpretationSelection"] == {
        "att-pdf": {"selected": True, "startPage": 1, "pageCount": 7},
        "att-image": {"selected": False, "startPage": 1, "pageCount": 2},
        "stale-att": {"selected": True, "startPage": 8, "pageCount": 0},
        "att-other": {"selected": False, "startPage": 1, "pageCount": 0},
    }
    assert results["defaultObjectInterpretationSelection"] == {
        "att-pdf": {"selected": False, "startPage": 1, "pageCount": 0},
        "att-image": {"selected": True, "startPage": 1, "pageCount": 4},
    }
    assert results["defaultNullSelection"] == {}
    assert results["updateTranslationSelection"] == {
        "att-pdf": {"selected": True, "startPage": 1, "pageCount": 4},
        "att-image": {"selected": True, "startPage": 3, "pageCount": 0},
        "stale-att": {"selected": True, "startPage": 8, "pageCount": 0},
    }
    assert results["updateInterpretationSelection"] == {
        "att-pdf": {"selected": False, "startPage": 1, "pageCount": 7},
        "att-image": {"selected": True, "startPage": 1, "pageCount": 2},
        "att-other": {"selected": False, "startPage": 1, "pageCount": 0},
        "stale-att": {"selected": True, "startPage": 8, "pageCount": 0},
    }
    assert results["updateInterpretationDeselect"] == {
        "att-pdf": {"selected": True, "startPage": 5, "pageCount": 7},
        "att-image": {"selected": False, "startPage": 1, "pageCount": 2},
    }
    assert results["updateMissingSelection"] == {
        "att-pdf": {"selected": True, "startPage": 2, "pageCount": 3},
    }
    assert results["updateObjectSelection"] == {
        "att-pdf": {"selected": True, "startPage": 2, "pageCount": 2},
    }
    assert results["startPageUpdatePdfHigh"] == {"selected": True, "startPage": 5, "pageCount": 5}
    assert results["startPageUpdatePdfInvalid"] == {"selected": False, "startPage": 1, "pageCount": 5}
    assert results["startPageUpdateImage"] == {"selected": True, "startPage": 1, "pageCount": 3}
    assert results["startPageUpdateInterpretationPdf"] == {"selected": True, "startPage": 1, "pageCount": 7}
    assert results["startPageUpdateNull"] == {"selected": False, "startPage": 1, "pageCount": 0}
    assert results["pageCountUpdatePdfClamp"] == {"selected": True, "startPage": 4, "pageCount": 4}
    assert results["pageCountUpdatePdfInvalid"] == {"selected": True, "startPage": 9, "pageCount": 0}
    assert results["pageCountUpdateImage"] == {"selected": True, "startPage": 1, "pageCount": 3}
    assert results["pageCountUpdateInterpretationPdf"] == {"selected": True, "startPage": 1, "pageCount": 2}
    assert results["pageCountUpdateNull"] == {"selected": False, "startPage": 1, "pageCount": 0}
    assert results["prepareSelections"] == [
        {"attachment_id": "att-pdf", "start_page": 4, "page_count": 4},
        {"attachment_id": "att-image", "start_page": 1},
    ]
    assert results["prepareSelectionOrder"] == ["att-pdf", "att-image"]
    assert results["prepareImageHasPageCount"] is True
    assert results["prepareObjectSelections"] == [
        {"attachment_id": "att-pdf", "start_page": 1},
        {"attachment_id": "att-other", "start_page": 1},
    ]
    assert results["prepareObjectPdfHasPageCount"] is True
    assert results["prepareObjectOtherHasPageCount"] is True
    assert results["prepareInterpretationSelections"] == [
        {"attachment_id": "att-pdf", "start_page": 1, "page_count": 5},
        {"attachment_id": "att-image", "start_page": 1, "page_count": 3},
    ]
    assert results["prepareNullSelections"] == []
    assert results["activeAttachmentTranslation"] == "att-pdf"
    assert results["activeAttachmentInterpretation"] == "att-image"
    assert results["activeAttachmentMissing"] == ""
    assert results["focusValidExisting"] == "att-pdf"
    assert results["focusSelectedFallback"] == "att-image"
    assert results["focusActiveSessionFallback"] == "att-other"
    assert results["focusFirstFallback"] == "att-pdf"
    assert results["focusEmpty"] == ""
    assert "Open this from Gmail" in results["stagePresentationIdle"]["description"]
    assert "Choose your workflow" in results["stagePresentationReview"]["description"]
    assert results["stagePresentationPrepared"]["title"] == "Translation is ready to start."
    assert "sentença 305.pdf" in results["stagePresentationPrepared"]["description"]
    assert results["stagePresentationRunning"]["title"] == "Translation is running."
    assert results["stagePresentationSave"]["title"] == "Review and save this attachment."
    assert results["stagePresentationFinalize"]["title"] == "Finalize Gmail reply."
    assert results["stagePresentationInterpretationReview"]["title"] == "Interpretation details are ready."
    assert "create the Gmail reply" in results["stagePresentationInterpretationReview"]["description"]
    assert results["stagePresentationInterpretationFinalize"]["title"] == "Create Gmail reply."
    assert "final files are ready" in results["stagePresentationInterpretationFinalize"]["description"]
    assert results["ctaHidden"]["visible"] is False
    assert results["ctaTranslationRecovery"]["visible"] is True
    assert results["ctaTranslationRecovery"]["action"] == "resume-translation-recovery"
    assert results["ctaTranslationRecovery"]["label"] == "Resume Recovery"
    assert results["ctaTranslationRecovery"]["title"] == "Translation needs attention."
    assert results["ctaTranslationSave"]["visible"] is True
    assert results["ctaTranslationSave"]["action"] == "resume-translation-save"
    assert results["ctaTranslationSave"]["label"] == "Resume Current Step"
    assert results["ctaTranslationFinalize"]["action"] == "resume-translation-finalize"
    assert results["ctaTranslationFinalize"]["label"] == "Resume Current Step"
    assert results["ctaInterpretationFinalize"]["action"] == "resume-interpretation-finalize"
    assert results["panelStatusDefaultReview"]["gmail"] == {
        "tone": "ok",
        "message": "Choose the attachment you want to process, preview it if needed, then continue.",
    }
    assert results["panelStatusDefaultReview"]["session"] == {
        "tone": "",
        "message": "No Gmail translation or interpretation step is active yet.",
    }
    assert results["panelStatusActiveStage"]["gmail"]["message"] == (
        "sentença 305.pdf is already in progress. Continue the Gmail step when you want to review progress or the next action."
    )
    assert results["panelStatusActiveStage"]["session"] == {
        "tone": "ok",
        "message": "sentença 305.pdf is already in progress. Continue the Gmail step when you want to review progress or the next action.",
    }
    assert results["panelStatusRecovered"]["gmail"]["message"] == (
        "A previous Gmail result is still available here, but this page is waiting for a new Gmail message."
    )
    assert results["panelStatusClickDiagnostic"]["gmail"]["message"] == (
        "The last Gmail redirect stopped during same tab redirect started. Use Back to Gmail or refresh this review before trying again."
    )
    assert results["panelStatusNull"]["session"]["message"] == "No Gmail translation or interpretation step is active yet."
    assert results["recoveredHidden"]["visible"] is False
    assert results["recoveredVisible"]["visible"] is True
    assert results["recoveredVisible"]["action"] == "open-restored-translation-finalize"
    assert results["recoveredVisible"]["label"] == "Open Last Finalization Result"
    assert results["recoveredVisible"]["title"] == "Last Gmail reply is still available."
    assert "Recovered batch" in results["recoveredVisible"]["description"]
    assert results["stableRecoveredOnly"] is False
    assert results["stableLoadedMessage"] is True
    assert results["stableWarmupPending"] is False
    assert results["redoHidden"]["visible"] is False
    assert results["redoFresh"]["visible"] is True
    assert results["redoFresh"]["enabled"] is True
    assert results["redoFresh"]["action"] == "redo-current-translation"
    assert results["redoMatchingCompleted"]["enabled"] is True
    assert results["redoMatchingCompleted"]["matchingJob"]["job_id"] == "tx-1"
    assert "keeps the earlier files" in results["redoMatchingCompleted"]["description"]
    assert results["redoMatchingRunning"]["enabled"] is False
    assert results["redoMatchingRunning"]["blocked"] is True
    assert results["redoMatchingRunning"]["matchingJob"]["job_id"] == "tx-2"
    assert results["previewInitial"] == {
        "open": False,
        "minimized": False,
        "attachmentId": "",
        "previewHref": "",
        "previewMimeType": "",
        "page": 1,
        "pageCount": 0,
        "editable": False,
    }
    assert results["previewOpened"] == {
        "open": True,
        "minimized": False,
        "attachmentId": "att-1",
        "previewHref": "/api/gmail/attachment/att-1",
        "previewMimeType": "application/pdf",
        "page": 2,
        "pageCount": 5,
        "editable": True,
    }
    assert results["previewMoved"]["page"] == 4
    assert results["previewMinimized"]["open"] is True
    assert results["previewMinimized"]["minimized"] is True
    assert results["previewMinimized"]["attachmentId"] == "att-1"
    assert results["previewMinimized"]["page"] == 4
    assert results["previewRestored"]["open"] is True
    assert results["previewRestored"]["minimized"] is False
    assert results["previewRestored"]["attachmentId"] == "att-1"
    assert results["previewRestored"]["page"] == 4
    assert results["previewApplied"] == 4
    assert results["previewUnchangedOnClose"] == 2
    assert results["previewInspectOnly"]["page"] == 1
    assert results["previewInspectOnlyMoved"]["page"] == 1
    assert results["previewInspectOnlyApplied"] == 1
    assert results["previewIsOpen"] is True
    assert results["previewClosedIsOpen"] is False
    assert results["previewContextClosed"] == {
        "attachment": None,
        "href": "",
        "page": 1,
        "pageCount": 0,
        "canApply": False,
        "isPdf": False,
        "isImage": False,
    }
    assert results["previewContextPdf"] == {
        "attachment": {"attachment_id": "att-1", "mime_type": "application/pdf", "filename": "doc.pdf"},
        "href": "/api/gmail/attachment/att-1#page=4",
        "page": 4,
        "pageCount": 5,
        "canApply": True,
        "isPdf": True,
        "isImage": False,
    }
    assert results["previewContextInspectPdf"] == {
        "attachment": {"attachment_id": "att-2", "mime_type": "application/pdf", "filename": "inspect.pdf"},
        "href": "/api/gmail/attachment/att-2#page=1",
        "page": 1,
        "pageCount": 7,
        "canApply": False,
        "isPdf": True,
        "isImage": False,
    }
    assert results["previewContextImage"] == {
        "attachment": {"attachment_id": "att-image", "mime_type": "image/png", "filename": "photo.png"},
        "href": "/api/gmail/attachment/att-image",
        "page": 7,
        "pageCount": 0,
        "canApply": False,
        "isPdf": False,
        "isImage": True,
    }
    assert results["previewContextFallback"] == {
        "attachment": {"attachment_id": "att-other", "mime_type": "application/octet-stream", "filename": "other.bin"},
        "href": "/api/gmail/attachment/att-other",
        "page": 2,
        "pageCount": 0,
        "canApply": False,
        "isPdf": False,
        "isImage": False,
    }
    assert results["previewContextMissingAttachment"] == results["previewContextClosed"]
    assert results["previewContextMissingHref"] == results["previewContextClosed"]
    assert results["previewContextInvalidPage"] == {
        "attachment": {"attachment_id": "att-1", "mime_type": "application/pdf", "filename": "doc.pdf"},
        "href": "/api/gmail/attachment/att-1#page=1",
        "page": 1,
        "pageCount": 0,
        "canApply": True,
        "isPdf": True,
        "isImage": False,
    }
    assert results["previewContextNull"] == results["previewContextClosed"]
    assert results["reviewRestoreZero"] == "Review Attachments — Restore"
    assert results["reviewRestoreOne"] == "Review Attachments — 1 selected"
    assert results["reviewRestoreTwo"] == "Review Attachments — 2 selected"
    assert results["previewRestoreClosed"] == "PDF Preview — Restore"
    assert results["previewRestorePage"] == "PDF Preview — page 4"
    assert results["dismissBackdrop"] == "keep-open"
    assert results["dismissOutside"] == "keep-open"
    assert results["dismissEscape"] == "minimize"
    assert results["dismissClose"] == "minimize"
    assert results["ignoreRowFocusForSelection"] is True
    assert results["ignoreRowFocusForStartPage"] is True
    assert results["ignoreRowFocusForButton"] is True
    assert results["keepRowFocusForPlainCell"] is False
    assert results["afterClear"] == {"reviewEventId": 0, "messageSignature": ""}


def test_gmail_review_state_builds_review_load_reset_state() -> None:
    script = """
const reviewModule = await import(__GMAIL_REVIEW_MODULE_URL__);

const malicious = "<img src=x onerror=alert(1)><script>bad()</script>";
const loaded = reviewModule.buildGmailReviewLoadResetState({
  payload: {
    normalized_payload: {
      review_event_id: `evt-${malicious}`,
      message_signature: `sig-${malicious}`,
      load_result: {
        ok: true,
        status_message: `Loaded ${malicious}`,
        message: {
          message_id: `msg-${malicious}`,
          attachments: [
            {
              attachment_id: `att-${malicious}`,
              filename: `document ${malicious}.pdf`,
            },
          ],
        },
      },
    },
  },
});

const unavailable = reviewModule.buildGmailReviewLoadResetState({
  payload: {
    normalized_payload: {
      review_event_id: 7,
      message_signature: "sig-7",
      load_result: null,
    },
  },
});

const malformed = reviewModule.buildGmailReviewLoadResetState({
  payload: {
    normalized_payload: `bad ${malicious}`,
  },
});

const empty = reviewModule.buildGmailReviewLoadResetState();

const historicalBootstrap = {
  current_handoff_context: {message_id: "previous-message"},
  handoff_session_id: "previous-handoff",
  pending_intake_context: {message_id: "pending-message"},
  pending_status: "warming",
  pending_review_open: true,
};
const clearedHistoricalBootstrap = {...historicalBootstrap, ...loaded.bootstrapPatch};

function summarize(state) {
  return {
    bootstrapPatch: state.bootstrapPatch,
    bootstrapKeys: Object.keys(state.bootstrapPatch).sort(),
    loadResult: state.loadResult,
    activeSession: state.activeSession,
    restoredCompletedSession: state.restoredCompletedSession,
    interpretationSeed: state.interpretationSeed,
    suggestedTranslationLaunch: state.suggestedTranslationLaunch,
    batchFinalizePreflight: state.batchFinalizePreflight,
    batchFinalizeDrawerSource: state.batchFinalizeDrawerSource,
    batchFinalizeResult: state.batchFinalizeResult,
    lastFinalizationReportPayload: state.lastFinalizationReportPayload,
    browserPdfStateIsMap: state.browserPdfState instanceof Map,
    browserPdfStateSize: state.browserPdfState?.size ?? -1,
  };
}

console.log(JSON.stringify({
  exportType: typeof reviewModule.buildGmailReviewLoadResetState,
  loaded: summarize(loaded),
  unavailable: summarize(unavailable),
  malformed: summarize(malformed),
  empty: summarize(empty),
  clearedHistoricalBootstrap,
}));
"""
    results = run_browser_esm_json_probe(
        script,
        {"__GMAIL_REVIEW_MODULE_URL__": "gmail_review_state.js"},
        timeout_seconds=20,
    )

    malicious = "<img src=x onerror=alert(1)><script>bad()</script>"
    expected_reset = {
        "activeSession": None,
        "restoredCompletedSession": None,
        "interpretationSeed": None,
        "suggestedTranslationLaunch": None,
        "batchFinalizePreflight": None,
        "batchFinalizeDrawerSource": "active",
        "batchFinalizeResult": None,
        "lastFinalizationReportPayload": None,
        "browserPdfStateIsMap": True,
        "browserPdfStateSize": 0,
    }
    expected_bootstrap_reset = {
        "current_handoff_context": {},
        "handoff_session_id": "",
        "pending_intake_context": {},
        "pending_status": "",
        "pending_review_open": False,
    }
    expected_bootstrap_keys = sorted([*expected_bootstrap_reset, "message_signature", "review_event_id"])

    assert results["exportType"] == "function"
    assert results["loaded"] == {
        "bootstrapPatch": {
            **expected_bootstrap_reset,
            "review_event_id": f"evt-{malicious}",
            "message_signature": f"sig-{malicious}",
        },
        "bootstrapKeys": expected_bootstrap_keys,
        "loadResult": {
            "ok": True,
            "status_message": f"Loaded {malicious}",
            "message": {
                "message_id": f"msg-{malicious}",
                "attachments": [
                    {
                        "attachment_id": f"att-{malicious}",
                        "filename": f"document {malicious}.pdf",
                    },
                ],
            },
        },
        **expected_reset,
    }
    assert results["unavailable"] == {
        "bootstrapPatch": {
            **expected_bootstrap_reset,
            "review_event_id": 7,
            "message_signature": "sig-7",
        },
        "bootstrapKeys": expected_bootstrap_keys,
        "loadResult": None,
        **expected_reset,
    }
    assert results["malformed"] == {
        "bootstrapPatch": expected_bootstrap_reset,
        "bootstrapKeys": expected_bootstrap_keys,
        "loadResult": None,
        **expected_reset,
    }
    assert results["empty"] == {
        "bootstrapPatch": expected_bootstrap_reset,
        "bootstrapKeys": expected_bootstrap_keys,
        "loadResult": None,
        **expected_reset,
    }
    assert results["clearedHistoricalBootstrap"] == {
        **expected_bootstrap_reset,
        "review_event_id": f"evt-{malicious}",
        "message_signature": f"sig-{malicious}",
    }


def test_build_gmail_selection_state_single_attachment_auto_selects_and_respects_explicit_uncheck() -> None:
    script = """
const reviewModule = await import(__GMAIL_REVIEW_MODULE_URL__);
const singleAtt = {{ attachment_id: "att-single", mime_type: "application/pdf", filename: "traduzir.pdf" }};
const freshSingle = Object.fromEntries(reviewModule.buildGmailSelectionStateMap({{
  attachments: [singleAtt],
  existingSelectionState: new Map(),
  workflowKind: "translation",
}}).entries());
const uncheckedSingle = Object.fromEntries(reviewModule.buildGmailSelectionStateMap({{
  attachments: [singleAtt],
  existingSelectionState: new Map([["att-single", {{ selected: false, startPage: 2, pageCount: 5 }}]]),
  workflowKind: "translation",
}}).entries());
const secondAtt = {{ attachment_id: "att-two", mime_type: "application/pdf", filename: "second.pdf" }};
const freshMulti = Object.fromEntries(reviewModule.buildGmailSelectionStateMap({{
  attachments: [singleAtt, secondAtt],
  existingSelectionState: new Map(),
  workflowKind: "translation",
}}).entries());
console.log(JSON.stringify({{ freshSingle, uncheckedSingle, freshMulti }}));
""".replace("{{", "{").replace("}}", "}")
    results = run_browser_esm_json_probe(
        script,
        {"__GMAIL_REVIEW_MODULE_URL__": "gmail_review_state.js"},
        timeout_seconds=20,
    )
    assert results["freshSingle"] == {"att-single": {"selected": True, "startPage": 1, "pageCount": 0}}
    assert results["uncheckedSingle"] == {"att-single": {"selected": False, "startPage": 2, "pageCount": 5}}
    assert results["freshMulti"] == {
        "att-single": {"selected": False, "startPage": 1, "pageCount": 0},
        "att-two": {"selected": False, "startPage": 1, "pageCount": 0},
    }
