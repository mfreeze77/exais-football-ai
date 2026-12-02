import assert from "node:assert/strict";

// Uses the real recording tags, missing metadata and field directory from the
// generated single-video and ZIP imports in the browser workflow.
export async function verifyFilmCategories({ page, request, first, second, player, until }) {
  const captured = await request(`/clips/${first.id}`);
  const undated = await request(`/clips/${second.id}`);
  const catalog = await request("/film-categories");
  const home = catalog.fields.find(field => field.name === "North Practice Field");
  const other = catalog.fields.find(field => field.name === "East Practice Field");
  assert.ok(home && other);
  const card = name => page.locator(".clip-card").filter({ has: page.getByRole("heading", { name, exact: true }) });
  const northClip = "Camera snap A";
  async function chooseFilter(selector, value, expected) {
    const response = page.waitForResponse(r => {
      const url = new URL(r.url());
      return url.pathname === "/api/clips" && Object.entries(expected).every(([key, val]) => url.searchParams.get(key) === val);
    });
    await page.locator(selector).selectOption(value);
    const result = await response;
    assert.ok(result.ok(), await result.text());
  }

  async function setHome(id) {
    await page.locator("#manage-library").click();
    const response = page.waitForResponse(r => r.url().endsWith("/film-categories/home") && r.request().method() === "PUT");
    await page.getByLabel("Home field", { exact: true }).selectOption(id);
    assert.equal((await (await response).json()).home_field_id, id || null);
    await until(() => page.locator("#home-field").isEnabled(), "Home field change did not finish");
    await page.locator('[data-close="manage-dialog"]').click();
  }

  await setHome(home.id);
  await page.reload();
  await card(northClip).locator(".clip-recording").filter({ hasText: /Recording day unknown · Home$/ }).waitFor();
  await card(captured.title).locator(".clip-recording").filter({ hasText: /2025 · Away$/ }).waitFor();
  assert.ok((await card(captured.title).locator(".clip-players").innerText()).includes(player.name));
  await card(undated.title).locator(".clip-recording").filter({ hasText: "Recording day unknown · Site unknown" }).waitFor();
  await page.locator("#more-filters").click();
  await page.locator("#filter-field").selectOption(home.id);
  await page.locator("#filter-site").selectOption("home");
  await chooseFilter("#filter-day", "unknown", { recording_day: "unknown", game_site: "home", field_id: home.id });
  await until(async () => (await page.locator("#active-filter-count").innerText()) === "3" && (await page.locator(".clip-card h3").allTextContents()).join() === northClip, "Combined home field and unknown recording day filters failed");
  await page.locator("#filter-day").selectOption("2025-09-18");
  await page.getByRole("heading", { name: "No clips match these filters" }).waitFor();
  await page.locator("#clear-filters").click();
  await page.locator("#filter-player").selectOption(player.id);
  await page.locator("#filter-day").selectOption("2025-09-18");
  await chooseFilter("#filter-site", "away", { recording_day: "2025-09-18", game_site: "away", player_id: player.id });
  await until(async () => (await page.locator(".clip-card h3").allTextContents()).join() === captured.title, "Recording day, away, and player filters did not identify the clip");
  await page.locator("#clear-filters").click();
  await page.locator("#filter-field").selectOption("unknown");
  await chooseFilter("#filter-site", "unknown", { field_id: "unknown", game_site: "unknown" });
  await until(async () => (await page.locator(".clip-card h3").allTextContents()).includes(undated.title) && !await card(northClip).count(), "Missing GPS filter failed");
  await page.locator("#clear-filters").click();
  await setHome(other.id);
  await card(northClip).locator(".clip-recording").filter({ hasText: / · Away$/ }).waitFor();
  await setHome("");
  await card(northClip).locator(".clip-recording").filter({ hasText: / · Site unknown$/ }).waitFor();
  console.log("PASS recording day, field, home/away and roster filters, missing recording metadata, and changing the library home field");
}
