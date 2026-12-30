import {
  formatTimecode,
  parseTimecode,
  normalizeSelection,
  moveSelection,
  zoomSelectionView,
} from "./topaz_trim_math.mjs";

const PLAY_ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 2.5 13 8l-9 5.5Z" fill="currentColor"/></svg>';
const PAUSE_ICON = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 3v10M12 3v10" fill="none" stroke="currentColor" stroke-width="2.5"/></svg>';
let activeDialog = null;

function el(tag, className = "", text = "") {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  return element;
}

function createDialog(titleText) {
  if (activeDialog?.isConnected) activeDialog.close("cancel");
  const dialog = el("dialog", "topaz-media-trim-dialog");
  dialog.setAttribute("closedby", "any");
  const title = el("h1", "topaz-media-trim-title", titleText);
  title.id = `topaz-media-trim-title-${globalThis.crypto.randomUUID()}`;
  dialog.setAttribute("aria-labelledby", title.id);
  dialog.appendChild(title);
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    dialog.addEventListener("click", event => {
      if (event.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      const outside = event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom;
      if (outside) dialog.close("cancel");
    });
  }
  document.body.appendChild(dialog);
  activeDialog = dialog;
  dialog.addEventListener("close", () => {
    if (activeDialog === dialog) activeDialog = null;
  });
  dialog.showModal();
  return dialog;
}

function timeBox(label, value = "") {
  const box = el("div", "topaz-media-trim-time");
  const caption = el("label", "", label);
  const input = document.createElement("input");
  input.value = value;
  input.setAttribute("aria-label", label);
  caption.appendChild(input);
  box.appendChild(caption);
  return { box, input };
}

function button(text, className = "") {
  const control = el("button", className, text);
  control.type = "button";
  return control;
}

function drawTimeline(canvas, context) {
  const { duration, viewStart, viewEnd, start, end, media } = context;
  if (!duration) return;
  const ratio = Math.max(1, window.devicePixelRatio || 1);
  const rect = canvas.getBoundingClientRect();
  const width = Math.max(1, Math.round(rect.width * ratio));
  const height = Math.max(1, Math.round(rect.height * ratio));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#0d1720";
  ctx.fillRect(0, 0, width, height);
  const xFor = seconds => (seconds - viewStart) / Math.max(0.001, viewEnd - viewStart) * width;
  ctx.fillStyle = "rgba(4,10,15,.65)";
  ctx.fillRect(0, 0, Math.max(0, xFor(start)), height);
  ctx.fillRect(xFor(end), 0, Math.max(0, width - xFor(end)), height);
  ctx.fillStyle = "rgba(10,164,214,.16)";
  ctx.fillRect(xFor(start), 0, Math.max(0, xFor(end) - xFor(start)), height);
  ctx.strokeStyle = "#27d9e5";
  ctx.lineWidth = Math.max(2, ratio * 2);
  for (const x of [xFor(start), xFor(end)]) {
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, height);
    ctx.stroke();
  }
  if (media && Number.isFinite(media.currentTime)) {
    ctx.strokeStyle = "#fff";
    ctx.lineWidth = ratio;
    ctx.beginPath();
    ctx.moveTo(xFor(media.currentTime), 0);
    ctx.lineTo(xFor(media.currentTime), height);
    ctx.stroke();
  }
  ctx.fillStyle = "#8095a3";
  ctx.font = `${9 * ratio}px Arial`;
  const tickCount = 6;
  for (let index = 0; index <= tickCount; index += 1) {
    const seconds = viewStart + (viewEnd - viewStart) * index / tickCount;
    const x = xFor(seconds);
    ctx.fillText(`${seconds.toFixed(seconds < 10 ? 1 : 0)}s`, Math.min(width - 24, Math.max(2, x + 2)), height - 5 * ratio);
  }
}

