/* Three screen-print designs, shared by the deck and crate thumbnails. */
(function () {
  'use strict';

  function print(index) {
    var ink = '';
    for (var i = 0; i < 52; i++) {
      if (index === 0) {
        // Elliptical cross sections swept around a twisted ring.
        var a = i * Math.PI / 26;
        var x = 250 + 135 * Math.cos(a);
        var y = 250 + 109 * Math.sin(a);
        ink += '<ellipse rx="93" ry="43" transform="translate(' + x.toFixed(1) + ' ' +
          y.toFixed(1) + ') rotate(' + (i * 360 / 52 + 35 * Math.cos(2 * a)).toFixed(1) + ')"/>';
      } else if (index === 1) {
        ink += '<path d="M286 210 470 235 315 253 272 236Z" transform="rotate(' +
          (i * 360 / 52).toFixed(2) + ' 250 250)"/>';
      } else {
        ink += '<path d="M32 300Q142 -32 250 250T468 200" transform="translate(0 ' + (i * 4 - 102) + ')"/>';
      }
    }
    var scale = [0.87, 0.81, 0.92][index];
    return '<g transform="translate(250 266) scale(' + scale + ') rotate(-28) translate(-250 -250)" fill="' + (index === 1 ? 'currentColor' : 'none') +
      '" stroke="currentColor" stroke-width="' + [4, 1, 2.6][index] + '">' + ink + '</g>';
  }

  window.RBSleeves = window.RBTracks.map(function (track, i) {
    return '<svg viewBox="0 0 500 500" class="cover ' + track.id + '" aria-hidden="true">' +
      print(i) +
      '<g fill="currentColor" font-family="Helvetica Neue, Arial, sans-serif" font-weight="bold">' +
      '<text x="23" y="50" font-size="39" letter-spacing="-1.7">' + track.title + '</text>' +
      '<text x="25" y="74" font-size="19" letter-spacing="-.7">' + track.artist + '</text>' +
      '<text x="24" y="473" font-size="14" letter-spacing="1.4">RB–00' + (i + 1) + '</text></g>' +
      '<g transform="translate(444 46) skewX(-22)" stroke="currentColor" stroke-width="4" fill="none">' +
      '<ellipse rx="12" ry="21"/><ellipse cx="-9" rx="12" ry="21"/><ellipse cx="9" rx="12" ry="21"/></g>' +
      '<path stroke="currentColor" stroke-width="26" stroke-dasharray="2 2 5 3 1 2 1 3 3 4 1 2 4 2 1 1 1 3" d="M374 461h102"/>' +
      '</svg>';
  });
})();
