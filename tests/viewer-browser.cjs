// Optional real-browser smoke check. Pass a generated example HTML path.
const { chromium } = require("playwright");
const fs = require("fs");
(async () => {
  const html = fs.readFileSync(process.argv[2], "utf8");
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_EXECUTABLE_PATH || undefined,
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.setContent(html);
    const tab = name => page.getByRole("tab", { name }).click();
    // The page opens on the outcome: what is selected, its result and the change from the starting version.
    const outcome = await page.locator("#outcome").innerText();
    for (const part of ["candidate-0002", "14", "+10", "from 4 in the starting version"])
      if (!outcome.includes(part)) throw Error("The outcome does not state: " + part);
    if (await page.locator("#session").isVisible()) throw Error("One session needs no picker");
    await page
      .getByRole("button", { name: "candidate-0002", exact: true })
      .click();
    const text = await page.locator("#detail").innerText();
    if (
      !text.includes("14") ||
      !text.includes("Measurement completed") ||
      !/Repeats\s+2\b/.test(text) ||
      !/\bvalid\b/i.test(text)
    ) {
      throw Error("Missing candidate metrics or validity");
    }
    await tab("Changes");
    if (!(await page.locator("#detail").innerText()).includes("Compare candidate"))
      throw Error("Missing comparison");
    await page.locator("#detail select").selectOption("1");
    const patch = page
      .locator("#detail pre")
      .filter({ hasText: "--- parent/items.json" });
    if (!(await patch.innerText()).includes("water")) throw Error("Missing comparison diff");
    // The marked-up diff is still the saved diff, character for character.
    const saved = await page.evaluate(() => data.sessions[0].candidates[1].comparisons[1].diff_patch);
    if ((await patch.evaluate((node) => node.textContent)) !== saved) throw Error("The diff's text changed");
    if (!(await patch.locator(".added", { hasText: "water" }).count())) throw Error("Added lines are not marked");
    if (await page.getByText("ATIF trajectory", { exact: false }).count())
      throw Error("Deterministic packing should not manufacture an agent trajectory");
    await page
      .getByRole("button", { name: "candidate-0003", exact: true })
      .click();
    await tab("Result");
    const refused = await page.locator("#detail").innerText();
    if (!/Rejected/.test(refused) || !refused.includes("Items must be distinct catalog entries"))
      throw Error("Missing invalid verdict or its reason");
    await page
      .getByRole("button", { name: "candidate-0004", exact: true })
      .click();
    const limited = await page.locator("#detail").innerText();
    if (!/Feasible\s+no\b/.test(limited) || !limited.includes("weight=9.0 is above maximum 7"))
      throw Error("Missing constraint outcome");
    if (errors.length) throw Error(errors.join("\n"));
    console.log(
      "Chromium viewer: selection, comparison, metrics, constraints, invalidity and measurement completion passed",
    );
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
