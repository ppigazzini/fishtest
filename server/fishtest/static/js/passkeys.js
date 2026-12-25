(() => {
  "use strict";

  // Browsers without these functions keep the forms hidden.
  const supported =
    window.PublicKeyCredential?.parseCreationOptionsFromJSON &&
    window.PublicKeyCredential.parseRequestOptionsFromJSON &&
    window.PublicKeyCredential.prototype.toJSON;
  if (!supported) {
    return;
  }

  async function readOptions(use) {
    const csrfToken = document.querySelector("meta[name='csrf-token']").content;
    const response = await fetch("/login/passkey/options", {
      method: "POST",
      headers: { "X-CSRF-Token": csrfToken },
      body: new URLSearchParams({ use }),
    });
    return response.ok ? response.json() : null;
  }

  function message(error) {
    switch (error.name) {
      case "NotAllowedError":
        // The user cancelled, or waited too long: the browser does not say which.
        return "No passkey was given. Try again.";
      case "InvalidStateError":
        return "This device already has a passkey for your account.";
      default:
        return "The passkey failed. Reload the page and try again.";
    }
  }

  function askDevice(use, options) {
    return use === "add"
      ? navigator.credentials.create({
          publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(options),
        })
      : navigator.credentials.get({
          publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(options),
        });
  }

  async function answer(form) {
    const use = form.dataset.passkey;
    const options = await readOptions(use);
    if (!options) {
      // The login or the confirmation is over, and the page says what to do.
      window.location.reload();
      return;
    }
    const credential = await askDevice(use, options);
    form.elements.passkey_answer.value = JSON.stringify(credential.toJSON());
    form.submit();
  }

  for (const form of document.querySelectorAll("form[data-passkey]")) {
    form.classList.remove("d-none");
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = form.querySelector("button[type=submit]");
      button.disabled = true;
      try {
        await answer(form);
      } catch (error) {
        alertError(message(error));
        button.disabled = false;
      }
    });
  }
})();