export function openVideoTrimEditor({ entry, sourceUrl, mediaDuration = null, onSave, onDetach }) {
  const dialog = createDialog("视频截取");
  const video = el("video", "topaz-media-trim-video");
  video.src = sourceUrl;
  video.controls = false;
  video.preload = "auto";
  const timeline = el("canvas", "topaz-media-timeline");
  const times = el("div", "topaz-media-trim-times");
  const startTime = timeBox("开始", formatTimecode(entry.trimStart));
  const endTime = timeBox("结束");
  const selected = timeBox("选区时长", "--");
  selected.input.readOnly = true;
  times.append(startTime.box, endTime.box, selected.box);
  const controls = el("div", "topaz-media-trim-controls");
  const preview = button("", "topaz-media-trim-preview");
  preview.innerHTML = PLAY_ICON;
  preview.setAttribute("aria-label", "播放选区");
  controls.append(preview, el("span", "topaz-media-trim-hint", "滚轮缩放；中键拖动视图；拖动起止手柄或整体移动选区"));
  const actions = el("div", "topaz-media-trim-actions");
  const detach = button("分离音频");
  const cancel = button("取消");
  const save = button("保存");
  actions.append(detach, cancel, save);
  dialog.append(video, timeline, times, controls, actions);

  let duration = 0;
  let start = entry.trimStart;
  let end = entry.trimEnd;
  let viewStart = 0;
  let viewEnd = 0;
  let dragging = null;
  let dragOrigin = 0;
  let dragStart = 0;
  let dragEnd = 0;
  let panOrigin = 0;
  let panViewStart = 0;
  let previewPlaying = false;

  const draw = () => drawTimeline(timeline, { duration, viewStart, viewEnd, start, end, media: video });
  const update = () => {
    stopPreview();
    startTime.input.value = formatTimecode(start);
    endTime.input.value = formatTimecode(end);
    selected.input.value = `${Math.max(0, end - start).toFixed(3)} s`;
    draw();
  };
  const stopPreview = () => {
    video.pause();
    try { video.currentTime = start; } catch { /* metadata unavailable */ }
    previewPlaying = false;
    preview.innerHTML = PLAY_ICON;
  };
  const close = () => {
    if (!dialog.isConnected) return;
    stopPreview();
    video.removeAttribute("src");
    video.load();
    dialog.remove();
  };
  const nativeClose = dialog.close.bind(dialog);
  dialog.close = returnValue => {
    nativeClose(returnValue);
    close();
  };
  dialog.addEventListener("close", close);
  detach.disabled = true;
  save.disabled = true;
  preview.disabled = true;

  const initialize = (nextDuration, allowPreview) => {
    duration = nextDuration;
    viewEnd = duration;
    [start, end] = normalizeSelection(start, end ?? duration, duration);
    try { video.currentTime = start; } catch { /* metadata unavailable */ }
    detach.disabled = false;
    save.disabled = false;
    preview.disabled = !allowPreview;
    update();
  };
  video.addEventListener("loadedmetadata", () => initialize(video.duration, true));
  if (mediaDuration > 0) initialize(mediaDuration, false);
  video.addEventListener("timeupdate", () => {
    if (previewPlaying && video.currentTime >= end) stopPreview();
    draw();
  });
  video.addEventListener("pause", () => {
    previewPlaying = false;
    preview.innerHTML = PLAY_ICON;
  });
  const readSelection = () => {
    try {
      endTime.input.setCustomValidity("");
      return normalizeSelection(parseTimecode(startTime.input.value), parseTimecode(endTime.input.value), duration);
    } catch (error) {
      endTime.input.setCustomValidity(error.message);
      endTime.input.reportValidity();
      return null;
    }
  };

  preview.addEventListener("click", async () => {
    if (previewPlaying) {
      stopPreview();
      return;
    }
    video.currentTime = start;
    try {
      await video.play();
      previewPlaying = true;
      preview.innerHTML = PAUSE_ICON;
    } catch { /* preview may be unavailable for this codec */ }
  });
  cancel.addEventListener("click", () => dialog.close("cancel"));
  save.addEventListener("click", () => {
    const selection = readSelection();
    if (!selection) return;
    [start, end] = selection;
    onSave(start, end);
    dialog.close("save");
  });
  detach.addEventListener("click", async () => {
    const selection = readSelection();
    if (!selection) return;
    [start, end] = selection;
    detach.disabled = true;
    try {
      await onDetach(start, end);
    } finally {
      detach.disabled = false;
    }
  });

  const secondsAt = event => {
    const rect = timeline.getBoundingClientRect();
    return Math.max(0, Math.min(duration, viewStart + (event.clientX - rect.left) / rect.width * (viewEnd - viewStart)));
  };
  timeline.addEventListener("wheel", event => {
    if (!duration) return;
    event.preventDefault();
    const rect = timeline.getBoundingClientRect();
    const anchor = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    [viewStart, viewEnd] = zoomSelectionView(viewStart, viewEnd, anchor, event.deltaY < 0 ? 0.8 : 1.25, duration);
    draw();
  }, { passive: false });
  timeline.addEventListener("pointerdown", event => {
    if (!duration || ![0, 1].includes(event.button)) return;
    event.preventDefault();
    const seconds = secondsAt(event);
    dragOrigin = seconds;
    dragStart = start;
    dragEnd = end;
    if (event.button === 1) {
      dragging = "view";
      panOrigin = event.clientX;
      panViewStart = viewStart;
    } else {
      const hit = (viewEnd - viewStart) * 10 / Math.max(1, timeline.clientWidth);
      if (Math.abs(seconds - start) <= hit) dragging = "start";
      else if (Math.abs(seconds - end) <= hit) dragging = "end";
      else if (seconds > start && seconds < end) dragging = "selection";
      else dragging = Math.abs(seconds - start) < Math.abs(seconds - end) ? "start" : "end";
    }
    timeline.setPointerCapture(event.pointerId);
  });
  timeline.addEventListener("pointermove", event => {
    if (!dragging) return;
    if (dragging === "view") {
      const span = viewEnd - viewStart;
      const delta = -(event.clientX - panOrigin) / Math.max(1, timeline.clientWidth) * span;
      viewStart = Math.max(0, Math.min(duration - span, panViewStart + delta));
      viewEnd = viewStart + span;
      draw();
      return;
    }
    const seconds = secondsAt(event);
    if (dragging === "start") start = Math.max(0, Math.min(end - 0.05, seconds));
    else if (dragging === "end") end = Math.min(duration, Math.max(start + 0.05, seconds));
    else [start, end] = moveSelection(dragStart, dragEnd, seconds - dragOrigin, duration);
    update();
  });
  const finishDrag = event => {
    if (!dragging) return;
    dragging = null;
    try { timeline.releasePointerCapture(event.pointerId); } catch { /* already released */ }
  };
  timeline.addEventListener("pointerup", finishDrag);
  timeline.addEventListener("pointercancel", finishDrag);
  startTime.input.addEventListener("change", () => {
    [start, end] = normalizeSelection(parseTimecode(startTime.input.value), end, duration);
    update();
  });
  endTime.input.addEventListener("change", () => {
    [start, end] = normalizeSelection(start, parseTimecode(endTime.input.value), duration);
    update();
  });
  return dialog;
}


