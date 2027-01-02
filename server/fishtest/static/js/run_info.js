// A table cuts the message of a run to two lines. The button of a cut message opens
// the whole one in a popover outside the tables, which stays open when a poll
// replaces the rows.
(() => {
  const popover = document.getElementById("run-info-popover");
  const title = document.getElementById("run-info-title");
  const text = document.getElementById("run-info-text");
  let runId = "";

  // It calls back for new rows, for a new width and for a panel or a row that comes
  // into view, before the browser paints them.
  const observer = new ResizeObserver((entries) => {
    const cut = entries.map(
      ({ target }) => target.scrollHeight > target.clientHeight + 1,
    );
    entries.forEach(({ target }, i) => {
      target.nextElementSibling.hidden = !cut[i];
    });
  });
  const observe = (root) => {
    for (const message of root.querySelectorAll(".run-info-cut > div")) {
      observer.observe(message);
    }
  };
  observe(document);
  window.htmx?.onLoad(observe);

  document.addEventListener("click", ({ target }) => {
    const button = target.closest(".run-info-more");
    if (!button) {
      return;
    }
    const row = button.closest("tr");
    runId = row.id;
    title.textContent = row.querySelector(".run-view").textContent.trim();
    text.replaceChildren(
      ...button.previousElementSibling.cloneNode(true).childNodes,
    );
    popover.showPopover();
  });

  // A poll replaces the button too, so the browser has nothing to give the focus to.
  popover.addEventListener("toggle", ({ newState }) => {
    const focused = document.activeElement;
    if (
      newState === "closed" &&
      (focused === document.body || popover.contains(focused))
    ) {
      document
        .querySelector(`#${runId} .run-info-more`)
        ?.focus({ preventScroll: true });
    }
  });
})();
