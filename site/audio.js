/* Audio layer for the demo page. One module, two calls: play(trackId) / stop().
 *
 * Nothing is audible until enable() runs inside a user gesture — browser autoplay
 * policy requires it, and so does basic courtesy.
 *
 * By default every sample track is SYNTHESISED here with the Web Audio API
 * (kick + hat + bass, seeded from the track id) so the page ships no audio files.
 *
 * To use a real clip for a track later:
 *   1. drop the file in site/audio/
 *   2. add one entry to CLIPS below, keyed by the same track id
 * The page then plays that file instead of the synth and shows the credit text
 * next to the playing track. Nothing else changes.
 *
 *   CLIPS['t03'] = {
 *     file: 'audio/t03.m4a',
 *     title: 'Clip title',
 *     artist: 'Artist name',
 *     licence: 'CC BY 4.0',
 *     licenceUrl: 'the licence deed address'
 *   };
 */
window.RBAudio = (function () {
  var CLIPS = {}; // trackId -> {file, title, artist, licence, licenceUrl} — intentionally empty

  var ctx = null, master = null, loops = {}, src = null, el = null;
  var current = null, watchers = [];
  var BPM = 124, BEAT = 60 / BPM, BAR = BEAT * 4, LOOP = BAR * 2;

  function announce() {
    for (var i = 0; i < watchers.length; i++) watchers[i](current);
  }

  // Deterministic per-track variation without storing a pattern per track.
  function seedOf(id) {
    var h = 2166136261;
    for (var i = 0; i < id.length; i++) { h ^= id.charCodeAt(i); h = (h * 16777619) >>> 0; }
    return h >>> 0;
  }
  function rng(seed) {
    var s = seed || 1;
    return function () { s = (s * 1664525 + 1013904223) >>> 0; return s / 4294967296; };
  }

  function env(gain, t, peak, decay) {
    gain.gain.setValueAtTime(0.0001, t);
    gain.gain.exponentialRampToValueAtTime(peak, t + 0.004);
    gain.gain.exponentialRampToValueAtTime(0.0001, t + decay);
  }

  function noiseBuffer(c) {
    var b = c.createBuffer(1, Math.floor(c.sampleRate * 0.25), c.sampleRate);
    var d = b.getChannelData(0);
    for (var i = 0; i < d.length; i++) d[i] = Math.random() * 2 - 1;
    return b;
  }

  /* Renders two bars offline, then loops the buffer — cheaper and steadier than
   * scheduling oscillators live, and it loops without drift. */
  function render(id) {
    var sr = 44100;
    var off = new (window.OfflineAudioContext || window.webkitOfflineAudioContext)(
      1, Math.ceil(sr * (LOOP + 0.4)), sr
    );
    var out = off.createGain();
    out.gain.value = 0.9;
    out.connect(off.destination);

    var r = rng(seedOf(id));
    var root = 36 + Math.floor(r() * 7);            // bass root, low midi-ish
    var swing = r() * 0.02;
    var hatGap = r() < 0.5 ? 2 : 1;                 // 8ths or 16ths
    var noise = noiseBuffer(off);
    var pattern = [0, 3, 6, 7, 10, 11, 14];         // 16th slots that get a bass note
    var steps = 32;

    for (var s = 0; s < steps; s++) {
      var t = s * (BEAT / 4) + (s % 2 ? swing : 0);

      if (s % 4 === 0) {                            // kick, four to the floor
        var k = off.createOscillator(), kg = off.createGain();
        k.type = 'sine';
        k.frequency.setValueAtTime(118, t);
        k.frequency.exponentialRampToValueAtTime(44, t + 0.09);
        env(kg, t, 0.95, 0.24);
        k.connect(kg); kg.connect(out);
        k.start(t); k.stop(t + 0.3);
      }

      if (hatGap === 1 ? s % 2 === 1 : s % 4 === 2) {
        var n = off.createBufferSource(), hp = off.createBiquadFilter(), hg = off.createGain();
        n.buffer = noise;
        hp.type = 'highpass';
        hp.frequency.value = 6800 + r() * 2200;
        env(hg, t, s % 8 === 2 ? 0.16 : 0.08, 0.035);
        n.connect(hp); hp.connect(hg); hg.connect(out);
        n.start(t); n.stop(t + 0.08);
      }

      if (pattern.indexOf(s % 16) !== -1) {
        var step = [0, 0, 12, 3, 7, 10][Math.floor(r() * 6)];
        var b = off.createOscillator(), lp = off.createBiquadFilter(), bg = off.createGain();
        b.type = r() < 0.5 ? 'sawtooth' : 'square';
        b.frequency.value = 440 * Math.pow(2, (root + step - 69) / 12);
        lp.type = 'lowpass';
        lp.frequency.value = 240 + r() * 180;
        lp.Q.value = 6;
        env(bg, t, 0.3, 0.17);
        b.connect(lp); lp.connect(bg); bg.connect(out);
        b.start(t); b.stop(t + 0.25);
      }
    }
    return off.startRendering();
  }

  function stop() {
    if (src) { try { src.stop(); } catch (e) {} src.disconnect(); src = null; }
    if (el) { el.pause(); el = null; }
    if (current !== null) { current = null; announce(); }
  }

  return {
    CLIPS: CLIPS,

    /* Must be called from a click/tap. Resolves once audio is allowed. */
    enable: function () {
      var AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return Promise.reject(new Error('no Web Audio'));
      if (!ctx) {
        ctx = new AC();
        master = ctx.createGain();
        master.gain.value = 0.5;
        master.connect(ctx.destination);
      }
      return ctx.resume ? ctx.resume().then(function () { return true; }) : Promise.resolve(true);
    },

    isOn: function () { return !!ctx && ctx.state === 'running'; },
    playing: function () { return current; },
    onchange: function (fn) { watchers.push(fn); },
    credit: function (id) { return CLIPS[id] || null; },

    play: function (id) {
      if (!this.isOn()) return false;
      stop();
      var clip = CLIPS[id];
      if (clip) {
        el = new Audio(clip.file);
        el.loop = true;
        el.volume = 0.8;
        el.play();
        current = id; announce();
        return true;
      }
      var start = function (buf) {
        src = ctx.createBufferSource();
        src.buffer = buf;
        src.loop = true;
        src.loopStart = 0;
        src.loopEnd = LOOP;
        src.connect(master);
        src.start();
        current = id; announce();
      };
      if (loops[id]) { start(loops[id]); return true; }
      current = id; announce();            // show the playing state while it renders
      render(id).then(function (buf) {
        loops[id] = buf;
        if (current === id && !src) start(buf);  // still wanted, not cancelled
      });
      return true;
    },

    stop: stop,

    /* Offline render of one track's loop. Public only so the page's
     * #selfcheck can assert the synth makes sound rather than silence;
     * OfflineAudioContext needs no user gesture. */
    _render: render,

    /* Visible off switch: silence anything playing and suspend the clock. */
    mute: function () {
      stop();
      if (ctx && ctx.suspend) ctx.suspend();
      announce();
    }
  };
})();
