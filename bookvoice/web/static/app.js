"use strict";

/* ---------- state ---------- */
const S = {
  bid: null, book: null,
  ch: -1, doc: null,        // the PLAYING chapter (transport bar)
  viewCh: null, viewDoc: null, viewAnn: {},  // the chapter shown in the reader
  ann: {},          // i -> {speaker, emotion, energy} for the playing chapter
  cast: null,
  cursor: 0,
  started: false, paused: true,
  playToken: 0,
  blobs: new Map(), // "ch:i" -> objectURL
  speakers: null,
  lastUserScroll: 0,
  volume: 1.0,
  mic: false,       // broadcast through the server's virtual mic
  version: null,    // server static version, for self-updating
  furthest: null,   // {chapter, segment} last contiguously-read line
};
const SPEEDS = [0.75, 0.85, 1.0, 1.15, 1.3, 1.5];
const audio = new Audio();
audio.preload = "auto";
audio.preservesPitch = true;
S.speed = +(localStorage.getItem("bv_speed") || 1.0);
S.gap = +(localStorage.getItem("bv_gap") || 0);
// Highlight style: "classic" (accent bg), "solid" (accent bg, forced dark
// text), "soft" (translucent bg, speaker colors stay visible).
S.hl = localStorage.getItem("bv_hl") || "solid";
document.documentElement.dataset.hl = S.hl;
let audioResolve = null;
let sse = null;

const $ = (id) => document.getElementById(id);
const EMOTIONS = ["neutral", "happy", "sad", "angry", "annoyed", "fearful",
                  "surprised", "calm", "disgusted", "whispering", "shouting"];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (e) {}
    const err = new Error(msg); err.status = r.status; throw err;
  }
  const ct = r.headers.get("Content-Type") || "";
  return ct.includes("json") ? r.json() : r;
}
const post = (path, body) => api(path, {
  method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body || {}),
});

function speakerColor(name) {
  let h = 5381;
  for (const c of name) h = ((h * 33) ^ c.codePointAt(0)) >>> 0;
  return `hsl(${h % 360} 65% 68%)`;
}
const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;");

function colorFor(name) {
  const entry = name === "Narrator" ? S.cast?.narrator : S.cast?.characters?.[name];
  if (entry && entry.color) return entry.color;
  return name === "Narrator" ? "" : speakerColor(name);
}

/* ---------- persistent audio cache (IndexedDB: works in the APK too) ---------- */
const idb = {
  db: null, puts: 0,
  open() {
    return new Promise((res) => {
      let r;
      try { r = indexedDB.open("ponybook-audio", 1); } catch (e) { return res(); }
      r.onupgradeneeded = () => r.result.createObjectStore("audio");
      r.onsuccess = () => { idb.db = r.result; res(); };
      r.onerror = () => res();
    });
  },
  _store(mode) { return idb.db.transaction("audio", mode).objectStore("audio"); },
  get(key) {
    return new Promise((res) => {
      if (!idb.db) return res(null);
      try {
        const r = idb._store("readonly").get(key);
        r.onsuccess = () => res(r.result || null);
        r.onerror = () => res(null);
      } catch (e) { res(null); }
    });
  },
  put(key, buf) {
    if (!idb.db) return;
    try { idb._store("readwrite").put({ t: Date.now(), buf }, key); } catch (e) {}
    if (++idb.puts % 50 === 0) idb.prune();
  },
  del(key) {
    if (!idb.db) return;
    try { idb._store("readwrite").delete(key); } catch (e) {}
  },
  clearBook(bid) {
    if (!idb.db) return;
    try {
      const st = idb._store("readwrite");
      st.getAllKeys().onsuccess = (e) => {
        for (const k of e.target.result)
          if (String(k).startsWith(bid + ":")) st.delete(k);
      };
    } catch (e) {}
  },
  prune(cap = 500) {
    try {
      const st = idb._store("readwrite");
      const rows = [];
      st.openCursor().onsuccess = (e) => {
        const c = e.target.result;
        if (c) { rows.push([c.key, c.value.t || 0]); c.continue(); return; }
        if (rows.length <= cap) return;
        rows.sort((a, b) => a[1] - b[1]);
        const st2 = idb._store("readwrite");
        for (const [k] of rows.slice(0, rows.length - cap)) st2.delete(k);
      };
    } catch (e) {}
  },
};
idb.open();

/* ---------- library ---------- */
async function showLibrary() {
  stopPlayback();
  if (sse) { sse.close(); sse = null; }
  S.bid = null;
  S.viewCh = null; S.viewDoc = null; S.viewAnn = {};
  renderIdleRow().catch(() => {});
  if (location.hash) history.replaceState(null, "", location.pathname);
  $("readerScreen").hidden = true;
  $("library").hidden = false;
  const books = await api("/api/books");
  renderContinueCard().catch(() => {});
  const list = $("book-list");
  list.innerHTML = "";
  for (const b of books) {
    const card = document.createElement("div");
    card.className = "book-card";
    card.dataset.bid = b.id;
    const main = document.createElement("div");
    main.className = "bc-main";
    card.appendChild(main);
    fillBookCard(card, b);
    card.onclick = () => openBook(b.id);
    card.appendChild(m4bChip(b));
    list.appendChild(card);
  }
  if (!books.length) $("lib-status").textContent = "No books yet. Import one above.";
}

const fmtN = (n) => (+n).toLocaleString("en-US");
const fmtDur = (sec) => sec >= 5400 ? (sec / 3600).toFixed(1) + " h"
                                    : Math.max(1, Math.round(sec / 60)) + " min";

