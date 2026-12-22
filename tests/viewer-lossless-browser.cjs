// Check that a transcript shows everything its ATIF file holds, in an exported page or a served run.
// Usage: node tests/viewer-lossless-browser.cjs URL RAW_ATIF.json
const { chromium } = require("playwright");
const fs = require("fs");
const assert = require("assert/strict");

(async () => {
  const [address, rawPath] = process.argv.slice(2), raw = fs.readFileSync(rawPath, "utf8"), saved = JSON.parse(raw);
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_EXECUTABLE_PATH || undefined,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1300, height: 1000 } });
    page.setDefaultTimeout(10000);
    const errors = [], fetched = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("request", request => fetched.push(request.url()));
    await page.goto(address);
    await page.getByRole("button", { name: "candidate-0002", exact: true }).click();
    await page.getByRole("tab", { name: "Agent sessions" }).click();
    const session = page.locator("#agent-traces .trace").nth(1);
    await session.locator("summary").first().click();
    await session.locator(".step").first().waitFor();

    // Open everything that opens, including nested sessions and folded text.
    for (let opened = 1; opened;) {
      opened = await session.evaluate(node => {
        const closed = [...node.querySelectorAll("details:not([open])")];
        closed.forEach(item => { item.querySelector("summary").click(); });
        const folded = [...node.querySelectorAll(".fold > button[aria-expanded=false]")];
        folded.forEach(item => item.click());
        return closed.length + folded.length;
      });
      await page.waitForTimeout(20);
    }
    const steps = await session.locator(".step-json pre").allTextContents();
    const readable = await session.evaluate(node => {
      const copy = node.cloneNode(true);
      copy.querySelectorAll(".step-json").forEach(item => item.remove());
      return copy.textContent;
    });

    // Every name and text is readable without the JSON of a step. Rounded numbers are exact in that JSON.
    const texts = new Set(), numbers = new Set();
    const walk = value => {
      if (typeof value === "string") texts.add(value);
      else if (typeof value === "number") numbers.add(String(value));
      else if (value) for (const [name, item] of Object.entries(value)) {
        if (/-key-/.test(name)) texts.add(name);
        walk(item);
      }
    };
    walk(saved);
    const markdown = [...texts].find(text => text.startsWith("# Title-word"));
    texts.delete(markdown); texts.delete(""); numbers.delete("12345678901234567000");
    assert.ok(texts.size > 60 && numbers.size > 40, "the example fills the schema");
    assert.deepEqual([...texts].filter(text => !readable.includes(text)), []);
    assert.deepEqual([...numbers].filter(number => !readable.includes(number) && !steps.join().includes(number)), []);
    assert.deepEqual(markdown.match(/[\w-]*\w[\w-]*/g).filter(word => !readable.includes(word)), []);
    assert.ok(readable.includes("12345678901234567891"), "a large number keeps all its digits");
    const all = [...saved.steps, ...saved.subagent_trajectories.flatMap(item => item.steps)];
    assert.equal(steps.length, all.length);
    steps.forEach((text, i) => {
      if (!text.includes("12345678901234567891")) assert.deepEqual(JSON.parse(text), all[i]);
    });

    // A saved image or clip is shown; one that is missing, remote or not really an image says so.
    const media = session.locator(".step").nth(2).locator(".trace-media");
    await page.waitForFunction(node => node.naturalWidth === 1, await media.first().locator("img").elementHandle());
    await media.nth(3).filter({ hasText: "not saved" }).waitFor();
    const captions = await media.locator("figcaption").allInnerTexts();
    assert.deepEqual(captions, ["image · image/png · images/shot 1.png",
      "image · image/png · images/lost.png · the file was not saved with the run",
      "image · image/png · https://example.invalid/far.png · at a web address, so not loaded",
      "image · image/png · notes.txt · the file was not saved with the run",
      "audio · audio/wav · clip.wav · 7.25 s"]);
    assert.equal(await media.locator("img").count(), 1);
    await page.waitForFunction(node => node.duration > 0, await media.locator("audio").elementHandle());
    assert.ok(!fetched.some(url => url.includes("example.invalid")));
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
