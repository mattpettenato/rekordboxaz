(function () {
  'use strict';

  function framesMatch(left, right, maxFrameDistance) {
    let distance = 0;
    for (let bits = left ^ right; bits !== 0; bits &= bits - 1) {
      distance++;
      if (distance > maxFrameDistance) return false;
    }
    return true;
  }

  function compare(excerpt, candidate, thresholds) {
    const frameCount = excerpt.length;
    let matches = 0;
    let score = 0;
    let nextDisjointOffset = 0;

    for (let offset = 0; frameCount > 0 && offset <= candidate.length - frameCount; offset++) {
      let matchingFrames = 0;
      for (let frame = 0; frame < frameCount; frame++) {
        if (framesMatch(excerpt[frame], candidate[offset + frame], thresholds.BIT_THRESH)) matchingFrames++;
      }
      const alignment = matchingFrames / frameCount;
      score = Math.max(score, alignment);

      // Count the earliest qualifying placement, then skip overlaps for counting.
      if (alignment >= thresholds.ALIGN_CONFIRM && offset >= nextDisjointOffset) {
        matches++;
        nextDisjointOffset = offset + frameCount;
      }
    }

    return { matches, score };
  }

  window.RBCompare = function (thresholds) {
    const fingerprints = window.RBFingerprints;
    return Object.fromEntries(
      Object.entries(fingerprints).map(([name, frames]) => [name, compare(fingerprints.excerpt, frames, thresholds)])
    );
  };
})();
