// The Transactions page's bulk bar: shows it while any row is ticked, with how many, and ticks every row of the page
// from the header's checkbox. Delegated, so that a swapped-in page of results needs nothing re-bound.
(() => {
  const rows = () => [...document.querySelectorAll("[data-select-row]")];
  const refresh = () => {
    const bar = document.querySelector("[data-bulk-bar]");
    if (!bar) return;
    const ticked = rows().filter((box) => box.checked).length;
    bar.hidden = ticked === 0;
    const count = bar.querySelector("[data-bulk-count]");
    if (count) count.textContent = ticked === 1 ? "1 selected" : `${ticked} selected`;
    const all = document.querySelector("[data-select-all]");
    if (all) {
      all.checked = ticked > 0 && ticked === rows().length;
      all.indeterminate = ticked > 0 && ticked < rows().length;
    }
  };
  document.addEventListener("change", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLInputElement)) return;
    if (target.matches("[data-select-all]")) rows().forEach((box) => (box.checked = target.checked));
    if (target.matches("[data-select-all], [data-select-row]")) refresh();
  });
  document.addEventListener("htmx:afterSwap", refresh);
  document.addEventListener("pageshow", refresh);
})();
