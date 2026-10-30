const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

async function main() {
  const url = process.argv[2];
  if (!url || !/^http:\/\/127\.0\.0\.1:\d+$/.test(url)) throw new Error("Provide a loopback preview URL.");
  const output = process.argv[3] || "/tmp/quant-workbench-ui";
  fs.mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({
    headless: true, ...(process.env.PLAYWRIGHT_CHANNEL ? { channel: process.env.PLAYWRIGHT_CHANNEL } : {}),
  });
  try {
    for (const width of [1440, 390]) {
      const page = await browser.newPage({ viewport: { width, height: 950 } });
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      // Never inspect the real desktop client while checking research.
      await page.route("**/api/client**", route => route.fulfill({
        contentType: "application/json", body: JSON.stringify({ ok: false, error: "Research-only check" }),
      }));
      await page.goto(`${url}/#workbench`);
      await page.locator("#workbench-param-lookback").waitFor();

      // Given an empty/new workspace / When importing a demo / Then retain a frozen snapshot.
      await page.locator("#workbench-data-name").fill(`UI demo ${width}`);
      await page.locator("#workbench-data-source").selectOption("demo");
      const savedData = page.waitForResponse(response =>
        response.url().endsWith("/research-workbench/datasets") && response.request().method() === "POST");
      await page.locator("#workbench-data-submit").click();
      const dataResponse = await savedData;
      assert.equal(dataResponse.status(), 200);
      const dataset = (await dataResponse.json()).dataset;
      await page.locator(`#workbench-run-dataset option[value="${dataset.id}"]`).waitFor({ state: "attached" });
      await page.locator("#workbench-strategy-name").fill(`UI strategy ${width}`);
      await page.locator("#workbench-strategy-owner").fill("Browser verification");
      await page.locator("#workbench-strategy-description").fill("Engineering demo only; stop on invalid data.");
      const savedVersion = page.waitForResponse(response =>
        response.url().endsWith("/research-workbench/strategies") && response.request().method() === "POST");
      await page.locator("#workbench-strategy-submit").click();
      const versionResponse = await savedVersion;
      assert.equal(versionResponse.status(), 200);
      const strategy = (await versionResponse.json()).strategy;
      await page.locator(`#workbench-run-strategy option[value="${strategy.id}"]`).waitFor({ state: "attached" });

      async function runExperiment() {
        await page.locator("#workbench-run-dataset").selectOption(dataset.id);
        await page.locator("#workbench-run-strategy").selectOption(strategy.id);
        const queued = page.waitForResponse(response =>
          response.url().endsWith("/research-workbench/jobs") && response.request().method() === "POST");
        await page.locator("#workbench-run-submit").click();
        const response = await queued;
        assert.equal(response.status(), 202);
        const identifier = (await response.json()).job.id;
        const deadline = Date.now() + 30000;
        while (Date.now() < deadline) {
          const state = await page.request.get(`${url}/api/research-workbench/jobs/${identifier}`);
          const job = (await state.json()).job;
          if (job.status === "SUCCEEDED") return job.result.run_id;
          assert(!["FAILED", "INTERRUPTED"].includes(job.status), job.error);
          await new Promise(resolve => setTimeout(resolve, 100));
        }
        throw new Error("Background research timed out.");
      }
      const first = await runExperiment();
      const second = await runExperiment();
      await page.locator("#workbench-refresh").click();
      const task = page.locator("#workbench-jobs tr").filter({ hasText: second });
      await task.getByRole("button", { name: "查看报告" }).click();
      await page.locator("#experiment-result").waitFor();
      await page.locator("#experiment-id").filter({ hasText: second }).waitFor();
      assert.match(await page.locator("#experiment-provenance").innerText(), /UI strategy/);
      assert.equal(await page.locator("#experiment-paper").isDisabled(), true);
      await page.screenshot({ path: path.join(output, `report-${width}.png`), fullPage: true });

      if (width < 720) await page.locator("#menu-button").click();
      await page.locator('.nav-sub-item[data-target="workbench"]').click();
      await page.locator(`input[aria-label="比较实验 ${first}"]`).check();
      await page.locator(`input[aria-label="比较实验 ${second}"]`).check();
      await page.locator("#workbench-compare").click();
      await page.locator("#workbench-comparison:not(.hidden)").waitFor();
      assert.equal(await page.locator("#workbench-comparison-rows tr").count(), 2);
      assert.match(await page.locator("#workbench-comparison-warning").innerText(), /留出期/);
      await page.locator("#workbench-strategy-name").fill("Unsaved input must survive refresh");
      await page.locator("#workbench-refresh").click();
      assert.equal(await page.locator("#workbench-strategy-name").inputValue(), "Unsaved input must survive refresh");
      const geometry = await page.evaluate(() => ({
        overflow: document.documentElement.scrollWidth > innerWidth,
        activePages: document.querySelectorAll("[data-page-panel].active").length,
        tabs: document.querySelectorAll('.nav-group[data-group="workbench"] .nav-sub-item').length,
      }));
      assert.equal(geometry.overflow, false);
      assert.equal(geometry.activePages, 1);
      assert.equal(geometry.tabs, 5);
      await page.screenshot({ path: path.join(output, `workbench-${width}.png`), fullPage: true });
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.screenshot({ path: path.join(output, `workbench-${width}-viewport.png`) });
      assert.deepEqual(errors, []);
      console.log(JSON.stringify({ width, first, second, geometry, errors }));
      await page.close();
    }
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
