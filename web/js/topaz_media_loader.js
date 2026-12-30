import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";
import {
  normalizeMediaState, addMedia, removeMedia, moveMedia, updateTrim, detachAudio, toggleVideoMute,
} from "./topaz_media_state.mjs?v=2";
import { openVideoTrimEditor, openAudioTrimEditor } from "./topaz_media_trim.js";

if (!document.querySelector('link[data-topaz-media-style]')) {
  const css = document.createElement("link");
  css.rel = "stylesheet";
  css.dataset.topazMediaStyle = "true";
  css.href = new URL("../css/topaz_media_loader.css", import.meta.url).href;
  document.head.appendChild(css);
}

const PLAY_ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 2.5 13 8l-9 5.5Z" fill="currentColor"/></svg>';
const PAUSE_ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 3v10M12 3v10" fill="none" stroke="currentColor" stroke-width="2.5"/></svg>';
const UPLOAD_ICON = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 13V3m0 0L6 7m4-4 4 4M3 12v4h14v-4" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const SCISSORS_ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="4" cy="4" r="2" fill="none" stroke="currentColor"/><circle cx="4" cy="12" r="2" fill="none" stroke="currentColor"/><path d="m5.5 5.5 8 8M5.5 10.5l8-8" fill="none" stroke="currentColor" stroke-linecap="round"/></svg>';
const SPEAKER_ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 6h3l4-3v10L5 10H2Z" fill="currentColor"/><path d="M11 5c1.4 1.6 1.4 4.4 0 6M13 3c2.4 2.8 2.4 7.2 0 10" fill="none" stroke="currentColor" stroke-linecap="round"/></svg>';
const MUTED_ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 6h3l4-3v10L5 10H2Z" fill="currentColor"/><path d="m11 5 4 6m0-6-4 6" fill="none" stroke="currentColor" stroke-linecap="round"/></svg>';

function el(tag, className = "", text = "") {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  return element;
}

function mediaKind(file) {
  if (file.type.startsWith("video/") || /\.(mp4|mov|webm|mkv|avi)$/i.test(file.name)) return "video";
  if (file.type.startsWith("audio/") || /\.(mp3|wav|flac|m4a|aac|ogg|oga|opus|wma|aif|aiff)$/i.test(file.name)) return "audio";
  return null;
}

export function mediaUrl(name) {
  const parts = String(name).replaceAll("\\", "/").split("/").filter(Boolean);
  const filename = parts.pop() || "";
  return api.apiURL("/view?" + new URLSearchParams({
    filename,
    subfolder: parts.join("/"),
    type: "input",
  }));
}

export async function uploadMedia(file) {
  const body = new FormData();
  body.append("image", file, file.name);
  body.append("type", "input");
  const response = await api.fetchApi("/upload/image", { method: "POST", body });
  if (!response.ok) throw new Error(`${file.name}: 上传失败 (${response.status})`);
  const result = await response.json();
  return [result.subfolder, result.name].filter(Boolean).join("/");
}

export async function mediaInfo(name) {
  const response = await api.fetchApi(`/topaz/media/info?name=${encodeURIComponent(name)}`);
  const result = await response.json();
  if (!response.ok || result.error) throw new Error(result.error || `HTTP ${response.status}`);
  return result;
}

function showError(summary, error) {
  app.extensionManager?.toast?.add?.({
    severity: "error",
    summary,
    detail: error?.message || String(error),
    life: 5000,
  });
}

function hideStateWidget(widget) {
  if (!widget) return;
  widget.hidden = true;
  widget.options = { ...widget.options, hidden: true };
  widget.computeSize = () => [0, -4];
}