function fillBookCard(card, b) {
  const main = card.querySelector(".bc-main");
  const st = b.stats;
  let sub = `${esc(b.author || b.source_type)} · ${b.chapters.length} chapters`;
  let bars = "", pstats = "";
  if (st && st.total_lines) {
    const pR = st.rendered_lines / st.total_lines;
    const pA = st.annotated_lines / st.total_lines;
    const pRead = st.read_lines / st.total_lines;
    sub += ` · ${fmtN(st.total_lines)} lines`;
    if (st.rendered_seconds > 30) sub += ` · ≈${fmtDur(st.rendered_seconds)} audio`;
    bars = `<div class="pbar" title="yellow = rendered, grey = annotated, white tick = how far you've read">
      <div class="pb-ann" style="width:${(pA * 100).toFixed(1)}%"></div>
      <div class="pb-ren" style="width:${(pR * 100).toFixed(1)}%"></div>
      ${st.read_lines ? `<div class="pb-read" style="left:${(pRead * 100).toFixed(1)}%"></div>` : ""}
    </div>`;
    const bits = [];
    if (st.rendered_lines >= st.total_lines) {
      bits.push("✓ fully rendered");
    } else {
      bits.push(`<b>${(pR * 100).toFixed(0)}%</b> rendered`);
      bits.push(`${fmtN(st.total_lines - st.rendered_lines)} lines left`);
      const chLeft = st.chapters_total - st.chapters_rendered;
      bits.push(`${chLeft} chapter${chLeft === 1 ? "" : "s"} to go`);
    }
    if (st.annotated_lines < st.total_lines)
      bits.push(`annotated ${fmtN(st.annotated_lines)}/${fmtN(st.total_lines)}`);
    if (st.read_lines)
      bits.push(`${(pRead * 100).toFixed(0)}% read`);
    pstats = `<div class="pstats">${bits.join(" · ")}</div>`;
  }
  main.innerHTML = `<div class="t">${esc(b.title)}</div>
    <div class="s">${sub}</div>${bars}${pstats}`;
}

async function refreshLibraryStats() {
  const books = await api("/api/books");
  for (const b of books) {
    const card = document.querySelector(`.book-card[data-bid="${b.id}"]`);
    if (!card) continue;
    fillBookCard(card, b);
    const chip = card.querySelector(".m4b-chip");
    if (chip && !chip.textContent.startsWith("⏳"))
      chip.textContent = b.m4b ? "🎧 M4B" : "🎧 make M4B";
  }
}

function m4bChip(b) {
  // Download the finished audiobook, or start baking one.
  const chip = document.createElement("button");
  chip.className = "btn small m4b-chip";
  chip.textContent = b.m4b ? "🎧 M4B" : "🎧 make M4B";
  chip.title = b.m4b
    ? "Download the whole book as a chaptered m4b audiobook"
    : "Stitch all rendered audio into a shareable m4b (needs the whole book rendered)";
  let timer = null;
  const poll = () => {
    timer = setInterval(async () => {
      try {
        const st = await api(`/api/book/${b.id}/export`);
        if (st.state === "building") {
          chip.textContent = "⏳ " + (st.detail || "building…");
        } else {
          clearInterval(timer); timer = null;
          chip.textContent = st.state === "ready" ? "🎧 M4B" : "⚠ " + (st.detail || "failed");
          chip.title = st.detail || chip.title;
        }
      } catch (e) { clearInterval(timer); timer = null; }
    }, 4000);
  };
  chip.onclick = async (e) => {
    e.stopPropagation();
    try {
      const st = await api(`/api/book/${b.id}/export`);
      if (st.state === "ready" || (b.m4b && st.state === "stale")) {
        location.href = `/api/book/${b.id}/export/download`;
        if (st.state === "stale") chip.title = "Audio changed since this build — tap 'make' later to refresh";
        return;
      }
      if (st.state !== "building") await post(`/api/book/${b.id}/export`);
      chip.textContent = "⏳ building…";
      if (!timer) poll();
    } catch (err) { chip.textContent = "⚠ " + err.message; }
  };
  return chip;
}

async function renderContinueCard() {
  const card = $("continue-card");
  const c = await api("/api/continue");
  if (!c || !c.book_id) { card.hidden = true; return; }
  card.hidden = false;
  card.className = "continue-card";
  card.innerHTML = `<div class="play">▶</div><div class="meta">
    <div class="t">Continue: ${esc(c.title)}</div>
    <div class="s">${esc(c.chapter_title)} · line ${c.segment + 1}/${c.n_segments}</div>
  </div>`;
  card.onclick = () => openBook(c.book_id, true);
}

async function renderIdleRow() {
  const row = $("idle-row");
  try {
    const st = await api("/api/idle");
    row.hidden = false;
    row.innerHTML = `<span>Idle pre-render: ${st.enabled
      ? esc(st.state + (st.detail ? " — " + st.detail : "")) : "off"}</span>
      <button class="btn small" id="idle-toggle">${st.enabled ? "Stop" : "Start"}</button>`;
    $("idle-toggle").onclick = async () => {
      await post("/api/idle", { enabled: !st.enabled });
      renderIdleRow();
    };
  } catch (e) { row.hidden = true; }
}

async function importSource(kind, payload) {
  $("lib-status").textContent = "Importing…";
  try {
    let res;
    if (kind === "url") res = await post("/api/import/url", { url: payload });
    else {
      const fd = new FormData();
      fd.append("file", payload);
      res = await api("/api/import/file", { method: "POST", body: fd });
    }
    $("lib-status").textContent = "";
    openBook(res.book_id);
  } catch (e) {
    $("lib-status").textContent = "Import failed: " + e.message;
  }
}

/* ---------- book / chapters ---------- */
async function openBook(bid, autoplay = false) {
  S.bid = bid;
  S.viewCh = null; S.viewDoc = null; S.viewAnn = {};
  S.ch = -1; S.doc = null; S.ann = {};
  history.replaceState(null, "", `#book/${bid}`);
  const info = await api(`/api/book/${bid}`);
  S.book = info.book;
  S.furthest = info.furthest || null;
  S.volume = info.position.volume ?? 1.0;
  audio.volume = S.volume;
  $("volume").value = S.volume;
  $("library").hidden = true;
  $("readerScreen").hidden = false;
  $("book-title").textContent = S.book.title;
  renderChapterList();
  connectSSE();
  api(`/api/book/${bid}/casting`).then((c) => { S.cast = c; retintAll(); })
    .catch(() => {});
  // Open at the furthest naturally-read point; fall back to the raw cursor.
  const start = info.resume || info.position || {};
  const ch = Math.min(start.chapter || 0, S.book.chapters.length - 1);
  await loadChapter(ch, start.segment || 0, autoplay);
  updateFurthestBtn();
  setupMediaSession();
}

