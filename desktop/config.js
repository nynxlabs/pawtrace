// The desktop app's settings file: read it, and replace it whole.
"use strict";

const fs = require("node:fs");
const path = require("node:path");

function loadConfig(file) {
  try {
    const c = JSON.parse(fs.readFileSync(file, "utf8"));
    return c && typeof c === "object" ? c : {};
  } catch {
    return {};
  }
}

// Two copies of the app may save at the same moment (both closing), so each writes a temporary file of its
// own. Settings aren't worth an error dialog: a save that fails is logged, and the old file stays.
function saveConfig(file, c) {
  const tmp = `${file}.${process.pid}.tmp`;
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(tmp, JSON.stringify(c, null, 2));
    fs.renameSync(tmp, file);
    return true;
  } catch (err) {
    console.error(`pawtrace: settings not saved: ${err.message}`);
    try {
      fs.rmSync(tmp, { force: true });
    } catch {}
    return false;
  }
}

module.exports = { loadConfig, saveConfig };
