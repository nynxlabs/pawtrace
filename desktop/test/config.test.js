"use strict";
const test = require("node:test");
const assert = require("node:assert");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { loadConfig, saveConfig, updateConfig } = require("../config");

const folder = (t) => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "pawtrace-config-"));
  t.after(() => fs.rmSync(d, { recursive: true, force: true }));
  return d;
};

test("saves and loads, making the folder", (t) => {
  const f = path.join(folder(t), "new", "desktop.json");
  assert.deepEqual(loadConfig(f), {});
  assert.equal(saveConfig(f, { bounds: { x: 1 } }), true);
  assert.deepEqual(loadConfig(f), { bounds: { x: 1 } });
});

test("a save that fails doesn't throw and leaves nothing behind", (t) => {
  const d = folder(t);
  const f = path.join(d, "desktop.json");
  fs.mkdirSync(path.join(f, "x"), { recursive: true }); // a folder in the way: the rename fails
  t.mock.method(console, "error", () => {});
  assert.equal(saveConfig(f, {}), false);
  assert.deepEqual(fs.readdirSync(d), ["desktop.json"]);
});

test("several processes saving at once all succeed", async (t) => {
  const d = folder(t);
  const f = path.join(d, "desktop.json");
  const code = `const {saveConfig}=require(${JSON.stringify(require.resolve("../config"))});
    let ok=true; for(let i=0;i<400;i++) ok=saveConfig(${JSON.stringify(f)},{pid:process.pid,i})&&ok; process.exit(ok?0:1)`;
  const codes = await Promise.all([1, 2, 3, 4].map(() => new Promise((r) => spawn(process.execPath, ["-e", code]).on("exit", r))));
  assert.deepEqual(codes, [0, 0, 0, 0]);
  assert.equal(loadConfig(f).i, 399);
  assert.deepEqual(fs.readdirSync(d), ["desktop.json"]);
});

test("an update keeps what was edited in the file meanwhile", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pawtrace-config-"));
  const file = path.join(dir, "desktop.json");
  fs.writeFileSync(file, '{"project": "/p", "tabLinks": {"url": "wss://links.example/ws"}}');
  updateConfig(file, { bounds: { width: 9 }, project: undefined });
  assert.deepEqual(loadConfig(file), { tabLinks: { url: "wss://links.example/ws" }, bounds: { width: 9 } });
  fs.rmSync(dir, { recursive: true });
});
