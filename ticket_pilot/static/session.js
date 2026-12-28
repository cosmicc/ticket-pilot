// Recheck on resume, at the server deadline, and periodically for admin revocation.
// Probes are read-only, including on public devices.
(() => {
  const request = window.fetch.bind(window);
  const token = document.querySelector('meta[name="csrf-token"]').content;
  let timer;
  let pending = false;
  let leaving = false;
  let deadline = Infinity;

  function signIn() {
    leaving = true;
    document.body.inert = true;
    window.location.replace("/login");
  }

  async function checkSession() {
    if (pending || leaving) return;
    pending = true;
    clearTimeout(timer);
    let retry = 30000;
    try {
      const response = await request("/session/status", {
        cache: "no-store", redirect: "manual", headers: { "X-CSRF-Token": token, Accept: "application/json" },
        signal: AbortSignal.timeout?.(8000),
      });
      if ([401, 403].includes(response.status) || response.type === "opaqueredirect") {
        signIn();
      } else if (response.status === 204) {
        const remaining = Number(response.headers.get("X-Session-Seconds")) * 1000;
        deadline = Date.now() + remaining;
        retry = Math.min(retry, remaining + 100);
      }
    } catch {
      // A transient connection loss alone does not prove the session expired.
      retry = 5000;
    } finally {
      pending = false;
      if (!leaving) {
        if (Date.now() > deadline) signIn();
        else timer = setTimeout(checkSession, retry);
      }
    }
  }

  window.fetch = async (...args) => {
    const response = await request(...args);
    if (response.status === 401 || response.status === 403 || response.redirected) void checkSession();
    return response;
  };
  window.addEventListener("pageshow", checkSession);
  window.addEventListener("focus", checkSession);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) void checkSession();
  });
  document.addEventListener("beforeinput", event => {
    if (Date.now() >= deadline) {
      event.preventDefault();
      void checkSession();
    }
  }, true);
})();