function renderChapterList() {
  const el = $("chapters");
  el.innerHTML = "";
  const sum = document.createElement("div");
  sum.id = "ch-summary";
  sum.innerHTML = `<div class="pbar"><div class="pb-ann"></div>
    <div class="pb-ren"></div></div><div class="pstats"></div>`;
  el.appendChild(sum);
  for (const c of S.book.chapters) {
    const row = document.createElement("div");
    row.className = "ch-row";
    row.dataset.idx = c.idx;
    row.innerHTML = `<span class="name">${esc(c.title)}</span>` +
      `<span class="rpct"></span><span class="dot"></span>`;
    // Chapter click only BROWSES: playback keeps going where it was.
    // Clicking a line inside the browsed chapter moves playback there.
    row.onclick = () => { viewChapter(c.idx); el.classList.remove("open"); };
    el.appendChild(row);
  }
  refreshBookStats().catch(() => {});
}

async function refreshBookStats() {
  if (S.bid === null) return;
  const st = await api(`/api/book/${S.bid}/stats`);
  const sum = $("ch-summary");
  if (!sum || !st.total_lines) return;
  const pR = st.rendered_lines / st.total_lines;
  const pA = st.annotated_lines / st.total_lines;
  sum.querySelector(".pb-ren").style.width = (pR * 100).toFixed(1) + "%";
  sum.querySelector(".pb-ann").style.width = (pA * 100).toFixed(1) + "%";
  sum.querySelector(".pstats").innerHTML =
    st.rendered_lines >= st.total_lines
      ? `✓ fully rendered · ≈${fmtDur(st.rendered_seconds)}`
      : `<b>${(pR * 100).toFixed(0)}%</b> rendered · ` +
        `${fmtN(st.total_lines - st.rendered_lines)} lines left` +
        (st.rendered_seconds > 30 ? ` · ≈${fmtDur(st.rendered_seconds)}` : "");
  for (const c of st.chapters) {
    const cell = document.querySelector(`.ch-row[data-idx="${c.idx}"] .rpct`);
    if (!cell) continue;
    if (!c.annotated) cell.textContent = "";
    else if (c.rendered >= c.total) { cell.textContent = "✓"; cell.classList.add("done"); }
    else { cell.textContent = Math.floor(100 * c.rendered / c.total) + "%"; cell.classList.remove("done"); }
  }
}
function setChapterDot(idx, s) {
  const row = document.querySelector(`.ch-row[data-idx="${idx}"] .dot`);
  if (row) row.textContent = s;
}
function markChapterActive() {
  document.querySelectorAll(".ch-row").forEach((r) => {
    r.classList.toggle("active", +r.dataset.idx === S.ch);
    r.classList.toggle("viewing",
      +r.dataset.idx === S.viewCh && S.viewCh !== S.ch);
  });
}

async function loadChapter(idx, seg = 0, autoplay = false) {
  // Loads a chapter FOR PLAYBACK. The reader view follows along unless the
  // user is browsing a different chapter right now.
  const follow = S.viewCh === null || S.viewCh === S.ch;
  S.playToken++;
  audio.pause();
  if (audioResolve) { audioResolve(); audioResolve = null; }
  for (const url of S.blobs.values()) URL.revokeObjectURL(url);
  S.blobs.clear();
  const doc = await api(`/api/book/${S.bid}/chapter/${idx}`);
  S.ch = idx; S.doc = doc; S.ann = doc.annotations || {};
  S.cursor = Math.min(seg, doc.segments.length - 1);
  S.started = false; S.paused = true;
  if (follow || S.viewCh === idx) {
    S.viewCh = idx; S.viewDoc = doc; S.viewAnn = S.ann;
    renderChapter();
    highlight(S.cursor, false);
  }
  markChapterActive();
  updateLabels();
  updatePlayBtn();
  post(`/api/book/${S.bid}/cursor`, { ch: idx, seg: S.cursor, volume: S.volume }).catch(() => {});
  if (autoplay) playFrom(S.cursor);
}

async function viewChapter(idx) {
  // Browse a chapter in the reader without touching playback.
  if (idx === S.ch && S.doc) {
    S.viewCh = idx; S.viewDoc = S.doc; S.viewAnn = S.ann;
    renderChapter();
    markChapterActive();
    highlight(S.cursor, true);
    return;
  }
  const doc = await api(`/api/book/${S.bid}/chapter/${idx}?view=1`);
  S.viewCh = idx; S.viewDoc = doc; S.viewAnn = doc.annotations || {};
  renderChapter();
  markChapterActive();
  $("reader").scrollTop = 0;
}

function handleSegClick(i) {
  // A click on a line always means "play from here" — switching the playing
  // chapter when the user is browsing a different one.
  if (S.viewCh === S.ch) { seek(i); return; }
  loadChapter(S.viewCh, i, S.started && !S.paused);
}

function renderChapter() {
  const el = $("reader");
  el.innerHTML = "";
  const h = document.createElement("h2");
  h.className = "ch-title";
  h.textContent = S.viewDoc.title;
  el.appendChild(h);
  const byPara = new Map();
  for (const s of S.viewDoc.segments) {
    if (!byPara.has(s.para)) byPara.set(s.para, []);
    byPara.get(s.para).push(s);
  }
  S.viewDoc.paragraphs.forEach((text, pi) => {
    const p = document.createElement("p");
    const segs = (byPara.get(pi) || []).sort((a, b) => a.start - b.start);
    let off = 0;
    for (const s of segs) {
      if (s.start > off) p.appendChild(document.createTextNode(text.slice(off, s.start)));
      const span = document.createElement("span");
      span.className = "seg";
      span.dataset.i = s.i;
      span.textContent = text.slice(s.start, s.end);
      span.onclick = () => handleSegClick(s.i);
      span.oncontextmenu = (e) => { e.preventDefault(); ctxMenu(s.i, e.clientX, e.clientY); };
      let lpTimer = null;
      span.addEventListener("touchstart", (e) => {
        lpTimer = setTimeout(() => {
          lpTimer = null;
          const t = e.touches[0];
          ctxMenu(s.i, t.clientX, t.clientY);
        }, 550);
      }, { passive: true });
      span.addEventListener("touchend", () => { if (lpTimer) clearTimeout(lpTimer); });
      span.addEventListener("touchmove", () => { if (lpTimer) clearTimeout(lpTimer); });
      p.appendChild(span);
      off = s.end;
    }
    if (off < text.length) p.appendChild(document.createTextNode(text.slice(off)));
    el.appendChild(p);
  });
  retintAll();
}

