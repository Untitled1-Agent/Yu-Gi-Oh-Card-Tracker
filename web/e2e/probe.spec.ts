import type { Page } from "@playwright/test";

import { makeCollection, ownPreferences } from "./app/helpers";
import { whatMoves } from "./app/standsStill";
import { test } from "./quiet";
import { noSealed, product } from "./sealed/helpers";

declare const process: { env: Record<string, string | undefined> };
const answer = (page: Page, path: string, json: unknown) => page.route(`**/api/v1${path}`, (route) => (route.request().method() === "GET" ? route.fulfill({ json }) : route.fallback()));

/** Only a measurement: the first part of "notes that come late move no button", at which WebKit broke off. */
test("home with late notes", async ({ page }) => {
  test.setTimeout(100_000);
  const start = Date.now();
  let gone = 0;
  if (process.env.HOW === "still") await page.emulateMedia({ reducedMotion: "reduce" });
  page.on("crash", () => (gone = Date.now() - start));
  try {
    const file = await makeCollection(page, "Notes", [{ card_id: 1002, set_code: "DS12-EN002", rarity: "Common", quantity: 3 }]);
    await ownPreferences(page, { collection: file });
    await noSealed(page);
    await product(page, "Quiet Box");
    await answer(page, "/history/status", { healthy: false, pending: 3, failures: 3, storage: {} });
    await answer(page, "/recovery", { files: [{ name: "gone.unsaved.json", collection: file, state: "not_saved", kept_at: null, stacks: [], conflicts: [] }] });
    await answer(page, "/sealed/old-storages", { storages: [{ collection: file, storage: "Old Box", cards: 0 }] });
    await whatMoves(page, "/", undefined, ["/history/status", "/recovery"]);
  } catch (error) {
    if (!gone) console.log(`ERROR ${String(error).split("\n")[0]}`);
  }
  console.log(`PROBE crashed ${gone ? 1 : 0} ${gone} ms | ${Date.now() - start} ms`);
});
