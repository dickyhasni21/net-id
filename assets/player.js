(() => {
  "use strict";

  function detectHostedGitHubRepo() {
    const h = (window.location.hostname || "").toLowerCase();
    const m = h.match(/^([^.]+)\.github\.io$/);
    if (!m) return null;
    const owner = m[1];
    const segs = (window.location.pathname || "/").split("/").filter(Boolean);
    const repo = segs[0] || `${owner}.github.io`;
    return {
      owner,
      repo,
      full: `${owner}/${repo}`,
      rawBase: `https://raw.githubusercontent.com/${owner}/${repo}/main/`,
    };
  }

  const HOSTED_REPO = detectHostedGitHubRepo();
  let mainRepoFull = HOSTED_REPO ? HOSTED_REPO.full : "";
  const DEFAULT_REPO_RAW_BASE = HOSTED_REPO ? HOSTED_REPO.rawBase : "";
  const BASE_PAGE_TITLE = "FILEM — Video Player";

  const brandHome = document.getElementById("brandHome");
  const backToGalleryBtn = document.getElementById("backToGalleryBtn");
  const galleryViewEl = document.getElementById("galleryView");
  const galleryGridEl = document.getElementById("galleryGrid");
  const gallerySearchInput = document.getElementById("gallerySearchInput");
  const playerViewEl = document.getElementById("playerView");

  const playerShellEl = document.getElementById("playerShell");
  const videoEl = document.getElementById("videoPlayer");
  const subtitleOverlayEl = document.getElementById("subtitleOverlay");
  const subtitleOverlayTopEl = document.getElementById("subtitleOverlayTop");
  const fsToggleBtn = document.getElementById("fsToggleBtn");
  const fsAudioCycleBtn = document.getElementById("fsAudioCycleBtn");
  const fsSubCycleBtn = document.getElementById("fsSubCycleBtn");
  const fullscreenBtn = document.getElementById("fullscreenBtn");
  const statusEl = document.getElementById("playerStatus");
  const clipCountBadge = document.getElementById("clipCountBadge");
  const clipTitleEl = document.getElementById("clipTitle");
  const clipDescEl = document.getElementById("clipDescription");
  const metaDurationEl = document.getElementById("metaDuration");
  const metaAudioEl = document.getElementById("metaAudio");
  const metaSubtitlesEl = document.getElementById("metaSubtitles");
  const clipTagsEl = document.getElementById("clipTags");
  const playlistEl = document.getElementById("playlistContainer");
  const searchInput = document.getElementById("searchInput");
  const prevBtn = document.getElementById("prevBtn");
  const nextBtn = document.getElementById("nextBtn");
  const autoNextToggle = document.getElementById("autoNextToggle");
  const audioSelect = document.getElementById("audioSelect");
  const subtitleSelect = document.getElementById("subtitleSelect");
  const subtitleSizeSelect = document.getElementById("subtitleSizeSelect");
  const qualitySelect = document.getElementById("qualitySelect");
  const copyLinkBtn = document.getElementById("copyLinkBtn");

  const isFileProtocol = window.location.protocol === "file:";
  const host = window.location.hostname;
  const isLocalHost =
    !isFileProtocol &&
    (host === "localhost" ||
      host === "127.0.0.1" ||
      host === "::1" ||
      host.startsWith("192.168.") ||
      host.startsWith("10.") ||
      host.endsWith(".local"));

  let repoRawBase = DEFAULT_REPO_RAW_BASE;
  let allClips = [];
  let filteredClips = [];
  let activeClipId = null;
  let hlsInstance = null;
  let loadToken = 0;
  let activeTrackObjectUrls = [];
  let activeAudioList = [];
  let activeAudioIdx = -1;
  let activeSubtitleList = [];
  let parsedSubCues = []; // Array<Array<{ start, end, text, isTop }>>
  let desiredSubIdx = -1;
  let lastActiveSubIdx = 0;
  let syncingSubtitleTracks = false;
  let suppressTrackChangeUntil = 0;
  let fsIdleTimer = null;
  let lastRenderedCueSig = "";
  let subRafId = null;
  let subRepaintToggle = false;

  const SUB_PREF_KEY = "filem_sub_pref";
  const SUB_SIZE_KEY = "filem_sub_size";
  const AUDIO_PREF_KEY = "filem_audio_pref";

  // -------------------------------------------------------------------------
  // Parallel Smart Lookahead Prefetcher (unduh 4-5 segmen .ts berikutnya
  // secara paralel di RAM agar video bitrate tinggi 15-20+ Mbps bebas macet!)
  // -------------------------------------------------------------------------
  const PREFETCH_AHEAD = 5;
  const MAX_CONCURRENT_PREFETCH = 4;
  const MAX_PREFETCH_CACHE = 7;

  function createPrefetchManager() {
    let fragMapByLevel = new Map(); // level -> Array<{ sn, url }>
    let cache = new Map(); // url -> { sn, controller, promise, done, data, finalUrl, tStart, tFirst, tEnd, byteLength }
    let queue = []; // Array<{ sn, url }>
    let inFlight = 0;
    let lastSn = -1;

    function abortEntry(url, entry) {
      if (entry && entry.controller && !entry.done) {
        try {
          entry.controller.abort();
        } catch {
          // Ignore
        }
      }
      cache.delete(url);
    }

    function reset() {
      queue = [];
      for (const [url, entry] of cache.entries()) {
        abortEntry(url, entry);
      }
      cache.clear();
      fragMapByLevel.clear();
      inFlight = 0;
      lastSn = -1;
    }

    function pruneForWindow(currentSn) {
      const minKeep = currentSn;
      const maxKeep = currentSn + PREFETCH_AHEAD + 1;
      queue = queue.filter((item) => item.sn >= minKeep && item.sn <= maxKeep);
      for (const [url, entry] of cache.entries()) {
        if (entry.sn < minKeep || entry.sn > maxKeep) {
          abortEntry(url, entry);
        }
      }
      while (cache.size > MAX_PREFETCH_CACHE) {
        const oldestKey = cache.keys().next().value;
        if (!oldestKey) break;
        abortEntry(oldestKey, cache.get(oldestKey));
      }
    }

    function pumpQueue() {
      while (inFlight < MAX_CONCURRENT_PREFETCH && queue.length > 0) {
        const next = queue.shift();
        if (!next || !next.url || cache.has(next.url)) continue;
        if (cache.size >= MAX_PREFETCH_CACHE) break;

        const controller = new AbortController();
        const entry = {
          sn: next.sn,
          controller,
          done: false,
          failed: false,
          data: null,
          finalUrl: next.url,
          tStart: performance.now(),
          tFirst: 0,
          tEnd: 0,
          byteLength: 0,
          promise: null,
        };

        inFlight++;
        entry.promise = fetch(next.url, {
          signal: controller.signal,
          mode: "cors",
          credentials: "omit",
        })
          .then(async (resp) => {
            entry.tFirst = performance.now();
            if (!resp.ok) {
              throw new Error(`HTTP ${resp.status}`);
            }
            const buf = await resp.arrayBuffer();
            entry.tEnd = performance.now();
            entry.data = buf;
            entry.byteLength = buf.byteLength;
            entry.finalUrl = resp.url || next.url;
            entry.done = true;
            return entry;
          })
          .catch(() => {
            entry.failed = true;
            cache.delete(next.url);
            return null;
          })
          .finally(() => {
            inFlight = Math.max(0, inFlight - 1);
            pumpQueue();
          });

        cache.set(next.url, entry);
      }
    }

    function setLevelFragments(level, fragments) {
      if (!Array.isArray(fragments)) return;
      const list = fragments
        .filter((f) => f && f.url && typeof f.sn === "number")
        .map((f) => ({ sn: f.sn, url: f.url }));
      fragMapByLevel.set(level, list);
    }

    function scheduleAhead(level, currentSn, currentUrl) {
      const list = fragMapByLevel.get(level);
      if (!list || !list.length) return;

      let idx = list.findIndex((f) => f.sn === currentSn);
      if (idx === -1 && currentUrl) {
        idx = list.findIndex((f) => f.url === currentUrl);
      }
      if (idx === -1) return;

      const isJump = lastSn >= 0 && Math.abs(currentSn - lastSn) > 3;
      lastSn = currentSn;
      if (isJump) {
        pruneForWindow(currentSn);
      } else {
        // Buang segmen yang sudah lewat dari cache
        for (const [url, entry] of cache.entries()) {
          if (entry.sn < currentSn) {
            abortEntry(url, entry);
          }
        }
      }

      for (let step = 1; step <= PREFETCH_AHEAD; step++) {
        const target = list[idx + step];
        if (!target) break;
        if (cache.has(target.url)) continue;
        if (queue.some((q) => q.url === target.url)) continue;
        queue.push(target);
      }
      pumpQueue();
    }

    function takeCached(url) {
      const entry = cache.get(url);
      if (!entry || entry.failed) return null;
      return entry;
    }

    function releaseUrl(url) {
      cache.delete(url);
    }

    function clearPendingOnSeek() {
      queue = [];
      for (const [url, entry] of cache.entries()) {
        abortEntry(url, entry);
      }
      cache.clear();
    }

    return {
      reset,
      setLevelFragments,
      scheduleAhead,
      takeCached,
      releaseUrl,
      clearPendingOnSeek,
    };
  }

  const prefetchMgr = createPrefetchManager();

  function createSmartFragLoaderClass(DefaultLoader) {
    return class SmartPrefetchFragLoader {
      constructor(config) {
        this._inner = new DefaultLoader(config);
        this.stats = this._inner.stats;
        this.context = null;
        this._aborted = false;
      }

      destroy() {
        this._aborted = true;
        if (this._inner) {
          this._inner.destroy();
        }
      }

      abort() {
        this._aborted = true;
        if (this.stats) {
          this.stats.aborted = true;
        }
        if (this._inner) {
          this._inner.abort();
        }
      }

      load(context, config, callbacks) {
        this.context = context;
        this._aborted = false;

        const isSimpleArrayBuf =
          context &&
          context.responseType === "arraybuffer" &&
          context.rangeStart === undefined &&
          context.rangeEnd === undefined &&
          context.frag &&
          context.frag.type === "main" &&
          typeof context.frag.sn === "number";

        if (!isSimpleArrayBuf) {
          this._inner.load(context, config, callbacks);
          return;
        }

        const level = typeof context.frag.level === "number" ? context.frag.level : 0;
        const sn = context.frag.sn;

        // Picu prefetch paralel 5 segmen berikutnya seketika!
        prefetchMgr.scheduleAhead(level, sn, context.url);

        const hit = prefetchMgr.takeCached(context.url);
        if (!hit) {
          this._inner.load(context, config, callbacks);
          return;
        }

        const now = performance.now();
        const stats = this.stats;
        stats.aborted = false;
        stats.trequest = hit.tStart || now;
        if (stats.loading) {
          stats.loading.start = hit.tStart || now;
        }

        hit.promise.then((resolved) => {
          prefetchMgr.releaseUrl(context.url);
          if (this._aborted || stats.aborted) return;

          if (!resolved || !resolved.data) {
            // Prefetch gagal -> fallback mulus ke DefaultLoader dengan retry penuh hls.js
            this._inner.load(context, config, callbacks);
            return;
          }

          const tEnd = resolved.tEnd || performance.now();
          const tFirst = resolved.tFirst || tEnd;
          stats.tfirst = tFirst;
          stats.tload = tEnd;
          stats.loaded = resolved.byteLength;
          stats.total = resolved.byteLength;
          if (stats.loading) {
            stats.loading.first = tFirst;
            stats.loading.end = tEnd;
          }
          if (typeof callbacks.onProgress === "function") {
            try {
              callbacks.onProgress(stats, context, resolved.data, null);
            } catch {
              // Ignore
            }
          }
          callbacks.onSuccess(
            { url: resolved.finalUrl || context.url, data: resolved.data },
            stats,
            context,
            null
          );
        });
      }
    };
  }

  function encodePath(relPath) {
    return relPath
      .replace(/^\/+/, "")
      .split("/")
      .map(encodeURIComponent)
      .join("/");
  }

  function toLocalUrl(relPath) {
    return "./" + encodePath(relPath);
  }

  function toRepoRawUrl(relPath) {
    return repoRawBase + encodePath(relPath);
  }

  function getRemoteStreamUrl(clip) {
    return clip.remoteUrl || toRepoRawUrl(clip.src);
  }

  function appendThumbVersion(url, clip) {
    if (!url || !clip || !clip.thumbVersion) return url;
    const sep = url.includes("?") ? "&" : "?";
    return `${url}${sep}v=${encodeURIComponent(String(clip.thumbVersion))}`;
  }

  function getRemoteThumbUrl(clip) {
    const base = clip.remoteThumbnail || (clip.thumbnail ? toRepoRawUrl(clip.thumbnail) : null);
    return appendThumbVersion(base, clip);
  }

  function isExternalDataRepo(clip) {
    if (!clip.repo) return false;
    if (!mainRepoFull) return true;
    return clip.repo.toLowerCase() !== mainRepoFull.toLowerCase();
  }

  function withCacheBust(url) {
    const sep = url.includes("?") ? "&" : "?";
    return `${url}${sep}t=${Date.now()}`;
  }

  function isPlayerOpen() {
    return !playerViewEl.classList.contains("hidden");
  }

  function showStatus(message, isError = false) {
    if (!message) {
      statusEl.classList.add("hidden");
      statusEl.classList.remove("error");
      statusEl.textContent = "";
      return;
    }
    statusEl.textContent = message;
    statusEl.classList.toggle("error", isError);
    statusEl.classList.remove("hidden");
  }

  function clearAudioTracks() {
    activeAudioList = [];
    activeAudioIdx = -1;
    if (audioSelect) {
      audioSelect.innerHTML = "";
      audioSelect.classList.add("hidden");
    }
    if (metaAudioEl) {
      metaAudioEl.classList.add("hidden");
      metaAudioEl.textContent = "";
    }
    if (fsAudioCycleBtn) {
      fsAudioCycleBtn.classList.add("hidden");
    }
  }

  function destroyHls() {
    prefetchMgr.reset();
    if (hlsInstance) {
      hlsInstance.destroy();
      hlsInstance = null;
    }
    clearAudioTracks();
    qualitySelect.classList.add("hidden");
    qualitySelect.innerHTML = "";
  }

  function parseVttTime(ts) {
    const m = String(ts || "")
      .trim()
      .match(/^(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})(?:[.,](\d{1,3}))?$/);
    if (!m) return NaN;
    const h = m[1] ? Number(m[1]) : 0;
    const min = Number(m[2]);
    const sec = Number(m[3]);
    const ms = m[4] ? Number(m[4].padEnd(3, "0").slice(0, 3)) : 0;
    return h * 3600 + min * 60 + sec + ms / 1000;
  }

  function parseVttCues(vttText) {
    const normalized = String(vttText || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").replace(/^\uFEFF/, "");
    const lines = normalized.split("\n");
    const cues = [];
    const timeLineRe = /^\s*([0-9:. ,]+?)\s*-->\s*([0-9:. ,]+?)(?:\s+(.*))?$/;
    let i = 0;

    while (i < lines.length) {
      const m = lines[i].match(timeLineRe);
      if (!m) {
        i++;
        continue;
      }
      const start = parseVttTime(m[1]);
      const end = parseVttTime(m[2]);
      const settings = m[3] || "";
      i++;

      const bodyLines = [];
      while (i < lines.length && lines[i].trim() !== "") {
        bodyLines.push(lines[i]);
        i++;
      }

      if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) continue;
      const text = bodyLines.join("\n").trim();
      if (!text) continue;

      let isTop = false;
      const lineMatch = settings.match(/\bline:(\d+(?:\.\d+)?)%?/i);
      if (lineMatch) {
        const lv = Number(lineMatch[1]);
        if (Number.isFinite(lv) && lv >= 0 && lv <= 30) {
          isTop = true;
        }
      }
      cues.push({ start, end, text, isTop });
    }
    return cues;
  }

  function stopSubtitleRaf() {
    if (subRafId !== null) {
      cancelAnimationFrame(subRafId);
      subRafId = null;
    }
  }

  function ensureSubtitleRaf() {
    if (subRafId !== null) return;
    if (desiredSubIdx < 0 || isNativeVideoFullscreen() || videoEl.paused || videoEl.ended) {
      return;
    }
    const tick = () => {
      subRafId = null;
      if (desiredSubIdx < 0 || isNativeVideoFullscreen()) return;
      renderActiveSubtitleCues();
      if (!videoEl.paused && !videoEl.ended) {
        subRafId = requestAnimationFrame(tick);
      }
    };
    subRafId = requestAnimationFrame(tick);
  }

  function clearSubtitleOverlayContent({ detachLayer = false } = {}) {
    lastRenderedCueSig = "";
    if (subtitleOverlayEl) {
      subtitleOverlayEl.innerHTML = "";
      if (detachLayer) {
        subtitleOverlayEl.classList.add("hidden");
      } else {
        // Pertahankan layer tetap ter-composite (tidak display:none!) agar Chromium tidak
        // masuk MPO overlay di jeda antar dialog (penyebab cue pendek 1-1.5s hilang!)
        subtitleOverlayEl.classList.remove("hidden");
      }
    }
    if (subtitleOverlayTopEl) {
      subtitleOverlayTopEl.innerHTML = "";
      subtitleOverlayTopEl.classList.add("hidden");
    }
  }

  function hideSubtitleOverlay() {
    clearSubtitleOverlayContent({ detachLayer: true });
  }

  function isNativeVideoFullscreen() {
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    return fsEl === videoEl;
  }

  const RTL_LANGS = new Set(["ar", "ara", "he", "heb", "iw", "fa", "fas", "per", "ur", "urd", "ps", "sd", "yi"]);
  const RTL_CHAR_RE = /[\u0590-\u05FF\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]/;

  const VTT_NAMED_ENTITIES = {
    amp: "&",
    lt: "<",
    gt: ">",
    quot: '"',
    apos: "'",
    nbsp: "\u00A0",
    lrm: "\u200E",
    rlm: "\u200F",
    ndash: "\u2013",
    mdash: "\u2014",
    hellip: "\u2026",
  };

  function decodeWebVttEntities(text) {
    return String(text || "").replace(/&(#x[0-9a-fA-F]+|#\d+|[a-zA-Z]+);/g, (full, code) => {
      if (code[0] === "#") {
        const num = code[1] === "x" || code[1] === "X"
          ? parseInt(code.slice(2), 16)
          : parseInt(code.slice(1), 10);
        if (Number.isFinite(num) && num > 0 && num <= 0x10FFFF) {
          try {
            return String.fromCodePoint(num);
          } catch {
            return full;
          }
        }
        return full;
      }
      const key = code.toLowerCase();
      return Object.prototype.hasOwnProperty.call(VTT_NAMED_ENTITIES, key)
        ? VTT_NAMED_ENTITIES[key]
        : full;
    });
  }

  function isRtlSubtitle(subMeta, cueText) {
    const lang = String((subMeta && subMeta.lang) || "").toLowerCase();
    if (RTL_LANGS.has(lang)) return true;
    return RTL_CHAR_RE.test(String(cueText || ""));
  }

  function appendSanitizedCueContent(container, rawText) {
    // Bersihkan tag WebVTT non-standar (<c.color>, <v Speaker>, <lang ...>) & decode entitas (&rlm;, &lrm;, &amp;, dll.)
    const cleaned = String(rawText || "").replace(/<\/?(?:c(?:\.[^>]*)?|v(?:\s[^>]*)?|lang(?:\s[^>]*)?|ruby|rt)\s*>/gi, "");
    // Render aman hanya tag <i>, <b>, <u>, <br> dari WebVTT (0 risiko XSS)
    const tokenRe = /(<\/?(?:i|b|u)\s*>|<br\s*\/?>)/gi;
    const parts = cleaned.split(tokenRe);
    const stack = [container];

    for (const part of parts) {
      if (!part) continue;
      const low = part.toLowerCase().replace(/\s+/g, "");
      if (low === "<br>" || low === "<br/>") {
        stack[stack.length - 1].appendChild(document.createElement("br"));
      } else if (low === "<i>" || low === "<b>" || low === "<u>") {
        const el = document.createElement(low.slice(1, 2));
        stack[stack.length - 1].appendChild(el);
        stack.push(el);
      } else if (low === "</i>" || low === "</b>" || low === "</u>") {
        const tag = low.slice(2, 3).toUpperCase();
        if (stack.length > 1 && stack[stack.length - 1].tagName === tag) {
          stack.pop();
        }
      } else {
        const decoded = decodeWebVttEntities(part).replace(/[\u202A-\u202E\u2066-\u2069]/g, "");
        stack[stack.length - 1].appendChild(document.createTextNode(decoded));
      }
    }
  }

  function renderActiveSubtitleCues() {
    if (!subtitleOverlayEl) return;

    // Jika subtitle mati atau berada di native <video> fullscreen (Firefox/Safari), sembunyikan overlay HTML
    if (isNativeVideoFullscreen() || desiredSubIdx < 0 || desiredSubIdx >= parsedSubCues.length) {
      hideSubtitleOverlay();
      return;
    }

    const cueList = parsedSubCues[desiredSubIdx] || [];
    const activeSubMeta = activeSubtitleList[desiredSubIdx] || null;
    const nowT = videoEl.currentTime || 0;
    const active = [];
    for (let i = 0; i < cueList.length; i++) {
      const c = cueList[i];
      if (c.start <= nowT + 0.02 && c.end >= nowT) {
        active.push(c);
      } else if (c.start > nowT + 0.02) {
        break;
      }
    }

    if (!active.length) {
      if (lastRenderedCueSig !== "__EMPTY__") {
        clearSubtitleOverlayContent({ detachLayer: false });
        lastRenderedCueSig = "__EMPTY__";
      }
      return;
    }

    const sig = active.map((c) => `${c.start}|${c.end}|${c.isTop ? 1 : 0}|${c.text}`).join("\n");
    if (sig === lastRenderedCueSig) {
      return;
    }
    lastRenderedCueSig = sig;

    const bottomFrag = document.createDocumentFragment();
    const topFrag = document.createDocumentFragment();
    let hasBottom = false;
    let hasTop = false;

    for (const cue of active) {
      const box = document.createElement("div");
      const rtl = isRtlSubtitle(activeSubMeta, cue.text);
      box.className = rtl ? "subtitle-cue-box subtitle-cue-rtl" : "subtitle-cue-box";
      box.dir = rtl ? "rtl" : "auto";
      appendSanitizedCueContent(box, cue.text);

      if (cue.isTop && subtitleOverlayTopEl) {
        topFrag.appendChild(box);
        hasTop = true;
      } else {
        bottomFrag.appendChild(box);
        hasBottom = true;
      }
    }

    subtitleOverlayEl.innerHTML = "";
    subtitleOverlayEl.classList.remove("hidden");
    if (hasBottom) {
      subtitleOverlayEl.appendChild(bottomFrag);
    }
    // Paksa Chromium compositor langsung commit frame baru begitu cue berubah
    subRepaintToggle = !subRepaintToggle;
    subtitleOverlayEl.style.transform = subRepaintToggle
      ? "translate3d(0, 0, 0)"
      : "translate3d(0, 0.01px, 0)";

    if (subtitleOverlayTopEl) {
      subtitleOverlayTopEl.innerHTML = "";
      if (hasTop) {
        subtitleOverlayTopEl.appendChild(topFrag);
        subtitleOverlayTopEl.classList.remove("hidden");
      } else {
        subtitleOverlayTopEl.classList.add("hidden");
      }
    }
  }

  function updateFsFloatingLabels() {
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    const isFs = Boolean(fsEl);
    if (fsToggleBtn) {
      fsToggleBtn.textContent = isFs ? "✕ Keluar Fullscreen" : "⛶ Fullscreen";
    }
    if (fullscreenBtn) {
      fullscreenBtn.textContent = isFs ? "✕ Keluar" : "⛶ Fullscreen";
    }
    if (fsAudioCycleBtn) {
      if (activeAudioList.length <= 1) {
        fsAudioCycleBtn.classList.add("hidden");
      } else {
        const cur = activeAudioList[activeAudioIdx] || activeAudioList[0];
        fsAudioCycleBtn.textContent = `Audio: ${cur ? cur.label : "Default"}`;
        fsAudioCycleBtn.classList.remove("hidden");
      }
    }
    if (fsSubCycleBtn) {
      if (!activeSubtitleList.length) {
        fsSubCycleBtn.classList.add("hidden");
      } else {
        const label =
          desiredSubIdx >= 0 && activeSubtitleList[desiredSubIdx]
            ? activeSubtitleList[desiredSubIdx].label
            : "Off";
        fsSubCycleBtn.textContent = `CC: ${label}`;
        fsSubCycleBtn.classList.remove("hidden");
      }
    }
  }

  function togglePlayerFullscreen() {
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    if (fsEl) {
      (document.exitFullscreen || document.webkitExitFullscreen)?.call(document)?.catch?.(() => {});
      return;
    }
    const target = playerShellEl || videoEl;
    const req = target.requestFullscreen || target.webkitRequestFullscreen;
    if (req) {
      try {
        const p = req.call(target);
        if (p && typeof p.catch === "function") p.catch(() => {});
      } catch {
        // Ignore
      }
    }
  }

  function bumpFullscreenActivity() {
    if (!playerShellEl) return;
    playerShellEl.classList.remove("fs-idle");
    if (fsIdleTimer) {
      clearTimeout(fsIdleTimer);
      fsIdleTimer = null;
    }
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    if (fsEl === playerShellEl && !videoEl.paused) {
      fsIdleTimer = setTimeout(() => {
        if ((document.fullscreenElement || document.webkitFullscreenElement) === playerShellEl && !videoEl.paused) {
          playerShellEl.classList.add("fs-idle");
        }
      }, 2500);
    }
  }

  function clearSubtitles() {
    stopSubtitleRaf();
    hideSubtitleOverlay();
    for (const u of activeTrackObjectUrls) {
      try {
        URL.revokeObjectURL(u);
      } catch {
        // Ignore
      }
    }
    activeTrackObjectUrls = [];
    activeSubtitleList = [];
    parsedSubCues = [];
    desiredSubIdx = -1;
    const oldTracks = videoEl.querySelectorAll("track");
    oldTracks.forEach((tr) => tr.remove());

    if (subtitleSelect) {
      subtitleSelect.innerHTML = "";
      subtitleSelect.classList.add("hidden");
    }
    if (subtitleSizeSelect) {
      subtitleSizeSelect.classList.add("hidden");
    }
    if (metaSubtitlesEl) {
      metaSubtitlesEl.classList.add("hidden");
      metaSubtitlesEl.textContent = "";
    }
    updateFsFloatingLabels();
  }

  function applySubtitleSize(size) {
    const valid = size === "sm" || size === "lg" ? size : "md";
    if (playerShellEl) {
      playerShellEl.classList.remove("sub-size-sm", "sub-size-md", "sub-size-lg");
      playerShellEl.classList.add(`sub-size-${valid}`);
    }
    videoEl.classList.remove("sub-size-sm", "sub-size-md", "sub-size-lg");
    videoEl.classList.add(`sub-size-${valid}`);
    if (subtitleSizeSelect) {
      subtitleSizeSelect.value = valid;
    }
    try {
      localStorage.setItem(SUB_SIZE_KEY, valid);
    } catch {
      // Ignore
    }
  }

  function setActiveSubtitleIndex(targetIdx, { savePref = true } = {}) {
    desiredSubIdx = targetIdx >= 0 && targetIdx < activeSubtitleList.length ? targetIdx : -1;
    const tracks = videoEl.textTracks;
    const nativeMode = isNativeVideoFullscreen() ? "showing" : "hidden";

    syncingSubtitleTracks = true;
    suppressTrackChangeUntil = performance.now() + 450;
    try {
      for (let i = 0; i < tracks.length; i++) {
        tracks[i].mode = i === desiredSubIdx ? nativeMode : "disabled";
      }
    } finally {
      syncingSubtitleTracks = false;
    }
    if (subtitleSelect) {
      subtitleSelect.value = String(desiredSubIdx);
    }
    if (desiredSubIdx >= 0 && desiredSubIdx < activeSubtitleList.length) {
      lastActiveSubIdx = desiredSubIdx;
      if (savePref) {
        const chosen = activeSubtitleList[desiredSubIdx];
        try {
          localStorage.setItem(SUB_PREF_KEY, chosen.lang && chosen.lang !== "und" ? chosen.lang : chosen.label);
        } catch {
          // Ignore
        }
      }
    } else if (savePref) {
      try {
        localStorage.setItem(SUB_PREF_KEY, "off");
      } catch {
        // Ignore
      }
    }
    updateFsFloatingLabels();
    lastRenderedCueSig = "";
    renderActiveSubtitleCues();
    if (desiredSubIdx >= 0 && !isNativeVideoFullscreen()) {
      ensureSubtitleRaf();
    } else {
      stopSubtitleRaf();
    }
  }

  function enforceDesiredSubtitle() {
    if (!activeSubtitleList.length) return;
    setActiveSubtitleIndex(desiredSubIdx, { savePref: false });
  }

  async function resolveSubtitleUrl(clip, sub) {
    const localUrl = sub.src ? toLocalUrl(sub.src) : null;
    const remoteUrl = sub.remoteUrl || (sub.src ? toRepoRawUrl(sub.src) : null);
    if (isFileProtocol) return remoteUrl;
    if (isLocalHost && localUrl && (await urlExists(localUrl))) return localUrl;
    if (isExternalDataRepo(clip)) return remoteUrl;
    if (localUrl && (await urlExists(localUrl))) return localUrl;
    return remoteUrl;
  }

  async function loadSubtitlesForClip(clip, myToken) {
    clearSubtitles();
    const subs = Array.isArray(clip.subtitles) ? clip.subtitles : [];
    if (!subs.length) return;

    // Fetch setiap file .vtt lalu bungkus Blob text/vtt agar 100% lolos MIME check
    // di semua browser (raw.githubusercontent.com mengirim Content-Type: text/plain).
    const loaded = [];
    await Promise.all(
      subs.map(async (sub, origIdx) => {
        try {
          const url = await resolveSubtitleUrl(clip, sub);
          if (!url) return;
          const resp = await fetch(withCacheBust(url), { cache: "no-store" });
          if (!resp.ok) return;
          const vttText = await resp.text();
          if (!vttText.trim()) return;
          const blob = new Blob([vttText], { type: "text/vtt; charset=utf-8" });
          const blobUrl = URL.createObjectURL(blob);
          const cues = parseVttCues(vttText);
          loaded.push({ origIdx, sub, blobUrl, cues });
        } catch {
          // Abaikan subtitle yang gagal dimuat agar pemutaran video tetap mulus
        }
      })
    );

    if (myToken !== loadToken) {
      for (const item of loaded) {
        try {
          URL.revokeObjectURL(item.blobUrl);
        } catch {
          // Ignore
        }
      }
      return;
    }

    loaded.sort((a, b) => a.origIdx - b.origIdx);
    if (!loaded.length) return;

    activeSubtitleList = loaded.map((x) => x.sub);
    activeTrackObjectUrls = loaded.map((x) => x.blobUrl);
    parsedSubCues = loaded.map((x) => x.cues || []);

    // Tentukan subtitle awal SEBELUM menempelkan <track> agar atribut `default` tepat
    // (mencegah browser me-reset track menjadi disabled saat loadedmetadata / fullscreen!)
    let savedPref = "";
    try {
      savedPref = localStorage.getItem(SUB_PREF_KEY) || "";
    } catch {
      savedPref = "";
    }

    let initialIdx = -1;
    if (savedPref !== "off") {
      if (savedPref) {
        initialIdx = activeSubtitleList.findIndex(
          (s) =>
            (s.lang && s.lang.toLowerCase() === savedPref.toLowerCase()) ||
            (s.label && s.label.toLowerCase() === savedPref.toLowerCase())
        );
      }
      if (initialIdx === -1) {
        initialIdx = activeSubtitleList.findIndex((s) => s.default);
      }
      if (initialIdx === -1) {
        initialIdx = 0;
      }
    }
    desiredSubIdx = initialIdx;
    lastActiveSubIdx = initialIdx >= 0 ? initialIdx : 0;

    if (subtitleSelect) {
      subtitleSelect.innerHTML = "";
      const offOpt = document.createElement("option");
      offOpt.value = "-1";
      offOpt.textContent = "CC: Off";
      subtitleSelect.appendChild(offOpt);
    }

    loaded.forEach(({ sub, blobUrl }, idx) => {
      const trackEl = document.createElement("track");
      trackEl.kind = "subtitles";
      trackEl.label = sub.label || sub.id || `Sub ${idx + 1}`;
      trackEl.srclang = sub.lang && sub.lang !== "und" ? sub.lang : "en";
      trackEl.src = blobUrl;
      trackEl.addEventListener("load", () => {
        if (myToken === loadToken) {
          enforceDesiredSubtitle();
        }
      });
      videoEl.appendChild(trackEl);

      // Pasang listener cuechange langsung pada TextTrack agar overlay HTML instan tiap ganti dialog!
      const tt = trackEl.track;
      if (tt) {
        tt.addEventListener("cuechange", () => {
          if (myToken === loadToken && idx === desiredSubIdx) {
            renderActiveSubtitleCues();
          }
        });
      }

      if (subtitleSelect) {
        const opt = document.createElement("option");
        opt.value = String(idx);
        opt.textContent = `CC: ${trackEl.label}`;
        subtitleSelect.appendChild(opt);
      }
    });

    if (subtitleSelect) subtitleSelect.classList.remove("hidden");
    if (subtitleSizeSelect) subtitleSizeSelect.classList.remove("hidden");
    if (metaSubtitlesEl) {
      metaSubtitlesEl.textContent = `Subtitle: ${loaded.length} bahasa`;
      metaSubtitlesEl.classList.remove("hidden");
    }

    enforceDesiredSubtitle();
    setTimeout(() => {
      if (myToken === loadToken) {
        enforceDesiredSubtitle();
      }
    }, 120);
  }

  function stopPlayback() {
    loadToken++;
    destroyHls();
    clearSubtitles();
    try {
      videoEl.pause();
    } catch {
      // Ignore
    }
    videoEl.removeAttribute("src");
    videoEl.removeAttribute("poster");
    try {
      videoEl.load();
    } catch {
      // Ignore
    }
    showStatus("");
  }

  async function urlExists(url) {
    try {
      const resp = await fetch(url, { method: "HEAD", cache: "no-store" });
      if (resp.ok) return true;
      if (resp.status === 405) {
        const getResp = await fetch(url, { cache: "no-store" });
        return getResp.ok;
      }
      return false;
    } catch {
      return false;
    }
  }

  async function resolveStream(clip) {
    const localUrl = toLocalUrl(clip.src);
    const remoteUrl = getRemoteStreamUrl(clip);

    if (isFileProtocol) {
      return remoteUrl;
    }

    if (isLocalHost) {
      if (await urlExists(localUrl)) {
        return localUrl;
      }
      return remoteUrl;
    }

    if (isExternalDataRepo(clip)) {
      return remoteUrl;
    }

    if (await urlExists(localUrl)) {
      return localUrl;
    }
    return remoteUrl;
  }

  function resolveThumbnailUrl(clip) {
    const remoteThumb = getRemoteThumbUrl(clip);
    if (!clip.thumbnail && !remoteThumb) return null;
    if (isFileProtocol) return remoteThumb;
    if (isLocalHost) return clip.thumbnail ? appendThumbVersion(toLocalUrl(clip.thumbnail), clip) : remoteThumb;
    if (isExternalDataRepo(clip)) return remoteThumb;
    return clip.thumbnail ? appendThumbVersion(toLocalUrl(clip.thumbnail), clip) : remoteThumb;
  }

  function updateNavButtons() {
    const idx = allClips.findIndex((c) => c.id === activeClipId);
    prevBtn.disabled = idx <= 0;
    nextBtn.disabled = idx === -1 || idx >= allClips.length - 1;
  }

  function updateUrlParam(clipId, { pushHistory = false } = {}) {
    if (isFileProtocol) return;
    try {
      const url = new URL(window.location.href);
      const current = url.searchParams.get("clip");
      if (clipId) {
        if (current === clipId) return;
        url.searchParams.set("clip", clipId);
      } else {
        if (current === null) return;
        url.searchParams.delete("clip");
      }
      if (pushHistory) {
        window.history.pushState({ clip: clipId || null }, "", url.toString());
      } else {
        window.history.replaceState({ clip: clipId || null }, "", url.toString());
      }
    } catch {
      // Ignore
    }
  }

  function openGallery({ syncUrl = true, pushHistory = true } = {}) {
    stopPlayback();
    activeClipId = null;
    playerViewEl.classList.add("hidden");
    galleryViewEl.classList.remove("hidden");
    backToGalleryBtn.classList.add("hidden");
    document.title = BASE_PAGE_TITLE;
    highlightActivePlaylistItem();
    updateNavButtons();
    if (syncUrl) {
      updateUrlParam(null, { pushHistory });
    }
  }

  function openPlayer(clip, { autoplay = true, syncUrl = true, pushHistory = true } = {}) {
    if (!clip) return;
    const wasGallery = !isPlayerOpen();
    galleryViewEl.classList.add("hidden");
    playerViewEl.classList.remove("hidden");
    backToGalleryBtn.classList.remove("hidden");
    if (wasGallery) {
      window.scrollTo({ top: 0, behavior: "instant" });
    }
    loadClip(clip, { autoplay, syncUrl, pushHistory });
  }

  function renderTags(tags) {
    clipTagsEl.innerHTML = "";
    if (!Array.isArray(tags) || tags.length === 0) {
      clipTagsEl.classList.add("hidden");
      return;
    }
    for (const tag of tags) {
      const span = document.createElement("span");
      span.className = "tag";
      span.textContent = `#${tag}`;
      clipTagsEl.appendChild(span);
    }
    clipTagsEl.classList.remove("hidden");
  }

  function setActiveAudioTrack(targetIdx, { savePref = true } = {}) {
    if (!activeAudioList.length || targetIdx < 0 || targetIdx >= activeAudioList.length) return;
    activeAudioIdx = targetIdx;
    const chosen = activeAudioList[targetIdx];

    if (hlsInstance) {
      if (hlsInstance.audioTrack !== targetIdx) {
        hlsInstance.audioTrack = targetIdx;
      }
    } else if (videoEl.audioTracks && videoEl.audioTracks.length) {
      for (let i = 0; i < videoEl.audioTracks.length; i++) {
        videoEl.audioTracks[i].enabled = i === targetIdx;
      }
    }

    if (audioSelect) {
      audioSelect.value = String(targetIdx);
    }
    if (savePref && chosen) {
      try {
        localStorage.setItem(AUDIO_PREF_KEY, chosen.lang || chosen.label);
      } catch {
        // Ignore
      }
    }
    updateFsFloatingLabels();
  }

  function populateAudioTracks(tracks, currentIdx = 0, { applySavedPref = true } = {}) {
    clearAudioTracks();
    if (!Array.isArray(tracks) || tracks.length <= 1) {
      return;
    }

    activeAudioList = tracks.map((t, idx) => ({
      idx,
      lang: String(t.lang || t.language || "").toLowerCase(),
      label: String(t.name || t.label || t.lang || t.language || `Audio ${idx + 1}`),
      default: Boolean(t.default),
    }));

    if (audioSelect) {
      audioSelect.innerHTML = "";
      activeAudioList.forEach((tr) => {
        const opt = document.createElement("option");
        opt.value = String(tr.idx);
        opt.textContent = `Audio: ${tr.label}`;
        audioSelect.appendChild(opt);
      });
      audioSelect.classList.remove("hidden");
    }

    if (metaAudioEl) {
      metaAudioEl.textContent = `Audio: ${activeAudioList.length} bahasa`;
      metaAudioEl.classList.remove("hidden");
    }

    let chosenIdx = currentIdx >= 0 && currentIdx < activeAudioList.length ? currentIdx : 0;
    if (applySavedPref) {
      let pref = "";
      try {
        pref = (localStorage.getItem(AUDIO_PREF_KEY) || "").toLowerCase();
      } catch {
        pref = "";
      }
      if (pref) {
        const matched = activeAudioList.find(
          (tr) => tr.lang === pref || tr.label.toLowerCase() === pref
        );
        if (matched) {
          chosenIdx = matched.idx;
        }
      } else {
        const indo = activeAudioList.find(
          (tr) => tr.lang === "id" || tr.lang === "ind" || tr.label.toLowerCase().startsWith("indonesia")
        );
        if (indo) {
          chosenIdx = indo.idx;
        }
      }
    }

    setActiveAudioTrack(chosenIdx, { savePref: false });
  }

  function populateQualitySelect(levels) {
    if (!hlsInstance || !Array.isArray(levels) || levels.length <= 1) {
      qualitySelect.classList.add("hidden");
      return;
    }
    qualitySelect.innerHTML = "";
    const autoOpt = document.createElement("option");
    autoOpt.value = "-1";
    autoOpt.textContent = "Kualitas: Auto";
    qualitySelect.appendChild(autoOpt);

    levels.forEach((lvl, idx) => {
      const opt = document.createElement("option");
      opt.value = String(idx);
      opt.textContent = lvl.height ? `${lvl.height}p` : `Level ${idx + 1}`;
      qualitySelect.appendChild(opt);
    });

    qualitySelect.value = "-1";
    qualitySelect.classList.remove("hidden");
  }

  async function loadClip(clip, { autoplay = false, syncUrl = true, pushHistory = false } = {}) {
    if (!clip) return;
    const myToken = ++loadToken;
    activeClipId = clip.id;
    if (syncUrl) {
      updateUrlParam(clip.id, { pushHistory });
    }
    updateNavButtons();
    highlightActivePlaylistItem();

    const displayTitle = clip.title || clip.id;
    document.title = `${displayTitle} — FILEM`;
    clipTitleEl.textContent = displayTitle;
    const desc = (clip.description || "").trim();
    if (desc) {
      clipDescEl.textContent = desc;
      clipDescEl.classList.remove("hidden");
    } else {
      clipDescEl.textContent = "";
      clipDescEl.classList.add("hidden");
    }
    metaDurationEl.textContent = `Durasi: ${clip.durationLabel || "—"}`;
    renderTags(clip.tags);

    const posterUrl = resolveThumbnailUrl(clip);
    if (posterUrl) {
      videoEl.poster = posterUrl;
    } else {
      videoEl.removeAttribute("poster");
    }

    destroyHls();
    clearSubtitles();
    showStatus("Memuat video...");

    const streamUrl = await resolveStream(clip);
    if (myToken !== loadToken) return;

    // Muat subtitle .vtt secara paralel tanpa menunda start video
    loadSubtitlesForClip(clip, myToken);

    if (window.Hls && window.Hls.isSupported()) {
      const SmartFragLoader = createSmartFragLoaderClass(window.Hls.DefaultConfig.loader);
      hlsInstance = new window.Hls({
        enableWorker: true,
        lowLatencyMode: false,
        autoStartLoad: true,
        startFragPrefetch: true,
        // Nonaktifkan pengambilalihan textTracks internal hls.js agar tidak mematikan <track> eksternal
        enableWebVTT: false,
        enableIMSC1: false,
        enableCEA708Captions: false,
        fLoader: SmartFragLoader,
        // Buffer aman di bawah kuota 150 MB SourceBuffer Chrome + 5 segmen paralel di RAM
        maxBufferLength: 45,
        maxMaxBufferLength: 90,
        maxBufferSize: 100 * 1000 * 1000,
        backBufferLength: 15,
        frontBufferFlushThreshold: 120,
        maxBufferHole: 0.5,
        maxFragLookUpTolerance: 0.25,
        highBufferWatchdogPeriod: 2,
        nudgeOffset: 0.1,
        nudgeMaxRetry: 8,
        fragLoadingTimeOut: 45000,
        fragLoadingMaxRetry: 6,
        fragLoadingRetryDelay: 1000,
      });

      hlsInstance.on(window.Hls.Events.LEVEL_LOADED, (_event, data) => {
        if (data && data.details && Array.isArray(data.details.fragments)) {
          prefetchMgr.setLevelFragments(data.level, data.details.fragments);
        }
      });

      hlsInstance.loadSource(withCacheBust(streamUrl));
      hlsInstance.attachMedia(videoEl);

      hlsInstance.on(window.Hls.Events.MANIFEST_PARSED, (_event, data) => {
        showStatus("");
        populateQualitySelect(data.levels);
        if (Array.isArray(hlsInstance.audioTracks) && hlsInstance.audioTracks.length > 1) {
          populateAudioTracks(hlsInstance.audioTracks, hlsInstance.audioTrack, { applySavedPref: true });
        }
        if (autoplay) {
          videoEl.play().catch(() => {});
        }
      });

      hlsInstance.on(window.Hls.Events.AUDIO_TRACKS_UPDATED, (_event, data) => {
        const list = (data && data.audioTracks) || (hlsInstance && hlsInstance.audioTracks) || [];
        if (list.length > 1) {
          populateAudioTracks(list, hlsInstance ? hlsInstance.audioTrack : 0, {
            applySavedPref: activeAudioList.length === 0,
          });
        }
      });

      hlsInstance.on(window.Hls.Events.AUDIO_TRACK_SWITCHED, (_event, data) => {
        if (data && typeof data.id === "number" && data.id >= 0 && data.id < activeAudioList.length) {
          activeAudioIdx = data.id;
          if (audioSelect) audioSelect.value = String(data.id);
          updateFsFloatingLabels();
          showStatus("");
        }
      });

      hlsInstance.on(window.Hls.Events.ERROR, (_event, data) => {
        if (data.fatal) {
          if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR) {
            showStatus("Gangguan jaringan saat memuat video.", true);
          } else if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR) {
            showStatus("Memulihkan pemutaran...", true);
            hlsInstance.recoverMediaError();
          } else {
            showStatus("Gagal memutar video.", true);
            destroyHls();
          }
        }
      });
    } else if (videoEl.canPlayType("application/vnd.apple.mpegurl")) {
      videoEl.src = withCacheBust(streamUrl);
      videoEl.addEventListener(
        "loadedmetadata",
        () => {
          showStatus("");
          if (videoEl.audioTracks && videoEl.audioTracks.length > 1) {
            const nativeList = Array.from(videoEl.audioTracks);
            const curNative = Math.max(0, nativeList.findIndex((t) => t.enabled));
            populateAudioTracks(nativeList, curNative, { applySavedPref: true });
          }
          if (autoplay) {
            videoEl.play().catch(() => {});
          }
        },
        { once: true }
      );
    } else {
      showStatus("Browser ini tidak mendukung pemutaran video.", true);
    }
  }

  function highlightActivePlaylistItem() {
    const items = playlistEl.querySelectorAll(".clip-item");
    items.forEach((btn) => {
      const isCurrent = btn.dataset.clipId === activeClipId;
      btn.classList.toggle("active", isCurrent);
      if (isCurrent) {
        btn.setAttribute("aria-current", "true");
      } else {
        btn.removeAttribute("aria-current");
      }
    });
  }

  function createThumbImage(clip) {
    const thumbUrl = resolveThumbnailUrl(clip);
    const remoteThumb = getRemoteThumbUrl(clip);
    if (thumbUrl) {
      const img = document.createElement("img");
      img.src = thumbUrl;
      img.alt = clip.title || clip.id;
      img.loading = "lazy";
      img.onerror = () => {
        if (remoteThumb && img.src !== remoteThumb) {
          img.src = remoteThumb;
        }
      };
      return img;
    }
    const fallback = document.createElement("span");
    fallback.className = "thumb-fallback";
    fallback.textContent = "▶";
    return fallback;
  }

  function renderGallery(clips) {
    galleryGridEl.innerHTML = "";
    if (!clips.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = allClips.length
        ? "Tidak ada video yang cocok dengan pencarian."
        : "Belum ada video.";
      galleryGridEl.appendChild(empty);
      return;
    }

    for (const clip of clips) {
      const card = document.createElement("button");
      card.type = "button";
      card.className = "tile-card";
      card.dataset.clipId = clip.id;
      card.setAttribute("role", "listitem");

      const thumb = document.createElement("div");
      thumb.className = "tile-thumb";
      thumb.appendChild(createThumbImage(clip));

      const playOverlay = document.createElement("div");
      playOverlay.className = "tile-play-badge";
      playOverlay.setAttribute("aria-hidden", "true");
      const playCircle = document.createElement("span");
      playCircle.textContent = "▶";
      playOverlay.appendChild(playCircle);
      thumb.appendChild(playOverlay);

      const dur = document.createElement("span");
      dur.className = "thumb-duration";
      dur.textContent = clip.durationLabel || "00:00";
      thumb.appendChild(dur);

      if (Array.isArray(clip.subtitles) && clip.subtitles.length > 0) {
        const cc = document.createElement("span");
        cc.className = "thumb-cc-badge";
        cc.textContent = clip.subtitles.length > 1 ? `CC ${clip.subtitles.length}` : "CC";
        cc.title = `Subtitle: ${clip.subtitles.map((s) => s.label).join(", ")}`;
        thumb.appendChild(cc);
      }

      const body = document.createElement("div");
      body.className = "tile-body";

      const title = document.createElement("div");
      title.className = "tile-title";
      title.textContent = clip.title || clip.id;

      body.appendChild(title);
      card.appendChild(thumb);
      card.appendChild(body);
      card.addEventListener("click", () =>
        openPlayer(clip, { autoplay: true, syncUrl: true, pushHistory: true })
      );

      galleryGridEl.appendChild(card);
    }
  }

  function renderPlaylist(clips) {
    playlistEl.innerHTML = "";
    if (!clips.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = allClips.length
        ? "Tidak ada video yang cocok dengan pencarian."
        : "Belum ada video.";
      playlistEl.appendChild(empty);
      return;
    }

    for (const clip of clips) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "clip-item";
      btn.dataset.clipId = clip.id;
      btn.setAttribute("role", "listitem");

      const thumbWrap = document.createElement("div");
      thumbWrap.className = "thumb-wrap";
      thumbWrap.appendChild(createThumbImage(clip));

      const body = document.createElement("div");
      body.className = "clip-item-body";

      const title = document.createElement("div");
      title.className = "clip-item-title";
      title.textContent = clip.title || clip.id;

      const metaParts = [clip.durationLabel || "00:00"];
      if (Array.isArray(clip.audioTracks) && clip.audioTracks.length > 1) {
        metaParts.push(`${clip.audioTracks.length} Audio`);
      }
      if (Array.isArray(clip.subtitles) && clip.subtitles.length > 0) {
        metaParts.push(clip.subtitles.length > 1 ? `CC (${clip.subtitles.length})` : "CC");
      }
      const meta = document.createElement("div");
      meta.className = "clip-item-meta";
      meta.textContent = metaParts.join(" • ");

      body.appendChild(title);
      body.appendChild(meta);
      btn.appendChild(thumbWrap);
      btn.appendChild(body);
      btn.addEventListener("click", () =>
        openPlayer(clip, { autoplay: true, syncUrl: true, pushHistory: false })
      );

      playlistEl.appendChild(btn);
    }

    highlightActivePlaylistItem();
  }

  function applyFilter(queryText) {
    const q = (queryText || "").trim().toLowerCase();
    if (!q) {
      filteredClips = [...allClips];
    } else {
      filteredClips = allClips.filter((c) => {
        const hay = [
          c.id,
          c.title,
          c.description,
          ...(Array.isArray(c.tags) ? c.tags : []),
        ]
          .join(" ")
          .toLowerCase();
        return hay.includes(q);
      });
    }
    renderGallery(filteredClips);
    renderPlaylist(filteredClips);
  }

  function stepClip(delta) {
    const idx = allClips.findIndex((c) => c.id === activeClipId);
    const nextIdx = idx + delta;
    if (nextIdx >= 0 && nextIdx < allClips.length) {
      openPlayer(allClips[nextIdx], { autoplay: true, syncUrl: true, pushHistory: false });
    }
  }

  function formatTimestamp(sec) {
    const total = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  }

  function isTimeBuffered(t) {
    const buf = videoEl.buffered;
    for (let i = 0; i < buf.length; i++) {
      if (buf.start(i) <= t + 0.25 && buf.end(i) >= t) {
        return true;
      }
    }
    return false;
  }

  videoEl.addEventListener("seeking", () => {
    const t = videoEl.currentTime || 0;
    if (!isTimeBuffered(t)) {
      prefetchMgr.clearPendingOnSeek();
      showStatus(`Melompat ke ${formatTimestamp(t)}...`);
    }
  });

  videoEl.addEventListener("seeked", () => {
    showStatus("");
    renderActiveSubtitleCues();
  });

  videoEl.addEventListener("loadedmetadata", () => {
    enforceDesiredSubtitle();
  });

  videoEl.addEventListener("playing", () => {
    showStatus("");
    enforceDesiredSubtitle();
    ensureSubtitleRaf();
    bumpFullscreenActivity();
  });

  videoEl.addEventListener("pause", () => {
    stopSubtitleRaf();
    renderActiveSubtitleCues();
    bumpFullscreenActivity();
  });

  videoEl.addEventListener("timeupdate", () => {
    if (desiredSubIdx >= 0 && !isNativeVideoFullscreen()) {
      renderActiveSubtitleCues();
    }
  });

  videoEl.addEventListener(
    "dblclick",
    (e) => {
      e.preventDefault();
      e.stopImmediatePropagation();
      togglePlayerFullscreen();
    },
    true
  );

  function handleFullscreenChange() {
    suppressTrackChangeUntil = performance.now() + 500;
    if (playerShellEl) {
      playerShellEl.classList.remove("fs-idle");
    }
    updateFsFloatingLabels();
    enforceDesiredSubtitle();
    bumpFullscreenActivity();
  }

  document.addEventListener("fullscreenchange", handleFullscreenChange);
  document.addEventListener("webkitfullscreenchange", handleFullscreenChange);

  if (playerShellEl) {
    playerShellEl.addEventListener("mousemove", bumpFullscreenActivity);
    playerShellEl.addEventListener("mousedown", bumpFullscreenActivity);
    playerShellEl.addEventListener("touchstart", bumpFullscreenActivity, { passive: true });
  }

  if (fsToggleBtn) {
    fsToggleBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      togglePlayerFullscreen();
    });
  }

  if (fullscreenBtn) {
    fullscreenBtn.addEventListener("click", () => {
      togglePlayerFullscreen();
    });
  }

  if (fsAudioCycleBtn) {
    fsAudioCycleBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (activeAudioList.length <= 1) return;
      const nextIdx = (activeAudioIdx + 1) % activeAudioList.length;
      showStatus(`Audio: ${activeAudioList[nextIdx].label}`);
      setActiveAudioTrack(nextIdx, { savePref: true });
      bumpFullscreenActivity();
    });
  }

  if (fsSubCycleBtn) {
    fsSubCycleBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (!activeSubtitleList.length) return;
      // Siklus: bahasa 0 -> bahasa 1 -> ... -> Off (-1) -> bahasa 0
      const nextIdx = desiredSubIdx + 1 >= activeSubtitleList.length ? -1 : desiredSubIdx + 1;
      setActiveSubtitleIndex(nextIdx, { savePref: true });
      bumpFullscreenActivity();
    });
  }

  videoEl.addEventListener("waiting", () => {
    if (!videoEl.seeking) {
      showStatus("Buffering...");
    }
  });

  videoEl.addEventListener("ended", () => {
    if (autoNextToggle.checked) {
      stepClip(1);
    }
  });

  brandHome.addEventListener("click", (e) => {
    e.preventDefault();
    if (isPlayerOpen()) {
      openGallery({ syncUrl: true, pushHistory: true });
    }
  });

  backToGalleryBtn.addEventListener("click", () => {
    openGallery({ syncUrl: true, pushHistory: true });
  });

  prevBtn.addEventListener("click", () => stepClip(-1));
  nextBtn.addEventListener("click", () => stepClip(1));

  qualitySelect.addEventListener("change", () => {
    if (hlsInstance) {
      hlsInstance.currentLevel = Number(qualitySelect.value);
    }
  });

  if (audioSelect) {
    audioSelect.addEventListener("change", () => {
      const nextIdx = Number(audioSelect.value);
      if (activeAudioList[nextIdx]) {
        showStatus(`Audio: ${activeAudioList[nextIdx].label}`);
      }
      setActiveAudioTrack(nextIdx, { savePref: true });
    });
  }

  if (subtitleSelect) {
    subtitleSelect.addEventListener("change", () => {
      setActiveSubtitleIndex(Number(subtitleSelect.value), { savePref: true });
    });
  }

  if (subtitleSizeSelect) {
    subtitleSizeSelect.addEventListener("change", () => {
      applySubtitleSize(subtitleSizeSelect.value);
    });
  }

  if (videoEl.textTracks && typeof videoEl.textTracks.addEventListener === "function") {
    videoEl.textTracks.addEventListener("change", () => {
      if (syncingSubtitleTracks || performance.now() < suppressTrackChangeUntil || !subtitleSelect) {
        return;
      }
      let showingIdx = -1;
      for (let i = 0; i < videoEl.textTracks.length; i++) {
        if (videoEl.textTracks[i].mode === "showing") {
          showingIdx = i;
          break;
        }
      }
      desiredSubIdx = showingIdx;
      subtitleSelect.value = String(showingIdx);
      if (showingIdx >= 0) {
        lastActiveSubIdx = showingIdx;
      }
    });
  }

  gallerySearchInput.addEventListener("input", () => {
    if (searchInput.value !== gallerySearchInput.value) {
      searchInput.value = gallerySearchInput.value;
    }
    applyFilter(gallerySearchInput.value);
  });

  searchInput.addEventListener("input", () => {
    if (gallerySearchInput.value !== searchInput.value) {
      gallerySearchInput.value = searchInput.value;
    }
    applyFilter(searchInput.value);
  });

  copyLinkBtn.addEventListener("click", async () => {
    const url = window.location.href;
    try {
      await navigator.clipboard.writeText(url);
      const old = copyLinkBtn.textContent;
      copyLinkBtn.textContent = "Tersalin ✓";
      setTimeout(() => {
        copyLinkBtn.textContent = old;
      }, 1600);
    } catch {
      window.prompt("Salin tautan video:", url);
    }
  });

  window.addEventListener("popstate", () => {
    const requestedId = new URLSearchParams(window.location.search).get("clip");
    if (requestedId) {
      const found = allClips.find((c) => c.id === requestedId);
      if (found) {
        openPlayer(found, { autoplay: false, syncUrl: false, pushHistory: false });
        return;
      }
    }
    openGallery({ syncUrl: false, pushHistory: false });
  });

  document.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (!isPlayerOpen()) return;

    if (e.key === "n" || e.key === "N") {
      stepClip(1);
    } else if (e.key === "p" || e.key === "P") {
      stepClip(-1);
    } else if (e.key === "a" || e.key === "A") {
      if (activeAudioList.length > 1) {
        const nextIdx = (activeAudioIdx + 1) % activeAudioList.length;
        showStatus(`Audio: ${activeAudioList[nextIdx].label}`);
        setActiveAudioTrack(nextIdx, { savePref: true });
      }
    } else if (e.key === "c" || e.key === "C") {
      if (activeSubtitleList.length > 0 && subtitleSelect) {
        const cur = Number(subtitleSelect.value);
        if (cur >= 0) {
          setActiveSubtitleIndex(-1, { savePref: true });
        } else {
          setActiveSubtitleIndex(
            lastActiveSubIdx < activeSubtitleList.length ? lastActiveSubIdx : 0,
            { savePref: true }
          );
        }
      }
    } else if (e.key === "m" || e.key === "M") {
      videoEl.muted = !videoEl.muted;
    } else if (e.key === "f" || e.key === "F") {
      togglePlayerFullscreen();
    }
  });

  async function fetchManifest() {
    if (!isFileProtocol) {
      try {
        const resp = await fetch(withCacheBust("./clips.json"), { cache: "no-store" });
        if (resp.ok) {
          return await resp.json();
        }
      } catch {
        // fallback ke raw repo milik domain ini sendiri
      }
    }

    if (DEFAULT_REPO_RAW_BASE) {
      const repoResp = await fetch(withCacheBust(DEFAULT_REPO_RAW_BASE + "clips.json"), {
        cache: "no-store",
      });
      if (repoResp.ok) {
        return await repoResp.json();
      }
      throw new Error(`HTTP ${repoResp.status}`);
    }

    throw new Error("clips.json tidak ditemukan.");
  }

  async function fetchOptionalPreviews() {
    const urls = [];
    if (!isFileProtocol) {
      urls.push("./live_previews.json");
    }
    if (repoRawBase) {
      urls.push(repoRawBase + "live_previews.json");
    }
    for (const u of urls) {
      try {
        const resp = await fetch(withCacheBust(u), { cache: "no-store" });
        if (resp.ok) {
          const parsed = await resp.json();
          if (Array.isArray(parsed.clips)) return parsed.clips;
        }
      } catch {
        // Optional file, ignore if absent
      }
    }
    return [];
  }

  async function init() {
    try {
      const savedSize = (() => {
        try {
          return localStorage.getItem(SUB_SIZE_KEY) || "md";
        } catch {
          return "md";
        }
      })();
      applySubtitleSize(savedSize);

      const data = await fetchManifest();
      if (data.repo && data.repo.rawUrl) {
        repoRawBase = data.repo.rawUrl;
      }
      if (data.repo && data.repo.owner && data.repo.name) {
        mainRepoFull = `${data.repo.owner}/${data.repo.name}`;
      }

      const mainClips = Array.isArray(data.clips) ? data.clips : [];
      const previewClips = await fetchOptionalPreviews();
      const existingIds = new Set(mainClips.map((c) => c.id));
      const merged = [
        ...mainClips,
        ...previewClips.filter((p) => p && p.id && !existingIds.has(p.id)),
      ].sort((a, b) => {
        const aSample = a.id === "sample-clip" ? 1 : 0;
        const bSample = b.id === "sample-clip" ? 1 : 0;
        if (aSample !== bSample) return aSample - bSample;
        return String(b.createdAt || "").localeCompare(String(a.createdAt || ""));
      });

      allClips = merged;
      filteredClips = [...allClips];

      clipCountBadge.textContent = `${allClips.length} Video`;
      renderGallery(filteredClips);
      renderPlaylist(filteredClips);

      const params = new URLSearchParams(window.location.search);
      const requestedId = params.get("clip");
      const matched = requestedId
        ? allClips.find((c) => c.id === requestedId)
        : null;

      if (matched) {
        openPlayer(matched, { autoplay: false, syncUrl: false, pushHistory: false });
      } else {
        openGallery({ syncUrl: false, pushHistory: false });
      }
    } catch {
      clipCountBadge.textContent = "Error";
      showStatus("Gagal memuat daftar video.", true);
      galleryGridEl.innerHTML =
        '<div class="empty-state">Gagal memuat daftar video.</div>';
      playlistEl.innerHTML =
        '<div class="empty-state">Gagal memuat daftar video.</div>';
    }
  }

  init();
})();