function segEl(i) { return document.querySelector(`.seg[data-i="${i}"]`); }

function tintSegment(i, a) {
  const el = segEl(i);
  if (!el) return;
  const st = a.strength != null ? ` ×${(+a.strength).toFixed(1)}` : "";
  el.title = `${a.speaker} · ${a.emotion} (${(+a.energy).toFixed(1)}${st})`;
  el.style.color = colorFor(a.speaker);
}

function retintAll() {
  if (!S.viewAnn) return;
  for (const [i, a] of Object.entries(S.viewAnn)) tintSegment(+i, a);
}

function highlight(i, scroll = true) {
  // The highlight belongs to the PLAYING chapter; while the user browses a
  // different one, the same line numbers exist there and must not light up.
  if (S.viewCh !== S.ch) return;
  document.querySelectorAll(".seg.current").forEach((e) => e.classList.remove("current"));
  const el = segEl(i);
  if (!el) return;
  el.classList.add("current");
  if (scroll && Date.now() - S.lastUserScroll > 3000)
    el.scrollIntoView({ block: "center", behavior: "smooth" });
}

function updateLabels() {
  const n = S.doc ? S.doc.segments.length : 0;
  $("pos-label").textContent = `Ch ${S.ch + 1} · ${Math.min(S.cursor + 1, n)}/${n}`;
  $("pos-label").title = S.viewCh !== S.ch
    ? "Playing another chapter — tap to jump back to it" : "";
  const a = S.ann[S.cursor];
  $("speaker-label").textContent = a ? `${a.speaker} · ${a.emotion}` : "";
  $("speaker-label").style.color = a ? colorFor(a.speaker) : "";
  if ("mediaSession" in navigator && S.book)
    navigator.mediaSession.metadata = new MediaMetadata({
      title: S.doc ? S.doc.title : S.book.title,
      artist: S.book.title, album: "Ponybook",
    });
}

/* ---------- playback ---------- */
function blobKey(ch, i) { return `${ch}:${i}`; }

function idbKey(ch, i) { return `${S.bid}:${ch}:${i}`; }

async function ensureBlob(ch, i) {
  const key = blobKey(ch, i);
  if (S.blobs.has(key)) return S.blobs.get(key);
  let buf = null;
  const rec = await idb.get(idbKey(ch, i));
  if (rec && rec.buf) buf = rec.buf;
  if (!buf) {
    const r = await api(`/api/book/${S.bid}/audio/${ch}/${i}`);
    buf = await r.arrayBuffer();
    idb.put(idbKey(ch, i), buf);
  }
  const url = URL.createObjectURL(new Blob([buf], { type: "audio/wav" }));
  S.blobs.set(key, url);
  if (S.blobs.size > 60) {
    const first = S.blobs.keys().next().value;
    URL.revokeObjectURL(S.blobs.get(first));
    S.blobs.delete(first);
  }
  return url;
}
function prefetch(ch, i) {
  for (let k = i; k < Math.min(i + 3, S.doc.segments.length); k++)
    ensureBlob(ch, k).catch(() => {});
}

function playUrl(url) {
  return new Promise((resolve) => {
    if (audioResolve) audioResolve();
    audioResolve = resolve;
    audio.src = url;
    audio.playbackRate = S.speed;
    audio.onended = () => { if (audioResolve === resolve) { audioResolve = null; resolve(); } };
    audio.onerror = audio.onended;
    audio.play().catch(() => {});
  });
}

async function playFrom(i) {
  const tok = ++S.playToken;
  S.started = true; S.paused = false;
  updatePlayBtn();
  while (tok === S.playToken) {
    if (i >= S.doc.segments.length) {
      if (S.ch + 1 < S.book.chapters.length) { loadChapter(S.ch + 1, 0, true); }
      else { S.started = false; S.paused = true; updatePlayBtn(); }
      return;
    }
    S.cursor = i;
    highlight(i);
    updateLabels();
    post(`/api/book/${S.bid}/cursor`, { ch: S.ch, seg: i, volume: S.volume }).catch(() => {});
    if (S.mic) {
      // Server-side playback into the virtual mic; the request blocks for
      // the duration of the segment.
      let res;
      try {
        $("spinner").hidden = false;
        res = await post(`/api/book/${S.bid}/mic/${S.ch}/${i}`, { volume: S.volume });
      } catch (e) {
        $("spinner").hidden = true;
        if (tok !== S.playToken) return;
        if (e.status === 422) { segEl(i)?.classList.add("failed"); i++; continue; }
        $("ann-status").textContent = "mic: " + e.message;
        await sleep(2000);
        continue;
      }
      $("spinner").hidden = true;
      if (tok !== S.playToken) return;
      if (!res.done) {
        // Interrupted (pause): wait, then replay this segment from the top.
        while (S.paused && tok === S.playToken) await sleep(120);
        if (tok !== S.playToken) return;
        continue;
      }
    } else {
      let url;
      try {
        $("spinner").hidden = false;
        url = await ensureBlob(S.ch, i);
      } catch (e) {
        $("spinner").hidden = true;
        if (tok !== S.playToken) return;
        if (e.status === 422) { segEl(i)?.classList.add("failed"); i++; continue; }
        $("ann-status").textContent = "audio: " + e.message;
        await sleep(2000);
        continue;
      }
      $("spinner").hidden = true;
      if (tok !== S.playToken) return;
      prefetch(S.ch, i + 1);
      await playUrl(url);
      if (tok !== S.playToken) return;
    }
    // The line finished naturally: advance the shared furthest-read mark.
    post(`/api/book/${S.bid}/played`, { ch: S.ch, seg: i })
      .then((r) => {
        if (r.furthest) { S.furthest = r.furthest; updateFurthestBtn(); }
      }).catch(() => {});
    while (S.paused && tok === S.playToken) await sleep(120);
    if (tok !== S.playToken) return;
    const cur = S.doc.segments[i], nxt = S.doc.segments[i + 1];
    const paraBreak = nxt && nxt.para !== cur.para;
    await sleep((paraBreak ? 350 : 100) + S.gap * 1000 * (paraBreak ? 1.5 : 1));
    i++;
  }
}

