import assert from "node:assert/strict";
import test from "node:test";

import { adjacentSong, automaticLists } from "../pages/settings/listen.js";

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
