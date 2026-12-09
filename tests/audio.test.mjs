import assert from "node:assert/strict";
import test from "node:test";

import { fetchStoredAudio } from "../pages/settings/audio.js";

const song = { reference: "#a", audio_revision: "rev1", size_bytes: 9 };
const mp3 = (bytes) => ({ content_type: "audio/mpeg", audio_base64: Buffer.from(bytes).toString("base64") });

test("versioned MP3s use stable byte ranges and assemble parallel replies in order", async () => {
  const ranges = [];
  const bridge = {
    async apiGet(endpoint, params) {
      assert.equal(endpoint, "library/audio");
      assert.equal(params.reference, song.reference);
      assert.equal(params.revision, song.audio_revision);
      if (params.info === "1") return { size_bytes: 9, chunk_bytes: 2 };
      ranges.push(params.range);
      const [start, end] = params.range.split("-").map(Number);
      if (!start) await new Promise((resolve) => setTimeout(resolve, 10));
      return mp3("ID3abcdef".slice(start, end + 1));
    },
  };
  const result = await fetchStoredAudio(bridge, song);
  assert.deepEqual(ranges, ["0-1", "2-3", "4-5", "6-7", "8-8"]);
  assert.equal(result.type, "audio/mpeg");
  assert.equal(await result.text(), "ID3abcdef");
});

test("denied access and changed or incomplete audio never produce a playable blob", async () => {
  const denied = { apiGet: async () => { throw new Error("请先登录"); } };
  await assert.rejects(fetchStoredAudio(denied, song), /请先登录/);
  let reads = 0;
  const truncated = { apiGet: async (_endpoint, params) => {
    if (params.info) return { size_bytes: 9, chunk_bytes: 9 };
    reads++;
    return mp3("short");
  } };
  await assert.rejects(fetchStoredAudio(truncated, { ...song, size_bytes: 3 }), /大小/);
  assert.equal(reads, 0);
  await assert.rejects(fetchStoredAudio(truncated, song), /大小/);
  assert.equal(reads, 1);
});

test("old catalog entries and old backends still play whole MP3s", async () => {
  const calls = [];
  const bridge = { apiGet: async (_endpoint, params) => {
    calls.push(params);
    return mp3("ID3abcdef");
  } };
  for (const entry of [{ reference: song.reference }, song]) {
    assert.equal(await (await fetchStoredAudio(bridge, entry)).text(), "ID3abcdef");
  }
  assert.deepEqual(calls, [
    { reference: "#a" },
    { reference: "#a", revision: "rev1", info: "1" },
  ]);
});