/* ---------- furthest-read ---------- */
function furthestNext() {
  // The first unread position: furthest + 1 in reading order.
  if (!S.furthest || !S.book) return null;
  let ch = S.furthest.chapter, seg = S.furthest.segment + 1;
  const metas = new Map(S.book.chapters.map((c) => [c.idx, c.n_segments]));
  while (metas.has(ch) && seg >= metas.get(ch)) { ch += 1; seg = 0; }
  if (!metas.has(ch)) {
    const last = S.book.chapters[S.book.chapters.length - 1];
    return { ch: last.idx, seg: Math.max(0, last.n_segments - 1) };
  }
  return { ch, seg };
}

const ACTIVITY_ICONS = { rendering: "⚙", exporting: "📦", waiting: "💤",
                         complete: "✅", starting: "⚙", off: "⏹" };

async function refreshActivity() {
  const el = $("activity-label");
  if (S.bid === null) { el.textContent = ""; return; }
  try {
    const a = await api("/api/activity");
    const icon = ACTIVITY_ICONS[a.state] || "⚙";
    el.textContent = a.detail
      ? `${icon} ${a.state}: ${a.detail}` : `${icon} ${a.state}`;
  } catch (e) { el.textContent = ""; }
}

function updateFurthestBtn() {
  const b = $("furthest-btn");
  const p = furthestNext();
  b.hidden = !p;
  if (p) b.title =
    `Continue from the furthest point read (Ch ${p.ch + 1}, line ${p.seg + 1})`;
}

function togglePlay() {
  if (!S.doc) return;
  if (!S.started) { playFrom(S.cursor); return; }
  S.paused = !S.paused;
  if (S.paused) {
    audio.pause();
    if (S.mic) post("/api/mic/stop").catch(() => {});
    savePosition();
  } else audio.play().catch(() => {});
  updatePlayBtn();
}
function savePosition() {
  if (S.bid === null || S.ch < 0) return;
  post(`/api/book/${S.bid}/cursor`,
       { ch: S.ch, seg: S.cursor, volume: S.volume }).catch(() => {});
}
function updatePlayBtn() {
  const playing = S.started && !S.paused;
  $("play-btn").textContent = playing ? "⏸" : "▶";
  if ("mediaSession" in navigator)
    navigator.mediaSession.playbackState = playing ? "playing" : "paused";
  if (window.AndroidBridge && AndroidBridge.onPlayState)
    try { AndroidBridge.onPlayState(playing); } catch (e) {}
}
function seek(i) {
  i = Math.max(0, Math.min(i, S.doc.segments.length - 1));
  const wasPlaying = S.started && !S.paused;
  S.playToken++;
  audio.pause();
  if (S.mic) post("/api/mic/stop").catch(() => {});
  if (audioResolve) { audioResolve(); audioResolve = null; }
  S.cursor = i;
  highlight(i);
  updateLabels();
  post(`/api/book/${S.bid}/cursor`, { ch: S.ch, seg: i, volume: S.volume }).catch(() => {});
  if (wasPlaying) playFrom(i);
  else { S.started = false; S.paused = true; updatePlayBtn(); }
}
async function regenerate(indices, ch = S.ch) {
  // New random takes for these segments; replay from the first one if it
  // covers the current line of the playing chapter.
  for (const i of indices) {
    await post(`/api/book/${S.bid}/rerender/${ch}/${i}`);
    S.blobs.delete(blobKey(ch, i));
    idb.del(idbKey(ch, i));
  }
  if (ch !== S.ch) return;
  if (indices.includes(S.cursor) && S.started && !S.paused) seek(indices[0]);
  else if (indices.includes(S.cursor)) S.cursor = indices[0];
}

function selectionSegment() {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed) return null;
  let node = sel.anchorNode;
  while (node && node.nodeType !== 1) node = node.parentNode;
  const span = node && node.closest ? node.closest(".seg") : null;
  return span ? +span.dataset.i : null;
}

function stopPlayback() {
  S.playToken++;
  audio.pause();
  if (S.mic) post("/api/mic/stop").catch(() => {});
  if (audioResolve) { audioResolve(); audioResolve = null; }
  S.started = false; S.paused = true;
}

/* ---------- SSE ---------- */
function connectSSE() {
  if (sse) sse.close();
  sse = new EventSource(`/api/book/${S.bid}/events`);
  sse.onmessage = (e) => {
    const ev = JSON.parse(e.data);
    if (ev.type === "lines") {
      if (ev.ch === S.ch) {
        for (const [i, a] of Object.entries(ev.lines)) {
          const old = S.ann[i];
          if (old && (old.speaker !== a.speaker || old.emotion !== a.emotion
                      || old.energy !== a.energy || old.strength !== a.strength)) {
            // The audio for an edited line is stale in the client caches.
            idb.del(idbKey(ev.ch, +i));
            S.blobs.delete(blobKey(ev.ch, +i));
          }
          S.ann[i] = a;
        }
        updateLabels();
      } else {
        for (const i of Object.keys(ev.lines)) idb.del(idbKey(ev.ch, +i));
      }
      if (ev.ch === S.viewCh) {
        for (const [i, a] of Object.entries(ev.lines)) {
          S.viewAnn[i] = a;
          tintSegment(+i, a);
        }
      }
    } else if (ev.type === "progress") {
      setChapterDot(ev.ch, "…");
      if (ev.ch === S.viewCh || ev.ch === S.ch)
        $("ann-status").textContent = `Annotating… ${ev.done}/${ev.total}`;
    } else if (ev.type === "ann_done") {
      setChapterDot(ev.ch, ev.failed ? "!" : "✓");
      if (ev.ch === S.viewCh || ev.ch === S.ch)
        $("ann-status").textContent = ev.failed ? "annotation fell back" : "";
    } else if (ev.type === "reannotate") {
      S.ann = {};
      S.viewAnn = {};
      idb.clearBook(S.bid);
      for (const dot of document.querySelectorAll(".ch-row .dot")) dot.textContent = "";
      loadChapter(S.ch, S.cursor, S.started && !S.paused);
      $("ann-status").textContent = "Re-annotating…";
    } else if (ev.type === "delivery") {
      idb.clearBook(S.bid);
      if (!$("delivery-modal").hidden) $("delivery-text").value = ev.text;
    } else if (ev.type === "furthest") {
      S.furthest = ev.furthest;
      updateFurthestBtn();
    } else if (ev.type === "casting") {
      S.cast = ev.casting;
      retintAll();
      updateLabels();
      if (!$("casting-modal").hidden) renderCastingRows();
    } else if (ev.type === "error") {
      $("ann-status").textContent = ev.message;
    }
  };
}