async function decodeAudio(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`音频读取失败: ${response.status}`);
  const bytes = await response.arrayBuffer();
  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!AudioContextClass) throw new Error("当前浏览器不支持音频解码");
  const context = new AudioContextClass();
  try {
    return await context.decodeAudioData(bytes.slice(0));
  } finally {
    await context.close();
  }
}

function drawWaveform(canvas, buffer, viewStart, viewEnd, start, end, playhead) {
  if (!buffer) return;
  const ratio = Math.max(1, window.devicePixelRatio || 1);
  const rect = canvas.getBoundingClientRect();
  const width = Math.max(1, Math.round(rect.width * ratio));
  const height = Math.max(1, Math.round(rect.height * ratio));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const context = canvas.getContext("2d");
  context.fillStyle = "#0d1720";
  context.fillRect(0, 0, width, height);
  const rulerHeight = 24 * ratio;
  const waveformHeight = Math.max(1, height - rulerHeight);
  const center = waveformHeight / 2;
  const channels = Array.from({ length: buffer.numberOfChannels }, (_, index) => buffer.getChannelData(index));
  const first = Math.max(0, Math.floor(viewStart * buffer.sampleRate));
  const last = Math.min(buffer.length, Math.ceil(viewEnd * buffer.sampleRate));
  context.strokeStyle = "#587080";
  context.lineWidth = Math.max(1, ratio);
  context.beginPath();
  for (let x = 0; x < width; x += 1) {
    const from = first + (last - first) * x / width;
    const to = Math.min(last, first + (last - first) * (x + 1) / width);
    let peak = 0;
    const stride = Math.max(1, Math.floor((to - from) / 32));
    for (let sample = Math.floor(from); sample < to; sample += stride) {
      for (const data of channels) peak = Math.max(peak, Math.abs(data[sample] || 0));
    }
    const amplitude = Math.max(1, peak * waveformHeight * 0.42);
    context.moveTo(x + 0.5, center - amplitude);
    context.lineTo(x + 0.5, center + amplitude);
  }
  context.stroke();
  const xFor = seconds => (seconds - viewStart) / Math.max(0.001, viewEnd - viewStart) * width;
  context.fillStyle = "rgba(4,10,15,.62)";
  context.fillRect(0, 0, Math.max(0, xFor(start)), waveformHeight);
  context.fillRect(xFor(end), 0, Math.max(0, width - xFor(end)), waveformHeight);
  context.fillStyle = "rgba(10,164,214,.16)";
  context.fillRect(xFor(start), 0, Math.max(0, xFor(end) - xFor(start)), waveformHeight);
  context.strokeStyle = "#27d9e5";
  context.lineWidth = Math.max(2, ratio * 2);
  for (const x of [xFor(start), xFor(end)]) {
    context.beginPath();
    context.moveTo(x, 0);
    context.lineTo(x, waveformHeight);
    context.stroke();
  }
  if (playhead !== null && playhead >= viewStart && playhead <= viewEnd) {
    context.strokeStyle = "#fff";
    context.lineWidth = ratio;
    context.beginPath();
    context.moveTo(xFor(playhead), 0);
    context.lineTo(xFor(playhead), waveformHeight);
    context.stroke();
  }
  context.fillStyle = "#0b141c";
  context.fillRect(0, waveformHeight, width, rulerHeight);
  context.fillStyle = "#8095a3";
  context.font = `${9 * ratio}px Arial`;
  const tickCount = 6;
  for (let index = 0; index <= tickCount; index += 1) {
    const seconds = viewStart + (viewEnd - viewStart) * index / tickCount;
    const x = xFor(seconds);
    context.fillText(`${seconds.toFixed(seconds < 10 ? 1 : 0)}s`, Math.min(width - 24, Math.max(2, x + 2)), height - 6 * ratio);
  }
}

