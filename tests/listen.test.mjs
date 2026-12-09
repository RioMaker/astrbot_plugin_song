import assert from "node:assert/strict";
import test from "node:test";

import { adjacentSong, automaticLists, ShuffleQueue } from "../pages/settings/listen.js";

const clip = { reference: "#clip", full_song: false, is_default: true };
const full = { reference: "#full", full_song: true };
const alt = { reference: "#alt", full_song: true, is_default: true };

test("automatic lists prefer a full version over a default clip and respect defaults within each type", () => {
  const firstClip = { reference: "#first" };
  const latest = { reference: "#latest", full_song: true };
  const recordings = new Map([
    ["one", [clip, full]],
    ["two", [firstClip, { ...clip, reference: "#second" }]],
    ["three", [latest, alt]],
  ]);
  const [all, complete] = automaticLists(recordings);
  assert.deepEqual(all.songs.map((song) => song.reference), ["#full", "#second", "#alt"]);
  assert.deepEqual(complete.songs, [full, alt]);
});

test("automatic lists preserve catalog order when no default is set", () => {
  const [all, complete] = automaticLists(new Map([
    ["clip", [{ reference: "#first" }, { reference: "#last" }]],
    ["full", [full, { ...alt, is_default: false }]],
  ]));
  assert.equal(all.songs[0].reference, "#first");
  assert.deepEqual(complete.songs, [full]);
});

test("queue wraps in both directions and handles a single song or an empty list", () => {
  assert.equal(adjacentSong([clip, full, alt], "#alt", 1), clip);
  assert.equal(adjacentSong([clip, full, alt], "#clip", -1), alt);
  assert.equal(adjacentSong([full], "#full", 1), full);
  assert.equal(adjacentSong([], "#full", 1), null);
  assert.equal(adjacentSong(undefined, "#clip", -1), null);
});

test("removing the playing version leaves the following song next", () => {
  assert.equal(adjacentSong([clip, alt], "#full", 1, 1), alt);
  assert.equal(adjacentSong([clip, alt], "#full", -1, 1), clip);
  assert.equal(adjacentSong([clip, full], "#alt", 1, 2), clip);
});

test("repeat-one replays the current song and continues at its old position if removed", () => {
  assert.equal(adjacentSong([clip, full, alt], "#full", 0, 1), full);
  assert.equal(adjacentSong([clip, alt], "#full", 0, 1), alt);
});

test("shuffle plays each track once per round and uses the preloaded track even at a round boundary", () => {
  const tracks = [clip, full, alt];
  const queue = new ShuffleQueue(tracks, full.reference);
  let current = full;
  function next() {
    const preloaded = queue.peek(current.reference);
    assert.notEqual(preloaded, current);
    assert.equal(queue.step(current.reference, 1), preloaded);
    current = preloaded;
    return current;
  }
  assert.deepEqual(new Set([current, next(), next()]), new Set(tracks));
  for (let round = 0; round < 3; round++) {
    assert.deepEqual(new Set([next(), next(), next()]), new Set(tracks));
  }
});

test("different random draws can select either of the two other tracks first", (t) => {
  const tracks = [clip, full, alt];
  const random = t.mock.method(Math, "random", () => 0);
  assert.equal(new ShuffleQueue(tracks, clip.reference).peek(clip.reference), full);
  random.mock.mockImplementation(() => 0.99);
  assert.equal(new ShuffleQueue(tracks, clip.reference).peek(clip.reference), alt);
});

test("shuffle previous retraces playback and next resumes the same order", () => {
  const queue = new ShuffleQueue([clip, full, alt], clip.reference);
  assert.equal(queue.step(clip.reference, -1), clip);
  const second = queue.step(clip.reference, 1);
  const third = queue.step(second.reference, 1);
  const boundary = queue.peek(third.reference);
  assert.equal(queue.step(third.reference, -1), second);
  assert.equal(queue.step(second.reference, -1), clip);
  assert.equal(queue.step(clip.reference, 1), second);
  assert.equal(queue.step(second.reference, 1), third);
  assert.equal(queue.step(third.reference, 1), boundary);
});

test("shuffle follows playlist edits and uses refreshed song metadata for a planned track", () => {
  const queue = new ShuffleQueue([clip, full], clip.reference);
  const updated = { ...full, audio_revision: "new" };
  assert.equal(queue.peek(clip.reference), full);
  queue.update([clip, updated, alt], clip.reference);
  assert.equal(queue.step(clip.reference, 1), updated);
  assert.equal(queue.peek(full.reference), alt);
  queue.update([full], full.reference);
  assert.equal(queue.step(full.reference, -1), full);
  assert.equal(queue.step(full.reference, 1), full);
  assert.equal(queue.peek(full.reference), full);
  queue.update([full, alt], full.reference);
  assert.equal(queue.peek(full.reference), alt);
  queue.update([alt], full.reference);
  assert.equal(queue.step(full.reference, 1), alt);
  queue.update([], alt.reference);
  assert.equal(queue.peek(alt.reference), null);
  assert.equal(queue.step(alt.reference, -1), null);
});
