/*
 * The thesis tracker on the trend-condor page: the implied volatility of NVDA's weekly 20% put (iv_put20, the put with
 * about a 20% risk-neutral chance of finishing in the money at the at-the-money implied volatility; a reference level,
 * not the condor's short put, whose cap is computed at each put's own implied volatility) against its 21-session
 * realized volatility, with the at-the-money implied volatility as a dashed line (config/tc_put_skew.yaml). No
 * libraries; plain ES5 plus fetch and Promise (Safari 15+).
 *
 * Every element with data-nvda-tracker holds a baked fallback. This script fetches data/nvda_vol_tracker.json
 * (written each weeknight by .github/workflows/nvda-vol-tracker.yml) relative to the page and never from the browser's
 * cache, checks it, and only then replaces the element's content with the latest readings, the status of wrong-if
 * condition 1 and a line chart. If the fetch fails or the file is malformed, the baked content stays and one muted
 * line says so. The payoff tracker (data/nvda_hedged_put.json) is then drawn into the page's element with
 * data-nvda-payoff, which follows the paragraph that defines it; a page without one gets it below the volatility chart.
 *
 * Both implied volatilities are converted to a trading-day basis first (toTradingDays). Wrong-if condition 1 (skew
 * lost): the skew (sold-put implied less at-the-money implied) at or below zero for data-run (default 40) consecutive
 * sessions, counted back from the latest session with all three values.
 *
 *   <div data-nvda-tracker="nvda" data-run="40"> ...baked... </div>
 *   <p>...the payoff tracker's definition...</p> <div data-nvda-payoff="nvda"></div>
 *   <script src="assets/nvda_vol_tracker.js" defer></script>
 */
