import { api, upload } from "./api.js";
import { $, duration, el, playerLabel } from "./ui.js";
import { highlightFPS, holdFrames, markerInCut, cutFrameCount, markerFrame } from "./highlight-marker.js";

const audioFormats = [
  ["audio/webm", "webm"], ["audio/ogg", "ogg"], ["audio/mp4", "m4a"],
  ["audio/aac", "aac"], ["audio/mpeg", "mp3"], ["audio/wav", "wav"],
];
const maxTrackBytes = 64 * 1024 * 1024;

function timecode(seconds) {
  const milliseconds = Math.round(seconds * 1000);
  return `${duration(Math.floor(milliseconds / 1000))}.${String(milliseconds % 1000).padStart(3, "0")}`;
}

export class PlaylistExport {
  constructor(onQueued, uploadLimit, players) {
    this.onQueued = onQueued;
    this.uploadLimit = uploadLimit;
    this.players = players;
    this.dialog = $("#playlist-export-dialog");
    this.form = $("#highlight-form");
    this.voice = $("#highlight-voice");
    this.preview = $("#highlight-voice-preview");
    this.session = 0;
    this.supportsMic = Boolean(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
    this.form.addEventListener("submit", event => this.submit(event));
    $("#highlight-record").addEventListener("click", () => this.record());
    $("#highlight-stop").addEventListener("click", () => this.stop());
    $("#highlight-discard").addEventListener("click", () => this.discard());
    this.voice.addEventListener("change", () => {
      this.recordingFile = null;
      this.setPreview(this.voice.files[0]);
      this.recorderStatus(this.voice.files[0]?.name || "");
      this.updateControls();
    });
    $("#highlight-close").addEventListener("click", () => {
      if (!this.submitting) this.dialog.close();
    });
    this.dialog.addEventListener("cancel", event => {
      if (this.submitting) event.preventDefault();
    });
    this.dialog.addEventListener("close", () => this.cleanup());
    window.addEventListener("pagehide", () => this.cleanup());
  }

  open(playlist) {
    if (!playlist || this.dialog.open) return;
    this.form.reset();
    this.renderCuts(playlist);
    this.message("");
    this.recorderStatus(this.supportsMic ? "" : "Microphone recording is unavailable in this browser. Choose a voiceover file to include narration.");
    this.updateControls();
    this.dialog.showModal();
  }

  renderCuts(playlist) {
    this.playlist = playlist;
    const cuts = playlist.clips;
    let frames = 0;
    $("#highlight-clips").replaceChildren(...cuts.map(clip => {
      const start = frames / highlightFPS;
      const cutFrames = cutFrameCount(clip.start_seconds, clip.end_seconds);
      const marker = clip.highlight_marker;
      const hasHold = markerInCut(marker, clip.start_seconds, clip.end_seconds);
      frames += cutFrames + (hasHold ? holdFrames : 0);
      const row = el("li");
      row.append(
        el("strong", "", clip.title),
        el("span", "highlight-time", `Highlight ${timecode(start)} – ${timecode(frames / highlightFPS)}`),
        el("span", "muted", `Source ${timecode(clip.start_seconds)} – ${timecode(clip.end_seconds)}`),
      );
      const player = marker?.player_id && this.players().find(item => item.id === marker.player_id);
      if (hasHold) {
        const atFrame = markerFrame(marker, clip.start_seconds, clip.end_seconds);
        const holdStart = start + atFrame / highlightFPS;
        row.append(el("span", "muted", `Player arrow ${timecode(holdStart)} – ${timecode(holdStart + holdFrames / highlightFPS)} · ${player ? playerLabel(player) : "Player unnamed"}`));
      } else if (marker) {
        row.append(el("span", "muted", `Player arrow outside this trim${player ? " · " + playerLabel(player) : ""}`));
      }
      if (clip.mute_source_audio) row.append(el("span", "muted", "Original audio muted"));
      return row;
    }));
    this.highlightDuration = frames / highlightFPS;
    $("#highlight-summary").textContent = `${playlist.title} · ${cuts.length} saved ${cuts.length === 1 ? "cut" : "cuts"} · ${timecode(this.highlightDuration)} at ${highlightFPS} fps`;
  }

  get sizeLimit() {
    return Math.min(maxTrackBytes, this.uploadLimit() || maxTrackBytes);
  }

  hasUnsavedWork() {
    return this.dialog.open && Boolean(this.submitting || this.requestingMic || this.recorder || this.recordingFile || this.voice.files.length || $("#highlight-music").files.length);
  }

  message(text, error = false) {
    const node = $("#highlight-status");
    node.textContent = text;
    node.classList.toggle("field-error", error);
  }

  recorderStatus(text) {
    $("#highlight-record-status").textContent = text;
  }

  updateControls() {
    const micBusy = Boolean(this.requestingMic || this.recorder);
    $("#highlight-mix").disabled = Boolean(this.submitting);
    $("#highlight-close").disabled = Boolean(this.submitting);
    $("#highlight-record").disabled = micBusy || !this.supportsMic;
    $("#highlight-stop").hidden = !this.recorder;
    $("#highlight-stop").disabled = this.recorder?.state !== "recording";
    $("#highlight-discard").hidden = micBusy || !this.previewURL;
    this.voice.disabled = micBusy;
    $("#highlight-submit").disabled = Boolean(micBusy || this.submitting || !this.playlist?.clips.length);
  }

  setPreview(file) {
    this.preview.pause();
    if (this.previewURL) URL.revokeObjectURL(this.previewURL);
    this.previewURL = file ? URL.createObjectURL(file) : null;
    if (this.previewURL) this.preview.src = this.previewURL;
    else this.preview.removeAttribute("src");
    this.preview.load();
    this.preview.hidden = !file;
  }

  discard() {
    this.recordingFile = null;
    this.voice.value = "";
    this.setPreview(null);
    this.recorderStatus("");
    this.updateControls();
  }

  stop() {
    if (this.recorder?.state === "recording") this.recorder.stop();
    this.updateControls();
  }

  async record() {
    if (this.requestingMic || this.recorder || !this.supportsMic) return;
    const session = this.session;
    this.requestingMic = true;
    this.preview.pause();
    this.recorderStatus("Waiting for microphone permission…");
    this.updateControls();
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (session !== this.session || !this.dialog.open) {
        stream.getTracks().forEach(track => track.stop());
        return;
      }
      const format = audioFormats.find(([mime]) => MediaRecorder.isTypeSupported(mime));
      const recorder = new MediaRecorder(stream, format ? { mimeType: format[0] } : undefined);
      this.recorder = recorder;
      const chunks = [];
      let bytes = 0;
      let failure = "";
      recorder.ondataavailable = event => {
        bytes += event.data.size;
        if (bytes > this.sizeLimit) {
          failure = "Recording exceeds the local audio limit. Record a shorter voiceover.";
          if (recorder.state === "recording") recorder.stop();
        } else if (event.data.size) chunks.push(event.data);
      };
      recorder.onerror = () => {
        failure = "Microphone recording failed. Try again or choose a voiceover file.";
        stream.getTracks().forEach(track => track.stop());
      };
      recorder.onstop = () => {
        stream.getTracks().forEach(track => track.stop());
        if (session !== this.session || !this.dialog.open) return;
        this.recorder = null;
        const type = chunks[0]?.type || recorder.mimeType;
        const extension = audioFormats.find(([mime]) => type?.split(";")[0] === mime)?.[1];
        if (!failure && (!chunks.length || !extension)) failure = "The microphone did not produce supported audio. Choose a voiceover file or try again.";
        if (failure) this.recorderStatus(failure);
        else {
          this.voice.value = "";
          this.recordingFile = new File(chunks, `voiceover.${extension}`, { type });
          this.setPreview(this.recordingFile);
          this.recorderStatus("Voiceover recorded. Play it back or record another take.");
        }
        this.updateControls();
      };
      recorder.start(1000);
      this.recorderStatus("Recording voiceover…");
    } catch (error) {
      stream?.getTracks().forEach(track => track.stop());
      if (session === this.session) {
        this.recorder = null;
        this.recorderStatus(error.name === "NotAllowedError" ? "Microphone access was denied. Allow access in your browser or choose a voiceover file." : "Could not start the microphone. Check the device or choose a voiceover file.");
      }
    } finally {
      if (session === this.session) {
        this.requestingMic = false;
        this.updateControls();
      }
    }
  }

