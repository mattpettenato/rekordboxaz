/* Full-length recordings for triage and a separate simulated replacement.
 * All decisions stay in this tab. */
(function () {
  'use strict';

  /* ── the CLI contract ─────────────────────────────────────────────────
   * Every command line printed on this page comes from here. One place to
   * edit when the CLI changes. */
  var CLI = {
    audit:   'rekordboxaz extended audit',
    dryRun:  'rekordboxaz extended apply --dry-run',
    apply:   'rekordboxaz extended apply',
    restore: 'rekordboxaz extended restore <swap-id>',
    xml:     'rekordboxaz xml master',
    curate:  'rekordboxaz curate'
  };

  /* ── thresholds, read from audio_identity.py / audio_quality.py ──────
   * The walkthrough computes each verdict from these values. */
  var ID = {
    BIT_THRESH: 6,          // FP_BIT_THRESH   — per-frame Hamming distance of 32
    ALIGN_CONFIRM: 0.70,    // FP_ALIGN_CONFIRM
    ALIGN_REJECT: 0.45,     // FP_ALIGN_REJECT
    EXTRA_MIN_MS: 60000,    // EXTRA_MIN_MS
    EXTRA_MIN_FRAC: 0.20,   // EXTRA_MIN_FRAC
    EXTRA_MAX_RATIO: 2.5,   // EXTRA_MAX_RATIO
    NOVELTY_MIN_MS: 45000,  // NOVELTY_MIN_MS
    MIN_REUSE_RUN: 20       // MIN_REUSE_RUN   — contiguous frames, about 2.5 s
  };
  var QU = {
    MIN_BITRATE: 256000,    // MIN_BITRATE
    MIN_SAMPLE_RATE: 44100, // MIN_SAMPLE_RATE
    SPECTRAL_MIN_HZ: 16000, // SPECTRAL_MIN_HZ
    DOWNGRADE_TOL: 0.90     // DOWNGRADE_BITRATE_TOL
  };

  /* ── sample library: entirely invented ──────────────────────────────── */
  var LIB = [
    { id: 't01', title: 'Low Ceiling',    artist: 'Vel Kompakt', genre: 'Tech House',          ms: 214000, bitrate: 320000, sampleRate: 44100 },
    { id: 't02', title: 'Ninth Letter',   artist: 'Hana Drift',  genre: 'Minimal / Deep Tech', ms: 401000, bitrate: 320000, sampleRate: 44100 },
    { id: 't03', title: 'Carpark Dub',    artist: 'Osmo & Lune', genre: 'Tech House',          ms: 192000, bitrate: 256000, sampleRate: 44100 },
    { id: 't04', title: 'Blue Hour Tool', artist: 'Pellucid',    genre: 'Minimal / Deep Tech', ms: 422000, bitrate: 320000, sampleRate: 48000 },
    { id: 't05', title: 'Sinter',         artist: 'Dust Rotary', genre: 'Afro House',          ms: 228000, bitrate: 320000, sampleRate: 44100 },
    { id: 't06', title: 'Paper Bassline', artist: 'Kiva Mode',   genre: 'Tech House',          ms: 375000, bitrate: 256000, sampleRate: 44100 },
    { id: 't07', title: 'Half Light',     artist: 'Trellis Noon', genre: 'Melodic House',      ms: 242000, bitrate: 320000, sampleRate: 44100 },
    { id: 't08', title: 'Transit Lounge', artist: 'Mono Garden', genre: 'Breaks',              ms: 351000, bitrate: 320000, sampleRate: 44100 },
    { id: 't09', title: 'Hall Pressure',  artist: 'Bitter Lake', genre: 'Tech House',          ms: 206000, bitrate: 256000, sampleRate: 44100 }
  ];

  /* Candidate replacement files, invented. `spans` are the regions of the
   * candidate that the fingerprint explains as reused library audio, as
   * fractions of the candidate's length; `primary` is the one the library
   * file aligns to. Everything left over is novel material. */
  var CANDS = {
    t01: [
      { id: 'a', name: 'Low Ceiling (Extended Mix).m4a', ms: 408000, bitrate: 320000, sampleRate: 44100, rolloffHz: 20400,
        align: 0.91, disjoint: 1, novelMs: 188000, spans: [[0.10, 0.62]], primary: 0 },
      { id: 'b', name: 'Low Ceiling (Extended) [v2].m4a', ms: 428000, bitrate: 320000, sampleRate: 44100, rolloffHz: 20100,
        align: 0.97, disjoint: 2, novelMs: 9000, spans: [[0.00, 0.50], [0.50, 1.00]], primary: 0 },
      { id: 'c', name: 'Low Ceiling (Club Tool).m4a', ms: 352000, bitrate: 320000, sampleRate: 44100, rolloffHz: 20600,
        align: 0.58, disjoint: 1, novelMs: 126000, spans: [[0.18, 0.79]], primary: 0 },
      { id: 'd', name: 'Low Ceiling (Long Edit).m4a', ms: 320000, bitrate: 320000, sampleRate: 44100, rolloffHz: 20300,
        align: 0.88, disjoint: 1, novelMs: 31000, spans: [[0.00, 0.67], [0.70, 0.97]], primary: 0 }
    ],
    t03: [
      { id: 'a', name: 'Carpark Dub (Extended Mix).m4a', ms: 366000, bitrate: 320000, sampleRate: 44100, rolloffHz: 20800,
        align: 0.84, disjoint: 1, novelMs: 164000, spans: [[0.14, 0.66]], primary: 0 },
      { id: 'b', name: 'Carpark Dub (Intro Edit).m4a', ms: 230000, bitrate: 320000, sampleRate: 44100, rolloffHz: 20700,
        align: 0.93, disjoint: 1, novelMs: 34000, spans: [[0.16, 1.00]], primary: 0 }
    ],
    t05: [
      { id: 'a', name: 'Sinter (Extended Mix).m4a', ms: 402000, bitrate: 256000, sampleRate: 44100, rolloffHz: 19900,
        align: 0.76, disjoint: 1, novelMs: 158000, spans: [[0.08, 0.65]], primary: 0 },
      { id: 'b', name: 'Sinter (Rework).m4a', ms: 372000, bitrate: 320000, sampleRate: 44100, rolloffHz: 20500,
        align: 0.38, disjoint: 0, novelMs: 301000, spans: [[0.21, 0.82]], primary: 0 }
    ]
  };

  var SWAP = { date: '2026-11-20', stamp: '143512-9f2ab1c7' }; // sample swap id
  var PLAYLIST = 'warehouse-mondays';
  var MOODS = ['dark', 'euphoric', 'rolling', 'peak-time', 'chill', 'uplifting', 'minimal', 'funky'];
  var SLOTS = ['warm-up', 'builder', 'peak', 'closer'];

  /* ── helpers ────────────────────────────────────────────────────────── */
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var esc = function (s) {
    return String(s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  };
  var mmss = function (ms) {
    var t = Math.floor(ms / 1000);
    return Math.floor(t / 60) + ':' + ('0' + (t % 60)).slice(-2);
  };
  var kbps = function (b) { return Math.round(b / 1000) + ' kbps'; };
  var f2 = function (n) { return n.toFixed(2); };
  var track = function (id) { for (var i = 0; i < LIB.length; i++) if (LIB[i].id === id) return LIB[i]; };

  /* Mirror of classify_structural's branch order in audio_identity.py. */
  function classify(cand, lib) {
    var extra = cand.ms - lib.ms;
    var floor = Math.max(ID.EXTRA_MIN_MS, Math.round(ID.EXTRA_MIN_FRAC * lib.ms));
    var upper = Math.round(ID.EXTRA_MAX_RATIO * lib.ms);
    if (cand.align < ID.ALIGN_REJECT)
      return { r: 'rejected', why: 'different recording (align ' + f2(cand.align) + ' < ' + ID.ALIGN_REJECT + ')' };
    if (cand.ms > upper)
      return { r: 'rejected', why: 'too long (' + cand.ms + ' ms > ' + ID.EXTRA_MAX_RATIO + 'x the library file)' };
    if (extra < floor)
      return { r: 'rejected', why: 'not substantially longer (+' + extra + ' ms < ' + floor + ')' };
    if (cand.disjoint >= 2)
      return { r: 'rejected', why: 'looped copy (' + cand.disjoint + ' disjoint alignments)' };
    if (cand.novelMs < ID.NOVELTY_MIN_MS)
      return { r: 'rejected', why: 'insufficient novel content (~' + cand.novelMs + ' ms < ' + ID.NOVELTY_MIN_MS + ')' };
    if (cand.align >= ID.ALIGN_CONFIRM)
      return { r: 'confirmed', why: 'library file aligns (' + f2(cand.align) + '), ~' + cand.novelMs + ' ms novel content' };
    return { r: 'uncertain', why: 'borderline alignment ' + f2(cand.align) };
  }

  /* Mirror of the quality gate's pure checks in audio_quality.py. */
  function quality(cand, lib) {
    if (cand.sampleRate < QU.MIN_SAMPLE_RATE)
      return { r: 'rejected', why: 'sample rate under ' + QU.MIN_SAMPLE_RATE + ' Hz' };
    if (cand.bitrate >= QU.MIN_BITRATE && cand.rolloffHz < QU.SPECTRAL_MIN_HZ)
      return { r: 'rejected', why: 'spectral rolloff ' + cand.rolloffHz + ' Hz under ' + QU.SPECTRAL_MIN_HZ + ' Hz — claims a bitrate it does not have' };
    if (cand.bitrate < QU.DOWNGRADE_TOL * lib.bitrate)
      return { r: 'uncertain', why: 'a downgrade on the library file (' + kbps(cand.bitrate) + ' against ' + kbps(lib.bitrate) + ', tolerance ' + QU.DOWNGRADE_TOL + ') — review, never automatic' };
    return { r: 'confirmed', why: 'meets the sample rate and spectrum checks with no bitrate downgrade' };
  }

  /* ── waveform-ish strip drawing ─────────────────────────────────────── */
  function lcg(seed) {
    var s = seed >>> 0 || 7;
    return function () { s = (s * 1664525 + 1013904223) >>> 0; return s / 4294967296; };
  }

  function ticks(x, w, y, h, seed, opacity) {
    var r = lcg(seed), out = '', step = 3.6;
    for (var t = x + 1.4; t < x + w - 1; t += step) {
      var hh = h * (0.18 + r() * 0.78);
      out += '<rect x="' + t.toFixed(2) + '" y="' + (y + (h - hh) / 2).toFixed(2) +
             '" width="1.5" height="' + hh.toFixed(2) + '" fill="currentColor" opacity="' + opacity + '"/>';
    }
    return out;
  }

  /* Two timelines: the shorter library file sitting over the contiguous
   * region of the longer candidate it aligns to. */
  function stripSVG(libMs, candMs, spans, primary, labelTop, labelBottom) {
    var X = 8, W = 304, TY = 20, BY = 76, H = 24, out = '';
    var p = spans[primary];
    var seed = Math.round(candMs + libMs);

    // library file, drawn over the region it matches
    var lx = X + p[0] * W, lw = (p[1] - p[0]) * W;
    out += '<rect x="' + lx.toFixed(2) + '" y="' + TY + '" width="' + lw.toFixed(2) + '" height="' + H +
           '" fill="none" stroke="currentColor" stroke-width="1"/>';
    out += ticks(lx, lw, TY, H, seed, '0.85');

    // candidate: outline, then reused regions filled, novel regions faint
    out += '<rect x="' + X + '" y="' + BY + '" width="' + W + '" height="' + H +
           '" fill="none" stroke="currentColor" stroke-width="1"/>';
    out += ticks(X, W, BY, H, seed + 11, '0.3');
    for (var i = 0; i < spans.length; i++) {
      var sx = X + spans[i][0] * W, sw = (spans[i][1] - spans[i][0]) * W;
      out += '<g class="grow" style="animation-delay:' + (i * 90) + 'ms">' +
             '<rect x="' + sx.toFixed(2) + '" y="' + BY + '" width="' + sw.toFixed(2) + '" height="' + H +
             '" fill="currentColor" opacity="0.1"/>' +
             ticks(sx, sw, BY, H, seed + 11 + Math.round(spans[i][0] * 997), '0.9') + '</g>';
    }

    // connectors from the library file down to its matched region
    out += '<g stroke="currentColor" stroke-width="1" stroke-dasharray="3 3" opacity="0.55">' +
           '<path d="M' + lx.toFixed(2) + ' ' + (TY + H) + ' V' + BY + '"/>' +
           '<path d="M' + (lx + lw).toFixed(2) + ' ' + (TY + H) + ' V' + BY + '"/></g>';

    // labels last, on a backdrop, so the connectors never run through them
    var label = function (txt, y) {
      return '<rect x="' + (X - 2) + '" y="' + (y - 9) + '" width="' + (txt.length * 5.75 + 4).toFixed(1) +
             '" height="12" class="lblbg"/>' +
             '<text x="' + X + '" y="' + y + '" font-size="9.5" fill="currentColor" opacity="0.72" ' +
             'font-family="ui-monospace, Menlo, monospace">' + esc(txt) + '</text>';
    };
    out += label(labelTop, 13) + label(labelBottom, 69);

    // caption under the candidate
    var caption = function (txt, mid) {
      return '<text x="' + (X + mid * W).toFixed(2) + '" y="' + (BY + H + 12) +
             '" font-size="9" text-anchor="middle" fill="currentColor" opacity="0.7" ' +
             'font-family="ui-monospace, Menlo, monospace">' + txt + '</text>';
    };
    out += caption('aligned', (p[0] + p[1]) / 2);

    // label the widest genuinely uncovered stretch, if there is one worth naming
    var sorted = spans.slice().sort(function (a, b) { return a[0] - b[0]; });
    var cursor = 0, best = null;
    for (var g = 0; g <= sorted.length; g++) {
      var end = g < sorted.length ? sorted[g][0] : 1;
      if (end - cursor > 0.17 && (!best || end - cursor > best[1] - best[0])) best = [cursor, end];
      if (g < sorted.length) cursor = Math.max(cursor, sorted[g][1]);
    }
    if (best) out += caption('new', (best[0] + best[1]) / 2);
    return out;
  }

  /* ── sound ──────────────────────────────────────────────────────────── */
  function soundBar(buttons) {
    var h = '<div class="sound">';
    h += '<button class="btn" type="button" data-sound-toggle>Sound on</button>';
    for (var i = 0; i < buttons.length; i++) {
      h += '<button class="btn" type="button" data-sid="' + esc(buttons[i].id) + '" data-label="' +
           esc(buttons[i].label) + '" aria-pressed="false" aria-disabled="true">' +
           '<span class="sl">' + esc(buttons[i].label) + '</span></button>';
    }
    h += '<p class="credit"></p></div>';
    return h;
  }

  function paintSound() {
    var on = window.RBAudio.isOn(), cur = on ? window.RBAudio.playing() : null;
    var toggles = document.querySelectorAll('[data-sound-toggle]');
    for (var i = 0; i < toggles.length; i++) toggles[i].textContent = on ? 'Sound off' : 'Sound on';
    var btns = document.querySelectorAll('[data-sid]');
    for (var j = 0; j < btns.length; j++) {
      var b = btns[j], active = on && b.dataset.sid === cur;
      b.setAttribute('aria-pressed', active ? 'true' : 'false');
      b.setAttribute('aria-disabled', on ? 'false' : 'true');
      $('.sl', b).textContent = active ? 'Stop' : b.dataset.label;
    }
    var txt = on ? 'These fictional files use generated loops. Hear the full songs in the player.'
      : 'Turn on sound to compare the simulated files.';
    var creds = document.querySelectorAll('.credit');
    for (var k = 0; k < creds.length; k++) creds[k].textContent = txt;
  }
  window.RBAudio.onchange(paintSound);

  document.addEventListener('click', function (e) {
    var t = e.target.closest ? e.target.closest('[data-sound-toggle],[data-sid]') : null;
    if (!t) return;
    if (t.hasAttribute('data-sound-toggle')) {
      if (window.RBAudio.isOn()) { window.RBAudio.mute(); paintSound(); }
      else window.RBAudio.enable().then(paintSound, paintSound);
      return;
    }
    if (!window.RBAudio.isOn()) return;
    if (window.RBAudio.playing() === t.dataset.sid) window.RBAudio.stop();
    else { pauseSong(); window.RBAudio.play(t.dataset.sid); }
    paintSound();
  });

  /* ── walkthrough ────────────────────────────────────────────────────── */
  var S = { step: 0, trackId: 't01', candId: 'a', dryRun: false, swap: 'none' };
  var STEPS = [
    { key: 'pick',    label: 'Pick',    render: stepPick },
    { key: 'verify',  label: 'Verify',  render: stepVerify },
    { key: 'swap',    label: 'Swap',    render: stepSwap },
    { key: 'restore', label: 'Restore', render: stepRestore },
    { key: 'xml',     label: 'Export',  render: stepXml }
  ];

  function cmd(c) { return '<div class="cmd">' + esc(c) + '</div>'; }
  function cur() { return track(S.trackId); }
  function curCand() {
    var list = CANDS[S.trackId];
    for (var i = 0; i < list.length; i++) if (list[i].id === S.candId) return list[i];
    return list[0];
  }
  function filename() { return cur().artist + ' - ' + cur().title + '.m4a'; }

  function decision(t, c) {
    var fingerprint = classify(c, t), audio = quality(c, t);
    if (fingerprint.r === 'rejected' || audio.r === 'confirmed') return fingerprint;
    return audio;
  }

  function stepPick() {
    var h = '<h3 class="steptitle">Choose a track</h3>';
    h += '<p>Pick a song with another version available. Next, check whether that version adds any new music.</p>';
    h += cmd(CLI.audit);
    h += '<ul class="tracks">';
    for (var i = 0; i < LIB.length; i++) {
      var t = LIB[i], n = CANDS[t.id] ? CANDS[t.id].length : 0;
      var inner = '<span class="t">' + esc(t.title) + '</span>' +
        '<span class="a">' + esc(t.artist) + ' &middot; ' + esc(t.genre) + ' &middot; ' + mmss(t.ms) + '</span>' +
        '<span class="f' + (n ? ' has' : '') + '">' + (n ? n + ' other version' + (n > 1 ? 's' : '') : 'only version') + '</span>';
      h += '<li>' + (n
        ? '<button type="button" data-pick="' + t.id + '" aria-pressed="' + (t.id === S.trackId) + '">' + inner + '</button>'
        : '<div class="tracks-row">' + inner + '</div>'
      ) + '</li>';
    }
    h += '</ul><p class="note">Selected: <strong>' + esc(cur().title) + '</strong> by ' + esc(cur().artist) +
         ' &mdash; ' + mmss(cur().ms) + ', ' + kbps(cur().bitrate) + '. Tap another flagged track to follow that one instead.</p>';
    return h;
  }

  function stepVerify() {
    var t = cur(), list = CANDS[t.id], c = curCand();
    var q = quality(c, t), v = classify(c, t), result = decision(t, c);
    var extra = c.ms - t.ms;
    var floor = Math.max(ID.EXTRA_MIN_MS, Math.round(ID.EXTRA_MIN_FRAC * t.ms));

    var h = '<h3 class="steptitle">Does the longer version add any music?</h3>';
    h += '<p>A longer song can be the short version played twice. Choose a file to check whether it contains the original song, adds new music and keeps the sound quality.</p>';

    h += '<div class="candrow" role="group" aria-label="Candidate files">';
    for (var i = 0; i < list.length; i++) {
      h += '<button type="button" data-cand="' + list[i].id + '" aria-pressed="' + (list[i].id === c.id) + '">' +
           esc(list[i].name) + '</button>';
    }
    h += '</div>';

    h += '<svg class="strip" viewBox="0 0 320 112" role="img" aria-label="' +
         esc(t.title + ' at ' + mmss(t.ms) + ' aligns to a region of ' + c.name + ' at ' + mmss(c.ms) + '. Verdict: ' + v.r + ', ' + v.why) + '">' +
         stripSVG(t.ms, c.ms, c.spans, c.primary,
           'library file  ' + mmss(t.ms), 'candidate  ' + mmss(c.ms)) + '</svg>';

    h += '<p style="margin:.9rem 0 0"><span class="verdict ' + result.r + '">' + (result.r === 'uncertain' ? 'review' : result.r) + '</span></p>';
    h += '<p>' + (result.r === 'confirmed' ? 'This version contains the song and adds new music.' :
      c.disjoint > 1 ? 'This file plays the same song twice.' :
      result.r === 'uncertain' ? 'Listen before deciding. The tool could not confirm a match.' :
      'Keep the original. This version failed a check.') + '</p>';
    h += '<details><summary>See the technical checks</summary>';
    h += '<p class="rule-line">' + esc(v.why) + '<br><em>quality: ' + esc(q.why) + '</em></p>';

    h += '<div class="facts">' +
      row('alignment', f2(c.align) + ' (confirm &ge; ' + ID.ALIGN_CONFIRM.toFixed(2) + ')') +
      row('disjoint alignments', c.disjoint + ' (reject at 2)') +
      row('extra length', '+' + extra + ' ms (min ' + floor + ')') +
      row('length ratio', (c.ms / t.ms).toFixed(2) + 'x (max ' + ID.EXTRA_MAX_RATIO + 'x)') +
      row('novel content', '~' + c.novelMs + ' ms (min ' + ID.NOVELTY_MIN_MS + ')') +
      row('bitrate', kbps(c.bitrate) + ' (original ' + kbps(t.bitrate) + ')') +
      row('sample rate', c.sampleRate + ' Hz (floor ' + QU.MIN_SAMPLE_RATE + ')') +
      row('spectral rolloff', c.rolloffHz + ' Hz (min ' + QU.SPECTRAL_MIN_HZ + ')') +
      '</div>';

    h += '<p class="note">An alignment under ' + ID.ALIGN_REJECT + ' is a different recording outright. ' +
         'A frame pair counts as matching within a Hamming distance of ' + ID.BIT_THRESH +
         ' bits out of 32, and candidate audio counts as reused only inside a contiguous run of at least ' +
         ID.MIN_REUSE_RUN + ' frames, about 2.5 seconds. Only <code>confirmed</code> is eligible for an automatic swap; <code>uncertain</code> goes to a review queue.</p></details>';

    h += soundBar([
      { id: t.id, label: 'Play library file' },
      { id: t.id + ':' + c.id, label: 'Play candidate' }
    ]);
    return h;
  }

  function row(k, v) { return '<div><span>' + k + '</span><span>' + v + '</span></div>'; }

  function treeBefore() {
    var t = cur();
    return '<div><h4>before</h4><div class="tree">crate/\n' +
      '  organized/' + esc(t.genre) + '/' + esc(t.artist) + '/\n' +
      '    ' + esc(filename()) + '\n' +
      '<i>      ' + mmss(t.ms) + ' &middot; ' + kbps(t.bitrate) + '</i>\n' +
      '  playlist.json\n  master.xml</div></div>';
  }

  function treeAfter(planned) {
    var t = cur(), c = curCand();
    var mark = function (s) { return planned ? '<i>' + s + '</i>' : '<b>' + s + '</b>'; };
    return '<div><h4>after' + (planned ? ' (planned)' : '') + '</h4><div class="tree">crate/\n' +
      '  organized/' + esc(t.genre) + '/' + esc(t.artist) + '/\n' +
      '    ' + mark(esc(filename())) + '\n' +
      '<i>      ' + mmss(c.ms) + ' &middot; ' + kbps(c.bitrate) + ' &middot; the candidate, copied in</i>\n' +
      '  _replaced/' + SWAP.date + '/' + SWAP.stamp + '/\n' +
      '    ' + mark(esc(filename())) + '\n' +
      '<i>      the original, byte for byte, outside organized/</i>\n' +
      '    ' + mark('restore.json') + '\n' +
      '  playlist.json\n' +
      '<i>      same file path and playlist order</i>\n' +
      '  master.xml\n' +
      '<i>      rebuilt to a temp file, checked, then moved into place</i></div></div>';
  }

  function stepSwap() {
    var t = cur(), c = curCand(), v = decision(t, c);
    var h = '<h3 class="steptitle">Swap it in, keep the original</h3>';
    if (v.r !== 'confirmed') {
      var reason = v.r === 'rejected' ? 'This candidate was rejected.' : 'This candidate needs human review.';
      return h + '<p class="rule-line"><strong>' + reason + '</strong> ' + esc(v.why) +
        '</p><p>Go back to Verify and choose the first version of Low Ceiling to try a swap.</p>';
    }
    h += '<p>For this example, assume you approved the match. The tool records the plan, moves the original to <code>_replaced/</code>, then copies the longer version to the same path. Rekordbox keeps the file location. Re-analyze the track after a swap.</p>';

    h += '<label class="toggle"><input type="checkbox" id="dryrun"' + (S.dryRun ? ' checked' : '') + '> Dry run &mdash; print the plan, change nothing</label>';
    h += cmd(S.dryRun ? CLI.dryRun : CLI.apply);

    var applied = S.swap === 'applied';
    if (S.dryRun) {
      h += '<p class="rule-line">Dry run. The original stays in place.</p>';
    } else if (!applied) {
      h += '<p><button class="btn btn-solid" type="button" id="doSwap">Simulate swap</button></p>';
    }
    h += '<div class="trees">' + treeBefore() + treeAfter(!applied) + '</div>';
    if (applied) {
      var path = 'crate/organized/' + t.genre + '/' + t.artist + '/' + filename();
      var record = {
        swap_id: SWAP.date + '-' + SWAP.stamp, status: 'complete',
        old_path: path, new_path: path,
        quarantined_file: 'crate/_replaced/' + SWAP.date + '/' + SWAP.stamp + '/' + filename(),
        manifest_updated: false
      };
      h += '<p class="lbl">restore.json (abridged)</p><div class="xml">' + esc(JSON.stringify(record, null, 2)) + '</div>';
    }
    return h;
  }

  function stepRestore() {
    var h = '<h3 class="steptitle">Put it back</h3>';
    if (S.swap === 'none') {
      return h + '<p class="rule-line">No swap to undo. ' + (S.dryRun ? 'Dry run left the library unchanged.' :
        'Simulate a swap with a confirmed candidate first.') + '</p>';
    }
    h += '<p>Restore checks the file hashes in <code>restore.json</code> before moving the original back. The journal stays in the library as a record of the swap.</p>';
    h += cmd(CLI.restore.replace('<swap-id>', SWAP.date + '-' + SWAP.stamp));
    if (S.swap === 'restored') {
      return h + '<p class="rule-line">Restored ' + esc(filename()) + ' to its original length of ' +
        mmss(cur().ms) + '.</p><div class="trees">' + treeBefore() + '</div>';
    }
    return h + '<p><button class="btn btn-solid" type="button" id="doRestore">Restore the original</button></p>' +
      '<div class="trees">' + treeAfter(false) + '</div>';
  }

  function stepXml() {
    var t = cur(), c = curCand();
    var swapped = S.swap === 'applied';
    var name = filename();
    var title = swapped ? c.name.replace(/\.m4a$/, '') : t.title;
    var loc = 'file://localhost/Users/dj/crate/organized/' + t.genre.replace(/ /g, '%20') + '/' +
              t.artist.replace(/ /g, '%20') + '/' + name.replace(/ /g, '%20');

    var h = '<h3 class="steptitle">One XML for Rekordbox to import</h3>';
    h += '<p>The export collects every playlist manifest into a single collection, deduplicated by absolute path, with one playlist node each. It writes location, name, artist, album and genre; a track you tagged in triage also carries a colour and a comment. Rekordbox does its own beatgrid and key analysis on import.</p>';
    h += cmd(CLI.xml);
    h += '<div class="xml">' + esc('<?xml version="1.0" encoding="UTF-8"?>') + '\n' +
      esc('<DJ_PLAYLISTS Version="1.0.0">') + '\n' +
      '  ' + esc('<PRODUCT Name="rekordboxaz" Version="6.0.0" Company="rekordboxaz"/>') + '\n' +
      '  ' + esc('<COLLECTION Entries="3">') + '\n' +
      '    ' + esc('<TRACK TrackID="1" Name="' + title + '" Artist="' + t.artist + '"') + '\n' +
      '           ' + esc('Album="" Genre="' + t.genre + '"') + '\n' +
      '           ' + esc('Location="' + loc + '"/>') + '\n' +
      '    ' + esc('<TRACK TrackID="2" Name="Half Light" Artist="Trellis Noon" Album=""') + '\n' +
      '           ' + esc('Genre="Melodic House" Location="file://localhost/..."/>') + '\n' +
      '    ' + esc('<TRACK TrackID="3" Name="Transit Lounge" Artist="Mono Garden" Album=""') + '\n' +
      '           ' + esc('Genre="Breaks" Location="file://localhost/..."/>') + '\n' +
      '  ' + esc('</COLLECTION>') + '\n' +
      '  ' + esc('<PLAYLISTS>') + '\n' +
      '    ' + esc('<NODE Type="0" Name="ROOT" Count="1">') + '\n' +
      '      ' + esc('<NODE Name="' + PLAYLIST + '" Type="1" KeyType="0" Entries="3">') + '\n' +
      '        ' + esc('<TRACK Key="1"/>') + '\n' +
      '        ' + esc('<TRACK Key="2"/>') + '\n' +
      '        ' + esc('<TRACK Key="3"/>') + '\n' +
      '      ' + esc('</NODE>') + '\n' +
      '    ' + esc('</NODE>') + '\n' +
      '  ' + esc('</PLAYLISTS>') + '\n' +
      esc('</DJ_PLAYLISTS>') + '</div>';
    h += '<p class="note">' + (swapped
      ? 'Track 1 is the swapped file, at its new length.'
      : 'Track 1 contains the original audio.') +
      ' A track culled in triage is simply left out of the export; its file stays on disk. Paths lose their leading slash so the <code>file://localhost/</code> prefix does not double up.</p>';
    return h;
  }

  function renderSteps() {
    window.RBAudio.stop();
    var ol = $('#stepList'), h = '';
    for (var i = 0; i < STEPS.length; i++) {
      h += '<li><button type="button" data-step="' + i + '" aria-current="' + (i === S.step) + '">' +
           STEPS[i].label + '</button></li>';
    }
    ol.innerHTML = h;
    $('#stepPanel').innerHTML = STEPS[S.step].render();
    $('#prevStep').disabled = S.step === 0;
    $('#nextStep').disabled = S.step === STEPS.length - 1;
    paintSound();
  }

  function goToStep(index) {
    S.step = index;
    renderSteps();
    $('[data-step][aria-current=true]').focus({ preventScroll: true });
    $('.steps').scrollIntoView({ block: 'nearest' });
  }
  $('#prevStep').addEventListener('click', function () { goToStep(S.step - 1); });
  $('#nextStep').addEventListener('click', function () { goToStep(S.step + 1); });

  $('#stepPanel').addEventListener('click', function (e) {
    var t = e.target.closest('[data-pick],[data-cand],#doSwap,#doRestore');
    if (!t) return;
    if (t.dataset.pick || t.dataset.cand) {
      if (t.dataset.pick) S.trackId = t.dataset.pick;
      S.candId = t.dataset.cand || CANDS[S.trackId][0].id;
      S.swap = 'none';
      S.dryRun = false;
    } else if (t.id === 'doSwap') {
      S.swap = 'applied';
    } else {
      S.swap = 'restored';
    }
    renderSteps();
  });
  $('#stepPanel').addEventListener('change', function (e) {
    if (e.target.id === 'dryrun') { S.dryRun = e.target.checked; S.swap = 'none'; renderSteps(); }
  });

  document.querySelector('.steps').addEventListener('click', function (e) {
    var b = e.target.closest('[data-step]');
    if (b) goToStep(+b.dataset.step);
  });

  renderSteps();

  var links = document.querySelectorAll('.head nav a');
  function markSection() {
    var current = links[0];
    links.forEach(function (link) {
      if (link.hash === '#triage' && !$('#copies').hidden) return;
      if ($(link.hash).getBoundingClientRect().top <= 130) current = link;
    });
    if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2) current = links[links.length - 1];
    links.forEach(function (link) {
      if (link === current) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    });
  }
  window.addEventListener('scroll', markSection, { passive: true });
  window.addEventListener('resize', markSection);

  /* ── full-track player ─────────────────────────────────────────────── */
  var REFERENCE_SECONDS = 92;
  var recordings = window.RBTracks;
  var player = $('#player'), songList = $('#songList'), playerError = $('#playerError');
  var selected = recordings[0];
  var matchPreview = null;
  var copies = $('#copies'), consolePanel = $('.console');
  var activeSample = null, reviewSong = null, playlist = [];
  var endTimer;

  var seek = $('#seek'), volume = $('#volume'), deck = $('#deck');
  var playMatch = $('#playMatch'), matchRegion = $('#matchRegion');
  var stops = document.querySelectorAll('#progress stop');

  function showTime(seconds) {
    var progress = Math.min(1, seconds / +seek.max);
    seek.value = seconds;
    seek.setAttribute('aria-valuetext', mmss(seconds * 1000) + ' of ' + mmss(selected.ms));
    $('#elapsed').textContent = mmss(seconds * 1000);
    stops[0].setAttribute('offset', progress);
    stops[1].setAttribute('offset', progress);
    if (activeSample) {
      var source = sources[activeSample.entry.source];
      var elapsed = source.track ? seconds :
        seconds - song.offset + Math.max(0, source.matches - Math.max(1, activeSample.remaining)) * REFERENCE_SECONDS;
      var fraction = elapsed * 1000 / (source.track || source).ms;
      $('#files').style.setProperty('--played', Math.max(0, Math.min(100, fraction * 100)) + '%');
    }
  }

  function waveform(levels) {
    return levels.map(function (level, i) {
      var h = Math.max(2, Math.round(62 * level / 100));
      return '<rect x="' + (i * 3) + '" y="' + (32 - h / 2) + '" width="2" height="' + h + '"/>';
    }).join('');
  }

  function matchRegionFor(t) {
    var duration = t.ms / 1000;
    return { start: t.offset / duration, width: REFERENCE_SECONDS / duration };
  }

  function showPressing(t) {
    $('.pressing').setAttribute('aria-label', 'Play ' + t.title);
    $('#sleeve').innerHTML = window.RBSleeves[recordings.indexOf(t)];
    deck.className = t.id;
    deck.classList.toggle('playing', !player.paused);
  }

  function selectSong(t) {
    selected = t;
    pauseSong();
    playerError.hidden = true;
    if (player.hasAttribute('src')) {
      player.removeAttribute('src');
      player.load();
    }
    player.setAttribute('aria-label', t.title + ' by ' + t.artist);
    var index = recordings.indexOf(t);
    showPressing(t);
    $('#position').textContent = '0' + (index + 1) + ' / 0' + recordings.length;
    $('#recording').innerHTML = '<h1>' + esc(t.title) + '</h1><p>' + esc(t.artist) +
      '<span title="Estimated tempo">~' + t.bpm + ' BPM</span></p>';
    $('#duration').textContent = mmss(t.ms);
    $('.wave g').innerHTML = waveform(t.levels);
    seek.max = t.ms / 1000;
    showTime(0);
    var range = mmss(t.offset * 1000) + ' to ' + mmss((t.offset + REFERENCE_SECONDS) * 1000);
    $('#matchScore').textContent = t.alignment + '% match';
    $('#matchRange').textContent = range;
    var region = matchRegionFor(t);
    matchRegion.style.left = (100 * region.start) + '%';
    matchRegion.style.width = (100 * region.width) + '%';
    $('#matchInfo').textContent = 'For “' + t.title + '”, Chromaprint matched ' + t.alignment +
      '% of frames in a ' + REFERENCE_SECONDS + '-second reference (' + range +
      ') against the full recording. Each comparison ran offline.';
  }

  function setMatchPreview(preview) {
    clearTimeout(endTimer);
    matchPreview = preview;
    playMatch.setAttribute('aria-pressed', String(Boolean(preview)));
    $('#matchAction').textContent = preview ? 'Stop match' : 'Play match';
  }

  function pauseSong() {
    setMatchPreview(null);
    player.pause();
  }

  function loadSong() {
    if (player.error || !player.hasAttribute('src')) player.src = 'audio/' + selected.id + '.mp3';
  }

  function playSong() {
    loadSong();
    var source = player.src;
    var preview = matchPreview;
    playerError.hidden = true;
    player.play().catch(function (err) {
      if (player.src !== source || err.name === 'AbortError') return;
      if (matchPreview === preview) setMatchPreview(null);
      playerError.hidden = false;
    });
  }

  function togglePlayback() {
    if (player.paused) playSong();
    else pauseSong();
  }

  function checkMatchEnd() {
    var clip = activeSample && activeSample.remaining;
    if (!matchPreview && !clip) return;
    clearTimeout(endTimer);
    var end = clip ? selected.offset + REFERENCE_SECONDS : matchPreview.end;
    var remaining = end - player.currentTime;
    if (remaining <= 0) {
      if (clip && --activeSample.remaining > 0) {
        player.currentTime = selected.offset;
        return;
      }
      pauseSong();
      player.currentTime = end;
      showTime(end);
    } else if (!player.paused && !player.seeking && player.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA &&
               player.playbackRate > 0) {
      endTimer = setTimeout(checkMatchEnd, Math.ceil(remaining * 1000 / player.playbackRate));
    }
  }

  function paintPlayback() {
    var playing = !player.paused;
    deck.classList.toggle('playing', playing);
    $('#play').setAttribute('aria-label', playing ? 'Pause' : 'Play');
    var coverTitle = selected.title;
    if (!copies.hidden) {
      coverTitle = activeSample ? activeSample.entry.name : recordings[0].title;
      $('#files').querySelectorAll('button').forEach(function (button, i) {
        var entry = playlist[i];
        var current = activeSample && activeSample.entry === entry;
        button.classList.toggle('listening', !!current && playing);
        $('.verb', button).textContent = current && playing ? 'Pause ' : 'Play ';
      });
    }
    $('.pressing').setAttribute('aria-label', (playing ? 'Pause ' : 'Play ') + coverTitle);
    $('#state').textContent = playing ? 'Now playing' : player.currentTime && !player.ended ? 'Paused' : 'On deck';
    songList.querySelectorAll('button').forEach(function (button, i) {
      var active = recordings[i] === selected;
      button.setAttribute('aria-pressed', String(active));
      var t = recordings[i];
      button.title = (active && playing ? 'Pause ' : 'Play ') + t.title;
      button.setAttribute('aria-label', button.title + ' by ' + t.artist + ', about ' + t.bpm +
        ' BPM, ' + mmss(t.ms) + ', fingerprint match ' + t.alignment + '%, ' + (T.verdicts[t.id] || 'unreviewed'));
    });
  }

  player.addEventListener('play', function () {
    if (copies.hidden) T.live = true;
    playerError.hidden = true;
    window.RBAudio.stop();
    paintPlayback();
  });
  player.addEventListener('playing', checkMatchEnd);
  player.addEventListener('pause', function () {
    if (player.paused) setMatchPreview(null);
    paintPlayback();
  });
  player.addEventListener('ended', paintPlayback);
  player.addEventListener('error', function () {
    setMatchPreview(null);
    playerError.hidden = false;
  });
  player.addEventListener('timeupdate', function () {
    checkMatchEnd();
    showTime(player.currentTime);
  });
  seek.addEventListener('input', function () {
    setMatchPreview(null);
    loadSong();
    var seconds = +seek.value;
    // With preload=none the first seek can precede the metadata.
    if (player.networkState === HTMLMediaElement.NETWORK_IDLE && !player.readyState) player.load();
    player.currentTime = seconds;
    showTime(seconds);
  });
  $('#play').addEventListener('click', togglePlayback);
  $('.pressing').addEventListener('click', function () {
    if (copies.hidden) togglePlayback();
    else toggleSample(activeSample ? activeSample.entry : playlist.find(function (entry) {
      return entry.source === 'full';
    }));
  });
  playMatch.addEventListener('click', function () {
    if (matchPreview) {
      pauseSong();
      return;
    }
    loadSong();
    setMatchPreview({ end: selected.offset + REFERENCE_SECONDS });
    // Before metadata, currentTime sets the position that playback starts from.
    player.currentTime = selected.offset;
    showTime(selected.offset);
    playSong();
  });
  function stepSong(delta) {
    var index = (recordings.indexOf(selected) + delta + recordings.length) % recordings.length;
    var playing = !player.paused;
    selectSong(recordings[index]);
    T.live = true;
    renderTriage();
    if (playing) playSong();
  }
  $('#previous').addEventListener('click', function () { stepSong(-1); });
  $('#next').addEventListener('click', function () { stepSong(1); });

  function paintVolume() {
    var silent = player.muted || !player.volume;
    volume.value = player.muted ? 0 : player.volume * 100;
    volume.style.setProperty('--volume', volume.value + '%');
    $('#mute').setAttribute('aria-label', silent ? 'Unmute' : 'Mute');
  }
  player.addEventListener('volumechange', paintVolume);
  volume.addEventListener('input', function () {
    player.volume = +volume.value / 100;
    player.muted = false;
    paintVolume();
  });
  $('#mute').addEventListener('click', function () {
    if (!player.volume) player.volume = 1;
    else player.muted = !player.muted;
  });

  function overview(t) {
    var region = matchRegionFor(t);
    var clip = 'clip-' + t.id;
    return '<svg class="overview ' + t.id + '" viewBox="0 0 480 64" preserveAspectRatio="none" aria-hidden="true">' +
      '<clipPath id="' + clip + '"><rect x="' + (480 * region.start) + '" width="' + (480 * region.width) +
      '" height="64"/></clipPath><g id="bars-' + t.id + '">' + waveform(t.levels) + '</g>' +
      '<use href="#bars-' + t.id + '" clip-path="url(#' + clip + ')" fill="var(--stock)"/></svg>';
  }

  songList.innerHTML = recordings.map(function (t, i) {
    return '<button class="row" type="button" data-song="' + i + '">' +
      '<span class="index">0' + (i + 1) + '</span>' +
      '<span class="track">' + window.RBSleeves[i] + esc(t.title) + '</span>' +
      overview(t) + '<span class="tempo">' + t.bpm +
      '</span><span class="length">' + mmss(t.ms) + '</span><span class="result">' + t.alignment +
      '%</span><span class="choice"></span></button>';
  }).join('');
  songList.addEventListener('click', function (event) {
    var button = event.target.closest('[data-song]');
    if (!button) return;
    var t = recordings[+button.dataset.song];
    if (t === selected) togglePlayback();
    else {
      selectSong(t);
      renderTriage();
      playSong();
    }
    if ($('.transport').getBoundingClientRect().top < $('header').offsetHeight) {
      $('#play').focus({ preventScroll: true });
      $('.console').scrollIntoView({ block: 'start' });
    }
  });
  selectSong(selected);

  /* ── triage mock ────────────────────────────────────────────────────── */
  function freshT() {
    return { mode: 'triage', verdicts: {}, tags: {}, passed: {}, live: false,
             sel: { energy: null, moods: [], slot: null } };
  }
  var T = freshT();
  var panel = $('#triagePanel');

  function queue() {
    return recordings.filter(function (t) {
      if (T.mode === 'triage') return !T.verdicts[t.id];
      return T.verdicts[t.id] === 'keep' && !T.tags[t.id] && !T.passed[t.id];
    });
  }

  function counts() {
    var c = { keep: 0, cull: 0, skip: 0, tagged: 0 };
    for (var k in T.verdicts) if (T.verdicts[k]) c[T.verdicts[k]]++;
    for (var j in T.tags) if (T.tags[j]) c.tagged++;
    return c;
  }

  function renderTriage() {
    var q = queue(), c = counts();
    // During tagging, only the currently active keeper has editable tags.
    var tagging = T.mode === 'vibe' && q.length > 0;
    $('#crate').hidden = tagging;
    $('#previous').disabled = $('#next').disabled = tagging;
    $('#reviewed').textContent = (c.keep + c.cull + c.skip) + ' of ' + recordings.length + ' reviewed';
    Array.prototype.forEach.call(songList.children, function (button, i) {
      var id = recordings[i].id;
      $('.choice', button).textContent = T.tags[id] ? 'Tagged' : T.verdicts[id] || '—';
    });
    paintPlayback();
    if (!q.length) return renderSummary();
    var h = tagging ? '<div class="prog">Tag the keepers · ' + c.tagged + ' of ' + c.keep + ' tagged</div>' : '';

    if (!tagging) {
      h += '<div class="actions">' +
        '<button class="btn" type="button" data-v="keep" title="Keep this track for tagging"><svg aria-hidden="true" viewBox="0 0 20 20"><path d="m3 10 4 4 10-10"/></svg>Keep <span class="key">P</span></button>' +
        '<button class="btn" type="button" data-v="cull" title="Leave out of the export and keep the file on disk"><svg aria-hidden="true" viewBox="0 0 20 20"><path d="M4 4l12 12M4 16 16 4"/></svg>Cull <span class="key">X</span></button>' +
        '<button class="btn" type="button" data-v="skip" title="Move on without keeping or culling"><svg aria-hidden="true" viewBox="0 0 20 20"><path d="M2 10h15m-6-6 6 6-6 6"/></svg>Skip <span class="key">U</span></button></div>';
    } else {
      h += '<p class="lbl">Energy</p><div class="energy" role="group" aria-label="Energy 1 to 10">';
      for (var e = 1; e <= 10; e++) {
        h += '<button type="button" data-e="' + e + '" aria-pressed="' + (T.sel.energy === e) + '">' + e + '</button>';
      }
      h += '</div>';
      h += '<p class="lbl">Mood &mdash; as many as fit</p><div class="chips">';
      for (var m = 0; m < MOODS.length; m++) {
        h += '<button type="button" data-m="' + MOODS[m] + '" aria-pressed="' +
             (T.sel.moods.indexOf(MOODS[m]) > -1) + '">' + MOODS[m] + '</button>';
      }
      h += '</div><p class="lbl">Set slot</p><div class="chips">';
      for (var s = 0; s < SLOTS.length; s++) {
        h += '<button type="button" data-s="' + SLOTS[s] + '" aria-pressed="' + (T.sel.slot === SLOTS[s]) + '">' + SLOTS[s] + '</button>';
      }
      h += '</div><div class="actions" style="margin-top:1rem">' +
        '<button class="btn btn-solid" type="button" data-v="save"' + (T.sel.energy ? '' : ' disabled') +
        '>Save <span class="key">Enter</span></button>' +
        '<button class="btn" type="button" data-v="vskip">Skip <span class="key">S</span></button></div>';
    }
    if (T.mode === 'triage' && T.verdicts[selected.id]) {
      h += '<p class="note">Current choice: ' + T.verdicts[selected.id] + '. Choose again to change it.</p>';
    }
    if (tagging) h += '<p class="note">1–9 and 0 set energy, Enter saves, S skips.</p>';
    panel.innerHTML = h;
  }

  function renderSummary() {
    var c = counts();
    var more = T.mode === 'triage' && c.keep > c.tagged;
    var h = '<div class="summary">' +
      '<div><span>' + c.keep + '</span><em>kept</em></div>' +
      '<div><span>' + c.cull + '</span><em>culled</em></div>' +
      '<div><span>' + c.skip + '</span><em>skipped</em></div>' +
      '<div><span>' + c.tagged + '</span><em>tagged</em></div></div>';
    h += '<p>' + (T.mode === 'triage'
      ? 'Review complete. Culled tracks stay on disk and drop out of the export.'
      : 'Tagging complete. Energy sets the Rekordbox track colour. Mood and set slot appear in the comment on export.') + '</p>';
    h += '<div class="actions">';
    if (more) h += '<button class="btn btn-solid" type="button" data-v="vibe">Tag the ' + c.keep + (c.keep === 1 ? ' keeper' : ' keepers') + '</button>';
    h += '<button class="btn" type="button" data-v="reset">Start over</button></div>';
    h += '<p class="note">' + esc(CLI.curate) + ' opens the real version of this on 127.0.0.1 and records each verdict in a local SQLite file. Nothing here is saved.</p>';
    panel.innerHTML = h;
  }

  function act(v) {
    var q = queue();
    if (v === 'reset') {
      T = freshT();
      T.live = true;
      selectSong(recordings[0]);
    } else if (v === 'vibe') {
      T.mode = 'vibe';
      selectSong(queue()[0]);
    } else {
      if (!q.length) return;
      if (T.mode === 'triage') {
        T.verdicts[selected.id] = v;
      } else {
        if (v === 'save') T.tags[selected.id] = T.sel;
        else T.passed[selected.id] = true;
        T.sel = { energy: null, moods: [], slot: null };
      }
      var next = queue()[0];
      if (next) selectSong(next);
      else pauseSong();
    }
    renderTriage();
  }

  panel.addEventListener('click', function (e) {
    var b = e.target.closest('[data-v],[data-e],[data-m],[data-s]');
    if (!b) return;
    T.live = true;
    if (b.dataset.v) {
      act(b.dataset.v === 'vskip' ? 'skip' : b.dataset.v);
      if (e.detail === 0) $('button', panel).focus();
      return;
    }
    if (b.dataset.e) T.sel.energy = +b.dataset.e;
    if (b.dataset.m) {
      var i = T.sel.moods.indexOf(b.dataset.m);
      if (i > -1) T.sel.moods.splice(i, 1); else T.sel.moods.push(b.dataset.m);
    }
    if (b.dataset.s) T.sel.slot = T.sel.slot === b.dataset.s ? null : b.dataset.s;
    renderTriage();
    if (e.detail === 0) {
      var key = Object.keys(b.dataset)[0];
      $('[data-' + key + '="' + b.dataset[key] + '"]', panel).focus();
    }
  });

  document.addEventListener('keydown', function (e) {
    if (e.repeat || e.metaKey || e.ctrlKey || e.altKey) return;
    if ('showPopover' in HTMLElement.prototype && $('[popover]:popover-open')) return;
    var tag = (e.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'audio' || e.target.isContentEditable) return;
    if (e.target !== document.body && !$('#triage').contains(e.target)) return;
    if ($('#triage').getBoundingClientRect().bottom <= $('header').offsetHeight) return;
    if ((tag === 'button' || tag === 'summary') && (e.key === ' ' || e.key === 'Enter')) return;
    if (!copies.hidden) {
      if (activeSample && e.key === ' ') {
        e.preventDefault();
        toggleSample(activeSample.entry);
      }
      return;
    }
    if (!T.live) return;
    var k = e.key.toLowerCase();
    if (e.key === ' ' || e.key === 'Spacebar') {          // play / pause, as in the real UI
      e.preventDefault();
      togglePlayback();
      return;
    }
    if (!queue().length) return;
    if (T.mode === 'triage') {
      if (k === 'p') { e.preventDefault(); act('keep'); }
      else if (k === 'x') { e.preventDefault(); act('cull'); }
      else if (k === 'u') { e.preventDefault(); act('skip'); }
    } else {
      if (/^[0-9]$/.test(k)) { e.preventDefault(); T.sel.energy = k === '0' ? 10 : +k; renderTriage(); }
      else if (e.key === 'Enter' && T.sel.energy) { e.preventDefault(); act('save'); }
      else if (k === 's') { e.preventDefault(); act('skip'); }
    }
  });

  renderTriage();

  /* Different names can point to the same piece of music. */
  var song = recordings[0];
  var region = matchRegionFor(song);
  var excerpt = song.levels.slice(Math.round(region.start * song.levels.length),
    Math.round((region.start + region.width) * song.levels.length));
  var shortMs = REFERENCE_SECONDS * 1000;
  var sources = {
    excerpt: { ms: shortMs, levels: excerpt, matches: 1, label: 'Just a part' },
    loop: { ms: shortMs * 2, levels: excerpt.concat(excerpt), matches: 2, label: 'Same part twice' },
    full: { track: song, matches: 1, label: 'Full song' },
    rhythm: { track: recordings[1], matches: 0 },
    motion: { track: recordings[2], matches: 0 }
  };
  var party = [
    { name: song.title, source: 'excerpt' },
    { name: recordings[1].title, source: 'rhythm' },
    { name: 'Recording 07', source: 'loop' },
    { name: song.title + ' (1)', source: 'excerpt' },
    { name: recordings[2].title, source: 'motion' },
    { name: 'Party favorite', source: 'full' }
  ];

  function toggleSample(entry) {
    var source = sources[entry.source];
    var plays = source.track ? 0 : source.matches;
    if (activeSample && activeSample.entry === entry && (!plays || activeSample.remaining)) {
      togglePlayback();
      return;
    }
    activeSample = { entry: entry, remaining: plays };
    selectSong(source.track || song);
    if (plays) {
      loadSong();
      player.currentTime = song.offset;
    }
    playSong();
  }

  $('#files').addEventListener('click', function (event) {
    var button = event.target.closest('button');
    if (button) toggleSample(playlist[+button.dataset.entry]);
  });

  function partyRow(entry, i) {
    var source = sources[entry.source];
    var audio = source.track || source;
    var kept = copies.dataset.stage === 'kept';
    var matched = !kept && comparison && comparison[entry.source].matches;
    var mark = kept ? window.RBSleeves[recordings.indexOf(audio)] :
      matched ? window.RBSleeves[0] : '<span class="sampleNumber">0' + (i + 1) + '</span>';
    var info = matched ? '<strong>' + source.label + '</strong>' :
      '<svg class="sampleWave" viewBox="0 0 480 64" preserveAspectRatio="none" aria-hidden="true">' +
      waveform(audio.levels) + '</svg>';
    return '<li><button type="button" data-entry="' + i + '" class="' + (matched ? 'sameSong' : '') + '">' +
      '<span class="sampleMark" aria-hidden="true">' + mark + '</span>' +
      '<span class="verb">Play </span><span class="sampleName">' + esc(entry.name) + '</span>' + info +
      '<span class="fileTime">' + mmss(audio.ms) + '</span></button></li>';
  }

  var comparison;
  function showCopies(stage) {
    var kept = stage === 'kept', compared = stage === 'compared';
    // Keep the full recording at the first occurrence of each song.
    var keys = kept ? new Set(party.map(function (entry) {
      return comparison[entry.source].matches ? 'full' : entry.source;
    })) : null;
    playlist = kept ? Array.from(keys, function (key) {
      return { name: sources[key].track.title, source: key };
    }) : party;
    if (activeSample && kept !== (copies.dataset.stage === 'kept')) {
      var key = activeSample.entry.source;
      var replacement = playlist.find(function (entry) { return entry.source === key; });
      if (replacement) activeSample.entry = replacement;
      else {
        pauseSong();
        activeSample = null;
      }
    }
    copies.dataset.stage = stage;
    $('#files').innerHTML = playlist.map(partyRow).join('');
    paintPlayback();
    $('#fileCount').textContent = kept ? '3 songs' : '6 entries';
    $('#compare').hidden = stage !== 'new';
    $('#keepFull').hidden = !compared;
    $('#openPlayer').hidden = $('#undo').hidden = !kept;
    $('#explain').hidden = kept;
    if (kept) {
      $('#copyTitle').textContent = 'No more repeats';
      $('#copyStory').textContent = 'Each song plays once. Tap a cover to listen. All the original files are still there.';
    } else if (compared) {
      $('#copyTitle').textContent = 'One song, four times';
      $('#copyStory').textContent = 'The four highlighted names all play "Move With Me". Only "Party favorite" plays the whole song.';
    }
  }

  $('#compare').addEventListener('click', function () {
    comparison = window.RBFingerprints && window.RBCompare && window.RBCompare(ID);
    if (!comparison || !Object.keys(sources).every(function (key) {
      return comparison[key] && comparison[key].matches === sources[key].matches;
    })) {
      $('#copyStory').textContent = 'We could not confirm which songs repeat. Your playlist is unchanged.';
      return;
    }
    $('#matchCounts').textContent = '"Recording 07" plays the same 92 seconds twice. "Party favorite" has the whole song. The other two songs are different.';
    $('#matchCounts').hidden = false;
    showCopies('compared');
    $('#keepFull').focus({ preventScroll: true });
  });
  $('#keepFull').addEventListener('click', function () {
    showCopies('kept');
    $('#files button').focus({ preventScroll: true });
  });
  $('#undo').addEventListener('click', function () {
    showCopies('compared');
    $('#keepFull').focus({ preventScroll: true });
  });
  showCopies('new');

  function showPlayer(open) {
    if (copies.hidden === open) return;
    copies.hidden = open;
    consolePanel.hidden = !open;
    if (open) {
      // A cleanup preview must never redirect an unfinished tag to another track.
      if (reviewSong) selectSong(reviewSong);
      else if (activeSample && !sources[activeSample.entry.source].track) pauseSong();
      activeSample = null;
      showPressing(selected);
      renderTriage();
    } else {
      pauseSong();
      reviewSong = $('#crate').hidden ? selected : null;
      $('#openPlayer').textContent = reviewSong ? 'Resume tagging' : 'Open player';
      showPressing(song);
      paintPlayback();
    }
    markSection();
  }

  function routeDeck() {
    if (location.hash === '#triage') showPlayer(true);
    else if (!location.hash || location.hash === '#cleanup') showPlayer(false);
  }
  window.addEventListener('hashchange', routeDeck);
  routeDeck();

  $('#openPlayer').addEventListener('click', function () {
    location.hash = 'triage';
  });

  /* ── self-check: the gate's branch order, against the sample data ──── */
  if (location.hash === '#selfcheck') {
    var want = { 't01:a': 'confirmed', 't01:b': 'rejected', 't01:c': 'uncertain', 't01:d': 'rejected',
                 't03:a': 'confirmed', 't03:b': 'rejected', 't05:a': 'confirmed', 't05:b': 'rejected' };
    var fails = [];
    for (var tid in CANDS) {
      for (var n = 0; n < CANDS[tid].length; n++) {
        var key = tid + ':' + CANDS[tid][n].id, got = classify(CANDS[tid][n], track(tid)).r;
        if (want[key] !== got) fails.push(key + ' expected ' + want[key] + ', got ' + got);
      }
    }
    if (stepRestore().includes('doRestore')) fails.push('cannot restore before applying a swap');
    if (decision(track('t05'), CANDS.t05[0]).r !== 'uncertain') fails.push('t05:a quality should route to review');
    window.RBAudio._render('t01').then(function (buf) {
      var d = buf.getChannelData(0), peak = 0;
      for (var i = 0; i < d.length; i++) if (Math.abs(d[i]) > peak) peak = Math.abs(d[i]);
      if (peak < 0.05) fails.push('synthesised loop is silent (peak ' + peak.toFixed(4) + ')');
      console.log(fails.length ? 'selfcheck FAILED: ' + fails.join('; ') : 'selfcheck ok (loop peak ' + peak.toFixed(2) + ')');
    });
  }
})();
