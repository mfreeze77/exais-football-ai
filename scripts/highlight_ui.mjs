/** Exercise the highlight export from the ordered playlist in ui_smoke's temporary library. */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import path from "node:path";

function decode(file, seconds, args) {
  return execFileSync("ffmpeg", ["-nostdin", "-v", "error", "-ss", String(seconds), "-i", file, ...args, "pipe:1"],
    { timeout: 30000, maxBuffer: 128 * 1024 });
}

function thumbnail(file, seconds) {
  return decode(file, seconds, ["-map", "0:v:0", "-frames:v", "1", "-vf", "scale=16:9",
    "-pix_fmt", "rgb24", "-threads", "1", "-f", "rawvideo"]);
}

function assertFrame(exported, outputTime, source, sourceTime) {
  const actual = thumbnail(exported, outputTime);
  const expected = thumbnail(source, sourceTime);
  assert.equal(actual.length, 16 * 9 * 3);
  assert.equal(expected.length, actual.length);
  const meanError = actual.reduce((sum, channel, i) => sum + Math.abs(channel - expected[i]), 0) / actual.length;
  assert.ok(meanError < 12, `Frame at ${outputTime}s differs from intended clip (mean RGB error ${meanError})`);
}

function checkMix(file, seconds, present, absent) {
  const rate = 8000;
  const pcm = decode(file, seconds, ["-t", "0.2", "-map", "0:a:0", "-ac", "1", "-ar", String(rate), "-f", "s16le"]);
  const count = pcm.length / 2;
  assert.equal(count, rate / 5, "Incomplete decoded audio sample");
  // Each tone has a whole number of periods in this 200 ms window. Measure each separately in the mix.
  for (const hz of [...present, ...absent]) {
    let real = 0, imaginary = 0;
    for (let i = 0; i < count; i++) {
      const phase = 2 * Math.PI * hz * i / rate;
      const sample = pcm.readInt16LE(2 * i);
      real += sample * Math.cos(phase);
      imaginary += sample * Math.sin(phase);
    }
    const amplitude = 2 * Math.hypot(real, imaginary) / count;
    if (present.includes(hz)) assert.ok(amplitude > 90, `Missing ${hz} Hz at ${seconds}s (amplitude ${amplitude})`);
    else assert.ok(amplitude < 35, `Unexpected ${hz} Hz at ${seconds}s (amplitude ${amplitude})`);
  }
}

async function submitAndDownload(page, output) {
  const queued = page.waitForResponse(response => response.request().method() === "POST" && response.url().endsWith("/exports"));
  await page.locator("#highlight-submit").click();
  const response = await queued;
  const job = await response.json();
  assert.equal(response.status(), 202, JSON.stringify(job));
  const jobs = page.locator("#jobs-dialog");
  const row = jobs.locator(`.job-row[data-job-id="${job.id}"]`);
  await row.waitFor();
  assert.match(await row.textContent(), /Release session/);
  const link = row.getByRole("link", { name: "Download MP4", exact: true });
  await row.locator('a[download], .job-error').first().waitFor({ timeout: 90000 });
  assert.ok(await link.isVisible(), await row.textContent());
  const pendingDownload = page.waitForEvent("download");
  await link.click();
  const download = await pendingDownload;
  await download.saveAs(output);
  await jobs.locator('[data-close="jobs-dialog"]').click();
  return job.snapshot;
}

async function qualifyMicrophone(page, workspace) {
  await page.getByRole("button", { name: "Export playlist", exact: true }).click();
  const dialog = page.locator("#playlist-export-dialog");
  await dialog.getByRole("button", { name: "Record voiceover" }).click();
  const stop = dialog.getByRole("button", { name: "Stop recording" });
  await stop.waitFor();
  assert.ok(await dialog.locator("#highlight-submit").isDisabled());
  // Let Firefox's generated microphone produce a full one-second recorder chunk.
  await page.waitForTimeout(1200);
  await stop.click();
  await dialog.locator("#highlight-voice-preview").waitFor();
  assert.match(await dialog.locator("#highlight-record-status").textContent(), /recorded/i);
  await dialog.locator("#highlight-source-volume").fill("0");
  await dialog.locator("#highlight-voice-start").fill("1");
  const output = path.join(workspace, "recorded-highlight.mp4");
  const snapshot = await submitAndDownload(page, output);
  const track = snapshot.tracks.voice;
  assert.match(track.name, /^voiceover\./);
  assert.ok(track.duration_seconds > 0.6, JSON.stringify(track));
  const rms = time => {
    const pcm = decode(output, time, ["-t", "0.2", "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le"]);
    assert.equal(pcm.length, 3200);
    let energy = 0;
    for (let i = 0; i < pcm.length; i += 2) energy += pcm.readInt16LE(i) ** 2;
    return Math.sqrt(energy / (pcm.length / 2));
  };
  assert.ok(rms(0.3) < 25, "Audio before the microphone start");
  assert.ok(rms(1.4) > 120, "Microphone recording is silent in the downloaded MP4");
  console.log(`PASS Firefox recorded ${track.codec} (${track.format}), exported it and decoded audible narration after the offset`);
}

