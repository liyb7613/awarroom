// VCP 计划页：计划内容放在 iframe 里（和邮件同一份排版），让 iframe 跟着内容长高，不出现内部滚动条。
function fitFrame(frame) {
  const doc = frame.contentDocument;
  if (!doc || !doc.documentElement) return;
  frame.style.height = `${doc.documentElement.scrollHeight}px`;
}

function watchFrame(frame) {
  if (frame.dataset.fitted) return;
  frame.dataset.fitted = "true";
  frame.addEventListener("load", () => fitFrame(frame));
  fitFrame(frame);
}

new MutationObserver(() => document.querySelectorAll("iframe.vcp-plan-frame").forEach(watchFrame))
  .observe(document.documentElement, { childList: true, subtree: true });
window.addEventListener("resize", () => document.querySelectorAll("iframe.vcp-plan-frame").forEach(fitFrame));
