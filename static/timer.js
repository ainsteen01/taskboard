// Live-updating timers: <span class="timer" data-s="SECONDS" data-live="1|0">
(function () {
  var t0 = Date.now();
  var els = [].slice.call(document.querySelectorAll(".timer"));
  function fmt(s) {
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
    return h + ":" + String(m).padStart(2, "0") + ":" + String(x).padStart(2, "0");
  }
  function tick() {
    var elapsed = Math.floor((Date.now() - t0) / 1000);
    els.forEach(function (e) {
      var base = parseInt(e.dataset.s, 10) || 0;
      e.textContent = fmt(e.dataset.live === "1" ? base + elapsed : base);
    });
  }
  tick();
  setInterval(tick, 1000);
})();
