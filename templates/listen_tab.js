/* listen_tab.js - Listen tab for Novel Polisher (talks to listen.py). */
(function () {
  "use strict";
  function $(id) { return document.getElementById(id); }
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  function jget(url) { return fetch(url).then(function (r) { return r.json(); }); }
  function jpost(url, body) { return fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) }).then(function (r) { return r.json(); }); }

  var page = $("listen-page");
  if (!page) return;
  page.innerHTML =
    "<div class='list'><div class='head'><input id='lsSearch' placeholder='Search chapters'></div><div id='lsList'></div>" +
    "<div class='muted' id='lsCount' style='padding:6px 10px;font-size:12px'></div></div>" +
    "<div class='lsr'><div class='ctl'>" +
    "<button id='lsPlay'>&#9654; Play</button>" +
    "<span class='lsnav'><button id='lsPrevCh' title='Previous chapter'>&#9198;</button> <button id='lsPrevP' title='Previous paragraph'>&#9664;</button> " +
    "<button id='lsNextP' title='Next paragraph'>&#9654;</button> <button id='lsNextCh' title='Next chapter'>&#9197;</button></span>" +
    "<label>Voice <select id='lsVoice'></select></label>" +
    "<label>Speed <input id='lsSpeed' type='range' min='0.6' max='1.6' step='0.05'> <span id='lsSpeedV'></span></label>" +
    "<label>Volume <input id='lsVol' type='range' min='0' max='1' step='0.05'></label>" +
    "<label title='Extra wait after each paragraph before the next one starts'>Pause between sentences <input id='lsPause' type='range' min='0' max='1.5' step='0.05'> <span id='lsPauseV'></span></label>" +
    "<label title='Stop reading after a while (the countdown only runs while playing)'>Sleep <select id='lsSleep'><option value='off'>Off</option><option value='15'>15 minutes</option><option value='30'>30 minutes</option><option value='45'>45 minutes</option><option value='60'>60 minutes</option><option value='90'>90 minutes</option><option value='end'>End of chapter</option></select> <span id='lsSleepLeft' class='lssleep'></span></label>" +
    "<label title='For this book: read every chapter from the original text, polished or not (1.4.0)'><input type='checkbox' id='lsOrig'> Read the original text (no polishing)</label>" +
    "<button id='lsPronBtn'>Name pronunciation</button></div>" +
    "<div id='lsPron'><div class='muted' style='margin-bottom:6px'>How names are spoken. This only changes the speech, never the chapter text. " +
    "Type the name as it is written in the book, then how it should sound. <b>Try</b> saves your changes and speaks the name inside a short sentence, the way the reader will say it. " +
    "<label><input type='checkbox' id='lsAuto'> Also say Chinese names from the glossary automatically</label></div>" +
    "<table><thead><tr><th style='width:22px'></th><th style='width:35%'>Name in the text</th><th>Say it like</th><th style='width:70px'></th><th style='width:40px'></th></tr></thead><tbody id='lsPronRows'></tbody></table>" +
    "<button id='lsPronAdd'>Add name</button> <button id='lsPronSuggest' title='Add the glossary names with a suggested spelling'>Add names from glossary</button> " +
    "<button id='lsPronClean' title='Remove stale auto-suggested names while always keeping your manual rows'>Clean pronunciation list</button> " +
    "<button id='lsPronSave' class='primary'>Save pronunciation</button> <span id='lsPronHint'></span> <button id='lsPronRevert' style='display:none'>Discard changes</button></div>" +
    "<div id='lsInfo'>Pick a book at the top, then press Play.</div><div id='lsText'></div></div>";

  var PR = { saved: "[]", dirty: false };
  var CACHE_MAX = 12;
  var L = { slug: "", chapters: [], state: null, ch: null, curSig: "", paras: [], i: 0, playing: false, player: null, fb: null, cache: {}, cacheOrder: [], token: 0, chCache: {}, auto: [], saveT: null, gapT: null, endT: null, clipDone: -1 };
  // Playback uses the Web Audio API: each paragraph's WAV is decoded into memory and played by its own
  // AudioBufferSourceNode. Before, one <audio> element was reused and its src was set to the next paragraph as soon
  // as "ended" fired. Changing src stops the element and can throw away the tail still waiting in the output buffer,
  // which cut off the end of the last word. Now a finished clip is never stopped; the next one only starts after the pause.
  var AC = window.AudioContext || window.webkitAudioContext;
  var actx = null, gain = null;
  try { if (AC) { actx = new AC(); gain = actx.createGain(); gain.connect(actx.destination); } } catch (e) { actx = null; }
  function decode(ab) {
    return new Promise(function (res, rej) {
      var p;
      try { p = actx.decodeAudioData(ab, res, rej); } catch (e) { rej(e); return; }
      if (p && p.then) p.then(res, rej);
    });
  }
  function makeWA() {
    var pl = { cur: null, ended: null };
    pl.play = function (buf, url, vol) {
      gain.gain.value = vol;
      var src = actx.createBufferSource();
      src.buffer = buf;
      src.connect(gain);
      src.onended = function () { try { src.disconnect(); } catch (e) {} if (pl.cur === src && pl.ended) pl.ended(); };
      pl.cur = src;
      var start = function () { src.start(0); };
      if (actx.state === "suspended") return actx.resume().then(start);
      start();
      return Promise.resolve();
    };
    pl.stop = function () { var c = pl.cur; pl.cur = null; if (c) { c.onended = null; try { c.stop(0); } catch (e) {} try { c.disconnect(); } catch (e) {} } if (actx.state === "suspended") actx.resume().catch(function () {}); };
    pl.setVolume = function (v) { gain.gain.value = v; };
    pl.onended = function (f) { pl.ended = f; };
    return pl;
  }
  function makeFB() {
    var a = new Audio(), pl = { el: a, ended: null };
    pl.play = function (buf, url, vol) { a.volume = vol; a.src = url; return a.play(); };
    pl.stop = function () { a.pause(); };
    pl.setVolume = function (v) { a.volume = v; };
    pl.onended = function (f) { pl.ended = f; };
    a.addEventListener("ended", function () { if (pl.ended) pl.ended(); });
    return pl;
  }
  function stopAll() { if (L.player) L.player.stop(); if (L.fb && L.fb !== L.player) L.fb.stop(); }
  L.player = actx ? (L.wa = makeWA()) : (L.fb = makeFB());

  function key(ch, i) { return [L.slug, ch, i, L.state.voice, L.state.speed, L.state.auto_names ? 1 : 0].join("|"); }
  function audioUrl(ch, i) {
    return "/api/projects/" + encodeURIComponent(L.slug) + "/listen/audio?ch=" + ch + "&i=" + i + "&voice=" + encodeURIComponent(L.state.voice) +
      "&speed=" + L.state.speed + "&auto=" + (L.state.auto_names ? 1 : 0);
  }
  function evictKey(k) {
    if (L.cache[k]) {
      L.cache[k].then(function (u) { if (u && u.url) URL.revokeObjectURL(u.url); }, function () {});
      delete L.cache[k];
    }
    var idx = L.cacheOrder.indexOf(k);
    if (idx >= 0) L.cacheOrder.splice(idx, 1);
  }
  function getAudio(ch, i) {
    var k = key(ch, i);
    if (!L.cache[k]) {
      L.cache[k] = fetch(audioUrl(ch, i)).then(function (r) {
        if (!r.ok) return r.json().catch(function () { return {}; }).then(function (j) { throw new Error(j.error || ("speech failed (HTTP " + r.status + ")")); });
        return r.arrayBuffer();
      }).then(function (ab) {
        var url = URL.createObjectURL(new Blob([ab], { type: "audio/wav" }));
        if (!actx) return { url: url, buf: null };
        return decode(ab.slice(0)).then(function (buf) { return { url: url, buf: buf }; }, function () { return { url: url, buf: null }; });
      });
      L.cacheOrder.push(k);
      L.cache[k].catch(function () { evictKey(k); });
      while (L.cacheOrder.length > CACHE_MAX) {
        var oldest = L.cacheOrder[0];
        if (oldest === k) break;
        evictKey(oldest);
      }
    } else {
      var pos = L.cacheOrder.indexOf(k);
      if (pos >= 0) { L.cacheOrder.splice(pos, 1); L.cacheOrder.push(k); }
    }
    return L.cache[k];
  }
  function dropCache() {
    Object.keys(L.cache).forEach(function (k) { L.cache[k].then(function (u) { if (u && u.url) URL.revokeObjectURL(u.url); }, function () {}); });
    L.cache = {};
    L.cacheOrder = [];
  }
  function trimCache(ch, i) {
    Object.keys(L.cache).forEach(function (k) {
      var p = k.split("|"), c = parseInt(p[1], 10), j = parseInt(p[2], 10);
      if (c !== ch && c !== nextChNum(ch) || (c === ch && j < i - 2)) evictKey(k);
    });
  }
  function loadChapter(n) {
    if (!L.chCache[n]) {
      L.chCache[n] = jget("/api/projects/" + encodeURIComponent(L.slug) + "/listen/chapter/" + n).then(function (j) {
        if (!j.ok) throw new Error(j.error || "could not load chapter");
        return j;
      });
      L.chCache[n].catch(function () { delete L.chCache[n]; });
    }
    return L.chCache[n];
  }
  function idxOf(n) { for (var k = 0; k < L.chapters.length; k++) if (L.chapters[k].num === n) return k; return -1; }
  function nextChNum(n) { var k = idxOf(n); return k >= 0 && k + 1 < L.chapters.length ? L.chapters[k + 1].num : null; }
  function prevChNum(n) { var k = idxOf(n); return k > 0 ? L.chapters[k - 1].num : null; }

  function info(msg) { $("lsInfo").textContent = msg; }
  function saveState() {
    clearTimeout(L.saveT);
    L.saveT = setTimeout(function () {
      if (!L.slug) return;
      jpost("/api/projects/" + encodeURIComponent(L.slug) + "/listen/state", { ch: L.ch, i: L.i, voice: L.state.voice, speed: L.state.speed, volume: L.state.volume, auto_names: L.state.auto_names, pause: pauseVal() });
    }, 400);
  }
  function renderList() {
    var q = ($("lsSearch").value || "").toLowerCase();
    var last = L.state && L.state.ch;
    $("lsList").innerHTML = L.chapters.filter(function (c) { return !q || (c.num + " " + c.title).toLowerCase().indexOf(q) >= 0; }).map(function (c) {
      return "<div class='ch lsch" + (c.num === L.ch ? " sel" : "") + (c.num === last ? " last" : "") + "' data-n='" + c.num + "'><span class='n'>" + c.num + "</span><span class='t'>" + esc(c.title) + "</span></div>";
    }).join("") || "<div class='muted' style='padding:10px'>" + (L.original ? "No chapters." : "No polished chapters yet.") + "</div>";
    $("lsCount").textContent = L.chapters.length + (L.original ? " chapter(s), original text" : " polished chapter(s)");
  }
  function renderText() {
    $("lsText").innerHTML = L.paras.map(function (p, k) { return "<p data-i='" + k + "' class='" + (k === 0 ? "head" : "") + "'>" + esc(p) + "</p>"; }).join("");
    mark(true);
  }
  function mark(jump) {
    var ps = $("lsText").children;
    for (var k = 0; k < ps.length; k++) ps[k].classList.toggle("cur", k === L.i);
    var cur = ps[L.i];
    if (cur) cur.scrollIntoView({ block: "center", behavior: jump ? "auto" : "smooth" });
    var c = L.chapters[idxOf(L.ch)];
    info((c ? "Chapter " + c.num + ": " + c.title : "") + "  \u2014  paragraph " + (L.i + 1) + " of " + L.paras.length + (L.playing ? "" : "  (paused)"));
  }

  // ---- 1.5.7: sleep timer (never remembered between sessions; always starts Off)
  var SL = { mode: "off", left: 0, since: 0, running: false, due: false, fade: 1, stopMsg: "" };
  function slLeft() { if (SL.mode !== "time") return Infinity; return Math.max(0, SL.left - (SL.running ? Date.now() - SL.since : 0)); }
  function slRun() { if (SL.mode === "time" && !SL.running && L.playing) { SL.since = Date.now(); SL.running = true; } }
  function slFreeze() { if (SL.running) { SL.left = slLeft(); SL.running = false; } }
  function slOutVol() { return (L.state ? L.state.volume : 0.9) * SL.fade; }
  function slApplyVol() { var v = slOutVol(); if (L.wa) L.wa.setVolume(v); if (L.fb) L.fb.setVolume(v); }
  function slShow() {
    var el = $("lsSleepLeft"); if (!el) return;
    if (SL.mode === "end") { el.textContent = "after this chapter"; return; }
    if (SL.mode !== "time") { el.textContent = ""; return; }
    var s = Math.ceil(slLeft() / 1000);
    el.textContent = Math.floor(s / 60) + ":" + (s % 60 < 10 ? "0" : "") + (s % 60);
  }
  function slCancel() { SL.mode = "off"; SL.running = false; SL.due = false; SL.fade = 1; if ($("lsSleep")) $("lsSleep").value = "off"; slApplyVol(); slShow(); }
  // Called when a paragraph has finished (from onClipEnded). True = the sleep timer stopped playback here.
  function slAfterPara() {
    var last = L.i + 1 >= L.paras.length;
    if (SL.mode === "time" && (SL.due || slLeft() <= 0)) SL.due = true;
    var stop = (SL.mode === "end" && last) || (SL.mode === "time" && SL.due);
    if (!stop) return false;
    setPlaying(false);
    slCancel();
    SL.stopMsg = "Sleep timer: stopped here. Press Play to go on.";
    if (!last) { L.i++; mark(false); saveState(); info(SL.stopMsg); SL.stopMsg = ""; return true; }
    var nx = nextChNum(L.ch);
    if (nx != null) openCh(nx, 0, false).then(function () { if (SL.stopMsg) { info(SL.stopMsg); SL.stopMsg = ""; } });
    else { mark(false); saveState(); info(SL.stopMsg); SL.stopMsg = ""; }
    return true;
  }
  function slTick() {
    if (SL.mode !== "time") return;
    var left = slLeft();
    if (left <= 0) { SL.due = true; if (SL.fade !== 0.3) { SL.fade = 0.3; slApplyVol(); } }
    else if (left < 30000) { SL.fade = 0.3 + 0.7 * (left / 30000); slApplyVol(); }
    else if (SL.fade !== 1) { SL.fade = 1; slApplyVol(); }
    // time ran out during the pause between paragraphs: that paragraph is already finished, so stop now
    if (SL.due && L.playing && L.gapT) slAfterPara();
    slShow();
  }
  setInterval(slTick, 500);
  function clearTimers() { clearTimeout(L.gapT); clearTimeout(L.endT); L.gapT = L.endT = null; }
  function openCh(n, i, keepPlaying) {
    L.token++;
    clearTimers();
    var t = L.token;
    stopAll();
    return loadChapter(n).then(function (j) {
      if (t !== L.token) return;
      L.ch = n; L.paras = j.paras; L.i = Math.max(0, Math.min(i || 0, L.paras.length - 1));
      var meta = L.chapters[idxOf(n)];
      L.curSig = (meta && meta.sig) || "";
      renderList(); renderText(); saveState();
      if (keepPlaying && L.playing) playCurrent();
      else if (SL.stopMsg) { info(SL.stopMsg); SL.stopMsg = ""; }
    }).catch(function (e) { info(e.message); });
  }
  function prefetch() {
    var t = L.token, ch = L.ch, i = L.i, chain = Promise.resolve(), want = [];
    for (var k = 1; k <= 2; k++) if (i + k < L.paras.length) want.push([ch, i + k]);
    var nx = nextChNum(ch);
    if (nx != null && L.paras.length - i <= 3) {
      loadChapter(nx).catch(function () {});
      want.push([nx, 0]);
    }
    want.forEach(function (w) {
      chain = chain.then(function () {
        if (t !== L.token || !L.playing) return;
        return getAudio(w[0], w[1]).catch(function () {});
      });
    });
    trimCache(ch, i);
  }
  function playCurrent() {
    L.token++;
    var t = L.token, ch = L.ch, i = L.i;
    mark(false);
    saveState();
    info("Preparing speech\u2026");
    getAudio(ch, i).then(function (a) {
      if (t !== L.token || !L.playing) return;
      mark(false);
      var pl;
      if (actx && a.buf) { pl = L.wa || (L.wa = makeWA()); }
      else { pl = L.fb || (L.fb = makeFB()); }
      pl.onended(function () { onClipEnded(pl); });
      if (L.player && L.player !== pl) L.player.stop();
      L.player = pl;
      L.clipDone = -1;
      return Promise.resolve(pl.play(a.buf, a.url, slOutVol())).then(function () {
        if (t !== L.token) return;
        // safety net: if "ended" never arrives, move on after the clip length + 2 s
        if (a.buf) { clearTimeout(L.endT); L.endT = setTimeout(function () { if (t === L.token) onClipEnded(pl); }, a.buf.duration * 1000 + 2000); }
        prefetch();
      });
    }).catch(function (e) {
      if (t !== L.token) return;
      setPlaying(false);
      info("Could not speak this paragraph: " + e.message);
    });
  }
  function advance() {
    if (L.i + 1 < L.paras.length) { L.i++; playCurrent(); return; }
    var nx = nextChNum(L.ch);
    if (nx == null) { setPlaying(false); info(L.original ? "That was the last chapter." : "That was the last polished chapter. New chapters appear here as soon as they are polished."); return; }
    openCh(nx, 0, true);
  }
  function setPlaying(on) {
    L.playing = on;
    $("lsPlay").innerHTML = on ? "&#10074;&#10074; Pause" : "&#9654; Play";
    $("lsPlay").classList.toggle("playing", on);
    if (!on) { L.token++; clearTimers(); stopAll(); slFreeze(); } else slRun();
  }
  function pauseVal() { var p = L.state ? parseFloat(L.state.pause) : NaN; return isFinite(p) ? Math.max(0, Math.min(p, 1.5)) : 0.3; }
  function onClipEnded(pl) {
    if (pl !== L.player || !L.playing || L.clipDone === L.token) return;
    L.clipDone = L.token;
    clearTimeout(L.endT); L.endT = null;
    var t = L.token;
    // wait for the chosen pause before starting the next paragraph (the finished clip is left alone meanwhile)
    clearTimeout(L.gapT);
    L.gapT = setTimeout(function () { L.gapT = null; if (t === L.token && L.playing && !slAfterPara()) advance(); }, Math.round(pauseVal() * 1000));
    if (SL.mode === "time" && (SL.due || slLeft() <= 0)) { SL.due = true; }
  }

  function refreshList() {
    if (!L.slug) return Promise.resolve();
    return jget("/api/projects/" + encodeURIComponent(L.slug) + "/listen").then(function (j) {
      L.chapters = j.chapters || [];
      L.original = !!j.original; $("lsOrig").checked = L.original;
      if (!L.state) {
        L.state = j.state;
        $("lsVoice").value = L.state.voice; $("lsSpeed").value = L.state.speed; $("lsSpeedV").textContent = L.state.speed + "x";
        $("lsVol").value = L.state.volume; $("lsAuto").checked = !!L.state.auto_names;
        $("lsPause").value = pauseVal(); $("lsPauseV").textContent = pauseVal().toFixed(2) + " s";
      }
      if (!j.engine.ok) info(j.engine.error);
      renderList();
      if (L.ch != null) {
        var curC = L.chapters[idxOf(L.ch)];
        if (curC && L.curSig && curC.sig && curC.sig !== L.curSig) {
          var keepI = L.i, wasP = L.playing;
          dropCache(); delete L.chCache[L.ch];
          openCh(L.ch, keepI, wasP);
        }
      }
    });
  }
  function openProject(slug) {
    // unsaved name changes belong to the book that is closing: offer to keep them
    if (L.slug && slug !== L.slug && pronDirty()) {
      if (confirm("You have name pronunciation changes that are not saved yet.\n\nSave them for the book you are leaving?")) {
        jpost("/api/projects/" + encodeURIComponent(L.slug) + "/listen/pronunciation", { entries: collectPron() }).catch(function () {});
      }
    }
    setPlaying(false); dropCache(); slCancel();
    L.slug = slug || ""; L.state = null; L.ch = null; L.curSig = ""; L.paras = []; L.chCache = {}; $("lsText").innerHTML = "";
    $("lsPronRows").innerHTML = ""; PR.saved = "[]"; showDirty();
    if (!L.slug) { $("lsList").innerHTML = ""; info("Pick a book at the top, then press Play."); return; }
    if ($("lsPron").classList.contains("on")) loadPron();
    refreshList().then(function () {
      var st = L.state;
      var start = st.ch != null && idxOf(st.ch) >= 0 ? st.ch : (L.chapters[0] ? L.chapters[0].num : null);
      if (start != null) openCh(start, st.ch === start ? st.i : 0, false).then(function () { if (L.ch) { var el = $("lsList").querySelector(".sel"); if (el) el.scrollIntoView({ block: "center" }); } });
      else info("No polished chapters yet. Start polishing, and they will appear here.");
    }).catch(function (e) { info(e.message); });
  }

  // ---- controls
  // 1.4.0: per-book "Read the original text (no polishing)"; reopens the same chapter from the other text
  function reloadSource() {
    if (!L.slug) return;
    var keep = L.ch, keepI = L.i, wasPlaying = L.playing;
    setPlaying(false); dropCache(); L.chCache = {}; L.curSig = "";
    refreshList().then(function () {
      var n = keep != null && idxOf(keep) >= 0 ? keep : (L.chapters[0] ? L.chapters[0].num : null);
      if (n != null) {
        if (wasPlaying) setPlaying(true);
        openCh(n, n === keep ? keepI : 0, wasPlaying);
      } else { L.ch = null; L.paras = []; $("lsText").innerHTML = ""; info("No polished chapters yet. Turn on \"Read the original text\" to hear the book unpolished."); }
    }).catch(function (e) { info(e.message); });
  }
  window.NPListenReload = reloadSource;
  $("lsOrig").onchange = function () {
    if (!L.slug) { this.checked = false; return; }
    jpost("/api/projects/" + encodeURIComponent(L.slug) + "/listen/source", { original: this.checked }).then(reloadSource).catch(function (e) { info(e.message); });
  };
  $("lsPlay").onclick = function () {
    if (!L.slug || L.ch == null) return;
    if (L.playing) { setPlaying(false); mark(false); saveState(); return; }
    setPlaying(true); playCurrent();
  };
  $("lsNextP").onclick = function () { if (L.ch == null) return; if (L.i + 1 < L.paras.length) { L.i++; L.playing ? playCurrent() : (mark(false), saveState()); } else { var n = nextChNum(L.ch); if (n != null) openCh(n, 0, true); } };
  $("lsPrevP").onclick = function () { if (L.ch == null) return; if (L.i > 0) { L.i--; L.playing ? playCurrent() : (mark(false), saveState()); } else { var n = prevChNum(L.ch); if (n != null) loadChapter(n).then(function (j) { openCh(n, j.paras.length - 1, true); }); } };
  $("lsNextCh").onclick = function () { var n = L.ch != null && nextChNum(L.ch); if (n != null && n !== false) openCh(n, 0, true); };
  $("lsPrevCh").onclick = function () { if (L.ch == null) return; if (L.i > 2) { openCh(L.ch, 0, true); return; } var n = prevChNum(L.ch); if (n != null) openCh(n, 0, true); };
  $("lsText").onclick = function (ev) { var p = ev.target.closest("p"); if (!p) return; L.i = parseInt(p.dataset.i, 10); if (L.playing) playCurrent(); else { setPlaying(true); playCurrent(); } };
  $("lsList").onclick = function (ev) { var d = ev.target.closest(".ch"); if (d && d.dataset.n) openCh(parseInt(d.dataset.n, 10), 0, true); };
  $("lsSearch").oninput = renderList;
  $("lsVoice").onchange = function () { L.state.voice = this.value; dropCache(); saveState(); if (L.playing) playCurrent(); };
  $("lsSpeed").oninput = function () { $("lsSpeedV").textContent = this.value + "x"; };
  $("lsSpeed").onchange = function () { L.state.speed = parseFloat(this.value); dropCache(); saveState(); if (L.playing) playCurrent(); };
  $("lsVol").oninput = function () { L.state.volume = parseFloat(this.value); slApplyVol(); saveState(); };
  $("lsSleep").onchange = function () {
    var v = this.value;
    SL.running = false; SL.due = false; SL.fade = 1; slApplyVol();
    if (v === "end") SL.mode = "end";
    else if (v === "off") SL.mode = "off";
    else { SL.mode = "time"; SL.left = parseInt(v, 10) * 60000; slRun(); }
    slShow();
  };
  $("lsPause").oninput = function () { if (!L.state) return; L.state.pause = parseFloat(this.value); $("lsPauseV").textContent = pauseVal().toFixed(2) + " s"; saveState(); };
  $("lsAuto").onchange = function () { L.state.auto_names = this.checked; dropCache(); saveState(); };
  document.addEventListener("keydown", function (ev) {
    if (!page.classList.contains("on") || /INPUT|TEXTAREA|SELECT/.test(ev.target.tagName)) return;
    if (ev.code === "Space") { ev.preventDefault(); $("lsPlay").click(); }
    else if (ev.code === "ArrowRight") $("lsNextP").click();
    else if (ev.code === "ArrowLeft") $("lsPrevP").click();
  });

  // ---- pronunciation list
  // Rows that differ from what is saved are marked (yellow ● and outline) and a hint is shown next to Save.
  // Try saves first, so what you hear is what the reader will say. Leaving the page, closing the panel or switching book asks first.
  function pronRow(e, isNew) {
    var tr = document.createElement("tr");
    tr.dataset.on = e.name || ""; tr.dataset.os = e.say || ""; tr.dataset.isnew = isNew ? "1" : "";
    tr.dataset.src = e.source === "auto" ? "auto" : "manual";
    tr.innerHTML = "<td class='udot' title='Changed, not saved yet'>&#9679;</td><td><input data-k='name' value='" + esc(e.name) + "'></td><td><input data-k='say' value='" + esc(e.say) + "'></td>" +
      "<td><button class='try' title='Save, then say this name inside a short sentence'>Try</button></td><td><button class='del' title='Remove'>&#10005;</button></td>";
    tr.querySelector(".del").onclick = function () { tr.remove(); showDirty(); };
    [].forEach.call(tr.querySelectorAll("input"), function (inp) {
      inp.addEventListener("input", function () { tr.dataset.src = "manual"; showDirty(); });
    });
    tr.querySelector(".try").onclick = function () { tryRow(tr); };
    return tr;
  }
  function collectPron() {
    return [].map.call($("lsPronRows").children, function (tr) {
      var o = { name: tr.querySelector("[data-k=name]").value.trim(), say: tr.querySelector("[data-k=say]").value.trim() };
      if (tr.dataset.src === "auto") o.source = "auto";
      return o;
    }).filter(function (e) { return e.name; });
  }
  function pronDirty() { return JSON.stringify(collectPron()) !== PR.saved; }
  function showDirty() {
    [].forEach.call($("lsPronRows").children, function (tr) {
      var n = tr.querySelector("[data-k=name]").value.trim(), s = tr.querySelector("[data-k=say]").value.trim();
      tr.classList.toggle("dirty", tr.dataset.isnew ? !!n : (n !== tr.dataset.on || s !== tr.dataset.os));
    });
    var d = pronDirty();
    PR.dirty = d;
    $("lsPronHint").textContent = d ? "\u25CF Unsaved changes \u2014 press Save pronunciation (Try also saves)." : "";
    $("lsPronSave").classList.toggle("unsaved", d);
    $("lsPronRevert").style.display = d ? "" : "none";
    return d;
  }
  function renderPron(entries) {
    var tb = $("lsPronRows"); tb.innerHTML = "";
    (entries || []).forEach(function (e) { tb.appendChild(pronRow(e, false)); });
    PR.saved = JSON.stringify(collectPron());
    showDirty();
  }
  function loadPron() {
    if (!L.slug) return Promise.resolve();
    return jget("/api/projects/" + encodeURIComponent(L.slug) + "/listen/pronunciation").then(function (j) {
      L.auto = j.auto || [];
      renderPron(j.entries || []);
    });
  }
  // Saves the whole list. quiet = no restart of the paragraph that is playing. Resolves true if saved.
  function savePron(quiet) {
    var entries = collectPron(), seen = {}, dup = null;
    entries.forEach(function (e) { var k = e.name.toLowerCase(); if (seen[k]) dup = e.name; seen[k] = 1; });
    return jpost("/api/projects/" + encodeURIComponent(L.slug) + "/listen/pronunciation", { entries: entries }).then(function (j) {
      if (!j.ok) throw new Error(j.error || "save failed");
      renderPron(j.entries); dropCache();
      info("Pronunciation saved (" + j.entries.length + " names)." + (dup ? " The name " + dup + " was listed twice; the lower row was kept." : ""));
      if (!quiet && L.playing) playCurrent();
      return true;
    }).catch(function (e) { info("Could not save the pronunciation: " + e.message); return false; });
  }
  function tryRow(tr) {
    var name = tr.querySelector("[data-k=name]").value.trim(), say = tr.querySelector("[data-k=say]").value.trim();
    if (!name) { info("Type the name as it is written in the book first, then how it should sound."); return; }
    if (!L.slug) { info("Pick a book first."); return; }
    var body = { slug: L.slug, name: name, say: say, auto: L.state ? !!L.state.auto_names : true, voice: L.state ? L.state.voice : "", speed: L.state ? L.state.speed : 1 };
    var saved = pronDirty() ? savePron(true) : Promise.resolve(true);
    saved.then(function (ok) {
      if (!ok) return;
      return fetch("/api/listen/preview", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then(function (r) {
        if (!r.ok) throw new Error("preview failed");
        var spoken = r.headers.get("X-Spoken-Text"), spelled = r.headers.get("X-Spelled-Out");
        spoken = spoken ? decodeURIComponent(spoken) : ""; spelled = spelled ? decodeURIComponent(spelled) : "";
        return r.blob().then(function (b) {
          var burl = URL.createObjectURL(b);
          var a = new Audio(burl); a.volume = L.state ? L.state.volume : 0.9;
          a.onended = a.onerror = function () { URL.revokeObjectURL(burl); };
          a.play();
          info((spelled ? "Warning: \u201C" + spelled + "\u201D would be read letter by letter, try another spelling.  " : "") + "Saved. Spoken as: \u201C" + spoken + "\u201D");
        });
      });
    }).catch(function (e) { info(e.message); });
  }
  $("lsPronBtn").onclick = function () {
    var on = !$("lsPron").classList.contains("on");
    if (!on && showDirty()) {
      if (!confirm("You have name changes that are not saved yet.\n\nPress OK to save them and close, or Cancel to keep editing.")) return;
      savePron().then(function (ok) { if (ok) $("lsPron").classList.remove("on"); });
      return;
    }
    $("lsPron").classList.toggle("on", on); if (on) loadPron();
  };
  $("lsPronAdd").onclick = function () { var tr = pronRow({ name: "", say: "" }, true); $("lsPronRows").appendChild(tr); showDirty(); tr.querySelector("input").focus(); };
  $("lsPronSuggest").onclick = function () {
    var have = {}; collectPron().forEach(function (e) { have[e.name.toLowerCase()] = 1; });
    var added = 0;
    L.auto.forEach(function (e) { if (!have[e.name.toLowerCase()]) { $("lsPronRows").appendChild(pronRow({ name: e.name, say: e.say, source: "auto" }, true)); added++; } });
    showDirty();
    info(added ? "Added " + added + " name(s). Press Try to hear them, fix any that sound wrong, then Save." : "No new glossary names to add.");
  };
  $("lsPronClean").onclick = function () {
    if (!L.slug) return;
    var prep = pronDirty() ? savePron(true) : Promise.resolve(true);
    prep.then(function (ok) {
      if (!ok) return;
      return jpost("/api/projects/" + encodeURIComponent(L.slug) + "/listen/pronunciation/clean", {}).then(function (j) {
        if (!j.ok) throw new Error(j.error || "clean failed");
        renderPron(j.entries || []);
        dropCache();
        var rem = j.removed || [], flg = j.flagged || [];
        var msg = rem.length ? ("Removed " + rem.length + " stale auto-suggested row(s).") : "No stale auto-suggested rows found.";
        if (flg.length) {
          var sample = flg.slice(0, 6).map(function (x) { return x.name + " (" + x.reason + ")"; }).join(", ");
          msg += " Kept all manual rows; review: " + sample + (flg.length > 6 ? " (+" + (flg.length - 6) + " more)" : "") + ".";
        }
        info(msg);
      });
    }).catch(function (e) { info("Could not clean pronunciation list: " + e.message); });
  };
  $("lsPronSave").onclick = function () { if (L.slug) savePron(); };
  $("lsPronRevert").onclick = function () { if (confirm("Throw away the changes that are not saved yet?")) loadPron(); };
  window.addEventListener("beforeunload", function (ev) {
    if (L.slug && pronDirty()) { ev.preventDefault(); ev.returnValue = ""; return ""; }
  });

  // ---- wiring to the main page
  jget("/api/listen/status").then(function (j) {
    $("lsVoice").innerHTML = (j.voices || []).map(function (v) { return "<option value='" + esc(v.id) + "'>" + esc(v.label) + "</option>"; }).join("");
    if (L.state) $("lsVoice").value = L.state.voice;
  });
  var proj = $("project");
  proj.addEventListener("change", function () { openProject(proj.value); });
  var seen = proj.value;
  setInterval(function () {
    if (proj.value !== seen) { seen = proj.value; if (seen !== L.slug) openProject(seen); }
    if (L.slug && page.classList.contains("on")) refreshList().catch(function () {});
  }, 15000);
  setTimeout(function () { seen = proj.value; if (seen) openProject(seen); }, 1200);
  [].forEach.call(document.querySelectorAll(".tab"), function (t) {
    t.addEventListener("click", function () { if (t.dataset.tab === "listen-page") { if (proj.value && proj.value !== L.slug) openProject(proj.value); else refreshList().then(function () { mark(true); }).catch(function () {}); } });
  });
})();
