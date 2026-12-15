// 策略回测页：点总览表里的策略名，展开下面对应的明细并滚过去。
document.addEventListener("click", (event) => {
  const link = event.target.closest(".bt-name a[href^='#bt-']");
  if (!link) return;
  const target = document.getElementById(link.getAttribute("href").slice(1));
  if (!target) return;
  event.preventDefault();
  target.open = true;
  target.scrollIntoView({ behavior: "smooth", block: "start" });
});
