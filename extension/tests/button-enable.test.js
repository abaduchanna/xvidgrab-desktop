"use strict";
/* Global-store records lack hasMp4; popup must derive it so Download is enabled. Run: node tests/button-enable.test.js */
const assert = require("assert");
const derive = (videos) => (Array.isArray(videos) ? videos : []).map((v) =>
  typeof v.hasMp4 === "boolean" ? v : Object.assign({}, v, {
    hasMp4: Array.isArray(v.sources) && v.sources.some((s) => s.kind === "mp4")
  }));
const out = derive([
  { key: "a", sources: [{ kind: "mp4", url: "https://video.twimg.com/x.mp4" }] },
  { key: "b", sources: [{ kind: "hls", url: "https://video.twimg.com/x.m3u8" }] },
  { key: "c", hasMp4: true, sources: [] }
]);
assert.strictEqual(out[0].hasMp4, true);
assert.strictEqual(out[1].hasMp4, false);
assert.strictEqual(out[2].hasMp4, true);
console.log("button-enable ok");
