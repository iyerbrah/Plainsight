// "Watch it work": plays a recorded run (replay.json) step by step. No model call, no network beyond the JSON.
// The question types itself, queries appear, a chart draws, and the answer arrives with its checked numbers
// marked as checked. Play/pause/restart; under prefers-reduced-motion the final state shows at once.
(function () {
  "use strict";
  var root = document.getElementById("replay");
  if (!root) return;
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var part = function (name) { return root.querySelector('[data-part="' + name + '"]'); };
  var playBtn = root.querySelector('[data-act="play"]');
  var restartBtn = root.querySelector('[data-act="restart"]');
  var data = null, actions = [], index = 0, timer = null, playing = false, started = false;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function svg(tag, attrs, text) {
    var e = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (text != null) e.textContent = text;
    return e;
  }
  function fmt(v) { return typeof v === "number" ? v.toLocaleString("en-US") : String(v); }

  // A sorted horizontal bar chart, sized to its container so text stays readable on a phone.
  function drawBars(host, spec) {
    var rows = spec.data.rows.slice().sort(function (a, b) { return b[1] - a[1]; });
    var W = Math.max(280, Math.min(host.clientWidth || 600, 720));
    var label = 84, valueRoom = 56, rowH = 28, top = 6, axis = 34;
    var H = top + rows.length * rowH + axis;
    var max = Math.max.apply(null, rows.map(function (r) { return r[1]; }));
    var plot = W - label - valueRoom;
    var s = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-labelledby": "replay-chart-t" });
    s.appendChild(svg("title", { id: "replay-chart-t" }, spec.title + ": " + rows.map(function (r) {
      return r[0] + " " + fmt(r[1]);
    }).join(", ")));
    rows.forEach(function (r, i) {
      var y = top + i * rowH;
      s.appendChild(svg("text", { x: label - 8, y: y + 17, "text-anchor": "end" }, r[0]));
      var w = Math.max(1, plot * r[1] / max);
      var bar = svg("rect", { class: "bar", x: label, y: y + 4, width: w, height: rowH - 10, rx: 2 });
      bar.style.animationDelay = (reduce ? 0 : i * 40) + "ms";
      s.appendChild(bar);
      s.appendChild(svg("text", { class: "v", x: label + w + 6, y: y + 17 }, fmt(r[1])));
    });
    s.appendChild(svg("text", { x: label + plot / 2, y: H - 8, "text-anchor": "middle" }, spec.y_title || ""));
    host.appendChild(s);
  }

  // Reads both formats: this file's own {type, data, ...} and a chart event, whose full spec sits under
  // "chart" with "type" set (the event itself says "chart_type").
  function chartSpec() {
    var a = data.answer || {};
    var spec = data.chart || a.chart || (a.charts || [])[0];
    if (spec && spec.chart && typeof spec.chart === "object") spec = spec.chart;
    if (spec && !spec.type && spec.chart_type) spec.type = spec.chart_type;
    return spec && spec.data && spec.data.rows ? spec : null;
  }

  function drawChart(host, spec) {
    if (!spec) { host.remove(); return; }
    var kit = window.PlainsightCharts;
    if (kit && typeof kit.render === "function") {
      try { kit.render(host, spec); return; } catch (e) { host.textContent = ""; }
    }
    drawBars(host, spec);
  }

  function highlighted(text, marks) {
    var p = el("p", "replay-answer");
    var rest = text;
    while (rest.length) {
      var best = -1, hit = null;
      marks.forEach(function (m) {
        var at = rest.indexOf(m);
        if (at >= 0 && (best < 0 || at < best)) { best = at; hit = m; }
      });
      if (best < 0) { p.appendChild(document.createTextNode(rest)); break; }
      p.appendChild(document.createTextNode(rest.slice(0, best)));
      var mk = el("mark", "checked", hit);
      mk.title = "Checked against its query";
      var tick = el("span", "tick", "\u2713");
      tick.setAttribute("aria-hidden", "true");
      mk.appendChild(tick);
      mk.appendChild(el("span", "sr-only", " (checked)"));
      p.appendChild(mk);
      rest = rest.slice(best + hit.length);
    }
    return p;
  }

  function card() {
    var a = data.answer, c = el("article", "replay-card");
    c.appendChild(el("h3", null, a.title));
    var chart = el("div", "replay-chart");
    c.appendChild(chart);
    c.appendChild(highlighted(a.summary, a.highlight || []));
    var checked = a.claims.filter(function (x) { return x.status === "checked"; }).length;
    var foot = el("div", "replay-foot");
    var n = data.queries.map(function (q) { return q.id; }).indexOf(a.answer_query_id) + 1;
    var q = data.queries[n - 1];
    if (q) foot.appendChild(el("span", "chip", "Query " + n + " · " + q.title));
    foot.appendChild(el("span", "chip", checked + " of " + a.claims.length + " numbers checked."));
    foot.appendChild(el("span", "chip", (data.latency_ms / 1000).toFixed(1) + " s"));
    c.appendChild(foot);
    part("card").appendChild(c);
    drawChart(chart, chartSpec());
  }

  function queryStep(q, n) {
    var li = el("li");
    li.appendChild(el("span", "label", "Query " + n + " · " + q.title + " · " + q.rows.length + " row" + (q.rows.length === 1 ? "" : "s")));
    li.appendChild(el("pre", null, q.sql));
    part("steps").appendChild(li);
  }

  function build() {
    actions = [];
    var qBox = part("question");
    var typed = el("span"), caret = el("span", "caret");
    actions.push({ wait: 0, run: function () { qBox.textContent = ""; qBox.appendChild(typed); qBox.appendChild(caret); } });
    var text = data.question;
    for (var i = 1; i <= text.length; i++) {
      (function (k) { actions.push({ wait: 28, run: function () { typed.textContent = text.slice(0, k); } }); })(i);
    }
    actions.push({ wait: 350, run: function () { caret.remove(); } });
    data.queries.forEach(function (q, i) {
      actions.push({ wait: 500, run: function () { part("progress").textContent = data.steps[i] || ""; } });
      actions.push({ wait: 900, run: function () { queryStep(q, i + 1); } });
    });
    actions.push({ wait: 600, run: function () { part("progress").textContent = "Checking every number against its query…"; } });
    actions.push({ wait: 900, run: function () {
      var a = data.answer, ok = a.claims.filter(function (x) { return x.status === "checked"; }).length;
      part("progress").textContent = ok + " of " + a.claims.length + " numbers checked.";
      card();
    } });
  }

  function reset() {
    clearTimeout(timer);
    index = 0;
    ["question", "progress", "steps", "card"].forEach(function (n) { part(n).textContent = ""; });
  }

  function setPlaying(on) {
    playing = on;
    playBtn.textContent = on ? "Pause" : (index >= actions.length ? "Play again" : (started ? "Resume" : "Play"));
    playBtn.setAttribute("aria-pressed", on ? "true" : "false");
  }

  function tick() {
    if (!playing) return;
    if (index >= actions.length) { setPlaying(false); return; }
    var a = actions[index++];
    a.run();
    var next = actions[index];
    timer = setTimeout(tick, next ? next.wait : 0);
  }

  function finalState() {
    reset();
    build();
    actions.forEach(function (a) { a.run(); });
    index = actions.length;
    started = true;
    setPlaying(false);
  }

  function play() {
    if (reduce) { finalState(); return; }
    if (index >= actions.length) { reset(); build(); }
    started = true;
    setPlaying(true);
    tick();
  }

  playBtn.addEventListener("click", function () {
    if (!data) return;
    if (playing) { clearTimeout(timer); setPlaying(false); } else play();
  });
  restartBtn.addEventListener("click", function () {
    if (!data) return;
    if (reduce) { finalState(); return; }
    reset(); build(); started = true; setPlaying(true); tick();
  });

  fetch(root.getAttribute("data-src")).then(function (r) { return r.json(); }).then(function (json) {
    data = json;
    build();
    if (reduce) { finalState(); return; }
    // Start once the replay scrolls into view; otherwise wait for Play.
    var box = root.getBoundingClientRect();
    if (box.top < window.innerHeight && box.bottom > 0) { play(); return; }
    if ("IntersectionObserver" in window) {
      var io = new IntersectionObserver(function (entries) {
        if (entries.some(function (e) { return e.isIntersecting; })) { io.disconnect(); if (!started) play(); }
      }, { threshold: 0.4 });
      io.observe(root);
    }
  }).catch(function () {
    part("progress").textContent = "The recorded run couldn't be loaded.";
  });
})();
