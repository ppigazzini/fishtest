// A table with run filters hides each run that has the value of an unchecked
// checkbox. The server does the same with the cookie, so the first paint and the
// rows of a poll need no script.
function setUpRunFilters(filters) {
  const { panel, heading, hiddenCookie, panelCookie, cookieMaxAge } =
    filters.dataset;
  const tbody = document.getElementById(`${panel}-tbody`);
  const count = document.getElementById(`${panel}-count`);
  const toggle = filters.querySelector(".run-filters-toggle");
  const filtersPanel = filters.querySelector(".run-filters-panel");
  const all = filters.querySelector(".run-filters-all");
  const boxes = [...filters.querySelectorAll("input[value]")];
  // A visitor has no checkboxes for the author, and keeps what a user saved.
  const kept = readUiCookie(hiddenCookie)
    .split(",")
    .filter((value) => value && !boxes.some((box) => box.value === value));

  const apply = () => {
    const hidden = new Set(
      boxes.filter((box) => !box.checked).map((box) => box.value),
    );
    all.checked = hidden.size === 0;
    all.indeterminate = hidden.size > 0 && hidden.size < boxes.length;

    const rows = [...tbody.querySelectorAll("tr[data-filter-values]")];
    for (const row of rows) {
      const values = row.dataset.filterValues.split(" ");
      row.hidden = values.some((value) => hidden.has(value));
    }
    const shown = rows.filter((row) => !row.hidden).length;
    const counts = hidden.size ? `${rows.length} (${shown})` : rows.length;
    count.textContent = `${heading} - ${counts} tests`;
    return hidden;
  };

  filters.addEventListener("change", (event) => {
    if (event.target === all) {
      for (const box of boxes) {
        box.checked = all.checked;
      }
    }
    const hidden = [...kept, ...apply()];
    if (hidden.length) {
      writeUiCookie(hiddenCookie, hidden.join(","), cookieMaxAge);
    } else {
      clearUiCookie(hiddenCookie);
    }
  });

  toggle.addEventListener("click", () => {
    filtersPanel.hidden = !filtersPanel.hidden;
    toggle.setAttribute("aria-expanded", String(!filtersPanel.hidden));
    if (filtersPanel.hidden) {
      writeUiCookie(panelCookie, "hidden", cookieMaxAge);
    } else {
      clearUiCookie(panelCookie);
    }
  });

  // A poll that left before the last change of a checkbox brings older rows.
  new MutationObserver(apply).observe(tbody, { childList: true });
  apply();
}

(async () => {
  await DOMContentLoaded();
  document.querySelectorAll(".run-filters").forEach(setUpRunFilters);
})();