(function () {
  "use strict";

  var SRC = "data/nvda_vol_tracker.json", HSRC = "data/nvda_hedged_put.json";
  var SVG = "http://www.w3.org/2000/svg";
  var MINUS = "−";
  var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  // series colors: blue, orange and a darker aqua for the at-the-money line, validated as a set (all pairs) for
  // colorblind separation and contrast on the white panel; the aqua line is also dashed and drawn on top
  var IV_C = "#2a78d6", RV_C = "#eb6834", ATM_C = "#14996b", uid = 0;
  // the shaded band's own tint (IV_C at the band's opacity, .16), so its legend swatch matches the band
  var BAND_C = "rgba(42,120,214,.16)";

  var CSS = [
    ".vt-w{font-family:var(--font,system-ui,-apple-system,sans-serif);color:var(--text,#1C2430);min-width:0;" +
      "margin-bottom:16px}",
    ".vt-w *{box-sizing:border-box}",
    ".vt-stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:4px 0 12px}",
    ".vt-stat{min-width:0;padding:10px 12px;border:1px solid var(--line,#E1E5EB);border-radius:8px;" +
      "background:var(--panel,#fff)}",
    ".vt-k{font-size:11px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:var(--faint,#5F6878)}",
    ".vt-v{font:600 21px/1.2 var(--font,system-ui,sans-serif);color:var(--heading,#16263F);margin-top:4px;" +
      "font-variant-numeric:tabular-nums}",
    ".vt-d{font-size:12.5px;color:var(--muted,#4E5868);margin-top:3px}",
    ".vt-status{font-size:14px;line-height:1.5;padding:8px 12px;border-radius:8px;margin:0 0 12px;border:1px solid}",
    ".vt-ok{color:var(--up,#1E7A46);background:rgba(30,122,70,.07);border-color:rgba(30,122,70,.3)}",
    ".vt-bad{color:var(--down,#B42318);background:rgba(180,35,24,.07);border-color:rgba(180,35,24,.32)}",
    ".vt-legend{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:13px;color:var(--muted,#4E5868);margin:0 0 4px}",
    ".vt-legend i{display:inline-block;width:18px;height:3px;border-radius:2px;vertical-align:middle;margin-right:6px}",
    ".vt-legend i.vt-band{height:10px;box-shadow:inset 0 0 0 1px rgba(42,120,214,.45)}",
    ".vt-chart{position:relative;min-width:0}",
    ".vt-chart svg{display:block;width:100%;height:auto;overflow:visible}",
    ".vt-chart svg:focus-visible{outline:2px solid var(--accent,#2F5D8A);outline-offset:3px;border-radius:4px}",
    ".vt-chart text{font-family:var(--font,system-ui,sans-serif);font-size:12px;fill:var(--faint,#5F6878)}",
    ".vt-tip{position:absolute;top:0;pointer-events:none;background:var(--panel,#fff);border:1px solid " +
      "var(--line,#E1E5EB);border-radius:6px;box-shadow:0 2px 8px rgba(22,38,63,.12);padding:6px 9px;" +
      "font-size:12.5px;line-height:1.45;color:var(--text,#1C2430);white-space:nowrap;display:none;z-index:2}",
    ".vt-tip b{color:var(--heading,#16263F)}",
    ".vt-fail{font-size:13px;color:var(--faint,#5F6878);margin:8px 0 0}",
    ".vt-h{margin:26px 0 10px;font:600 17px/1.35 var(--serif,Georgia,serif);color:var(--heading,#16263F)}",
    ".vt-note{font-size:13px;line-height:1.5;color:var(--muted,#4E5868);margin:8px 0 0}",
    "@media (max-width:640px){.vt-stats{grid-template-columns:repeat(2,minmax(0,1fr))}.vt-v{font-size:18px}}"
  ].join("\n");

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function svg(tag, attrs, style) {
    var e = document.createElementNS(SVG, tag), k;
    for (k in attrs) if (attrs.hasOwnProperty(k)) e.setAttribute(k, attrs[k]);
    if (style) e.setAttribute("style", style);
    return e;
  }
  function pct(x) { return (x * 100).toFixed(1) + "%"; }
  function pts(x) { var v = (x * 100).toFixed(1); return (x < 0 ? MINUS + v.slice(1) : "+" + v) + " pts"; }
  function longDate(s) {
    var p = s.split("-");
    return ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
            "November", "December"][+p[1] - 1] + " " + (+p[2]) + ", " + p[0];
  }
  function num(x) { return typeof x === "number" && isFinite(x); }

  function check(d) {
    if (!d || !d.rows || !d.rows.length) throw new Error("no rows");
    var prev = "", n = 0;
    d.rows.forEach(function (r) {
      if (typeof r.date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(r.date) || r.date <= prev) throw new Error("dates");
      prev = r.date;
      ["iv", "rv21", "iv_put20"].forEach(function (k) {
        if (r[k] != null && (!num(r[k]) || r[k] <= 0 || r[k] >= 5)) throw new Error(k + " on " + r.date);
      });
      if (complete(r)) n++;
    });
    if (n < 2) throw new Error("fewer than two rows with the sold put, at-the-money and realized");
  }
  function complete(r) { return num(r.iv_put20) && num(r.iv) && num(r.rv21); }

  // how many of the latest complete sessions, in a row, have the skew at or below zero
  function flatRun(full) {
    var n = 0, i;
    for (i = full.length - 1; i >= 0 && full[i].iv_put20 - full[i].iv <= 0; i--) n++;
    return n;
  }

  function stat(k, v, d) {
    var b = el("div", "vt-stat");
    b.appendChild(el("div", "vt-k", k));
    b.appendChild(el("div", "vt-v", v));
    if (d) b.appendChild(el("div", "vt-d", d));
    return b;
  }

  function chart(box, rows, title) {
    var W = Math.max(300, box.clientWidth || 640), narrow = W < 520;
    var H = narrow ? 250 : 300, m = {l: narrow ? 38 : 46, r: 10, t: 10, b: 28};
    var pw = W - m.l - m.r, ph = H - m.t - m.b, n = rows.length, hi = 0, i;
    rows.forEach(function (r) {
      hi = Math.max(hi, num(r.iv) ? r.iv : 0, num(r.rv21) ? r.rv21 : 0, num(r.iv_put20) ? r.iv_put20 : 0);
    });
    var step = hi > 1.2 ? 0.4 : 0.2, top = Math.ceil(hi / step) * step;
    var X = function (j) { return m.l + (n === 1 ? 0 : j * pw / (n - 1)); };
    var Y = function (v) { return m.t + ph - v / top * ph; };
    var id = "vt" + (++uid);
    var s = svg("svg", {viewBox: "0 0 " + W + " " + H, width: W, height: H, role: "img", tabindex: "0",
                        "aria-labelledby": id + "t", "aria-describedby": id + "d"});
    var t = svg("title", {id: id + "t"}); t.textContent = title; s.appendChild(t);
    var last = rows[n - 1];
    var dsc = svg("desc", {id: id + "d"});
    dsc.textContent = "Daily, " + rows[0].date + " to " + last.date + ", trading-day basis. Latest: 20% put implied " +
      (num(last.iv_put20) ? pct(last.iv_put20) : "n/a") + ", at-the-money implied " + (num(last.iv) ? pct(last.iv) : "n/a") +
      ", 21-session realized " + (num(last.rv21) ? pct(last.rv21) : "n/a") + ".";
    s.appendChild(dsc);
    for (var v = 0; v <= top + 1e-9; v += step) {                                 // gridlines and y labels
      s.appendChild(svg("line", {x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v)}, "stroke:var(--line-soft,#EBEEF2)"));
      var yl = svg("text", {x: m.l - 6, y: Y(v) + 4, "text-anchor": "end"}); yl.textContent = Math.round(v * 100) + "%";
      s.appendChild(yl);
    }
    var lastQ = "", every = narrow ? 2 : 1, q = 0;                                // x labels: each quarter's start
    rows.forEach(function (r, j) {
      var mo = +r.date.slice(5, 7), key = r.date.slice(0, 4) + "-" + Math.floor((mo - 1) / 3);
      if (key !== lastQ && (mo - 1) % 3 === 0) {
        if (q++ % every === 0) {
          var xl = svg("text", {x: X(j), y: H - 8, "text-anchor": "middle"});
          xl.textContent = MONTHS[mo - 1] + " " + r.date.slice(2, 4);
          s.appendChild(xl);
          s.appendChild(svg("line", {x1: X(j), x2: X(j), y1: m.t + ph, y2: m.t + ph + 4}, "stroke:var(--line,#E1E5EB)"));
        }
      }
      lastQ = key;
    });
    var band = "", runA = [], runB = [];                                 // shaded where the sold put's > realized
    function flush() {
      if (runA.length > 1) band += "M" + runA.join("L") + "L" + runB.reverse().join("L") + "Z";
      runA = []; runB = [];
    }
    var pp = "", ap = "", rvp = "", ok = {p: false, a: false, r: false};
    function seg(path, key, v, x) {
      if (!num(v)) { ok[key] = false; return path; }
      path += (ok[key] ? "L" : "M") + x + "," + Y(v).toFixed(1); ok[key] = true; return path;
    }
    rows.forEach(function (r, j) {
      var x = X(j).toFixed(1);
      pp = seg(pp, "p", r.iv_put20, x); ap = seg(ap, "a", r.iv, x); rvp = seg(rvp, "r", r.rv21, x);
      if (num(r.iv_put20) && num(r.rv21) && r.iv_put20 > r.rv21) {
        runA.push(x + "," + Y(r.iv_put20).toFixed(1)); runB.push(x + "," + Y(r.rv21).toFixed(1));
      } else flush();
    });
    flush();
    if (band) s.appendChild(svg("path", {d: band}, "fill:" + IV_C + ";opacity:.16;stroke:none"));
    s.appendChild(svg("path", {d: rvp}, "fill:none;stroke:" + RV_C + ";stroke-width:2;stroke-linejoin:round"));
    s.appendChild(svg("path", {d: pp}, "fill:none;stroke:" + IV_C + ";stroke-width:2.2;stroke-linejoin:round"));
    // drawn last and dashed: it runs a few points under the sold-put line and would otherwise be hidden by it
    s.appendChild(svg("path", {d: ap}, "fill:none;stroke:" + ATM_C + ";stroke-width:2;stroke-dasharray:6 3;" +
                                       "stroke-linejoin:round"));
    var cross = svg("line", {x1: 0, x2: 0, y1: m.t, y2: m.t + ph}, "stroke:var(--faint,#5F6878);stroke-width:1;display:none");
    s.appendChild(cross);
    var wrap = el("div", "vt-chart"), tip = el("div", "vt-tip");
    wrap.appendChild(s); wrap.appendChild(tip);
    function show(clientX) {
      var rect = s.getBoundingClientRect(), x = (clientX - rect.left) * W / rect.width;
      var j = Math.max(0, Math.min(n - 1, Math.round((x - m.l) / pw * (n - 1)))), r = rows[j];
      cross.setAttribute("x1", X(j)); cross.setAttribute("x2", X(j)); cross.style.display = "";
      tip.innerHTML = "";
      tip.appendChild(el("b", null, longDate(r.date)));
      tip.appendChild(el("div", null, "20% put implied " + (num(r.iv_put20) ? pct(r.iv_put20) : "n/a")));
      tip.appendChild(el("div", null, "At-the-money implied " + (num(r.iv) ? pct(r.iv) : "n/a")));
      tip.appendChild(el("div", null, "Realized 21-session " + (num(r.rv21) ? pct(r.rv21) : "n/a")));
      if (num(r.iv_put20) && num(r.iv)) tip.appendChild(el("div", null, "Skew " + pts(r.iv_put20 - r.iv)));
      tip.style.display = "block";
      var px = X(j) * rect.width / W, tw = tip.offsetWidth;
      tip.style.left = Math.max(0, Math.min(rect.width - tw, px + 12 > rect.width - tw ? px - tw - 12 : px + 12)) + "px";
    }
    function hide() { tip.style.display = "none"; cross.style.display = "none"; }
    s.addEventListener("mousemove", function (e) { show(e.clientX); });
    s.addEventListener("mouseleave", hide);
    s.addEventListener("touchstart", function (e) { if (e.touches[0]) show(e.touches[0].clientX); }, {passive: true});
    s.addEventListener("touchmove", function (e) { if (e.touches[0]) show(e.touches[0].clientX); }, {passive: true});
    s.addEventListener("touchend", hide);
    s.addEventListener("blur", hide);
    return wrap;
  }

  function render(node, data) {
    var rows = data.rows, line = Math.max(1, parseInt(node.getAttribute("data-run"), 10) || 40);
    var full = rows.filter(complete);
    var last = full[full.length - 1], run = flatRun(full);
    var out = el("div", "vt-w");
    var st = el("div", "vt-stats");
    st.appendChild(stat("20% put implied", pct(last.iv_put20), "trading-day basis"));
    st.appendChild(stat("Realized", pct(last.rv21), "last 21 sessions"));
    st.appendChild(stat("Skew", pts(last.iv_put20 - last.iv), "20% put less at-the-money"));
    st.appendChild(stat("Skew at or below 0", run + (run === 1 ? " session" : " sessions"),
                        "consecutive; condition: " + line));
    out.appendChild(st);
    var bad = run >= line;
    out.appendChild(el("p", "vt-status " + (bad ? "vt-bad" : "vt-ok"),
      "Wrong-if condition 1 (skew lost): " + (bad ? "met. " : "not met. ") +
      (run ? "The skew has been at or below zero for " + run + " consecutive session" + (run === 1 ? "" : "s")
           : "The skew is above zero at the latest close") +
      "; the condition requires " + line + " consecutive sessions at or below zero. As of the " +
      longDate(data.as_of || last.date) + " close."));
    var lg = el("div", "vt-legend");
    [[IV_C, "", "20% put implied"], [ATM_C, "", "At-the-money implied"], [RV_C, "", "Realized (21-session)"],
     [BAND_C, "vt-band", "20% put implied above realized"]].forEach(function (x) {
      var sp = el("span"), sw = el("i", x[1] || null);
      sw.style.background = x[0];
      if (x[0] === ATM_C) {
        sw.style.background = "none"; sw.style.height = "0"; sw.style.borderTop = "2px dashed " + ATM_C;
      }
      sp.appendChild(sw); sp.appendChild(document.createTextNode(x[2])); lg.appendChild(sp);
    });
    out.appendChild(lg);
    var holder = el("div");
    out.appendChild(holder);
    node.innerHTML = "";
    node.appendChild(out);
    var title = "NVDA 20% put implied, at-the-money implied and realized volatility, daily";
    function draw() { holder.innerHTML = ""; holder.appendChild(chart(holder, rows, title)); }
    draw();
    var w = holder.clientWidth, timer;
    window.addEventListener("resize", function () {
      clearTimeout(timer);
      timer = setTimeout(function () { if (holder.clientWidth !== w) { w = holder.clientWidth; draw(); } }, 150);
    });
  }

  // ---- the payoff tracker (config/tc_hedged_put.yaml): one sold put a week, hedged daily and unhedged
  function usd(x) {
    var v = Math.round(Math.abs(x)).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return (x < 0 ? MINUS : x > 0 ? "+" : "") + "$" + v;
  }
  function checkHedged(d) {
    if (!d || !d.weeks || !d.weeks.length) throw new Error("no weeks");
    var prev = "";
    d.weeks.forEach(function (w) {
      if (typeof w.entry !== "string" || w.entry <= prev || !num(w.hedged) || !num(w.unhedged) || !num(w.bid) ||
          !num(w.strike) || !num(w.payoff)) throw new Error("week " + w.entry);
      prev = w.entry;
    });
  }
  function hedgedChart(box, weeks) {
    var W = Math.max(300, box.clientWidth || 640), narrow = W < 520;
    var H = narrow ? 230 : 270, m = {l: narrow ? 52 : 62, r: 10, t: 10, b: 28};
    var pw = W - m.l - m.r, ph = H - m.t - m.b, n = weeks.length, ch = 0, cu = 0, lo = 0, hi = 0;
    var cum = weeks.map(function (w) {
      ch += w.hedged; cu += w.unhedged;
      lo = Math.min(lo, ch, cu); hi = Math.max(hi, ch, cu);
      return {h: ch, u: cu, w: w};
    });
    var span = Math.max(hi - lo, 1), raw = span / 5, mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
    var step = [1, 2, 2.5, 5, 10].map(function (f) { return f * mag; }).filter(function (v) { return v >= raw; })[0];
    var bot = Math.floor(lo / step) * step, top = Math.ceil(hi / step) * step;
    if (top === bot) top = bot + step;
    var X = function (j) { return m.l + (n === 1 ? pw / 2 : j * pw / (n - 1)); };
    var Y = function (v) { return m.t + ph - (v - bot) / (top - bot) * ph; };
    var id = "vh" + (++uid), last = cum[n - 1];
    var s = svg("svg", {viewBox: "0 0 " + W + " " + H, width: W, height: H, role: "img", tabindex: "0",
                        "aria-labelledby": id + "t", "aria-describedby": id + "d"});
    var t = svg("title", {id: id + "t"}); t.textContent = "Cumulative P&L of a weekly short 20% put with and without a daily hedge";
    s.appendChild(t);
    var dsc = svg("desc", {id: id + "d"});
    dsc.textContent = n + " weeks from " + weeks[0].entry + " to " + last.w.entry + ". Cumulative per contract: hedged " +
      usd(last.h) + ", unhedged " + usd(last.u) + ".";
    s.appendChild(dsc);
    for (var v = bot; v <= top + 1e-9; v += step) {
      s.appendChild(svg("line", {x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v)},
        v === 0 ? "stroke:var(--faint,#5F6878);stroke-width:1" : "stroke:var(--line-soft,#EBEEF2)"));
      var yl = svg("text", {x: m.l - 6, y: Y(v) + 4, "text-anchor": "end"}); yl.textContent = usd(v);
      s.appendChild(yl);
    }
    var lastQ = "", every = narrow ? 2 : 1, q = 0;
    weeks.forEach(function (w, j) {
      var mo = +w.entry.slice(5, 7), key = w.entry.slice(0, 4) + "-" + Math.floor((mo - 1) / 3);
      if (key !== lastQ && (mo - 1) % 3 === 0 && q++ % every === 0) {
        var xl = svg("text", {x: X(j), y: H - 8, "text-anchor": "middle"});
        xl.textContent = MONTHS[mo - 1] + " " + w.entry.slice(2, 4);
        s.appendChild(xl);
      }
      lastQ = key;
    });
    function path(k) {
      return cum.map(function (c, j) { return (j ? "L" : "M") + X(j).toFixed(1) + "," + Y(c[k]).toFixed(1); }).join("");
    }
    s.appendChild(svg("path", {d: path("u")}, "fill:none;stroke:" + RV_C + ";stroke-width:2;stroke-linejoin:round"));
    s.appendChild(svg("path", {d: path("h")}, "fill:none;stroke:" + IV_C + ";stroke-width:2.2;stroke-linejoin:round"));
    var cross = svg("line", {x1: 0, x2: 0, y1: m.t, y2: m.t + ph}, "stroke:var(--faint,#5F6878);stroke-width:1;display:none");
    s.appendChild(cross);
    var wrap = el("div", "vt-chart"), tip = el("div", "vt-tip");
    wrap.appendChild(s); wrap.appendChild(tip);
    function show(clientX) {
      var rect = s.getBoundingClientRect(), x = (clientX - rect.left) * W / rect.width;
      var j = Math.max(0, Math.min(n - 1, Math.round((x - m.l) / pw * (n - 1)))), c = cum[j], w = c.w;
      cross.setAttribute("x1", X(j)); cross.setAttribute("x2", X(j)); cross.style.display = "";
      tip.innerHTML = "";
      tip.appendChild(el("b", null, "Week of " + longDate(w.entry)));
      tip.appendChild(el("div", null, "Put " + w.strike + ", sold at $" + w.bid.toFixed(2) + "; payoff " + usd(-w.payoff)));
      tip.appendChild(el("div", null, "Hedged " + usd(w.hedged) + ", unhedged " + usd(w.unhedged)));
      tip.appendChild(el("div", null, "Cumulative: hedged " + usd(c.h) + ", unhedged " + usd(c.u)));
      tip.style.display = "block";
      var px = X(j) * rect.width / W, tw = tip.offsetWidth;
      tip.style.left = Math.max(0, Math.min(rect.width - tw, px + 12 > rect.width - tw ? px - tw - 12 : px + 12)) + "px";
    }
    function hide() { tip.style.display = "none"; cross.style.display = "none"; }
    s.addEventListener("mousemove", function (e) { show(e.clientX); });
    s.addEventListener("mouseleave", hide);
    s.addEventListener("touchstart", function (e) { if (e.touches[0]) show(e.touches[0].clientX); }, {passive: true});
    s.addEventListener("touchmove", function (e) { if (e.touches[0]) show(e.touches[0].clientX); }, {passive: true});
    s.addEventListener("touchend", hide);
    s.addEventListener("blur", hide);
    return wrap;
  }
  function renderHedged(host, d) {
    var weeks = d.weeks, n = weeks.length, ch = 0, cu = 0, up = 0, left = 0, k;
    weeks.forEach(function (w) { ch += w.hedged; cu += w.unhedged; if (w.hedged > 0) up++; });
    for (k in (d.left_out && d.left_out.counts) || {}) if (d.left_out.counts.hasOwnProperty(k)) left += d.left_out.counts[k];
    host.appendChild(el("h4", "vt-h", "Cumulative P&L of a weekly short 20% put with and without a daily hedge"));
    var st = el("div", "vt-stats");
    st.appendChild(stat("Cumulative hedged", usd(ch), "per contract"));
    st.appendChild(stat("Cumulative unhedged", usd(cu), "per contract"));
    st.appendChild(stat("Weeks counted", String(n), left ? left + " left out" : "none left out"));
    st.appendChild(stat("Hedged weeks with a gain", Math.round(up / n * 100) + "%", up + " of " + n));
    host.appendChild(st);
    var lg = el("div", "vt-legend");
    var ZERO_C = "var(--faint,#5F6878)";            // the zero line's own neutral, as drawn above
    [[IV_C, "Hedged daily"], [RV_C, "Unhedged"], [ZERO_C, "Zero"]].forEach(function (x) {
      var sp = el("span"), sw = el("i");
      sw.style.background = x[0];
      if (x[0] === ZERO_C) sw.style.height = "1px";
      sp.appendChild(sw); sp.appendChild(document.createTextNode(x[1])); lg.appendChild(sp);
    });
    host.appendChild(lg);
    var holder = el("div");
    host.appendChild(holder);
    function draw() { holder.innerHTML = ""; holder.appendChild(hedgedChart(holder, weeks)); }
    draw();
    var o = d.open;
    if (o && num(o.mark_hedged) && num(o.mark_unhedged)) {
      host.appendChild(el("p", "vt-note", "Open week of " + longDate(o.entry) + " (put " + o.strike + ", sold at $" +
        o.bid.toFixed(2) + "): marked at the " + longDate(o.as_of) + " close, hedged " + usd(o.mark_hedged) +
        ", unhedged " + usd(o.mark_unhedged) + "; not counted until its expiry."));
    }
    var w0 = holder.clientWidth, timer;
    window.addEventListener("resize", function () {
      clearTimeout(timer);
      timer = setTimeout(function () { if (holder.clientWidth !== w0) { w0 = holder.clientWidth; draw(); } }, 150);
    });
  }

  // LSEG quotes implied volatility on calendar days, with a time to expiry about two-thirds of a day longer than the
  // calendar days D (its IMP_VOLT reprices the closing mid only at T = (D + 2/3) / 365); the realized line is on
  // trading sessions (252 a year). Both implied volatilities (iv, iv_put20: same expiry) go on the trading-day basis
  // before anything is compared: iv x sqrt(((D + 2/3) / 365) / (h / 252)), D the calendar days to the row's expiry,
  // h the sessions after the row through the expiry (the file's own dates, then weekdays less NYSE holidays past its
  // last row). The same rule as tc/class_page.py's to_trading_days.
  var HOLIDAYS = {"2026-12-25": 1, "2027-01-01": 1, "2027-01-18": 1, "2027-02-15": 1, "2027-03-26": 1, "2027-05-31": 1,
                  "2027-06-18": 1, "2027-07-05": 1, "2027-09-06": 1, "2027-11-25": 1, "2027-12-24": 1};
  function iso(t) { return new Date(t).toISOString().slice(0, 10); }
  function toTradingDays(rows) {
    var DAY = 864e5, dates = rows.map(function (r) { return r.date; });
    var t = Date.parse(dates[dates.length - 1] + "T00:00:00Z");
    for (var k = 0; k < 40; ) {
      t += DAY;
      var wd = new Date(t).getUTCDay(), s = iso(t);
      if (wd > 0 && wd < 6 && !HOLIDAYS[s]) { dates.push(s); k++; }
    }
    rows.forEach(function (r) {
      if (!(num(r.iv) || num(r.iv_put20)) || typeof r.expiry !== "string") return;
      var D = Math.round((Date.parse(r.expiry + "T00:00:00Z") - Date.parse(r.date + "T00:00:00Z")) / DAY), h = 0;
      for (var i = 0; i < dates.length; i++) if (dates[i] > r.date && dates[i] <= r.expiry) h++;
      if (!(D > 0 && h > 0)) return;
      var f = Math.sqrt(((D + 2 / 3) / 365) / (h / 252));
      if (num(r.iv)) { r.iv_calendar = r.iv; r.iv = r.iv * f; }
      if (num(r.iv_put20)) { r.iv_put20_calendar = r.iv_put20; r.iv_put20 = r.iv_put20 * f; }
    });
  }

  // where the payoff tracker goes: the page's own element for it (after the paragraph that defines it), wrapped in
  // the script's styles, or below the volatility chart of the same tracker element when the page has none
  function payHost(node, i) {
    var p = document.querySelectorAll("[data-nvda-payoff]")[i];
    if (!p) return node.querySelector(".vt-w") || node;
    var w = p.querySelector(".vt-w");
    if (!w) { w = el("div", "vt-w"); p.appendChild(w); }
    return w;
  }

  function start() {
    var nodes = document.querySelectorAll("[data-nvda-tracker]");
    if (!nodes.length) return;
    var style = document.createElement("style");
    style.textContent = CSS;
    document.head.appendChild(style);
    fetch(SRC, {cache: "no-store"})
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function (d) {
        check(d);
        toTradingDays(d.rows);
        Array.prototype.forEach.call(nodes, function (n) { render(n, d); });
        return fetch(HSRC, {cache: "no-store"})
          .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
          .then(function (h) {
            checkHedged(h);
            Array.prototype.forEach.call(nodes, function (n, i) { renderHedged(payHost(n, i), h); });
          })
          .catch(function (e) {
            Array.prototype.forEach.call(nodes, function (n, i) {
              payHost(n, i).appendChild(el("p", "vt-fail", "The payoff tracker's file could not be loaded (" +
                                           e.message + ")."));
            });
          });
      })
      .catch(function (e) {
        Array.prototype.forEach.call(nodes, function (n) {
          n.appendChild(el("p", "vt-fail", "The nightly tracker file could not be loaded (" + e.message +
                           "); the figures above are from the page's last build."));
        });
      });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
