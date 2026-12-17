"""Device sign-in should display the wait time even for a proxy-generated 429."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_sign_in_retry_messages() -> None:
    """Both throttle responses leave the Device sign-in button usable for retry."""

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute passkeys.js.")
    script = Path(__file__).resolve().parents[1] / "ticket_pilot" / "static" / "passkeys.js"
    harness = """
    const assert = require("node:assert/strict");
    const vm = require("node:vm");
    const source = require("node:fs").readFileSync(process.argv[1], "utf8");
    const status = {classList: {toggle() {}}};
    const checkbox = {checked: false, addEventListener() {}};
    const button = {
      dataset: {}, classList: {toggle() {}}, closest: () => ({querySelector: () => status}),
      getAttribute() {}, removeAttribute() {}, addEventListener(event, fn) { this.click = fn; },
    };
    const document = {
      querySelector: selector => selector.includes("public-device") ? checkbox : null,
      querySelectorAll: selector => selector.includes("login-button") ? [button] : [],
    };
    let retryAfter = null;
    const fetch = async () => ({status: 429, headers: {get: () => retryAfter}});
    vm.runInNewContext(source, {document, window: {PublicKeyCredential: {}}, navigator: {credentials: {}}, fetch});
    (async () => {
      await button.click();
      assert.match(status.textContent, /Try again in a minute/);
      assert.equal(button.disabled, false);
      retryAfter = "10";
      await button.click();
      assert.match(status.textContent, /Try again in 10 seconds/);
      assert.equal(button.disabled, false);
    })().catch(err => { console.error(err); process.exitCode = 1; });
    """
    subprocess.run([node, "-e", harness, str(script)], check=True, timeout=10)
