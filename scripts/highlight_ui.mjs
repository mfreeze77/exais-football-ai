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
}