async function qualifyPlayerArrow(page, workspace, run, title) {
  const video = page.locator("#review-video");
  const layer = page.locator("#marker-layer");
  const direction = page.getByRole("combobox", { name: "Arrow direction" });
  const open = async () => {
    await page.getByRole("button", { name: `Review ${title}`, exact: true }).click();
    await page.locator("#review-dialog").getByRole("heading", { name: title, exact: true }).waitFor();
    await page.waitForFunction(() => document.querySelector("#review-video").readyState >= 2);
  };
  const save = async () => {
    const saved = page.waitForResponse(response => response.request().method() === "PATCH" && response.url().includes("/api/clips/"));
    await page.locator("#save-clip").click();
    const response = await saved;
    assert.ok(response.ok(), await response.text());
    await page.getByText("All changes saved", { exact: true }).waitFor();
    return response.json();
  };
  await open();
  assert.equal(await direction.inputValue(), "down");
  await direction.selectOption("up");
  assert.ok(await page.locator("#save-clip").isDisabled(), "Direction alone does not create a marker");
  await direction.selectOption("down");
  await video.evaluate(async v => {
    // A narrow video element exercises clicks on the letterbox and on the picture.
    v.style.width = "60%";
    const seek = new Promise(resolve => v.addEventListener("seeked", resolve, { once: true }));
    v.currentTime = 1.02;
    await seek;
  });
  await page.locator("#place-marker").click();
  const box = await layer.boundingBox();
  const picture = await video.evaluate(v => {
    const rect = v.getBoundingClientRect();
    const scale = Math.min(rect.width / v.videoWidth, rect.height / v.videoHeight);
    const w = scale * v.videoWidth, h = scale * v.videoHeight;
    return { x: rect.x + (rect.width - w) / 2, y: rect.y + (rect.height - h) / 2, w, h };
  });
  // Top center is in the black bar, even though it is inside the video element.
  await layer.click({ position: { x: box.width / 2, y: 3 } });
  assert.equal(await page.locator("#place-marker").textContent(), "Cancel placement");
  await layer.click({ position: { x: picture.x - box.x + picture.w * 0.25, y: picture.y - box.y + picture.h * 0.25 } });
  const { highlight_marker: marker } = await save();
  assert.ok(Math.abs(marker.at_seconds - 1.02) < 0.003);
  assert.ok(Math.abs(marker.x - 0.25) < 0.007 && Math.abs(marker.y - 0.25) < 0.007, JSON.stringify(marker));
  assert.equal(marker.direction, "down");
  async function checkPreview(pointsUp) {
    await layer.waitFor();
    const { below, above } = await layer.evaluate((canvas, y) => {
      const v = document.querySelector("#review-video");
      const box = v.getBoundingClientRect();
      const h = Math.min(box.width / v.videoWidth, box.height / v.videoHeight) * v.videoHeight;
      const stage = canvas.getBoundingClientRect();
      const tip = (box.y - stage.y + (box.height - h) / 2 + h * y) * canvas.height / stage.height;
      const pixels = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height).data;
      let above = 0, below = 0;
      for (let i = 0; i < pixels.length; i += 4) {
        if (pixels[i] > 200 && pixels[i + 1] > 150 && pixels[i + 2] < 120 && pixels[i + 3] > 200) {
          if (Math.floor(i / 4 / canvas.width) > tip) below++;
          else above++;
        }
      }
      return { above, below };
    }, marker.y);
    assert.ok(pointsUp ? below > 3 && above === 0 : above > 3 && below === 0,
      `Arrow body should be ${pointsUp ? "below" : "above"} the player (${above} above, ${below} below)`);
  }
  await checkPreview(false);
  await video.evaluate(v => { v.style.width = ""; });
  await page.locator("#review-close").click();
  await page.locator(".clip-arrow-state.unassigned").filter({ hasText: "Arrow needs a name" }).waitFor();
  await open();
  const target = page.locator("#marker-player");
  assert.equal(await target.inputValue(), "", "An existing anonymous arrow stays unnamed on reopen");
  const player = await target.locator("option").filter({ hasText: "Test receiver" }).getAttribute("value");
  await target.selectOption(player);
  assert.equal(await page.locator("#marker-player-stats").innerText(), "2025: 24 catches");
  const linked = await save();
  assert.equal(linked.arrow_status, "identified");
  assert.deepEqual(linked.highlight_marker, { ...marker, player_id: player });
  assert.ok(linked.player_ids.includes(player));
  await page.locator("#show-marker").click();
  await layer.waitFor();
  assert.ok(Math.abs(await video.evaluate(v => v.currentTime) - 1) < 0.003, "Preview must seek to the exported 30 fps frame");
  await page.locator("#place-marker").click();
  for (let i = 0; i < 5; i++) await layer.press("Shift+ArrowUp");
  assert.match(await page.locator("#marker-status").textContent(), /near the top edge/i);
  await direction.selectOption("up");
  await layer.press("Escape");
  assert.equal(await direction.inputValue(), "down", "Cancel restores the saved direction");
  assert.ok(await page.locator("#save-clip").isDisabled());
  await direction.selectOption("up");
  await checkPreview(true);
  assert.deepEqual((await save()).highlight_marker, { ...linked.highlight_marker, direction: "up" });
  await page.locator("#review-close").click();
  await open();
  assert.equal(await direction.inputValue(), "up");
  await page.locator("#show-marker").click();
  await layer.waitFor();
  await page.locator("#place-marker").click();
  await layer.press("ArrowRight");
  await layer.press("Enter");
  await page.locator("#trim-end").fill("1");
  assert.match(await page.locator("#marker-status").textContent(), /outside this trim/i);
  await page.locator("#review-close").click();
  await page.getByRole("button", { name: "Discard draft" }).click();
  await page.locator("#filter-marked-player").selectOption(player);
  await page.locator("#filter-marked-position").selectOption("wr");
  await page.locator(".clip-arrow-state.identified").filter({ hasText: /Test receiver · WR · #18/ }).waitFor();
  await page.locator("#playlist-arrow-summary").filter({ hasText: "Showing 1" }).waitFor();
  assert.equal(await page.locator(".clip-card").count(), 1);
  assert.match(await page.locator("#playlist-arrow-summary").textContent(), /1 of 2 plays identified/);
  await page.getByRole("button", { name: "Export playlist", exact: true }).click();
  const rows = page.locator("#highlight-clips li");
  assert.equal(await rows.count(), 2, "Export always includes the complete playlist while filtered");
  assert.match(await rows.first().textContent(), /Player arrow 00:01\.000 – 00:03\.000/);
  assert.match(await rows.nth(1).textContent(), /Highlight 00:06\.000 – 00:08\.000/);
  const output = path.join(workspace, "player-arrow-highlight.mp4");
  await submitAndDownload(page, output);
  const duration = Number(run("ffprobe", ["-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", output]));
  assert.ok(Math.abs(duration - 8) < 0.04, `Player arrow highlight lasts ${duration}s`);
  // This camera points at a solid green fixture. Sample the middle of the arrow shaft.
  const px = Math.round(marker.x * 1279);
  const py = Math.round(marker.y * 719) + 34;
  const shaft = time => decode(output, time, ["-frames:v", "1", "-vf", `crop=4:4:${px - 2}:${py - 2},scale=1:1`, "-pix_fmt", "rgb24", "-threads", "1", "-f", "rawvideo"]);
  for (const time of [1.2, 2.8]) {
    const [r, g, b] = shaft(time);
    assert.ok(r > 160 && g > 150 && b < 120, `Missing yellow arrow at ${time}s: ${r},${g},${b}`);
  }
  for (const time of [0.8, 3.2]) assert.ok(shaft(time)[0] < 80, `Arrow visible outside the pause at ${time}s`);
  checkMix(output, 0.5, [550], []);
  checkMix(output, 1.5, [], [550]);
  checkMix(output, 3.5, [550], []);
  await page.locator('[data-view="library"]').click();
  const filterResult = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === "/api/clips" && url.searchParams.get("marked_player_id") === player
      && url.searchParams.get("arrow_status") === "identified" && url.searchParams.get("marked_position") === "wr";
  });
  await page.locator("#filter-arrow-status").selectOption("identified");
  await page.locator("#filter-marked-player").selectOption(player);
  await page.locator("#filter-marked-position").selectOption("wr");
  assert.equal((await (await filterResult).json()).total, 1);
  await page.locator(".clip-arrow-state.identified").waitFor();
  await page.locator("#filter-arrow-status").selectOption("");
  await page.locator("#filter-marked-position").selectOption("");
  await page.locator("#filter-marked-player").selectOption("");
  await page.locator("#playlist-nav").getByRole("button", { name: "Release session" }).click();
  await page.locator("#filter-arrow-status").selectOption("needs_arrow");
  await page.locator(".playlist-card-controls").getByText("PLAY 02").waitFor();
  assert.equal(await page.locator(".clip-card").count(), 1);
  await page.locator("#filter-arrow-status").selectOption("");
  await open();
  await page.locator("#remove-marker").click();
  assert.equal((await save()).highlight_marker, null);
  await page.locator("#review-close").click();
  console.log("PASS player arrow placement, keyboard edit, trim boundary, discard, removal and two-second MP4 hold");
}

