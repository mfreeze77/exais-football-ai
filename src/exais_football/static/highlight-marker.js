import { $, duration, fillSelect, playerLabel } from "./ui.js";

export const highlightFPS = 30;
export const holdFrames = 2 * highlightFPS;

export function markerInCut(marker, start, end) {
  return Boolean(marker && marker.at_seconds >= start && marker.at_seconds < end);
}

export function cutFrameCount(start, end) {
  return Math.max(1, Math.floor((end - start) * highlightFPS + 0.5));
}

export function markerFrame(marker, start, end) {
  return Math.min(cutFrameCount(start, end) - 1, Math.floor((marker.at_seconds - start) * highlightFPS + 1e-9));
}

// The browser and FFmpeg both fit the oriented picture inside a centered box.
function pictureBounds(video) {
  const box = video.getBoundingClientRect();
  const scale = Math.min(box.width / video.videoWidth, box.height / video.videoHeight);
  const width = video.videoWidth * scale;
  const height = video.videoHeight * scale;
  return { width, height, left: box.left + (box.width - width) / 2, top: box.top + (box.height - height) / 2 };
}

const clamp = value => Math.max(0, Math.min(1, value));

export class HighlightMarkerEditor {
  constructor(video, onChange) {
    this.video = video;
    this.onChange = onChange;
    this.layer = $("#marker-layer");
    this.direction = $("#marker-direction");
    this.player = $("#marker-player");
    this.playerStats = $("#marker-player-stats");
    this.place = $("#place-marker");
    this.show = $("#show-marker");
    this.remove = $("#remove-marker");
    this.status = $("#marker-status");
    this.player.addEventListener("change", () => {
      const player_id = this.player.value || null;
      if (this.pending) {
        this.pending.player_id = player_id;
        this.layer.focus();
      } else if (this.value) {
        this.value = { ...this.value, player_id };
        if (video.readyState >= 2 && !video.error) {
          video.pause();
          if (!this.onFrame(this.value)) video.currentTime = this.previewTime(this.value);
        }
        this.onChange();
      }
      this.refresh();
    });
    this.direction.addEventListener("change", () => {
      if (this.pending) {
        this.pending.direction = this.direction.value;
        this.refresh();
        this.layer.focus();
      } else if (this.value) {
        this.value = { ...this.value, direction: this.direction.value };
        if (video.readyState >= 2 && !video.error) {
          video.pause();
          if (!this.onFrame(this.value)) video.currentTime = this.previewTime(this.value);
        }
        this.onChange();
      }
    });
    this.place.addEventListener("click", () => {
      if (this.pending) this.cancel();
      else {
        video.pause();
        this.pending = {
          at_seconds: video.currentTime, x: this.value?.x ?? 0.5, y: this.value?.y ?? 0.5,
          direction: this.direction.value,
          player_id: this.player.value || null,
        };
        const time = this.previewTime(this.pending);
        if (Math.abs(time - video.currentTime) > 0.001) video.currentTime = time;
        this.refresh();
        this.layer.focus();
      }
    });
    this.show.addEventListener("click", () => {
      video.pause();
      video.currentTime = this.previewTime(this.value);
      this.refresh();
      video.scrollIntoView({ block: "nearest" });
    });
    this.remove.addEventListener("click", () => this.commit(null));
    this.layer.addEventListener("click", event => {
      if (!this.pending) return;
      const picture = pictureBounds(video);
      const x = (event.clientX - picture.left) / picture.width;
      const y = (event.clientY - picture.top) / picture.height;
      if (x >= 0 && x <= 1 && y >= 0 && y <= 1) this.commit({ ...this.pending, x, y });
    });
    this.layer.addEventListener("keydown", event => this.keydown(event));
    for (const name of ["loadeddata", "canplay", "pause", "seeked", "timeupdate", "error"]) {
      video.addEventListener(name, () => this.refresh());
    }
    video.addEventListener("play", () => { this.pending = null; this.refresh(); });
    video.addEventListener("seeking", () => {
      if (this.pending && !this.onFrame(this.pending)) this.pending = null;
      this.refresh();
    });
    new ResizeObserver(() => this.draw()).observe(video);
    this.reset(null, 0);
  }

  reset(marker, sourceDuration, players = [], assigned = []) {
    this.players = players;
    this.defaultPlayerId = assigned.length === 1 ? assigned[0] : "";
    this.value = marker ? { ...marker, direction: marker.direction ?? "down" } : null;
    fillSelect(this.player, players, "Unnamed player", marker ? marker.player_id : this.defaultPlayerId, playerLabel);
    this.direction.value = this.value?.direction ?? "down";
    this.pending = null;
    this.sourceDuration = sourceDuration;
    this.setRange(0, sourceDuration);
  }

  setRange(start, end) {
    if (start !== this.start || end !== this.end) this.pending = null;
    this.start = start;
    this.end = end;
    this.refresh();
  }

  previewTime(marker) {
    if (!markerInCut(marker, this.start, this.end)) return marker.at_seconds;
    return this.start + markerFrame(marker, this.start, this.end) / highlightFPS;
  }

