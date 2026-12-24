(() => {
  "use strict";

  const togglePasswordVisibility = document.querySelectorAll(
    ".toggle-password-visibility",
  );
  togglePasswordVisibility.forEach((toggle) => {
    toggle.addEventListener("click", () => {
      const input = toggle.parentNode.querySelector("input");
      const icon = toggle.querySelector("i");
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      toggle.setAttribute("aria-pressed", String(show));
      icon.classList.toggle("fa-eye");
      icon.classList.toggle("fa-eye-slash");
    });
  });
})();