/* ---------- context menu ---------- */
function ctxMenu(i, x, y) {
  const menu = $("ctx-menu");
  const chars = ["Narrator", ...Object.keys(S.cast?.characters || {}).sort()];
  menu.innerHTML =
    `<div class="mh">Speaker</div>` +
    chars.map((c) => `<div class="mi" data-sp="${esc(c)}">${esc(c)}</div>`).join("") +
    `<hr><div class="mh">Emotion</div>` +
    EMOTIONS.map((em) => `<div class="mi" data-em="${em}">${em}</div>`).join("") +
    `<hr><div class="mi" data-play="1">▶ Play from here</div>` +
    `<div class="mi" data-rr="1">↻ Regenerate sentence</div>` +
    `<div class="mi" data-rrp="1">↻ Regenerate paragraph</div>` +
    `<div class="mi" data-mark="1">✓ Mark read up to here</div>`;
  menu.hidden = false;
  const rect = { w: menu.offsetWidth, h: menu.offsetHeight };
  menu.style.left = Math.min(x, innerWidth - rect.w - 8) + "px";
  menu.style.top = Math.min(y, innerHeight - rect.h - 8) + "px";
  menu.onclick = async (e) => {
    const t = e.target;
    menu.hidden = true;
    const vch = S.viewCh;
    try {
      if (t.dataset.sp) await post(`/api/book/${S.bid}/annotation/${vch}/${i}`, { speaker: t.dataset.sp });
      else if (t.dataset.em) await post(`/api/book/${S.bid}/annotation/${vch}/${i}`, { emotion: t.dataset.em });
      else if (t.dataset.play) handleSegClick(i);
      else if (t.dataset.rr) await regenerate([i], vch);
      else if (t.dataset.rrp) {
        const para = S.viewDoc.segments[i].para;
        await regenerate(
          S.viewDoc.segments.filter((s) => s.para === para).map((s) => s.i), vch);
      } else if (t.dataset.mark) {
        const r = await post(`/api/book/${S.bid}/progress`, { ch: vch, seg: i });
        S.furthest = r.furthest;
        updateFurthestBtn();
      }
    } catch (err) { $("ann-status").textContent = err.message; }
  };
}
document.addEventListener("click", (e) => {
  if (!$("ctx-menu").hidden && !$("ctx-menu").contains(e.target)) $("ctx-menu").hidden = true;
  if (!$("color-pop").hidden && !$("color-pop").contains(e.target)
      && !e.target.classList.contains("swatch")) $("color-pop").hidden = true;
});

/* ---------- casting modal ---------- */
async function openCasting() {
  if (!S.speakers) S.speakers = await api("/api/speakers");
  S.cast = await api(`/api/book/${S.bid}/casting`);
  renderCastingRows();
  showModal("casting-modal");
}

function castRow(name, entry, lines) {
  const row = document.createElement("div");
  row.className = "cast-row";
  const sel = document.createElement("select");
  for (const s of S.speakers) {
    const o = document.createElement("option");
    o.value = s.id;
    o.textContent = s.label || s.name;
    if (s.id === entry.voice_id) o.selected = true;
    sel.appendChild(o);
  }
  sel.onchange = () => post(`/api/book/${S.bid}/casting`,
    { name, voice_id: +sel.value }).catch(() => {});
  const st = document.createElement("input");
  st.type = "number"; st.min = 0; st.max = 2.3; st.step = 0.1;
  st.value = entry.strength_mult ?? 1.0;
  st.onchange = () => post(`/api/book/${S.bid}/casting`,
    { name, strength_mult: +st.value }).catch(() => {});
  const pv = document.createElement("button");
  pv.className = "btn small"; pv.textContent = "▶";
  pv.title = "Preview";
  pv.onclick = async () => {
    pv.disabled = true;
    try {
      const r = await api(`/api/preview/${sel.value}?strength=${st.value}`);
      new Audio(URL.createObjectURL(await r.blob())).play();
    } catch (e) { pv.title = e.message; }
    pv.disabled = false;
  };
  const nm = document.createElement("div");
  nm.className = "cname"; nm.textContent = name;
  nm.style.color = colorFor(name);
  const sw = document.createElement("button");
  sw.className = "swatch";
  sw.title = "Dialogue color";
  sw.style.background = colorFor(name) || "#555a68";
  sw.onclick = (e) => { e.stopPropagation(); colorPopover(sw, name); };
  const ln = document.createElement("div");
  ln.className = "lines"; ln.textContent = lines ? lines + " lines" : "";
  row.append(nm, ln, sw, sel, st, pv);
  return row;
}

const PRESET_COLORS = [
  "#e05f5f", "#e0824c", "#e6a83c", "#e6cc4a", "#b8d84f", "#7ed05e",
  "#4fc98b", "#3fc9c0", "#4fb8e0", "#5f8ce0", "#7d74e8", "#a06fe8",
  "#c45fe0", "#e05fb4", "#e05f85", "#d8d5cd",
];

