(function(){
  "use strict";
  var C = window.ATROBA || {};
  var base = "https://github.com/" + C.user + "/" + C.repo;
  var links = {
    download: base + "/releases/latest/download/" + (C.installer || "Atroba-setup.exe"),
    releases: base + "/releases",
    source: base,
    issues: base + "/issues",
    telegram: C.telegram, discord: C.discord, donate: C.donate,
    email: C.email ? "mailto:" + C.email : ""
  };
  document.querySelectorAll("[data-link]").forEach(function(a){
    var key = a.dataset.link, url = links[key];
    if (url) { a.href = url; if (/^https?:/.test(url)) a.rel = "noopener"; }
    else if (key in links) a.hidden = true;
  });
  document.querySelectorAll("[data-show]").forEach(function(el){
    if (!links[el.dataset.show]) el.hidden = true;
  });
  document.querySelectorAll("[data-field=version]").forEach(function(el){ if (C.version) el.textContent = C.version; });

  // hide screenshots that are not uploaded yet
  var shots = document.getElementById("shots");
  if (shots) {
    shots.querySelectorAll("img").forEach(function(img){
      img.addEventListener("error", function(){ img.closest("figure").hidden = true; checkShots(); });
    });
    var checkShots = function(){
      var any = Array.prototype.some.call(shots.children, function(f){ return !f.hidden; });
      if (!any) { var sec = document.getElementById("screens"); if (sec) sec.hidden = true;
        document.querySelectorAll('a[href="#screens"]').forEach(function(a){ a.hidden = true; }); }
    };
    setTimeout(checkShots, 1500);
  }

  // mobile menu
  var nav = document.getElementById("nav"), btn = document.getElementById("menuBtn");
  if (btn) {
    btn.addEventListener("click", function(){
      var open = nav.classList.toggle("open"); btn.setAttribute("aria-expanded", String(open));
    });
    nav.addEventListener("click", function(e){ if (e.target.tagName === "A") { nav.classList.remove("open"); btn.setAttribute("aria-expanded", "false"); } });
  }

  // accent colour picker (remembered in the browser)
  var colors = ["#7ac7ff", "#38d6b8", "#ff8f8f", "#c4a4ff", "#ffc86b"];
  var pick = document.getElementById("accentPick");
  function ink(hex){
    var r = parseInt(hex.substr(1,2),16), g = parseInt(hex.substr(3,2),16), b = parseInt(hex.substr(5,2),16);
    return (0.2126*r + 0.7152*g + 0.0722*b)/255 > 0.56 ? "#06223a" : "#ffffff";
  }
  function setAccent(hex, save){
    document.documentElement.style.setProperty("--accent", hex);
    document.documentElement.style.setProperty("--accent-ink", ink(hex));
    if (pick) pick.querySelectorAll("button").forEach(function(b){ b.setAttribute("aria-pressed", String(b.dataset.c === hex)); });
    window.__accent = hex;
    if (save) { try { localStorage.setItem("atroba-accent", hex); } catch(e){} }
  }
  if (pick) {
    colors.forEach(function(c){
      var b = document.createElement("button");
      b.type = "button"; b.dataset.c = c; b.style.background = c; b.setAttribute("aria-label", "Акцентный цвет " + c);
      b.addEventListener("click", function(){ setAccent(c, true); });
      pick.appendChild(b);
    });
  }
  var saved = null; try { saved = localStorage.getItem("atroba-accent"); } catch(e){}
  setAccent(saved && /^#[0-9a-f]{6}$/i.test(saved) ? saved : colors[0], false);

  // reveal on scroll
  var items = document.querySelectorAll(".reveal");
  if ("IntersectionObserver" in window) {
    var io = new IntersectionObserver(function(entries){
      entries.forEach(function(e){ if (e.isIntersecting) { e.target.classList.add("in"); io.unobserve(e.target); } });
    }, { threshold: .15 });
    items.forEach(function(el, i){ el.style.transitionDelay = (i % 4) * 70 + "ms"; io.observe(el); });
  } else items.forEach(function(el){ el.classList.add("in"); });

  // hero orb: soft glowing blobs that lean towards the pointer
  var canvas = document.getElementById("orb");
  if (!canvas || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  var ctx = canvas.getContext("2d"), W = 0, H = 0, dpr = 1, mx = .5, my = .5, t0 = performance.now(), running = true;
  var blobs = [
    { r: .34, sx: .00031, sy: .00041, ox: .72, oy: .38, k: 0 },
    { r: .28, sx: .00047, sy: .00029, ox: .64, oy: .58, k: 1 },
    { r: .24, sx: .00037, sy: .00053, ox: .84, oy: .50, k: 2 },
    { r: .20, sx: .00061, sy: .00043, ox: .55, oy: .30, k: 3 }
  ];
  function size(){
    var rect = canvas.getBoundingClientRect(); dpr = Math.min(1.5, window.devicePixelRatio || 1);
    W = canvas.width = Math.max(1, rect.width * dpr); H = canvas.height = Math.max(1, rect.height * dpr);
  }
  function rgba(hex, a){
    return "rgba(" + parseInt(hex.substr(1,2),16) + "," + parseInt(hex.substr(3,2),16) + "," + parseInt(hex.substr(5,2),16) + "," + a + ")";
  }
  function frame(now){
    if (!running) return;
    var t = now - t0, acc = window.__accent || "#7ac7ff", pal = [acc, "#38d6b8", "#3b6df0", acc];
    ctx.clearRect(0, 0, W, H); ctx.globalCompositeOperation = "lighter";
    blobs.forEach(function(b){
      var x = (b.ox + Math.sin(t * b.sx * 2 + b.k) * .08 + (mx - .5) * .06 * (b.k + 1)) * W;
      var y = (b.oy + Math.cos(t * b.sy * 2 + b.k * 2) * .09 + (my - .5) * .05 * (b.k + 1)) * H;
      var r = b.r * Math.min(W, H) * (1 + Math.sin(t * .0008 + b.k) * .07) * 1.5;
      var g = ctx.createRadialGradient(x, y, 0, x, y, r);
      g.addColorStop(0, rgba(pal[b.k], .34)); g.addColorStop(1, rgba(pal[b.k], 0));
      ctx.fillStyle = g; ctx.beginPath(); ctx.arc(x, y, r, 0, 6.2832); ctx.fill();
    });
    requestAnimationFrame(frame);
  }
  window.addEventListener("resize", size);
  canvas.parentElement.addEventListener("pointermove", function(e){
    var r = canvas.getBoundingClientRect(); mx = (e.clientX - r.left) / r.width; my = (e.clientY - r.top) / r.height;
  });
  document.addEventListener("visibilitychange", function(){
    running = !document.hidden; if (running) requestAnimationFrame(frame);
  });
  size(); requestAnimationFrame(frame);
})();