  cleanup() {
    this.session++;
    if (this.recorder) {
      if (this.recorder.state === "recording") this.recorder.stop();
      this.recorder.stream.getTracks().forEach(track => track.stop());
    }
    this.recorder = null;
    this.requestingMic = false;
    this.playlist = null;
    this.recordingFile = null;
    this.setPreview(null);
    this.form.reset();
  }

  async submit(event) {
    event.preventDefault();
    if (!this.playlist?.clips.length || this.submitting || this.recorder || this.requestingMic) return;
    const payload = new FormData(this.form);
    const music = $("#highlight-music").files[0];
    const voice = this.recordingFile || this.voice.files[0];
    if (voice && Number(payload.get("voice_start")) >= this.highlightDuration) {
      this.message(`Start narration before the highlight ends (${timecode(this.highlightDuration)}).`, true);
      $("#highlight-voice-start").focus();
      return;
    }
    if ([music, voice].some(file => file && file.size > this.sizeLimit)) {
      this.message(`Each audio file must be ${Math.floor(this.sizeLimit / 1024 / 1024)} MiB or smaller.`, true);
      return;
    }
    if (music) payload.append("music", music);
    if (voice) payload.append("voice", voice);
    payload.set("expected_clips", JSON.stringify(this.playlist.clips.map(clip => ({ clip_id: clip.id, version: clip.version }))));
    const playlistURL = `/playlists/${encodeURIComponent(this.playlist.id)}`;
    this.submitting = true;
    this.updateControls();
    this.message("Submitting your highlight…");
    try {
      const job = await upload(`${playlistURL}/exports`, payload, percent => {
        this.message(percent < 100 ? `Sending export settings and audio · ${percent}%` : "Preparing your export…");
      });
      this.dialog.close();
      this.onQueued(job);
    } catch (error) {
      if (error.code === "version_conflict") {
        try {
          this.renderCuts(await api(playlistURL));
          this.message("The playlist or a saved cut changed. Review the updated cuts above before exporting again.", true);
        } catch (refreshError) {
          this.playlist = null;
          this.message(`${refreshError.message} Close and reopen the playlist to refresh its cuts.`, true);
        }
      } else this.message(error.message, true);
    } finally {
      this.submitting = false;
      this.updateControls();
    }
  }
}
