if (process.env.MONITOR_DISPOSABLE !== "1")
  throw new Error(
    "Run only on an unclaimed disposable monitor with MONITOR_DISPOSABLE=1.",
  );
const { chromium, webkit } = require(
    process.env.PLAYWRIGHT_MODULE || "playwright",
  ),
  assert = require("node:assert/strict"),
  { execFileSync } = require("node:child_process");
const url = new URL(process.env.MONITOR_TEST_URL).href;
const origin = new URL(url).origin;
const code = execFileSync("linux-system-monitor-setup", ["setup-code"], {
  encoding: "utf8",
})
  .trim()
  .split(": ")[1];
const pass = require("node:crypto").randomBytes(18).toString("hex");
(async () => {
  const chrome = await chromium.launch({
    executablePath: process.env.CHROME || undefined,
  });
  let wk;
  try {
    const ctx = await chrome.newContext({
        ignoreHTTPSErrors: process.env.MONITOR_TEST_PRIVATE_CA === "1",
      }),
      page = await ctx.newPage();
    const errors = [];
    page.on("pageerror", (e) => errors.push(e.message));
    const cdp = await ctx.newCDPSession(page);
    await cdp.send("WebAuthn.enable");
    await cdp.send("WebAuthn.addVirtualAuthenticator", {
      options: {
        protocol: "ctap2",
        transport: "internal",
        hasResidentKey: true,
        hasUserVerification: true,
        isUserVerified: true,
        automaticPresenceSimulation: true,
      },
    });
    await page.goto(url);
    await page.locator("#claim:visible").waitFor();
    await page.locator("[name=code]").fill(code);
    await page.locator("#claim [name=password]").fill(pass);
    await page.locator("#claim [name=confirm]").fill(pass);
    await page.locator("#claim button").click();
    await page.waitForSelector("#host");
    assert.match(await page.locator("footer").innerText(), /v\d+\.\d+\.\d+/);
    await page.locator('#tab-general[aria-selected="true"]').waitFor();
    await page.getByRole("tab", { name: /GPU/i }).click();
    await page.locator("#gpu:visible").waitFor();
    assert.equal(await page.locator("#general").isVisible(), false);
    await page.reload();
    await page.locator("#gpu:visible").waitFor();
    await page.locator("#tab-gpu").press("Home");
    await page.locator("#general:visible").waitFor();
    await page.setViewportSize({ width: 390, height: 844 });
    assert.equal(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth + 1,
      ),
      true,
    );
    await page.getByRole("tab", { name: /Settings/i }).click();
    await page.locator("#account-link a:visible").waitFor();
    console.log(
      "Chromium setup, general and detailed tabs, keyboard, deep links and mobile width passed",
    );
    wk = await webkit.launch({
      executablePath: process.env.WEBKIT || undefined,
    });
    const wc = await wk.newContext({
      ignoreHTTPSErrors: process.env.MONITOR_TEST_PRIVATE_CA === "1",
    });
    const wp = await wc.newPage();
    await wp.goto(url);
    await wp.locator("#login:visible").waitFor();
    await wp.locator("#login [name=password]").fill(pass);
    await wp.locator("#login button").click();
    await wp.waitForSelector("#host");
    await wp.waitForFunction(() =>
      document.querySelector("#updated")?.textContent.includes("Updated"),
    );
    await wp.locator('#tab-general[aria-selected="true"]').waitFor();
    await wp.getByRole("tab", { name: /CPU/i }).click();
    await wp.locator("#cpu:visible").waitFor();
    console.log(
      "WebKit password sign-in, live dashboard and detail tab passed",
    );
    await page.goto(url + "account.html");
    await page.locator("#key-name").fill("QA platform key");
    await page.locator("#add-key").click();
    await page.waitForFunction(() =>
      document.querySelector("#keys")?.textContent.includes("QA platform key"),
    );
    await page.locator("#new-token [name=name]").fill("QA reader");
    await page.locator("#new-token button").click();
    await page.locator("#token-result:visible").waitFor();
    const token = await page.locator("#token-value").inputValue();
    const api = await chrome.newContext({
      ignoreHTTPSErrors: process.env.MONITOR_TEST_PRIVATE_CA === "1",
      extraHTTPHeaders: { Authorization: "Bearer " + token },
    });
    assert.equal((await api.request.get(url + "api/status")).status(), 200);
    assert.equal(
      (
        await api.request.post(url + "api/config", {
          data: {},
          headers: { Origin: origin, "X-Monitor-Client": "web" },
        })
      ).status(),
      401,
    );
    await page.locator("#logout").click();
    await page.locator("#use-key").click();
    await page.waitForSelector("#host");
    await page.goto(url + "account.html");
    page.on("dialog", (d) => d.accept());
    await page.locator("#password-off").click();
    await page.waitForFunction(() =>
      document.querySelector("#message")?.textContent.includes("off"),
    );
    await page.locator("#keys button").click();
    await page.waitForFunction(() =>
      document
        .querySelector("#message")
        ?.textContent.includes("Keep a password"),
    );
    await page.locator("#tokens button").click();
    await page.waitForFunction(
      () => document.querySelectorAll("#tokens li").length === 0,
    );
    assert.equal((await api.request.get(url + "api/status")).status(), 401);
    await page.locator("#logout").click();
    await page.locator("#use-key:visible").waitFor();
    assert.equal(await page.locator("#login").isVisible(), false);
    await page.locator("#use-key").click();
    await page.waitForSelector("#host");
    assert.deepEqual(errors, []);
    console.log(
      "Passkey enrollment, login, passwordless-only, last-method protection, read token and revocation passed",
    );
  } finally {
    if (wk) await wk.close();
    await chrome.close();
  }
})().catch((e) => {
  console.error(e.message);
  process.exit(1);
});
