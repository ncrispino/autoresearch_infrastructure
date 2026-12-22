// Follow the scripted researcher session of tests/test_serve.py, in an exported page or a served run.
// Usage: node tests/viewer-transcript-browser.cjs URL RAW_ATIF.json [SCREENSHOT.png]
const { chromium } = require("playwright");
const fs = require("fs");
const assert = require("assert/strict");

(async () => {
  const [address, rawPath, screenshot] = process.argv.slice(2);
  const served = address.startsWith("http"), raw = fs.readFileSync(rawPath, "utf8");
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_EXECUTABLE_PATH || undefined,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1300, height: 1000 }, deviceScaleFactor: screenshot ? 2 : 1 });
    page.setDefaultTimeout(10000);
    const errors = [], fetched = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("request", request => { if (/^https?:/.test(request.url())) fetched.push(request.url()); });
    const traces = () => fetched.filter(url => url.includes("/trajectories/")).length;
    await page.goto(address);

    // The overview names the session, its parent and both submissions, and loads no trace.
    const overview = page.locator("#researcher-sessions .trace");
    await overview.first().waitFor();
    assert.equal(await overview.count(), 1);
    const title = await overview.locator("summary").first().innerText();
    assert.match(title, /Researcher session 1 · completed · started from candidate-0001 · submitted candidate-0002, candidate-0003/);
    assert.equal(traces(), 0);

    // From candidate 2: its session, its review and its evaluations are separate.
    await page.getByRole("button", { name: "candidate-0002", exact: true }).click();
    const detail = page.locator("#agent-traces");
    assert.deepEqual(await detail.locator("h3").allInnerTexts(), ["Researcher", "Reviewer", "Evaluations (4)"]);
    const session = detail.locator(".trace").first();
    await session.locator("summary").first().click();
    await session.locator(".step").first().waitFor();
    assert.equal(traces(), served ? 1 : 0);
    // It opens at the submission that made this candidate.
    await page.waitForFunction(() => document.activeElement?.classList.contains("step"));
    assert.match(await page.evaluate(() => document.activeElement.innerText), /^4 · agent/);
    assert.equal(await session.locator(".step").count(), 6);

    // Each result sits with the call it answers, although they were saved in the other order.
    const reads = session.locator(".step").nth(1).locator(".call");
    assert.match(await reads.nth(0).innerText(), /value\.json[\s\S]*first result: 0/);
    assert.match(await reads.nth(1).innerText(), /notes\.md[\s\S]*second result: notes/);
    assert.match(await session.locator(".step").nth(4).locator(".call").first().innerText(), /No result was recorded/);
    assert.match(await session.locator(".step").nth(5).innerText(), /unrecognized step[\s\S]*a step with no familiar field/);
    const more = session.locator(".step").nth(1).locator("details.more", { hasText: "More fields" });
    await more.locator("summary").click();
    await more.locator("pre").waitFor();
    assert.match(await more.innerText(), /lab_field/);

    // Long output is folded, and all of it is there.
    const long = session.locator(".step").nth(2).locator(".call");
    assert.ok(!(await long.innerText()).includes("THE END"));
    await long.getByRole("button", { name: /Show all/ }).click();
    assert.ok((await long.innerText()).includes("THE END"));

    // Jumps reach each edit and submission.
    const jumps = session.locator(".jumps");
    assert.deepEqual(await jumps.locator("button").allInnerTexts(),
      ["step 4 → candidate-0002", "step 5 → candidate-0003", "step 3", "step 5"]);
    await jumps.getByRole("button", { name: "step 3" }).click();
    assert.match(await page.evaluate(() => document.activeElement.innerText), /^3 · agent/);
    if (screenshot) await page.screenshot({ path: screenshot });

    // The raw text is the saved file, exactly.
    await session.getByRole("button", { name: "Show raw JSON" }).click();
    assert.equal(await session.locator("pre").last().evaluate(node => node.textContent), raw);
    await session.getByRole("button", { name: "Show transcript" }).click();
    assert.equal(await session.locator(".step").count(), 6);

    // The baseline has no researcher, and says so.
    await page.getByRole("button", { name: "candidate-0001", exact: true }).click();
    assert.match(await detail.innerText(), /starting version, so no researcher proposed it/);
    assert.equal(await page.evaluate(() => window.hacked), undefined);
    assert.deepEqual(errors, []);
    if (!served) assert.deepEqual(fetched, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
