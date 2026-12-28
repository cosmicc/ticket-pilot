(function () {
  "use strict";

  // Browsers do not expose a list of stored passkeys. Remember only consent
  // for this origin, never a credential or account identifier.
  const preference = "ticketpilot.autoSignIn";
  function autoSignInEnabled() {
    try { return window.localStorage.getItem(preference) === "on"; }
    catch { return false; }
  }

  const toggle = document.querySelector("[data-auto-sign-in]");
  if (toggle) {
    toggle.checked = autoSignInEnabled();
    toggle.addEventListener("change", () => {
      try { window.localStorage.setItem(preference, toggle.checked ? "on" : "off"); }
      catch {
        toggle.checked = false;
        setStatus(document.querySelector("[data-passkey-register-status]"), "Browser storage is unavailable.", true);
      }
    });
  }

  function csrfToken() {
    const csrfMeta = document.querySelector("meta[name='csrf-token']");
    return csrfMeta ? csrfMeta.getAttribute("content") || "" : "";
  }

  function setStatus(element, message, isError) {
    if (!element) {
      return;
    }
    element.textContent = message;
    element.classList.toggle("error-text", Boolean(isError));
  }

  function base64urlToBuffer(value) {
    const padding = "=".repeat((4 - (value.length % 4)) % 4);
    const base64 = `${value}${padding}`.replace(/-/g, "+").replace(/_/g, "/");
    const binary = window.atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let index = 0; index < binary.length; index += 1) {
      bytes[index] = binary.charCodeAt(index);
    }
    return bytes.buffer;
  }

  function bufferToBase64url(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = "";
    bytes.forEach((byte) => {
      binary += String.fromCharCode(byte);
    });
    return window.btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
  }

  function creationOptionsFromJSON(publicKey) {
    const options = { ...publicKey };
    options.challenge = base64urlToBuffer(publicKey.challenge);
    options.user = { ...publicKey.user, id: base64urlToBuffer(publicKey.user.id) };
    if (Array.isArray(publicKey.excludeCredentials)) {
      options.excludeCredentials = publicKey.excludeCredentials.map((credential) => ({
        ...credential,
        id: base64urlToBuffer(credential.id),
      }));
    }
    return options;
  }

  function requestOptionsFromJSON(publicKey) {
    const options = { ...publicKey };
    options.challenge = base64urlToBuffer(publicKey.challenge);
    if (Array.isArray(publicKey.allowCredentials)) {
      options.allowCredentials = publicKey.allowCredentials.map((credential) => ({
        ...credential,
        id: base64urlToBuffer(credential.id),
      }));
    }
    return options;
  }

  function credentialToJSON(credential) {
    const response = credential.response;
    const payload = {
      id: credential.id,
      rawId: bufferToBase64url(credential.rawId),
      type: credential.type,
      authenticatorAttachment: credential.authenticatorAttachment || null,
      response: {},
    };

    if (response.clientDataJSON) {
      payload.response.clientDataJSON = bufferToBase64url(response.clientDataJSON);
    }
    if (response.attestationObject) {
      payload.response.attestationObject = bufferToBase64url(response.attestationObject);
    }
    if (response.authenticatorData) {
      payload.response.authenticatorData = bufferToBase64url(response.authenticatorData);
    }
    if (response.signature) {
      payload.response.signature = bufferToBase64url(response.signature);
    }
    if (response.userHandle) {
      payload.response.userHandle = bufferToBase64url(response.userHandle);
    }
    if (typeof response.getTransports === "function") {
      payload.response.transports = response.getTransports();
    }
    return payload;
  }

  async function postJSON(url, body) {
    const response = await fetch(url, {
      method: "POST",
      headers: {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken(),
      },
      body: JSON.stringify(body || {}),
    });
    // The local proxy can return a branded HTML response before FastAPI
    // handles a busy sign-in request. Never render that response as markup.
    if (response.status === 429) {
      const seconds = Number(response.headers.get("Retry-After"));
      const wait = Number.isSafeInteger(seconds) && seconds > 0
        ? `in ${seconds} ${seconds === 1 ? "second" : "seconds"}`
        : "in a minute";
      throw new Error(`Too many sign-in attempts. Try again ${wait}.`);
    }
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(payload.detail || "Device sign-in request failed.");
    }
    return payload;
  }

  function browserSupportsPasskeys() {
    return Boolean(window.PublicKeyCredential && navigator.credentials);
  }

  function publicDeviceLoginSelected() {
    const checkbox = document.querySelector("[data-public-device-login]");
    return Boolean(checkbox && checkbox.checked);
  }

  function initializePublicDeviceLoginToggle(button) {
    const checkbox = document.querySelector("[data-public-device-login]");
    if (!checkbox) {
      return () => {};
    }

    const normalTitle = button.getAttribute("title") || "";
    const publicDeviceTitle = "Device sign-in is unavailable when public-device mode is selected.";
    function updateButtonState() {
      if (button.dataset.passkeyLoginBusy === "true") {
        return;
      }

      const publicDeviceSelected = checkbox.checked;
      button.disabled = publicDeviceSelected;
      button.classList.toggle("passkey-login-public-disabled", publicDeviceSelected);
      if (publicDeviceSelected) {
        button.setAttribute("title", publicDeviceTitle);
        return;
      }
      if (normalTitle) {
        button.setAttribute("title", normalTitle);
      } else {
        button.removeAttribute("title");
      }
    }

    checkbox.addEventListener("change", updateButtonState);
    updateButtonState();
    return updateButtonState;
  }

  function initializePasskeyRegistration(button) {
    const panel = button.closest("[data-passkey-register-panel]") || document;
    const statusElement = panel.querySelector("[data-passkey-register-status]");

    if (!browserSupportsPasskeys()) {
      button.disabled = true;
      setStatus(statusElement, "Device sign-in is not available in this browser.", true);
      return;
    }

    button.addEventListener("click", async () => {
      button.disabled = true;
      setStatus(statusElement, "Waiting for device unlock...", false);
      try {
        const optionsPayload = await postJSON("/config/passkeys/options");
        const credential = await navigator.credentials.create({
          publicKey: creationOptionsFromJSON(optionsPayload.publicKey),
        });
        if (!credential) {
          throw new Error("Device sign-in setup was canceled.");
        }

        const verificationPayload = await postJSON(
          "/config/passkeys/verify",
          credentialToJSON(credential),
        );
        setStatus(statusElement, verificationPayload.message || "Device sign-in added.", false);
        window.setTimeout(() => {
          window.location.reload();
        }, 500);
      } catch (error) {
        setStatus(statusElement, error.message || "Device sign-in setup failed.", true);
        button.disabled = false;
      }
    });
  }

  function initializePasskeyLogin(button) {
    const panel = button.closest("[data-passkey-login-panel]") || document;
    const statusElement = panel.querySelector("[data-passkey-login-status]");
    const updatePublicDeviceButtonState = initializePublicDeviceLoginToggle(button);

    if (!browserSupportsPasskeys()) {
      button.hidden = true;
      return;
    }

    async function signIn() {
      if (publicDeviceLoginSelected() || button.disabled) {
        updatePublicDeviceButtonState();
        return;
      }

      button.dataset.passkeyLoginBusy = "true";
      button.disabled = true;
      setStatus(statusElement, "Waiting for device unlock...", false);
      try {
        const optionsPayload = await postJSON("/login/passkey/options");
        if (publicDeviceLoginSelected()) throw new Error("Use your password on a public device.");
        const credential = await navigator.credentials.get({
          publicKey: requestOptionsFromJSON(optionsPayload.publicKey),
        });
        if (!credential) {
          throw new Error("Device sign-in was canceled.");
        }

        if (publicDeviceLoginSelected()) throw new Error("Use your password on a public device.");
        const verificationPayload = await postJSON(
          "/login/passkey/verify",
          {
            ...credentialToJSON(credential),
            public_device: publicDeviceLoginSelected(),
          },
        );
        window.location.href = verificationPayload.redirect_url || "/work";
      } catch (error) {
        setStatus(statusElement, error.message || "Device sign-in failed. Use username and password.", true);
        delete button.dataset.passkeyLoginBusy;
        updatePublicDeviceButtonState();
      }
    }

    button.addEventListener("click", signIn);
    if (autoSignInEnabled() && button.dataset.skipAuto !== "true" && !publicDeviceLoginSelected()) {
      void signIn();
    }
  }

  document.querySelectorAll("[data-passkey-register-button]").forEach(initializePasskeyRegistration);
  document.querySelectorAll("[data-passkey-login-button]").forEach(initializePasskeyLogin);
}());
