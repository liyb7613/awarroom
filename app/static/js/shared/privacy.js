// Whether sensitive amounts (positions, PnL, trade prices) show as real
// numbers or masked "******" -- global across every page, same localStorage
// convention as this app's other persisted UI toggles (e.g. quote/macd-
// settings.js). Defaults to VISIBLE (not masked) when nothing's been
// chosen yet -- an earlier version of this file always reset to masked on
// every full page load with no persistence at all; changed on request so
// the choice sticks across reloads/navigation instead of forcing a re-
// reveal click on every single page view.
const STORAGE_KEY = "warroom.financialDetailsVisible";

function getStoredVisible() {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    return stored === null ? true : stored === "1";
  } catch (_) {
    return true;
  }
}

function setStoredVisible(visible) {
  try { localStorage.setItem(STORAGE_KEY, visible ? "1" : "0"); } catch (_) { /* storage unavailable -- choice just won't persist */ }
}

export function updateFinancialPrivacyControls() {
  const visible = document.body.classList.contains("financial-details-visible");
  document.querySelectorAll("[data-privacy-toggle]").forEach((button) => {
    button.setAttribute("aria-pressed", String(visible));
    button.setAttribute("aria-label", visible ? "隐藏全部敏感金额" : "显示全部敏感金额");
    const label = button.querySelector("[data-privacy-label]");
    const icon = button.querySelector("span");
    if (label) label.textContent = visible ? "隐藏金额" : "显示金额";
    if (icon) icon.textContent = visible ? "◎" : "◉";
  });
}

export function initializeFinancialPrivacy() {
  document.body.classList.toggle("financial-details-visible", getStoredVisible());
  updateFinancialPrivacyControls();
}

document.addEventListener("click", (event) => {
  const privacyToggle = event.target.closest("[data-privacy-toggle]");
  if (privacyToggle) {
    const next = !document.body.classList.contains("financial-details-visible");
    document.body.classList.toggle("financial-details-visible", next);
    setStoredVisible(next);
    updateFinancialPrivacyControls();
  }
});
