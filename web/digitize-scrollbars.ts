// The digitize page (src/pawtrace/digitize/static/digitize.html) is one self-contained file that the server
// also serves without the front end, so it can't import densk-core. This copies densk-core's drawn scrollbars
// into it, comments and extra whitespace removed. Part of `bun run build`; `--check` only compares.
import { readFileSync, writeFileSync } from "node:fs";

const page = new URL("../src/pawtrace/digitize/static/digitize.html", import.meta.url).pathname;
const source = readFileSync(new URL("densk-core/src/overlay-scrollbars.js", import.meta.url), "utf8");
const code = new Bun.Transpiler({ loader: "js", minifyWhitespace: true }).transformSync(source).trim();
if (code.includes("</script")) throw new Error("overlay-scrollbars.js can't be inlined: it contains </script");

const html = readFileSync(page, "utf8");
const block = /(<script id="ovsb">)[\s\S]*?(<\/script>)/;
if (!block.test(html)) throw new Error(`no <script id="ovsb"> in ${page}`);
const next = html.replace(block, (_m, open: string, close: string) => open + code + close);
if (next === html) console.log("digitize.html: scrollbars up to date");
else if (process.argv.includes("--check")) {
  console.error("digitize.html: its scrollbars differ from densk-core's; run `bun digitize-scrollbars.ts`");
  process.exit(1);
} else {
  writeFileSync(page, next);
  console.log("digitize.html: scrollbars updated from densk-core");
}
