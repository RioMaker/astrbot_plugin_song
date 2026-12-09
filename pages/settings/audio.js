function decodeAudio(result, expectedSize) {
  if (result?.content_type !== "audio/mpeg" || typeof result.audio_base64 !== "string" || !result.audio_base64) {
    throw new Error("歌库音频格式无效。");
  }
  let bytes;
  if (Uint8Array.fromBase64) {
    bytes = Uint8Array.fromBase64(result.audio_base64);
  } else {
    const binary = atob(result.audio_base64);
    bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  }
  if (expectedSize != null && bytes.length !== expectedSize) {
    throw new Error("歌库音频大小与版本记录不一致。");
  }
  return bytes;
}

export async function fetchStoredAudio(bridge, song) {
  const get = (params) => bridge.apiGet("library/audio", { reference: song.reference, ...params });
  const mp3 = { type: "audio/mpeg" };
  if (!song.audio_revision) return new Blob([decodeAudio(await get())], mp3);

  // Confirm access and the current revision before reusing the browser's private HTTP cache.
  const revision = song.audio_revision;
  const info = await get({ revision, info: "1" });
  if (info?.audio_base64) {
    // Older plugin backends return the whole MP3 for this request.
    return new Blob([decodeAudio(info, song.size_bytes)], mp3);
  }
  const size = info?.size_bytes;
  const chunkSize = info?.chunk_bytes;
  if (!Number.isSafeInteger(size) || size <= 0 || size !== song.size_bytes
      || !Number.isSafeInteger(chunkSize) || chunkSize <= 0) {
    throw new Error("歌库音频大小与版本记录不一致。");
  }
  const parts = [];
  const readPart = async (start) => {
    const end = Math.min(start + chunkSize, size) - 1;
    return decodeAudio(await get({ revision, range: `${start}-${end}` }), end - start + 1);
  };
  for (let start = 0; start < size;) {
    const batch = [];
    while (batch.length < 3 && start < size) {
      batch.push(readPart(start));
      start += chunkSize;
    }
    parts.push(...await Promise.all(batch));
  }
  return new Blob(parts, mp3);
}