function colorPopover(anchor, name) {
  const pop = $("color-pop");
  pop.innerHTML =
    `<div class="cp-grid">` +
    PRESET_COLORS.map((c) =>
      `<button class="cp-swatch" data-c="${c}" style="background:${c}"></button>`).join("") +
    `</div><div class="cp-row">` +
    `<input type="color" id="cp-custom" value="${colorFor(name) || "#d8d5cd"}" title="Custom color">` +
    `<div class="mi" data-auto="1">Auto</div></div>`;
  const r = anchor.getBoundingClientRect();
  pop.hidden = false;
  pop.style.left = Math.max(8, Math.min(r.left, innerWidth - pop.offsetWidth - 8)) + "px";
  pop.style.top = Math.min(r.bottom + 6, innerHeight - pop.offsetHeight - 8) + "px";
  const apply = async (color) => {
    pop.hidden = true;
    try { await post(`/api/book/${S.bid}/casting`, { name, color }); }
    catch (e) { $("ann-status").textContent = e.message; }
  };
  pop.onclick = (e) => {
    if (e.target.dataset.c) apply(e.target.dataset.c);
    else if (e.target.dataset.auto) apply(null);
  };
  pop.querySelector("#cp-custom").onchange = (e) => apply(e.target.value);
}

function renderCastingRows() {
  const box = $("casting-rows");
  box.innerHTML = "";
  box.appendChild(castRow("Narrator",
    { voice_id: S.cast.narrator.voice_id,
      strength_mult: S.cast.narrator.strength_mult },
    S.cast.line_counts?.Narrator));
  for (const name of Object.keys(S.cast.characters).sort())
    box.appendChild(castRow(name, S.cast.characters[name],
                            S.cast.line_counts?.[name]));
}

/* ---------- delivery modal ---------- */
async function openDelivery() {
  const d = await api(`/api/book/${S.bid}/delivery`);
  $("delivery-text").value = d.text || "";
  showModal("delivery-modal");
}
async function applyDelivery() {
  await post(`/api/book/${S.bid}/delivery`, { text: $("delivery-text").value });
  closeModals();
  // All cached audio for this book goes stale as lines re-annotate.
  for (const url of S.blobs.values()) URL.revokeObjectURL(url);
  S.blobs.clear();
  idb.clearBook(S.bid);
  $("ann-status").textContent = "Re-annotating with the new delivery…";
}

/* ---------- settings modal ---------- */
async function openSettings() {
  const s = await api("/api/settings");
  $("set-tts").value = s.tts_url;
  $("set-llm-base").value = s.llm.base_url;
  $("set-llm-key").value = "";
  $("set-llm-key").placeholder = s.llm.api_key ? "unchanged (set)" : "not set";
  $("set-llm-model").value = s.llm.model;
  $("set-prefetch").value = s.prefetch_segments;
  $("set-temp").value = s.audio_temperature;
  $("set-cache").value = s.cache_cap_mb;
  $("set-hl").value = S.hl;
  try {
    const idle = await api("/api/idle");
    $("set-idle").checked = !!idle.enabled;
  } catch (e) { $("set-idle").checked = true; }
  $("settings-status").textContent = "";
  showModal("settings-modal");
}
async function saveSettings() {
  const body = {
    tts_url: $("set-tts").value.trim().replace(/\/+$/, ""),
    llm: { base_url: $("set-llm-base").value.trim(), model: $("set-llm-model").value.trim() },
    prefetch_segments: +$("set-prefetch").value,
    audio_temperature: +$("set-temp").value,
    cache_cap_mb: +$("set-cache").value,
  };
  if ($("set-llm-key").value) body.llm.api_key = $("set-llm-key").value;
  S.hl = $("set-hl").value;
  localStorage.setItem("bv_hl", S.hl);
  document.documentElement.dataset.hl = S.hl;
  post("/api/idle", { enabled: $("set-idle").checked }).catch(() => {});
  await post("/api/settings", body);
  closeModals();
  if (S.bid) { const b = S.bid; const c = S.ch, cur = S.cursor; await openBook(b); await loadChapter(c, cur); }
}
async function testSettings() {
  $("settings-status").textContent = "testing…";
  try {
    const h = await api("/api/health");
    const tts = h.tts.status === "ok"
      ? `TTS ok (${h.tts.num_speakers} voices)` : `TTS: ${h.tts.status}`;
    $("settings-status").textContent =
      `${tts} · LLM ${h.llm_configured ? "configured" : "not configured (plain narration)"}`;
  } catch (e) { $("settings-status").textContent = e.message; }
}

function showModal(id) {
  $("modal-backdrop").hidden = false;
  document.querySelectorAll(".modal").forEach((m) => (m.hidden = true));
  $(id).hidden = false;
}
function closeModals() { $("modal-backdrop").hidden = true; }

/* ---------- media session ---------- */
function setupMediaSession() {
  if (!("mediaSession" in navigator)) return;
  navigator.mediaSession.setActionHandler("play", () => { if (S.paused) togglePlay(); });
  navigator.mediaSession.setActionHandler("pause", () => { if (!S.paused) togglePlay(); });
  navigator.mediaSession.setActionHandler("previoustrack", () => seek(S.cursor - 1));
  navigator.mediaSession.setActionHandler("nexttrack", () => seek(S.cursor + 1));
}

