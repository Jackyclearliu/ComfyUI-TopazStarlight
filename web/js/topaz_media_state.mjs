export const emptyMediaState = () => ({ videos: [], audios: [] });
const collection = kind => kind === "video" ? "videos" : "audios";
const copy = state => ({ videos: [...state.videos], audios: [...state.audios] });

export function normalizeMediaState(value) {
  const state = emptyMediaState();
  for (const kind of ["video", "audio"]) {
    for (const item of value?.[collection(kind)] || []) {
      if (!item?.id || !item?.name || item.kind !== kind) continue;
      state[collection(kind)].push({
        id: String(item.id),
        kind,
        name: String(item.name),
        displayName: String(item.displayName || item.name.split("/").pop()),
        sourceId: item.sourceId || null,
        muted: Boolean(item.muted),
        trimStart: Number(item.trimStart) || 0,
        trimEnd: item.trimEnd !== null && item.trimEnd !== undefined && item.trimEnd !== "" && Number.isFinite(Number(item.trimEnd)) ? Number(item.trimEnd) : null,
      });
    }
  }
  return state;
}

export function addMedia(state, entry) {
  const next = copy(state);
  next[collection(entry.kind)].push(entry);
  return next;
}

export function removeMedia(state, kind, id) {
  const next = copy(state);
  next[collection(kind)] = next[collection(kind)].filter(item => item.id !== id);
  return next;
}

export function moveMedia(state, kind, sourceId, targetId) {
  if (sourceId === targetId) return copy(state);
  const next = copy(state);
  const items = next[collection(kind)];
  const from = items.findIndex(item => item.id === sourceId);
  const to = items.findIndex(item => item.id === targetId);
  if (from < 0 || to < 0) return next;
  const [moved] = items.splice(from, 1);
  items.splice(to, 0, moved);
  return next;
}

export function updateTrim(state, kind, id, trimStart, trimEnd) {
  const next = copy(state);
  next[collection(kind)] = next[collection(kind)].map(item => item.id === id ? { ...item, trimStart, trimEnd } : item);
  return next;
}

export function detachAudio(state, videoId, hasAudio) {
  const video = state.videos.find(item => item.id === videoId);
  if (!video) throw new Error("视频不存在");
  if (!hasAudio) throw new Error("源视频没有音轨");
  return addMedia(state, {
    ...video,
    id: globalThis.crypto.randomUUID(),
    kind: "audio",
    sourceId: videoId,
  });
}


export function toggleVideoMute(state, id) {
  const next = copy(state);
  next.videos = next.videos.map(item => item.id === id ? { ...item, muted: !item.muted } : item);
  return next;
}