function createPanel(node) {
  const root = el("div", "topaz-media-root");
  root.addEventListener("pointerdown", event => event.stopPropagation());
  const stateWidget = node.widgets?.find(widget => widget.name === "media_state");
  hideStateWidget(stateWidget);

  const readState = () => {
    try {
      return normalizeMediaState(JSON.parse(stateWidget?.value || node.properties?.topaz_media_state || "{}"));
    } catch {
      return normalizeMediaState({});
    }
  };
  let restoring = true;
  let state = readState();
  let activeMedia = null;
  let suppressClickUntil = 0;

  const persist = () => {
    const value = JSON.stringify(state);
    if (stateWidget) stateWidget.value = value;
    node.properties = { ...node.properties, topaz_media_state: value };
    if (!restoring) node.graph?.change?.();
  };

  let domWidget = null;
  let lastContentHeight = 0;
  const fitHeight = () => {
    if (!node.size || !domWidget) return;
    const contentHeight = Math.max(180, root.scrollHeight + 12);
    if (contentHeight === lastContentHeight) return;
    lastContentHeight = contentHeight;
    domWidget.computedHeight = contentHeight;
    node.setSize([node.size[0], contentHeight + 110]);
    node.setDirtyCanvas?.(true, true);
  };

  const stopActiveMedia = (reset = true) => {
    if (!activeMedia) return;
    const { media, entry, button, duration, updateDuration } = activeMedia;
    media.pause();
    if (reset) {
      try { media.currentTime = entry.trimStart; } catch { /* metadata not ready */ }
    }
    button.innerHTML = PLAY_ICON;
    button.setAttribute("aria-label", "播放");
    updateDuration();
    activeMedia = null;
    if (duration) duration.classList.remove("topaz-media-duration-playing");
  };

  const selectionEnd = (media, entry) => {
    const duration = Number.isFinite(media.duration) ? media.duration : media._topazDuration || 0;
    if (entry.trimEnd !== null) return Math.min(entry.trimEnd, duration || entry.trimEnd);
    return duration;
  };

  const updatePlayState = (media, entry, button, time) => {
    const updateDuration = () => {
      const end = selectionEnd(media, entry);
      const seconds = Math.max(0, end - entry.trimStart);
      time.textContent = `${String(Math.round(seconds)).padStart(2, "0")} s`;
    };
    media.addEventListener("loadedmetadata", () => {
      updateDuration();
      try { media.currentTime = entry.trimStart; } catch { /* ignored */ }
    });
    media.addEventListener("timeupdate", () => {
      if (!media.paused && media.currentTime >= selectionEnd(media, entry)) {
        if (activeMedia?.media === media) stopActiveMedia();
        else {
          media.pause();
          media.currentTime = entry.trimStart;
        }
      }
    });
    media.addEventListener("ended", () => {
      if (activeMedia?.media === media) stopActiveMedia();
    });
    media.addEventListener("play", () => {
      button.innerHTML = PAUSE_ICON;
      button.setAttribute("aria-label", "暂停");
    });
    media.addEventListener("pause", () => {
      button.innerHTML = PLAY_ICON;
      button.setAttribute("aria-label", "播放");
    });
    updateDuration();
    return updateDuration;
  };

  const togglePlayback = (media, entry, button, time, updateDuration) => {
    if (activeMedia?.media === media && !media.paused) {
      stopActiveMedia();
      return;
    }
    stopActiveMedia();
    activeMedia = { media, entry, button, duration: time, updateDuration };
    media.currentTime = entry.trimStart;
    media.play().catch(error => {
      activeMedia = null;
      button.innerHTML = PLAY_ICON;
      showError("媒体播放失败", error);
    });
  };

  const commitMove = (entry, targetId) => {
    if (!targetId || targetId === entry.id) return;
    state = moveMedia(state, entry.kind, entry.id, targetId);
    persist();
    render();
  };

  const installReorder = (card, entry) => {
    card.tabIndex = 0;
    card.setAttribute("aria-label", `${entry.displayName}，长按拖拽排序，Alt 加左右方向键移动`);
    card.addEventListener("keydown", event => {
      if (!event.altKey || !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
      event.preventDefault();
      const items = state[entry.kind === "video" ? "videos" : "audios"];
      const index = items.findIndex(item => item.id === entry.id);
      const delta = ["ArrowLeft", "ArrowUp"].includes(event.key) ? -1 : 1;
      const target = items[index + delta];
      if (target) commitMove(entry, target.id);
    });
    card.addEventListener("pointerdown", event => {
      if (event.button !== 0 || !event.isPrimary || event.target.closest("button")) return;
      const pointerId = event.pointerId;
      const originX = event.clientX;
      const originY = event.clientY;
      let dragging = false;
      let targetCard = null;
      let timer = window.setTimeout(() => {
        dragging = true;
        suppressClickUntil = Date.now() + 500;
        card.classList.add("topaz-media-reorder-source");
        card.setPointerCapture(pointerId);
      }, 350);
      const clearTarget = () => {
        targetCard?.classList.remove("topaz-media-reorder-target");
        targetCard = null;
      };
      const move = moveEvent => {
        if (moveEvent.pointerId !== pointerId) return;
        if (!dragging) {
          if (Math.hypot(moveEvent.clientX - originX, moveEvent.clientY - originY) > 8) {
            clearTimeout(timer);
            cleanup();
          }
          return;
        }
        moveEvent.preventDefault();
        const candidate = document.elementFromPoint(moveEvent.clientX, moveEvent.clientY)?.closest?.("[data-media-id]");
        const valid = candidate && root.contains(candidate) && candidate.dataset.mediaKind === entry.kind && candidate !== card;
        clearTarget();
        if (valid) {
          targetCard = candidate;
          targetCard.classList.add("topaz-media-reorder-target");
        }
      };
      const finish = finishEvent => {
        if (finishEvent.pointerId !== pointerId) return;
        clearTimeout(timer);
        const targetId = targetCard?.dataset.mediaId;
        cleanup();
        if (!dragging) return;
        finishEvent.preventDefault();
        suppressClickUntil = Date.now() + 500;
        commitMove(entry, targetId);
      };
      const cancel = cancelEvent => {
        if (cancelEvent.key === "Escape" || cancelEvent.type === "pointercancel") {
          clearTimeout(timer);
          cleanup();
        }
      };
      const cleanup = () => {
        window.removeEventListener("pointermove", move, true);
        window.removeEventListener("pointerup", finish, true);
        window.removeEventListener("pointercancel", cancel, true);
        window.removeEventListener("keydown", cancel, true);
        card.classList.remove("topaz-media-reorder-source");
        clearTarget();
        try {
          if (card.hasPointerCapture(pointerId)) card.releasePointerCapture(pointerId);
        } catch { /* capture already released */ }
      };
      window.addEventListener("pointermove", move, true);
      window.addEventListener("pointerup", finish, true);
      window.addEventListener("pointercancel", cancel, true);
      window.addEventListener("keydown", cancel, true);
    });
  };

  const createCard = (entry, index) => {
    const card = el("article", "topaz-media-card");
    card.dataset.mediaId = entry.id;
    card.dataset.mediaKind = entry.kind;
    let media;
    let fallback = null;
    if (entry.kind === "video") {
      media = el("video", "topaz-media-preview");
      media.src = mediaUrl(entry.name);
      media.preload = "metadata";
      media.playsInline = true;
      media.draggable = false;
      media.muted = Boolean(entry.muted);
      card.appendChild(media);
      media.addEventListener("error", () => {
        media.style.display = "none";
        if (!fallback) {
          fallback = el("div", "topaz-media-preview-fallback", "▣");
          card.insertBefore(fallback, card.firstChild);
        }
      });
    } else {
      const icon = el("div", "topaz-media-audio-icon", "♫");
      card.appendChild(icon);
      media = new Audio(mediaUrl(entry.name));
      media.preload = "metadata";
    }

    const play = el("button", "topaz-media-play");
    play.type = "button";
    play.innerHTML = PLAY_ICON;
    play.setAttribute("aria-label", "播放");
    const time = el("span", "topaz-media-duration", "-- s");
    const updateDuration = updatePlayState(media, entry, play, time);
    mediaInfo(entry.name).then(info => {
      media._topazDuration = info.duration;
      updateDuration();
    }).catch(() => {});
    play.addEventListener("click", event => {
      event.stopPropagation();
      togglePlayback(media, entry, play, time, updateDuration);
    });
    card.append(play, time);
    if (entry.kind === "video") {
      const mute = el("button", `topaz-media-mute${entry.muted ? " is-muted" : ""}`);
      mute.type = "button";
      mute.innerHTML = entry.muted ? MUTED_ICON : SPEAKER_ICON;
      mute.title = entry.muted ? "取消静音" : "静音";
      mute.setAttribute("aria-label", mute.title);
      mute.setAttribute("aria-pressed", String(Boolean(entry.muted)));
      mute.addEventListener("click", event => {
        event.stopPropagation();
        state = toggleVideoMute(state, entry.id);
        persist();
        render();
      });
      card.appendChild(mute);
    }
    if (entry.kind === "video" || entry.kind === "audio") {
      const trim = el("button", "topaz-media-trim");
      trim.type = "button";
      trim.innerHTML = SCISSORS_ICON;
      trim.title = entry.kind === "video" ? "截取视频" : "截取音频";
      trim.setAttribute("aria-label", `截取 ${entry.displayName}`);
      trim.addEventListener("click", async event => {
        event.stopPropagation();
        stopActiveMedia();
        if (entry.kind === "audio") {
          openAudioTrimEditor({
            entry,
            sourceUrl: mediaUrl(entry.name),
            onSave: (start, end) => {
              state = updateTrim(state, "audio", entry.id, start, end);
              persist();
              render();
            },
          });
          return;
        }
        let info;
        try {
          info = await mediaInfo(entry.name);
        } catch (error) {
          showError("视频信息读取失败", error);
          return;
        }
        openVideoTrimEditor({
          entry,
          sourceUrl: mediaUrl(entry.name),
          mediaDuration: info.duration,
          onSave: (start, end) => {
            state = updateTrim(state, "video", entry.id, start, end);
            persist();
            render();
          },
          onDetach: async (start, end) => {
            try {
              const selectionState = updateTrim(state, "video", entry.id, start, end);
              const next = detachAudio(selectionState, entry.id, info.hasAudio);
              state = { ...next, videos: state.videos };
              persist();
              render();
            } catch (error) {
              showError("音频分离失败", error);
            }
          },
        });
      });
      card.appendChild(trim);
    }

    const footer = el("footer", "topaz-media-name");
    footer.textContent = `${entry.kind} ${index + 1}: ${entry.displayName}`;
    footer.title = entry.displayName;
    const remove = el("button", "topaz-media-remove", "×");
    remove.type = "button";
    remove.title = "移除素材";
    remove.setAttribute("aria-label", `移除 ${entry.displayName}`);
    remove.addEventListener("click", event => {
      event.stopPropagation();
      if (activeMedia?.media === media) stopActiveMedia();
      state = removeMedia(state, entry.kind, entry.id);
      persist();
      render();
    });
    card.append(footer, remove);
    installReorder(card, entry);
    card.addEventListener("click", event => {
      if (Date.now() < suppressClickUntil) event.stopPropagation();
    });
    return card;
  };

  const acceptFiles = async (files, kind) => {
    for (const file of files) {
      if (mediaKind(file) !== kind) continue;
      try {
        const name = await uploadMedia(file);
        state = addMedia(state, {
          id: globalThis.crypto.randomUUID(),
          kind,
          name,
          displayName: file.name,
          sourceId: null,
          muted: false,
          trimStart: 0,
          trimEnd: null,
        });
        persist();
        render();
      } catch (error) {
        showError("媒体上传失败", error);
      }
    }
  };

  const createSection = (kind, title) => {
    const section = el("section", "topaz-media-section");
    section.appendChild(el("div", "topaz-media-section-title", title));
    const grid = el("div", "topaz-media-grid");
    const entries = state[kind === "video" ? "videos" : "audios"];
    entries.forEach((entry, index) => grid.appendChild(createCard(entry, index)));
    const add = el("button", "topaz-media-add");
    add.type = "button";
    add.innerHTML = `${UPLOAD_ICON}<span>+ 添加${kind === "video" ? "视频" : "音频"}</span>`;
    const input = document.createElement("input");
    input.type = "file";
    input.multiple = true;
    input.accept = `${kind}/*`;
    input.hidden = true;
    add.addEventListener("click", () => input.click());
    input.addEventListener("change", () => {
      const files = Array.from(input.files);
      input.value = "";
      acceptFiles(files, kind);
    });
    grid.append(add, input);
    section.appendChild(grid);
    section.addEventListener("dragover", event => {
      if (event.dataTransfer?.types?.includes("Files")) event.preventDefault();
    });
    section.addEventListener("drop", event => {
      event.preventDefault();
      acceptFiles(event.dataTransfer.files, kind);
    });
    return section;
  };

  function render() {
    stopActiveMedia();
    root.replaceChildren(
      createSection("video", "视频区"),
      createSection("audio", "音频区"),
    );
    fitHeight();
    setTimeout(fitHeight, 0);
  }

  const originalConfigure = node.onConfigure;
  node.onConfigure = function (...args) {
    restoring = true;
    const result = originalConfigure?.apply(this, args);
    if (args[0]?.properties?.topaz_media_state && stateWidget) {
      stateWidget.value = args[0].properties.topaz_media_state;
    }
    state = readState();
    restoring = false;
    render();
    return result;
  };

  const originalSerialize = node.onSerialize;
  node.onSerialize = function (...args) {
    persist();
    if (args[0]) {
      args[0].properties = { ...args[0].properties, topaz_media_state: JSON.stringify(state) };
    }
    return originalSerialize?.apply(this, args);
  };

  const originalResize = node.onResize;
  node.onResize = function (...args) {
    const result = originalResize?.apply(this, args);
    fitHeight();
    return result;
  };

  const originalRemoved = node.onRemoved;
  node.onRemoved = function (...args) {
    stopActiveMedia();
    resizeObserver.disconnect();
    return originalRemoved?.apply(this, args);
  };
  domWidget = node.addDOMWidget("media_panel", "media_panel", root, {
    serialize: false,
    hideOnZoom: false,
  });
  domWidget.computeSize = function (width) {
    this.computedHeight = Math.max(180, root.scrollHeight + 12);
    return [width, this.computedHeight];
  };
  const resizeObserver = new ResizeObserver(fitHeight);
  resizeObserver.observe(root);
  if (node.size[0] < 640) node.setSize([720, node.size[1]]);
  restoring = false;
  persist();
  render();
}

app.registerExtension({
  name: "TopazStarlight.MediaLoader",
  async beforeRegisterNodeDef(nodeType, nodeData) {
    if (nodeData.name !== "TopazMediaLoader") return;
    const original = nodeType.prototype.onNodeCreated;
    nodeType.prototype.onNodeCreated = function () {
      const result = original?.apply(this, arguments);
      createPanel(this);
      return result;
    };
  },
});
