const LOAD_FAILURE_MESSAGE = "Gmail message could not be loaded. Open Advanced message details to review the message and try again.";
const RECONNECT_MESSAGE = "Gmail access has expired or was revoked. Reconnect your Gmail account, then load this message again.";
const AUTH_EXPIRED_RE = /invalid_grant|token has been expired or revoked|token (?:has )?expired|token (?:has )?revoked|unauthorized|\b401\b/i;

export function isGmailAuthExpiredLoadResult(loadResult = null) {
  if (!loadResult || loadResult.ok !== false) {
    return false;
  }
  if (loadResult.auth_expired === true) {
    return true;
  }
  const reason = String(loadResult.status_message || "").trim();
  return AUTH_EXPIRED_RE.test(reason);
}

export function gmailLoadFailureMessage(loadResult = null) {
  const reason = String(loadResult?.status_message || "").trim();
  if (isGmailAuthExpiredLoadResult(loadResult) || AUTH_EXPIRED_RE.test(reason)) {
    return RECONNECT_MESSAGE;
  }
  // Helper transport responses belong in technical diagnostics, not the main status.
  if (!reason || reason.length > 400 || /[\r\n]|^\s*[{[]|https?:\/\/|oauth2?:/i.test(reason)) {
    return LOAD_FAILURE_MESSAGE;
  }
  return reason;
}

export function gmailFailedLoadPayload(error) {
  const payload = error?.payload;
  // Recover only the known application load outcome. HTTP/transport failures still throw.
  return error?.status === 200 && payload?.status === "failed"
    && payload?.normalized_payload?.load_result?.ok === false
    ? payload
    : null;
}