  onFrame(marker) {
    // Some browsers quantize the media clock to a few milliseconds.
    return Math.abs(this.video.currentTime - this.previewTime(marker)) < 0.003;
  }

  cancel() {
    this.pending = null;
    this.refresh();
    this.place.focus();
  }

  commit(marker) {
    this.pending = null;
    this.value = marker;
    if (!marker) {
      this.direction.value = "down";
      this.player.value = this.defaultPlayerId;
    }
    this.onChange();
    this.place.focus({ preventScroll: true });
  }

  keydown(event) {
    if (!this.pending || event.altKey || event.ctrlKey || event.metaKey) return;
    const steps = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
    const move = steps[event.key];
    if (move) {
      const step = event.shiftKey ? 0.05 : 0.01;
      this.pending.x = clamp(this.pending.x + move[0] * step);
      this.pending.y = clamp(this.pending.y + move[1] * step);
      this.refresh();
    } else if (event.key === "Enter" || event.key === " ") this.commit(this.pending);
    else if (event.key === "Escape") this.cancel();
    else return;
    event.preventDefault();
    event.stopPropagation();
  }

  refresh() {
    const { video, pending, value } = this;
    const marker = pending || value;
    if (marker) {
      this.direction.value = marker.direction;
      this.player.value = marker.player_id || "";
    }
    const statLine = this.players.find(player => player.id === this.player.value)?.stat_line || "";
    if (this.playerStats.textContent !== statLine) this.playerStats.textContent = statLine;
    this.playerStats.hidden = !statLine;
    const hasPicture = video.videoWidth > 0 && !video.error;
    const ready = hasPicture && video.readyState >= 2;
    this.place.disabled = !pending && (!ready || video.currentTime >= this.sourceDuration);
    const placeText = pending ? "Cancel placement" : value ? "Replace arrow" : "Place arrow";
    if (this.place.textContent !== placeText) this.place.textContent = placeText;
    this.show.hidden = this.remove.hidden = !value || Boolean(pending);
    this.show.disabled = !ready;
    let message = "";
    if (pending) {
      message = `Click the player, or use the arrow keys and press Enter. Escape cancels. Position ${Math.round(pending.x * 100)}% across, ${Math.round(pending.y * 100)}% down.`;
    } else if (value) {
      const included = markerInCut(value, this.start, this.end);
      message = `Arrow at ${duration(value.at_seconds, true)} · ${included ? "Adds 2 seconds to the playlist highlight." : "Outside this trim. The playlist highlight will skip this pause."}`;
    } else if (ready && video.currentTime >= this.sourceDuration) {
      message = "Seek to a frame before the end to place an arrow.";
    }
    if (marker && hasPicture) {
      const pictureHeight = Math.min(720, 1280 * video.videoHeight / video.videoWidth);
      const room = marker.direction === "up" ? 1 - marker.y : marker.y;
      if (room * pictureHeight < 50) {
        message += marker.direction === "up"
          ? " Near the bottom edge. Choose Down to see the full arrow."
          : " Near the top edge. Choose Up to see the full arrow.";
      }
    }
    if (this.status.textContent !== message) this.status.textContent = message;
    this.layer.classList.toggle("placing", Boolean(pending));
    this.layer.tabIndex = pending ? 0 : -1;
    const sameFrame = value && this.onFrame(value);
    this.layer.hidden = !hasPicture || !video.paused || (!pending && (!ready || video.seeking || !sameFrame));
    const showControls = !pending;
    if (video.controls !== showControls) video.controls = showControls;
    this.draw();
  }

  draw() {
    if (this.layer.hidden) return;
    const marker = this.pending || this.value;
    if (!marker) return;
    const box = this.layer.getBoundingClientRect();
    const picture = pictureBounds(this.video);
    if (!box.width || !box.height || !picture.width || !picture.height) return;
    const ratio = window.devicePixelRatio || 1;
    this.layer.width = Math.round(box.width * ratio);
    this.layer.height = Math.round(box.height * ratio);
    const ctx = this.layer.getContext("2d");
    ctx.scale(ratio, ratio);
    ctx.translate(picture.left - box.left, picture.top - box.top);
    ctx.beginPath();
    ctx.rect(0, 0, picture.width, picture.height);
    ctx.clip();
    ctx.translate(marker.x * picture.width, marker.y * picture.height);
    // The export draws this fixed-size arrow on a 1280 x 720 canvas.
    const scale = Math.max(picture.width / 1280, picture.height / 720);
    ctx.scale(scale, marker.direction === "up" ? -scale : scale);
    ctx.beginPath();
    ctx.moveTo(0, 0);
    for (const [x, y] of [[-16, -21], [-4, -21], [-4, -50], [4, -50], [4, -21], [16, -21]]) ctx.lineTo(x, y);
    ctx.closePath();
    ctx.fillStyle = "#ffda32";
    ctx.fill();
    ctx.clip();
    ctx.strokeStyle = "#171717";
    ctx.lineWidth = 4;
    ctx.stroke();
  }
}
