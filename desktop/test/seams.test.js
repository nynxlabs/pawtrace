"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const os = require("node:os");
const path = require("node:path");
const { seamSettings, seamsFromFile, windowsInFile, claimKeys, seamsFromKomorebi, joinedOf, payloadOf, parseEdges, expandPath, NO_SEAMS } = require("../seams");

test("seams are off without settings", () => {
  for (const raw of [undefined, null, false, "yes", [], {}]) assert.equal(seamSettings(raw, "linux"), null);
  assert.equal(seamSettings({ neighborsDir: "/x" }, "darwin"), null);
  assert.equal(seamSettings({ apps: [] }, "win32"), null);
});

test("settings expand {runtime}, {tmp} and ~", () => {
  const env = { XDG_RUNTIME_DIR: "/run/user/7" };
  const s = seamSettings({ neighborsDir: "{runtime}/seams", edgesDir: "~/edges" }, "linux", env);
  assert.deepEqual(s, { kind: "file", neighborsDir: "/run/user/7/seams", edgesDir: path.join(os.homedir(), "edges") });
  assert.equal(expandPath("{tmp}/e", {}), path.resolve(os.tmpdir(), "e"));
  const w = seamSettings({ apps: ["Other.exe"] }, "win32", env);
  assert.equal(w.kind, "komorebi");
  assert.equal(w.komorebic, "komorebic.exe");
  assert.ok(w.apps.has("other.exe"));
  assert.equal(w.edgesDir, null);
});

test("a seams-service file", () => {
  assert.deepEqual(seamsFromFile('{"left":true,"right":false,"leftPid":42,"rightPid":9}'), { left: true, right: false, leftId: 42, rightId: null });
  const withScreen = seamsFromFile('{"left":false,"right":true,"leftPid":null,"rightPid":5,"window":"0xa","windows":{"0xa":{"screenLeft":true,"screenRight":false}}}');
  assert.deepEqual(withScreen, { left: false, right: true, leftId: null, rightId: 5, screenLeft: true, screenRight: false });
  for (const bad of ["", "nope", "[]", '{"left":1,"right":false}', '{"left":true,"right":true,"leftPid":"x"}']) assert.deepEqual(seamsFromFile(bad), NO_SEAMS);
});

test("komorebi state: partners on both sides", () => {
  const w = (hwnd, exe, left) => ({ windows: { elements: [{ hwnd, exe, rect: { left, top: 0, right: 100, bottom: 500 } }], focused: 0 } });
  const state = { monitors: { elements: [{ workspaces: { elements: [{ containers: { elements: [w(1, "other.exe", 0), w(2, "pawtrace.exe", 100), w(3, "notepad.exe", 200)] } }], focused: 0 } }] } };
  const apps = new Set(["other.exe"]);
  assert.deepEqual(seamsFromKomorebi(state, 2, apps), { left: true, right: false, leftId: 1, rightId: null });
  assert.deepEqual(seamsFromKomorebi(state, 99, apps), NO_SEAMS);
});

test("joined lines and the page payload", () => {
  const seams = { left: true, right: true, leftId: 1, rightId: 2 };
  const edges = { 1: { left: false, right: true }, 2: { left: false, right: false } };
  assert.deepEqual(joinedOf(seams, { left: false, right: false }, (id) => edges[id]), { joinedLeft: true, joinedRight: false });
  assert.deepEqual(joinedOf(seams, { left: false, right: true }, () => null), { joinedLeft: false, joinedRight: true });
  assert.deepEqual(joinedOf(NO_SEAMS, { left: true, right: true }, () => null), { joinedLeft: false, joinedRight: false });
  assert.deepEqual(payloadOf({ ...seams, screenLeft: false, screenRight: true }, { left: true, right: false }, () => null), {
    left: true, right: true, screenLeft: false, screenRight: true, joinedLeft: true, joinedRight: false,
  });
  assert.deepEqual(parseEdges('{"left":true,"right":false}'), { left: true, right: false });
  assert.equal(parseEdges('{"left":true}'), null);
});

test("two windows of one process: each reads its own record", () => {
  const rec = (left, leftPid, right, rightPid) => ({ left, leftPid, right, rightPid, screenLeft: !left, screenRight: !right });
  const both = JSON.stringify({ left: false, right: false, leftPid: null, rightPid: null, window: null, active: "0xb", windows: { "0xa": rec(true, 7, false, null), "0xb": rec(false, null, true, 8) } });
  assert.deepEqual(seamsFromFile(both, "0xa"), { left: true, right: false, leftId: 7, rightId: null, screenLeft: false, screenRight: true });
  assert.deepEqual(seamsFromFile(both, "0xb"), { left: false, right: true, leftId: null, rightId: 8, screenLeft: true, screenRight: false });
  assert.deepEqual(seamsFromFile(both, "0xc"), NO_SEAMS); // hidden or gone
  assert.deepEqual(windowsInFile(both), { keys: ["0xa", "0xb"], active: "0xb", sole: null });
  assert.deepEqual(windowsInFile("nope"), { keys: [], active: null, sole: null });
});

test("which window is which: the new key goes to the new window", () => {
  const a = { key: null, focused: () => true };
  const b = { key: null, focused: () => false };
  claimKeys([a], { keys: ["0xa"], active: null });
  assert.equal(a.key, "0xa");
  claimKeys([a, b], { keys: ["0xa"], active: "0xa" }); // b isn't mapped yet
  assert.equal(b.key, null);
  claimKeys([a, b], { keys: ["0xa", "0xb"], active: "0xa" });
  assert.deepEqual([a.key, b.key], ["0xa", "0xb"]);
  // two unknown at once: only the focused one can be told
  const c = { key: null, focused: () => false };
  const d = { key: null, focused: () => true };
  claimKeys([c, d], { keys: ["0xc", "0xd"], active: null });
  assert.deepEqual([c.key, d.key], [null, null]);
  claimKeys([c, d], { keys: ["0xc", "0xd"], active: "0xd" });
  assert.deepEqual([c.key, d.key], ["0xc", "0xd"]);
  // a closed window's key, still listed, isn't the next window's
  const e = { key: null, focused: () => false };
  const dead = new Set(["0xb"]);
  claimKeys([a, e], { keys: ["0xa", "0xb"], active: null }, dead);
  assert.equal(e.key, null);
  claimKeys([a, e], { keys: ["0xa"], active: null }, dead);
  claimKeys([a, e], { keys: ["0xa", "0xb"], active: null }, dead); // the address used again
  assert.equal(e.key, "0xb");
});
