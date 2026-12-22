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
    await page.getByRole("tab", { name: "Agent sessions" }).click();
    const detail = page.locator("#agent-traces");
    assert.deepEqual(await detail.locator("h3").allInnerTexts(), ["Researcher", "Reviewer", "Evaluations 4"]);
    const session = detail.locator(".trace").first();
    await session.locator("summary").first().click();
    await session.locator(".step").first().waitFor();
    assert.equal(traces(), served ? 1 : 0);
    // It opens at its start, with the submission that made this candidate marked and one click away.
    const mine = session.locator(".jumps [aria-current]");
    await mine.waitFor();
    assert.equal(await mine.innerText(), "step 4 → candidate-0002");
    assert.ok(await session.locator("summary").first().evaluate(node => node === document.activeElement));
    await mine.click();
    assert.match(await page.evaluate(() => document.activeElement.innerText), /^4 · agent/);
    assert.match(await session.locator(".step").nth(3).locator(".record").innerText(), /Current record[\s\S]*Valid[\s\S]*quality 1/);
    assert.equal(await session.locator(".step").count(), 6);

    // Each result sits with the call it answers, although they were saved in the other order.
    // A call is one line with its telling argument until it is opened; an edit or a submission starts open.
    const reads = session.locator(".step").nth(1).locator(".call");
    assert.match(await reads.nth(0).innerText(), /^read_file\s+value\.json$/);
    assert.equal(await session.locator(".call[open]").count(), 4);
    await reads.nth(0).locator("summary").first().click();
    await reads.nth(1).locator("summary").first().click();
    assert.match(await reads.nth(0).innerText(), /value\.json[\s\S]*first result: 0/);
    assert.match(await reads.nth(1).innerText(), /notes\.md[\s\S]*second result: notes/);
    assert.match(await session.locator(".step").nth(4).locator(".call > summary").first().innerText(), /no result recorded/);
    assert.match(await session.locator(".step").nth(4).locator(".call").first().innerText(), /No result was recorded/);
    assert.match(await session.locator(".step").nth(5).innerText(), /unrecognized step[\s\S]*a step with no familiar field/);
    const more = session.locator(".step").nth(1).locator("details.more", { hasText: "More fields" });
    await more.locator("summary").click();
    await more.locator("pre").waitFor();
    assert.match(await more.innerText(), /lab_field/);
    const reasoning = session.locator(".reasoning");
    assert.match(await reasoning.innerText(), /Reasoning\s+Look before editing\./);

    // Long output is folded, and all of it is there.
    const long = session.locator(".step").nth(2).locator(".call");
    assert.ok(!(await long.innerText()).includes("THE END"));
    await long.getByRole("button", { name: /Show all/ }).click();
    assert.ok((await long.innerText()).includes("THE END"));

    // Jumps reach each edit and submission.
    const jumps = session.locator(".jumps");
    assert.deepEqual(await jumps.locator(".chips button").allInnerTexts(),
      ["step 4 → candidate-0002", "step 5 → candidate-0003", "step 3", "step 5"]);
    await jumps.getByRole("button", { name: "step 3" }).click();
    assert.match(await page.evaluate(() => document.activeElement.innerText), /^3 · agent/);
    if (screenshot) await page.screenshot({ path: screenshot });
    // Playwright scrolls a sticky button before it clicks, which moves the place these buttons start from.
    await jumps.getByRole("button", { name: "Next edit" }).dispatchEvent("click");
    assert.match(await session.locator(".step[aria-current]").innerText(), /^5 · agent/);
    await session.getByRole("button", { name: "Expand all" }).click();
    assert.equal(await session.locator(".call:not([open]), .reasoning:not([open])").count(), 0);
    await session.getByRole("button", { name: "Collapse all" }).click();
    assert.equal(await session.locator(".call[open], .reasoning[open]").count(), 0);

    // The raw text is the saved file, exactly.
    await session.getByRole("button", { name: "Show raw JSON" }).click();
    assert.equal(await session.locator("pre").last().evaluate(node => node.textContent), raw);
    await session.getByRole("button", { name: "Show transcript" }).click();
    assert.equal(await session.locator(".step").count(), 6);

    // Three hundred steps with odd times, recorded failures and a large output.
    const odd = detail.locator(".trace").nth(1);
    await odd.locator("summary").first().click();
    await odd.locator(".step").first().waitFor();
    assert.equal(await odd.locator(".step").count(), 303);
    assert.match(await odd.locator(".trace-facts").innerText(), /Elapsed 4s[\s\S]*added up from 1 step\(s\) 1,200 in · 30 out/);
    assert.match(await odd.locator(".trace-note").innerText(), /301 step\(s\) have no readable timestamp/);
    const first = odd.locator(".step").first(), second = odd.locator(".step").nth(1);
    assert.equal(await first.locator(".when").innerText(), "+0s");
    assert.equal(await second.locator(".when").innerText(), "−4s");
    assert.match(await second.innerText(), /earlier than the step before it[\s\S]*1,200 in · 30 out · \$0\.50/);
    assert.match(await odd.locator(".step").nth(2).innerText(), /timestamp not readable: yesterday/);
    assert.deepEqual([await first.locator(".rendered strong").innerText(), await first.locator(".rendered li").count(),
      await first.locator(".rendered pre").innerText()], ["hold", 2, "<b>code</b>"]);
    // A failure shows on the closed row only where a field or a shell tool's header records it.
    assert.deepEqual((await second.locator(".call > summary").allInnerTexts()).map(text => text.split(/\s*\n\s*/).join(" | ")),
      ["Bash | make | error", "look_up | depth: 3", "run | grep x | exit 1", "Edit | a.py"]);
    assert.deepEqual(await second.locator(".patch > span").allTextContents(), [" keep\n", "-old\n", "+new\n"]);
    assert.ok((await odd.textContent()).length < 200000);
    assert.equal(await odd.locator(".chips button").count(), 51);
    const barHeight = (await odd.locator(".jumps").boundingBox()).height;
    assert.ok(barHeight < 60, "the jump bar stays one line");
    await odd.locator(".chips button").last().click();
    assert.match(await page.evaluate(() => document.activeElement.innerText), /^300 · agent/);
    assert.ok((await odd.locator(".jumps").boundingBox()).y < 100, "the jump bar stays in view");
    await odd.getByRole("button", { name: "Previous edit" }).dispatchEvent("click");
    assert.match(await odd.locator(".step[aria-current]").innerText(), /^294 · agent/);

    // It says how it compares with the winner, and each score leads to the trace behind it.
    await page.getByRole("tab", { name: "Result" }).click();
    assert.match(await page.locator("#panel-result .why").innerText(), /quality 1; candidate-0003 has 2\. Higher is better/);
    await page.getByRole("tab", { name: /Evaluations/ }).click();
    const cases = page.locator("#panel-cases");
    assert.equal(await cases.getByRole("button", { name: /View trace/ }).count(), 4);
    await cases.getByRole("button", { name: /View trace/ }).nth(2).click();
    const opened = detail.locator(".trace[open]").last();
    assert.match(await opened.locator("summary").first().innerText(), /^b · default · repeat 1[\s\S]*quality 1/);
    await opened.locator(".step").first().waitFor();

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
