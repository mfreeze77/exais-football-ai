import assert from "node:assert/strict";
import path from "node:path";

export async function verifyZipImport({ page, workspace, clips, run, python }) {
  const names = ["Camera snap A", "Camera snap B"];
  const endpoint = path => new URL(`/api${path}`, page.url()).href;
  const addField = async (name, latitude) => {
    const created = await page.request.post(endpoint("/fields"), { data: {
      name, locality: "Test Town", latitude, longitude: -94.7, radius_m: 70,
      source_url: "https://example.org/test-field",
    } });
    assert.ok(created.ok(), await created.text());
  };
  await addField("North Practice Field", 38.9);
  const videos = names.map(name => path.join(workspace, `${name}.mp4`));
  for (const [i, video] of videos.entries()) {
    run("ffmpeg", ["-nostdin", "-v", "error", "-y", "-i", clips[i], "-map", "0", "-c", "copy",
      "-metadata", "creation_time=2025-09-21T12:34:56Z", "-metadata", i ? "location=+38.9100-094.7000/" : "location=+38.9000-094.7000/",
      video]);
  }
  const file = path.join(workspace, "sideline-camera.zip");
  run(python, ["-c", [
    "import sys, zipfile",
    "with zipfile.ZipFile(sys.argv[1], 'w', zipfile.ZIP_DEFLATED) as z:",
    "    z.write(sys.argv[2], 'DCIM/100CAM/Camera snap A.mp4')",
    "    z.write(sys.argv[3], 'Endzone/Camera snap B.mp4')",
    "    z.write(sys.argv[4], 'Endzone/Original.mp4')",
    "    z.writestr('__MACOSX/._Camera snap A.mp4', b'metadata')",
    "    z.writestr('Endzone/Damaged.mp4', b'unreadable media')",
  ].join("\n"), file, ...videos, clips[0]]);

  await page.reload();
  await page.locator("#import-game option").nth(1).waitFor({ state: "attached" });
  const gameId = await page.locator("#import-game option").nth(1).getAttribute("value");
  await page.locator("#import-game").selectOption(gameId);
  await page.locator("#import-mute-source").check();
  const response = page.waitForResponse(r => r.url().endsWith("/api/imports/zip") && r.request().method() === "POST");
  await page.locator("#import-files").setInputFiles(file);
  const result = await (await response).json();
  assert.deepEqual([result.imported, result.duplicates, result.ignored, result.failed], [2, 1, 1, 1]);
  const report = page.locator("#upload-list .zip-import-results");
  await report.getByText(/Endzone\/Damaged.mp4.*Failed/).waitFor();
  assert.equal(await report.locator("li").count(), 5);
  await report.getByText(/Endzone\/Original.mp4.*Already in library/).waitFor();
  await report.getByText(/__MACOSX.*Ignored/).waitFor();

  const firstCard = page.locator(".clip-card").filter({ has: page.getByRole("button", { name: `Review ${names[0]}`, exact: true }) });
  await firstCard.getByText(/Likely field · North Practice Field/).waitFor();
  const mapURL = "https://www.openstreetmap.org/?mlat=38.9&mlon=-94.7#map=18/38.9/-94.7";
  assert.equal(await firstCard.getByRole("link", { name: /View GPS pin/ }).getAttribute("href"), mapURL);
  const clipId = result.items.find(item => item.path.endsWith("Camera snap A.mp4")).clip_id;
  const playback = url => url.pathname === `/api/clips/${clipId}/playback`;
  await page.route(playback, route => route.fulfill({status: 422, json: {error: {code: "playback_timing"}}}));
  await firstCard.getByRole("button", { name: `Review ${names[0]}`, exact: true }).click();
  await page.locator("#video-error").waitFor();
  const reportedStatus = await page.locator("#review-video").evaluate(v =>
    performance.getEntriesByName(v.currentSrc, "resource").at(-1)?.responseStatus);
  const message = await page.locator("#video-error p").textContent();
  assert.match(message, reportedStatus === 422 ? /muted playback copy \(HTTP 422\)/ : /playback copy may be unavailable/);
  await page.locator("#review-close").click();
  await page.unroute(playback);
  await firstCard.getByRole("button", { name: `Review ${names[0]}`, exact: true }).click();
  await page.locator("#review-content").waitFor();
  await page.waitForFunction(() => document.querySelector("#review-video").readyState >= 2);
  assert.ok(await page.locator("#video-error").isHidden());
  assert.ok(await page.locator("#edit-mute-source").isChecked());
  assert.equal(await page.locator("#edit-game").inputValue(), gameId);
  await page.locator("#field-location-name").filter({hasText: "Likely GPS match · North Practice Field, Test Town"}).waitFor();
  assert.equal(await page.locator("#field-location-links").getByRole("link", {name: "View GPS pin"}).getAttribute("href"), mapURL);
  assert.equal(await page.locator("#field-location-links").getByRole("link", {name: "Field source"}).getAttribute("rel"), "noopener noreferrer");
  assert.equal(await page.locator("#look-up-field").isVisible(), false);
  const details = page.locator(".source-details");
  if (await details.getAttribute("open") === null) await details.locator("summary").click();
  await page.locator("#camera-detail-list").getByText(/2025-09-21T12:34:56/).waitFor();
  await page.locator("#camera-detail-list").getByText(/38\.9, -94\.7/).waitFor();
  for (const muted of [false, true]) {
    await page.locator("#edit-mute-source").setChecked(muted);
    const saved = page.waitForResponse(r => r.url().endsWith(`/api/clips/${clipId}`) && r.request().method() === "PATCH");
    await page.locator("#save-clip").click();
    const clip = await (await saved).json();
    assert.equal(clip.mute_source_audio, muted);
    await page.waitForFunction(({version}) => {
      const video = document.querySelector("#review-video");
      return video.readyState >= 1 && video.currentSrc.endsWith(`/playback?v=${version}`);
    }, {version: clip.version});
    assert.equal(await page.locator("#review-video").evaluate(video => video.muted), muted);
  }
  await page.locator("#review-close").click();
  await page.getByRole("button", { name: `Review ${names[1]}`, exact: true }).click();
  await page.locator("#look-up-field").waitFor();
  const secondId = result.items.find(item => item.path.endsWith("Camera snap B.mp4")).clip_id;
  const lookupRoute = endpoint(`/clips/${secondId}/field-lookup`);
  await page.route(lookupRoute, route => route.fulfill({ status: 503, json: { error: { message: "Map service offline." } } }));
  await page.locator("#edit-title").fill("Unsaved practice review");
  await page.locator("#look-up-field").click();
  await page.locator("#field-lookup-status").filter({hasText: "Map service offline"}).waitFor();
  assert.equal(await page.locator("#field-location-links a").count(), 1);
  await page.unroute(lookupRoute);
  await addField("East Practice Field", 38.91);
  await page.route(lookupRoute, async route => {
    assert.equal(route.request().method(), "POST");
    const refreshed = await page.request.get(endpoint(`/clips/${secondId}`));
    await route.fulfill({ json: await refreshed.json() });
  });
  await page.locator("#look-up-field").click();
  await page.locator("#field-location-name").filter({hasText: "East Practice Field"}).waitFor();
  await page.unroute(lookupRoute);
  await addField("West Practice Field", 38.9103);
  if (await details.getAttribute("open") === null) await details.locator("summary").click();
  await page.locator("#read-camera-metadata").click();
  await page.locator("#field-location-name").filter({hasText: "Several fields"}).waitFor();
  assert.equal(await page.locator("#field-location-links a").count(), 1);
  assert.equal(await page.locator("#look-up-field").isVisible(), false);
  assert.equal(await page.locator("#edit-title").inputValue(), "Unsaved practice review");
  await page.locator("#edit-title").fill(names[1]);
  await page.locator("#review-close").click();
  await page.locator("#open-study-tools").click();
  for (const name of names) await page.getByRole("checkbox", { name: `Select ${name}`, exact: true }).check();
  await page.locator("#batch-mute-source").selectOption("no");
  await page.locator("#study-bulk-preview-button").click();
  await page.locator("#study-bulk-apply").click();
  await page.locator("#study-batch-undo").waitFor();
  const getClip = async id => (await page.request.get(new URL(`/api/clips/${id}`, page.url()).href)).json();
  for (const entry of result.items.filter(item => item.status === "imported")) {
    assert.equal((await getClip(entry.clip_id)).mute_source_audio, false);
  }
  await page.locator("#study-tools-close").click();
  console.log("PASS nested camera ZIP, per-file outcomes, GPS/date display, field matches and map links, explicit lookup, batch import mute and bulk unmute");
}