export async function qualifyHighlightExport({ page, workspace, run, shot, clips, orderedTitles, fakeMic }) {
  const music = path.join(workspace, "generated-music.mp3");
  const voice = path.join(workspace, "generated-narration.wav");
  for (const [file, hz, length] of [[music, 1010, 7], [voice, 1470, 4]]) {
    run("ffmpeg", ["-nostdin", "-v", "error", "-f", "lavfi", "-i",
      `sine=frequency=${hz}:sample_rate=48000:duration=${length}`, file]);
  }
  await page.getByRole("button", { name: "Export playlist", exact: true }).click();
  const dialog = page.locator("#playlist-export-dialog");
  await dialog.waitFor();
  const rows = await dialog.locator("#highlight-clips li").allTextContents();
  assert.equal(rows.length, orderedTitles.length);
  orderedTitles.forEach((title, i) => assert.ok(rows[i].includes(title), `Export order: ${rows}`));
  await dialog.locator("#highlight-music").setInputFiles(music);
  await dialog.locator("#highlight-voice").setInputFiles(voice);
  for (const track of ["source", "music", "voice"]) await dialog.locator(`#highlight-${track}-volume`).fill("60");
  await dialog.locator("#highlight-voice-start").fill("7");
  await dialog.locator("#highlight-submit").click();
  const problem = dialog.locator("#highlight-status.field-error");
  await problem.waitFor();
  assert.match(await problem.textContent(), /start narration before the highlight ends/i);
  await dialog.locator("#highlight-voice-start").fill("1");
  await shot("playlist-highlight-export");
  const output = path.join(workspace, "downloaded-highlight.mp4");
  await submitAndDownload(page, output);
  const { streams, format } = JSON.parse(run("ffprobe", ["-v", "error", "-show_entries",
    "format=duration:stream=codec_type,codec_name", "-of", "json", output]));
  assert.deepEqual(streams.map(stream => stream.codec_name), ["h264", "aac"]);
  assert.ok(Math.abs(Number(format.duration) - 6) < 0.1, `Expected the 4 s and 2 s cuts, got ${format.duration}s`);
  assertFrame(output, 0.3, clips[1], 0.3);
  assertFrame(output, 4.3, clips[0], 0.8);
  checkMix(output, 0.25, [550, 1010], [440, 660, 1470]);
  checkMix(output, 1.5, [550, 1010, 1470], [440, 660]);
  checkMix(output, 4.2, [660, 1010, 1470], [440, 550]);
  checkMix(output, 5.7, [660, 1010], [440, 550, 1470]);
  console.log("PASS downloaded playlist MP4: ordered video cuts, preserved game sound, MP3 bed and timed narration");
  if (fakeMic) await qualifyMicrophone(page, workspace);
  await qualifyPlayerArrow(page, workspace, run, orderedTitles[0]);
}
