// node site/check.mjs _site (see harness.mjs)
import { check } from "./harness.mjs";

await check(process.argv[2] || "_site", async (page, name, assert) => {
  const now = page.locator("#src .now"), total = page.locator('[data-f="WS-TOTAL"]');
  await page.waitForSelector("#src .now");
  assert.match(await page.locator("#out").textContent(), /total: \+0000539\.99/);
  await total.click();
  await page.waitForFunction(() => /564\.99 to 539\.99/.test(document.querySelector("#why").textContent));
  assert.match(await now.textContent(), /SUBTRACT 25 FROM WS-TOTAL/);
  await total.click();
  await page.waitForFunction(() => /465\.00 to 564\.99/.test(document.querySelector("#why").textContent));
  assert.match(await now.textContent(), /ADD WS-AMT/);
  await page.locator("#next").click();
  assert.match(await total.textContent(), /564\.99/);
  await page.locator("#start").click();
  assert.match(await now.textContent(), /MOVE 1042/);
  await page.locator("#scrub").focus();
  await page.keyboard.press("End");
  assert.equal(await page.locator("#count").textContent(), "END");
  assert.match(await page.locator("#hex").textContent(), /00 53 99 9c/);
});
