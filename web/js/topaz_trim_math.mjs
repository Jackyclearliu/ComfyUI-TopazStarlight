export function formatTimecode(value) {
  const seconds = Math.max(0, Number(value) || 0);
  const minutes = Math.floor(seconds / 60);
  return `${String(minutes).padStart(2, "0")}:${(seconds - minutes * 60).toFixed(3).padStart(6, "0")}`;
}

export function parseTimecode(text) {
  const value = String(text).trim();
  if (!value) throw new Error("时间不能为空");
  const parts = value.split(":").map(Number);
  if (parts.some(part => !Number.isFinite(part) || part < 0)) throw new Error("无效时间");
  return parts.reduce((total, part) => total * 60 + part, 0);
}

export function normalizeSelection(start, end, duration, minimum = 0.05) {
  const span = Math.max(0, Number(duration) || 0);
  if (span === 0) return [0, 0];
  const minSelection = Math.min(minimum, span);
  const first = Math.max(0, Math.min(Number(start) || 0, span - minSelection));
  const last = Math.max(first + minSelection, Math.min(Number(end) || span, span));
  return [first, last];
}

export function moveSelection(start, end, delta, duration) {
  const length = end - start;
  const nextStart = Math.max(0, Math.min(duration - length, start + delta));
  return [nextStart, nextStart + length];
}

export function zoomSelectionView(viewStart, viewEnd, anchorRatio, factor, duration) {
  const anchor = viewStart + (viewEnd - viewStart) * anchorRatio;
  const span = Math.max(0.05, Math.min(duration, (viewEnd - viewStart) * factor));
  const nextStart = Math.max(0, Math.min(duration - span, anchor - span * anchorRatio));
  return [nextStart, nextStart + span];
}
