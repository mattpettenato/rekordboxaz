/* Waveform: the slice of wavesurfer.js the two local UIs actually used, in
   plain DOM + Web Audio, so neither page loads a script from the internet.
   Supported: bar waveform with a progress colour and cursor, click/drag seek,
   play/pause, duration/time/seekTo, a 'ready' | 'play' | 'pause' listener and
   destroy. Audio plays from an <audio> element (so the server's byte ranges do
   the seeking); the peaks come from one decodeAudioData of the same URL. */
(function () {
  "use strict";
  let sharedCtx = null;
  function audioContext() {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!sharedCtx && Ctx) sharedCtx = new Ctx();
    return sharedCtx;
  }

  function peaksOf(buffer, bars) {
    const data = buffer.getChannelData(0);
    const per = Math.max(1, Math.floor(data.length / bars));
    const peaks = new Array(bars);
    for (let i = 0; i < bars; i++) {
      let max = 0;
      const from = i * per;
      const to = Math.min(from + per, data.length);
      for (let n = from; n < to; n++) {
        const v = data[n] < 0 ? -data[n] : data[n];
        if (v > max) max = v;
      }
      peaks[i] = max;
    }
    const loudest = Math.max.apply(null, peaks) || 1;
    return peaks.map((p) => p / loudest);
  }

  class Waveform {
    static create(options) {
      return new Waveform(options);
    }

    constructor(options) {
      const o = Object.assign(
        {
          height: 90,
          barWidth: 2,
          barGap: 1,
          barRadius: 0,
          waveColor: "#8b93a7",
          progressColor: "#fff",
          cursorColor: "rgba(255,255,255,.85)",
          cursorWidth: 0,
        },
        options
      );
      this.o = o;
      this.el = typeof o.container === "string" ? document.querySelector(o.container) : o.container;
      this.handlers = {};
      this.peaks = null;
      this.buffer = null;
      this.dead = false;
      this.dragging = false;
      this.pendingSeek = null;
      this.frame = null;

      this.canvas = document.createElement("canvas");
      this.canvas.style.cssText =
        "display:block;width:100%;height:" + o.height + "px;cursor:pointer;touch-action:none";
      this.g = this.canvas.getContext("2d");
      if (this.el) this.el.appendChild(this.canvas);

      this.audio = new Audio();
      this.audio.preload = "auto";
      this.audio.src = o.url;
      this.audio.addEventListener("loadedmetadata", () => {
        const pending = this.pendingSeek;
        this.pendingSeek = null;
        if (pending !== null) this.seekTo(pending);
        this.draw();
      });
      this.audio.addEventListener("play", () => {
        this.emit("play");
        this.tick();
      });
      this.audio.addEventListener("pause", () => this.emit("pause"));
      this.audio.addEventListener("ended", () => {
        this.emit("pause");
        this.draw();
      });
      this.audio.addEventListener("timeupdate", () => this.draw());

      this.canvas.addEventListener("pointerdown", (e) => {
        this.dragging = true;
        this.canvas.setPointerCapture(e.pointerId);
        this.seekAt(e);
      });
      this.canvas.addEventListener("pointermove", (e) => this.dragging && this.seekAt(e));
      this.canvas.addEventListener("pointerup", () => (this.dragging = false));
      this.canvas.addEventListener("pointercancel", () => (this.dragging = false));

      if (window.ResizeObserver) {
        this.observer = new ResizeObserver(() => this.rebar());
        this.observer.observe(this.canvas);
      }
      this.load();
    }

    bars() {
      const width = this.canvas.clientWidth || 600;
      return Math.max(8, Math.floor(width / (this.o.barWidth + this.o.barGap)));
    }

    load() {
      const ctx = audioContext();
      fetch(this.o.url)
        .then((r) => {
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.arrayBuffer();
        })
        .then((bytes) => (ctx ? ctx.decodeAudioData(bytes) : null))
        .then((buffer) => {
          if (this.dead || !buffer) return;
          this.buffer = buffer;
          this.peaks = peaksOf(buffer, this.bars());
        })
        .catch((e) => {
          if (!this.dead) console.warn("waveform: " + this.o.url + ": " + e.message);
        })
        .then(() => {
          if (this.dead) return;
          this.draw();
          this.emit("ready");
        });
    }

    rebar() {
      if (this.dead || !this.buffer) return this.draw();
      this.peaks = peaksOf(this.buffer, this.bars());
      this.draw();
    }

    on(event, fn) {
      (this.handlers[event] = this.handlers[event] || []).push(fn);
      return this;
    }

    emit(event) {
      (this.handlers[event] || []).forEach((fn) => fn());
    }

    getDuration() {
      const d = this.audio.duration;
      return isFinite(d) && d > 0 ? d : this.buffer ? this.buffer.duration : 0;
    }

    getCurrentTime() {
      return this.audio.currentTime || 0;
    }

    seekTo(fraction) {
      const clamped = Math.max(0, Math.min(1, fraction || 0));
      const duration = this.audio.duration;
      if (!isFinite(duration) || duration <= 0) {
        this.pendingSeek = clamped;
        return;
      }
      this.audio.currentTime = clamped * duration;
      this.draw();
    }

    seekAt(event) {
      const box = this.canvas.getBoundingClientRect();
      if (box.width) this.seekTo((event.clientX - box.left) / box.width);
    }

    play() {
      const started = this.audio.play();
      if (started && started.catch) started.catch(() => {});
      return started;
    }

    pause() {
      this.audio.pause();
    }

    playPause() {
      if (this.audio.paused) this.play();
      else this.pause();
    }

    tick() {
      if (this.dead) return;
      this.draw();
      if (!this.audio.paused) this.frame = requestAnimationFrame(() => this.tick());
    }

    draw() {
      if (this.dead) return;
      const c = this.canvas;
      const dpr = window.devicePixelRatio || 1;
      const w = c.clientWidth || 600;
      const h = this.o.height;
      if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) {
        c.width = Math.round(w * dpr);
        c.height = Math.round(h * dpr);
      }
      const g = this.g;
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, w, h);
      const duration = this.getDuration();
      const played = duration ? (this.getCurrentTime() / duration) * w : 0;
      if (!this.peaks || !this.peaks.length) {
        g.fillStyle = this.o.waveColor;
        g.fillRect(0, h / 2 - 1, w, 2);
      } else {
        const step = this.o.barWidth + this.o.barGap;
        const radius = Math.min(this.o.barRadius, this.o.barWidth / 2);
        for (let i = 0; i < this.peaks.length; i++) {
          const x = i * step;
          if (x > w) break;
          const bh = Math.max(this.peaks[i], 0.01) * (h - 2);
          g.fillStyle = x + this.o.barWidth / 2 <= played ? this.o.progressColor : this.o.waveColor;
          const y = (h - bh) / 2;
          if (radius && g.roundRect) {
            g.beginPath();
            g.roundRect(x, y, this.o.barWidth, bh, radius);
            g.fill();
          } else {
            g.fillRect(x, y, this.o.barWidth, bh);
          }
        }
      }
      if (this.o.cursorWidth && duration) {
        g.fillStyle = this.o.cursorColor;
        g.fillRect(Math.min(played, w - this.o.cursorWidth), 0, this.o.cursorWidth, h);
      }
    }

    destroy() {
      this.dead = true;
      if (this.frame) cancelAnimationFrame(this.frame);
      if (this.observer) this.observer.disconnect();
      this.audio.pause();
      this.audio.removeAttribute("src");
      this.audio.load();
      if (this.canvas.parentNode) this.canvas.parentNode.removeChild(this.canvas);
    }
  }

  window.Waveform = Waveform;
})();
