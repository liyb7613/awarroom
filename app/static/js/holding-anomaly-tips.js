// 今日总览 holdings: hovering a 异动 line whose reason is cut off shows the
// whole reason in a floating card. A line that already fits gets no card
// (it would only repeat what's on screen), and an expanded line has the
// text in place already. Clicking still expands it, which is how touch
// screens read it.
//
// The card is one fixed-position element on <body>, so the holdings
// panel's overflow:hidden can't clip it, and listeners are delegated from
// document, so panel swaps (htmx, async regions) need no rebinding.
let bound = false;
let card = null;

function getCard() {
  if (!card) {
    card = document.createElement("div");
    card.className = "holding-anomaly-card";
    card.setAttribute("role", "tooltip");
    card.hidden = true;
    document.body.appendChild(card);
  }
  return card;
}

function hideCard() {
  if (card) card.hidden = true;
}

function showCard(summary) {
  const details = summary.closest(".holding-anomaly");
  const text = summary.querySelector(".holding-anomaly-text");
  if (!details || !text || details.open) return;
  if (text.scrollWidth <= text.clientWidth + 1) return;
  const tag = summary.querySelector(".holding-anomaly-tag");
  const body = details.querySelector("p:not(.holding-anomaly-keywords)");
  const keywords = details.querySelector(".holding-anomaly-keywords");
  const el = getCard();
  el.replaceChildren();
  if (tag) {
    const head = document.createElement("span");
    head.className = tag.className;
    head.textContent = tag.textContent.trim();
    el.appendChild(head);
  }
  const reason = document.createElement("p");
  reason.textContent = (body || text).textContent.trim();
  el.appendChild(reason);
  if (keywords) {
    const words = document.createElement("p");
    words.className = "holding-anomaly-card-keywords";
    words.textContent = keywords.textContent.trim();
    el.appendChild(words);
  }
  el.hidden = false;
  // Below the line, flipped above when there's no room; kept inside the
  // viewport horizontally.
  const box = summary.getBoundingClientRect();
  const margin = 8;
  const width = Math.min(el.offsetWidth, window.innerWidth - margin * 2);
  const left = Math.min(Math.max(box.left, margin), window.innerWidth - width - margin);
  const below = box.bottom + 6;
  const top = below + el.offsetHeight > window.innerHeight - margin
    ? Math.max(margin, box.top - 6 - el.offsetHeight)
    : below;
  el.style.left = `${left}px`;
  el.style.top = `${top}px`;
}

export function initializeHoldingAnomalyTips() {
  if (bound) return;
  bound = true;
  document.addEventListener("mouseover", (event) => {
    const summary = event.target.closest?.(".holding-anomaly > summary");
    if (!summary) return;
    if (summary.contains(event.relatedTarget)) return;
    showCard(summary);
  });
  document.addEventListener("mouseout", (event) => {
    const summary = event.target.closest?.(".holding-anomaly > summary");
    if (!summary || summary.contains(event.relatedTarget)) return;
    hideCard();
  });
  // Expanding shows the full text in place; scrolling would leave the
  // fixed card behind.
  document.addEventListener("toggle", hideCard, true);
  window.addEventListener("scroll", hideCard, true);
}
