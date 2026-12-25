(() => {
  "use strict";

  const modal = document.getElementById("github_unlink_modal");
  if (!modal) {
    return;
  }
  const steps = modal.querySelectorAll("[data-unlink-step]");
  const login = modal.querySelector("input[name=github_login]");
  const submit = modal.querySelector("button[type=submit]");

  const show = (shown) => {
    steps.forEach((step, index) => {
      step.classList.toggle("d-none", index !== shown);
    });
    steps[shown].querySelector("input, button").focus();
  };
  steps.forEach((step, index) => {
    step
      .querySelector("[data-unlink-next]")
      ?.addEventListener("click", () => show(index + 1));
  });
  login.addEventListener("input", () => {
    submit.disabled = login.value !== login.dataset.login;
  });
  modal.addEventListener("shown.bs.modal", () => show(0));
  modal.addEventListener("hidden.bs.modal", () => {
    login.value = "";
    submit.disabled = true;
    show(0);
  });
})();
