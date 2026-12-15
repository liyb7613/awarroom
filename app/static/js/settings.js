document.addEventListener("input", (event) => {
  if (event.target.matches("[data-opening-quantity]")) {
    const available = event.target.form?.querySelector("[data-opening-available]");
    if (available && available.dataset.manuallyEdited !== "true") available.value = event.target.value;
    return;
  }
  if (event.target.matches("[data-opening-available]")) {
    event.target.dataset.manuallyEdited = "true";
  }
});