/* ---------- wiring ---------- */
window.addEventListener("DOMContentLoaded", () => {
  $("file-input").onchange = (e) => {
    if (e.target.files[0]) importSource("file", e.target.files[0]);
    e.target.value = "";
  };
  $("url-go").onclick = () => importSource("url", $("url-input").value.trim());
  $("url-input").onkeydown = (e) => { if (e.key === "Enter") $("url-go").click(); };
  $("back-btn").onclick = showLibrary;
  $("chapters-btn").onclick = () => $("chapters").classList.toggle("open");
  $("play-btn").onclick = togglePlay;
  $("prev-btn").onclick = () => seek(S.cursor - 1);
  $("next-btn").onclick = () => seek(S.cursor + 1);
  $("furthest-btn").onclick = () => {
    const p = furthestNext();
    if (p) loadChapter(p.ch, p.seg, true);
  };
  $("pos-label").onclick = () => {
    // Jump the reader view back to the playing chapter and line.
    if (S.ch >= 0) viewChapter(S.ch);
  };
  $("regen-btn").onclick = () => regenerate([S.cursor]);
  $("regen-para-btn").onclick = () => {
    const para = S.doc.segments[S.cursor].para;
    regenerate(S.doc.segments.filter((s) => s.para === para).map((s) => s.i));
  };

  document.addEventListener("selectionchange", () => {
    const bar = $("sel-bar");
    const i = selectionSegment();
    if (i === null) { bar.hidden = true; return; }
    const sel = window.getSelection();
    const rect = sel.getRangeAt(0).getBoundingClientRect();
    bar.hidden = false;
    bar.style.left = Math.max(8, Math.min(rect.left, innerWidth - 320)) + "px";
    bar.style.top = Math.max(8, rect.top - 44) + "px";
    bar.dataset.i = i;
  });
  $("sel-play").onclick = () => {
    handleSegClick(+$("sel-bar").dataset.i);
    window.getSelection().removeAllRanges();
    $("sel-bar").hidden = true;
  };
  $("sel-regen").onclick = () => {
    const i = +$("sel-bar").dataset.i;
    const para = S.viewDoc.segments[i].para;
    regenerate(S.viewDoc.segments.filter((s) => s.para === para && s.i >= i)
                 .map((s) => s.i), S.viewCh);
    window.getSelection().removeAllRanges();
    $("sel-bar").hidden = true;
  };
  $("casting-btn").onclick = openCasting;
  $("reannotate-btn").onclick = async () => {
    if (!S.bid) return;
    if (!confirm("Throw away all annotations for this book and run the LLM again?")) return;
    try { await post(`/api/book/${S.bid}/reannotate`, {}); }
    catch (e) { $("ann-status").textContent = String(e); }
  };
  $("delivery-btn").onclick = openDelivery;
  $("delivery-apply").onclick = applyDelivery;
  const gapEl = $("gap");
  gapEl.value = S.gap;
  $("gap-label").textContent = "+" + S.gap.toFixed(1) + "s";
  gapEl.oninput = (e) => {
    S.gap = +e.target.value;
    localStorage.setItem("bv_gap", S.gap);
    $("gap-label").textContent = "+" + S.gap.toFixed(1) + "s";
  };
  const speedBtn = $("speed-btn");
  speedBtn.textContent = S.speed.toFixed(2).replace(/0$/, "") + "×";
  speedBtn.onclick = () => {
    const idx = SPEEDS.indexOf(S.speed);
    S.speed = SPEEDS[(idx + 1) % SPEEDS.length] || 1.0;
    audio.playbackRate = S.speed;
    localStorage.setItem("bv_speed", S.speed);
    speedBtn.textContent = S.speed.toFixed(2).replace(/0$/, "") + "×";
  };
  const micBtn = $("mic-btn");
  micBtn.onclick = () => {
    S.mic = !S.mic;
    micBtn.classList.toggle("active", S.mic);
    micBtn.title = S.mic ? "Broadcasting over the virtual mic — tap to stop"
                         : "Broadcast over the virtual mic on the server";
    if (!S.mic) post("/api/mic/stop").catch(() => {});
    // Restart the current line through the new output path.
    if (S.started && !S.paused) seek(S.cursor);
    else if (S.mic) audio.pause();
  };
  $("settings-btn").onclick = openSettings;
  $("lib-settings").onclick = openSettings;
  $("settings-save").onclick = saveSettings;
  $("settings-test").onclick = testSettings;
  $("volume").oninput = (e) => { S.volume = +e.target.value; audio.volume = S.volume; };
  $("modal-backdrop").onclick = (e) => { if (e.target === $("modal-backdrop")) closeModals(); };
  document.querySelectorAll("[data-close]").forEach((b) => (b.onclick = closeModals));

  const reader = $("reader");
  for (const evt of ["wheel", "touchmove", "pointerdown"])
    reader.addEventListener(evt, () => { S.lastUserScroll = Date.now(); }, { passive: true });

  document.addEventListener("keydown", (e) => {
    if (e.target.matches("input, select, textarea") || S.bid === null) return;
    if (e.code === "Space") { e.preventDefault(); togglePlay(); }
    else if (e.key === "ArrowLeft") seek(S.cursor - 1);
    else if (e.key === "ArrowRight") seek(S.cursor + 1);
  });

  if ("serviceWorker" in navigator && window.isSecureContext)
    navigator.serviceWorker.register("/sw.js").catch(() => {});

  // Persist the position the instant the app goes to the background, and
  // self-update (reload) when the server ships new static files — but never
  // in the middle of listening.
  api("/api/version").then((v) => { S.version = v.version; }).catch(() => {});
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      if (S.bid !== null && S.ch >= 0)
        navigator.sendBeacon(`/api/book/${S.bid}/cursor`,
          new Blob([JSON.stringify({ ch: S.ch, seg: S.cursor, volume: S.volume })],
                   { type: "application/json" }));
      return;
    }
    api("/api/version").then((v) => {
      if (S.version && v.version !== S.version && (!S.started || S.paused))
        location.reload();
      else S.version = S.version || v.version;
    }).catch(() => {});
    if (!$("library").hidden) renderContinueCard().catch(() => {});
  });
  window.addEventListener("pagehide", () => {
    if (S.bid !== null && S.ch >= 0)
      navigator.sendBeacon(`/api/book/${S.bid}/cursor`,
        new Blob([JSON.stringify({ ch: S.ch, seg: S.cursor, volume: S.volume })],
                 { type: "application/json" }));
  });

  setInterval(() => {
    if (!$("library").hidden) {
      renderIdleRow().catch(() => {});
      refreshLibraryStats().catch(() => {});
      renderContinueCard().catch(() => {});
    } else if (S.bid !== null) {
      refreshBookStats().catch(() => {});
    }
  }, 30000);
  setInterval(refreshActivity, 5000);
  refreshActivity();

  const m = location.hash.match(/^#book\/([0-9a-f]+)/);
  if (m) openBook(m[1]).catch(showLibrary);
  else showLibrary();
});