export function openAudioTrimEditor({ entry, sourceUrl, onSave }) {
  const dialog = createDialog("音频截取");
  const waveWrap = el("div", "topaz-media-wave-wrap");
  const wave = el("canvas", "topaz-media-timeline topaz-media-wave");
  const loading = el("div", "topaz-media-wave-loading", "正在解码音频…");
  waveWrap.append(wave, loading);
  const times = el("div", "topaz-media-trim-times");
  const startTime = timeBox("开始", formatTimecode(entry.trimStart));
  const endTime = timeBox("结束");
  const selected = timeBox("选区时长", "--");
  selected.input.readOnly = true;
  startTime.input.disabled = true;
  endTime.input.disabled = true;
  times.append(startTime.box, endTime.box, selected.box);
  const controls = el("div", "topaz-media-trim-controls");
  const preview = button("", "topaz-media-trim-preview");
  preview.innerHTML = PLAY_ICON;
  preview.setAttribute("aria-label", "试听选区");
  preview.disabled = true;
  controls.append(preview, el("span", "topaz-media-trim-hint", "滚轮缩放；中键拖动视图；点击选区试听；拖动选区移动位置"));
  const actions = el("div", "topaz-media-trim-actions");
  const cancel = button("取消");
  const save = button("保存");
  save.disabled = true;
  actions.append(cancel, save);
  dialog.append(waveWrap, times, controls, actions);

  let buffer = null;
  let start = entry.trimStart;
  let end = entry.trimEnd;
  let viewStart = 0;
  let viewEnd = 0;
  let dragging = null;
  let dragOrigin = 0;
  let dragStart = 0;
  let dragEnd = 0;
  let panOrigin = 0;
  let panViewStart = 0;
  let previewPlaying = false;
  let playheadFrame = 0;
  const previewAudio = new Audio(sourceUrl);
  previewAudio.preload = "auto";

  const draw = () => drawWaveform(wave, buffer, viewStart, viewEnd, start, end, previewPlaying ? previewAudio.currentTime : null);
  const update = () => {
    stopPreview();
    startTime.input.value = formatTimecode(start);
    endTime.input.value = formatTimecode(end);
    selected.input.value = `${Math.max(0, end - start).toFixed(3)} s`;
    draw();
  };
  const stopPreview = (reset = true) => {
    previewAudio.pause();
    if (reset && buffer) {
      try { previewAudio.currentTime = start; } catch { /* metadata unavailable */ }
    }
    previewPlaying = false;
    preview.innerHTML = PLAY_ICON;
    cancelAnimationFrame(playheadFrame);
    playheadFrame = 0;
    draw();
  };
  const close = () => {
    if (!dialog.isConnected) return;
    stopPreview(false);
    previewAudio.removeAttribute("src");
    dialog.remove();
  };
  const nativeClose = dialog.close.bind(dialog);
  dialog.close = returnValue => {
    nativeClose(returnValue);
    close();
  };
  dialog.addEventListener("close", close);
  cancel.addEventListener("click", () => dialog.close("cancel"));

  const secondsAt = event => {
    const rect = wave.getBoundingClientRect();
    return Math.max(0, Math.min(buffer.duration, viewStart + (event.clientX - rect.left) / rect.width * (viewEnd - viewStart)));
  };
  const startPreview = async () => {
    if (!buffer || end <= start) return;
    previewAudio.currentTime = start;
    try {
      await previewAudio.play();
      previewPlaying = true;
      preview.innerHTML = PAUSE_ICON;
      const animate = () => {
        if (!previewPlaying) return;
        if (previewAudio.currentTime >= end) {
          stopPreview();
          return;
        }
        draw();
        playheadFrame = requestAnimationFrame(animate);
      };
      animate();
    } catch (error) {
      loading.textContent = `试听失败: ${error.message || error}`;
      waveWrap.appendChild(loading);
    }
  };
  preview.addEventListener("click", () => previewPlaying ? stopPreview() : startPreview());
  previewAudio.addEventListener("timeupdate", () => {
    if (previewPlaying && previewAudio.currentTime >= end) stopPreview();
    draw();
  });
  previewAudio.addEventListener("ended", () => stopPreview());

  wave.addEventListener("wheel", event => {
    if (!buffer) return;
    event.preventDefault();
    const rect = wave.getBoundingClientRect();
    const anchor = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    [viewStart, viewEnd] = zoomSelectionView(viewStart, viewEnd, anchor, event.deltaY < 0 ? 0.8 : 1.25, buffer.duration);
    draw();
  }, { passive: false });
  wave.addEventListener("pointerdown", event => {
    if (!buffer || ![0, 1].includes(event.button)) return;
    event.preventDefault();
    const seconds = secondsAt(event);
    dragOrigin = seconds;
    dragStart = start;
    dragEnd = end;
    if (event.button === 1) {
      dragging = "view";
      panOrigin = event.clientX;
      panViewStart = viewStart;
    } else {
      const hit = (viewEnd - viewStart) * 10 / Math.max(1, wave.clientWidth);
      if (Math.abs(seconds - start) <= hit) dragging = "start";
      else if (Math.abs(seconds - end) <= hit) dragging = "end";
      else if (seconds > start && seconds < end) dragging = "selection";
      else dragging = Math.abs(seconds - start) < Math.abs(seconds - end) ? "start" : "end";
    }
    wave.setPointerCapture(event.pointerId);
  });
  wave.addEventListener("pointermove", event => {
    if (!dragging || !buffer) return;
    if (dragging === "view") {
      const span = viewEnd - viewStart;
      const delta = -(event.clientX - panOrigin) / Math.max(1, wave.clientWidth) * span;
      viewStart = Math.max(0, Math.min(buffer.duration - span, panViewStart + delta));
      viewEnd = viewStart + span;
      draw();
      return;
    }
    const seconds = secondsAt(event);
    if (dragging === "start") start = Math.max(0, Math.min(end - 0.05, seconds));
    else if (dragging === "end") end = Math.min(buffer.duration, Math.max(start + 0.05, seconds));
    else [start, end] = moveSelection(dragStart, dragEnd, seconds - dragOrigin, buffer.duration);
    update();
  });
  const finishDrag = event => {
    if (!dragging) return;
    const clickedSelection = dragging === "selection" && Math.abs(secondsAt(event) - dragOrigin) < 0.03;
    dragging = null;
    try { wave.releasePointerCapture(event.pointerId); } catch { /* already released */ }
    if (clickedSelection) previewPlaying ? stopPreview() : startPreview();
  };
  wave.addEventListener("pointerup", finishDrag);
  wave.addEventListener("pointercancel", finishDrag);

  const readSelection = () => {
    try {
      endTime.input.setCustomValidity("");
      return normalizeSelection(parseTimecode(startTime.input.value), parseTimecode(endTime.input.value), buffer?.duration || 0);
    } catch (error) {
      endTime.input.setCustomValidity(error.message);
      endTime.input.reportValidity();
      return null;
    }
  };
  startTime.input.addEventListener("change", () => {
    const selection = readSelection();
    if (!selection) return;
    [start, end] = selection;
    update();
  });
  endTime.input.addEventListener("change", () => {
    const selection = readSelection();
    if (!selection) return;
    [start, end] = selection;
    update();
  });
  save.addEventListener("click", () => {
    const selection = readSelection();
    if (!selection) return;
    [start, end] = selection;
    onSave(start, end);
    dialog.close("save");
  });

  (async () => {
    try {
      buffer = await decodeAudio(sourceUrl);
      if (!dialog.isConnected) return;
      [start, end] = normalizeSelection(start, end ?? buffer.duration, buffer.duration);
      viewEnd = buffer.duration;
      previewAudio.currentTime = start;
      loading.remove();
      startTime.input.disabled = false;
      endTime.input.disabled = false;
      preview.disabled = false;
      save.disabled = false;
      update();
    } catch (error) {
      loading.textContent = `音频解码失败: ${error.message || error}`;
    }
  })();
  return dialog;
}
