// Shared "type a stock name/ticker/pinyin initials, pick from a dropdown"
// widget — replaces manually typing a stock's name and code as two separate
// fields (easy to typo one, or have them silently not match the same
// stock). Reuses the same /quote/search endpoint and match ranking
// (ticker-prefix / name-substring / pinyin-initials-prefix) the quote
// page's own top-bar search already uses, so results are identical either
// place.
//
// Markup contract, per instance:
//   <div data-stock-picker [data-required]>
//     <input data-stock-picker-input>
//     <div data-stock-picker-results hidden></div>
//     <input type="hidden" name="..." data-stock-picker-name>
//     <input type="hidden" name="..." data-stock-picker-ticker>
//     <input type="hidden" name="..." data-stock-picker-thscode>  (optional)
//   </div>
// data-required marks the picker as blocking form submission until a real
// selection has been made (checked on the ancestor form's submit event,
// since a hidden input can't carry the native `required` attribute).

const SEARCH_DEBOUNCE_MS = 150;

function closeResults(results) {
  results.hidden = true;
  results.innerHTML = "";
}

function bindPicker(container) {
  const input = container.querySelector("[data-stock-picker-input]");
  const results = container.querySelector("[data-stock-picker-results]");
  const nameField = container.querySelector("[data-stock-picker-name]");
  const tickerField = container.querySelector("[data-stock-picker-ticker]");
  const thscodeField = container.querySelector("[data-stock-picker-thscode]");
  if (!input || !results || !nameField || !tickerField) return;

  const clearSelection = () => {
    nameField.value = "";
    tickerField.value = "";
    if (thscodeField) thscodeField.value = "";
    container.dataset.selected = "false";
  };

  const select = (item) => {
    nameField.value = item.name;
    tickerField.value = item.ticker;
    if (thscodeField) thscodeField.value = item.thscode || "";
    input.value = `${item.name} ${item.ticker}`;
    container.dataset.selected = "true";
    container.classList.remove("stock-picker-invalid");
    closeResults(results);
  };

  // A form re-rendered after a validation error (htmx outerHTML swap) may
  // still carry the previous submission's values in these hidden fields —
  // show that as an already-made selection instead of forcing a re-search.
  if (nameField.value && tickerField.value) {
    input.value = `${nameField.value} ${tickerField.value}`;
    container.dataset.selected = "true";
  }

  let debounceTimer = null;
  input.addEventListener("input", () => {
    clearSelection();
    const query = input.value.trim();
    if (debounceTimer) clearTimeout(debounceTimer);
    if (!query) {
      closeResults(results);
      return;
    }
    debounceTimer = setTimeout(async () => {
      let items = [];
      try {
        const response = await fetch(`/quote/search?q=${encodeURIComponent(query)}`);
        if (response.ok) items = await response.json();
      } catch (_) {
        items = [];
      }
      if (input.value.trim() !== query) return; // a newer keystroke already superseded this response
      container._stockPickerItems = items;
      results.innerHTML = "";
      if (!items.length) {
        results.innerHTML = '<div class="stock-picker-empty">没有找到匹配的股票</div>';
        results.hidden = false;
        return;
      }
      items.forEach((item, index) => {
        const row = document.createElement("a");
        row.href = "#";
        row.dataset.index = String(index);
        const nameEl = document.createElement("b");
        nameEl.textContent = item.name;
        const tickerEl = document.createElement("span");
        tickerEl.textContent = item.ticker;
        row.append(nameEl, tickerEl);
        // mousedown (not click) fires before the input's blur, so picking a
        // result isn't lost to the outside-click handler closing the
        // dropdown first.
        row.addEventListener("mousedown", (event) => {
          event.preventDefault();
          select(item);
        });
        results.appendChild(row);
      });
      results.hidden = false;
    }, SEARCH_DEBOUNCE_MS);
  });

  input.addEventListener("focus", () => {
    if (container.dataset.selected === "true") input.select();
  });

  input.addEventListener("keydown", (event) => {
    if (results.hidden) return;
    const rows = Array.from(results.querySelectorAll("a"));
    if (!rows.length) return;
    const active = results.querySelector("a.is-active");
    let index = active ? rows.indexOf(active) : -1;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      index = (index + 1) % rows.length;
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      index = (index - 1 + rows.length) % rows.length;
    } else if (event.key === "Enter") {
      if (!active) return;
      event.preventDefault();
      const item = (container._stockPickerItems || [])[Number(active.dataset.index)];
      if (item) select(item);
      return;
    } else if (event.key === "Escape") {
      closeResults(results);
      return;
    } else {
      return;
    }
    rows.forEach((row) => row.classList.remove("is-active"));
    rows[index].classList.add("is-active");
  });
}

export function initializeStockPickers() {
  document.querySelectorAll("[data-stock-picker]").forEach((container) => {
    if (container.dataset.stockPickerBound === "true") return;
    container.dataset.stockPickerBound = "true";
    bindPicker(container);
  });
}

document.addEventListener("click", (event) => {
  document.querySelectorAll("[data-stock-picker-results]:not([hidden])").forEach((results) => {
    const container = results.closest("[data-stock-picker]");
    if (container && !container.contains(event.target)) closeResults(results);
  });
});

// A hidden input can't carry the native `required` attribute (barred from
// constraint validation), so a data-required picker's own emptiness is
// enforced here instead, right alongside whatever native validation the
// rest of the form already went through.
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  const picker = form.querySelector("[data-stock-picker][data-required]");
  if (!picker || picker.dataset.selected === "true") return;
  event.preventDefault();
  picker.classList.add("stock-picker-invalid");
  const input = picker.querySelector("[data-stock-picker-input]");
  if (input) input.focus();
});
