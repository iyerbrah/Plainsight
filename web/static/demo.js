// The landing demo: a silent loop of a recorded run. It plays only while on screen, and stays a still
// (its poster) under prefers-reduced-motion, where it gets controls so it can still be played by choice.
(function () {
  "use strict";
  var video = document.getElementById("demo-video");
  if (!video) return;
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduce) { video.controls = true; return; }
  var play = function () { var p = video.play(); if (p && p.catch) p.catch(function () {}); };
  if (!("IntersectionObserver" in window)) { play(); return; }
  new IntersectionObserver(function (entries) {
    entries.forEach(function (e) { if (e.isIntersecting) play(); else video.pause(); });
  }, { threshold: 0.4 }).observe(video);
})();
