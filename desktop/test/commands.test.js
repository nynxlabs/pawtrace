"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const { eventParser, followCommands } = require("../commands");

test("server-sent events, split anywhere", () => {
  const got = [];
  const feed = eventParser((name, data) => got.push([name, data]));
  for (const c of 'retry: 3000\n\n: keep-alive\n\nevent: command\ndata: {"a":1}\n\ndata: x\ndata: y\n\nevent: comm') feed(c);
  assert.deepEqual(got, [["command", '{"a":1}'], ["message", "x\ny"]]);
});

test("commands are run in order, with the token, and answered", async () => {
  const answers = [];
  let done;
  const all = new Promise((r) => (done = r));
  const srv = http.createServer((req, res) => {
    assert.equal(req.headers["x-pawtrace-token"], "secret");
    if (req.url === "/api/app/events") {
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      for (const c of [{ id: "1", n: 1 }, { id: "2", n: 0 }]) res.write(`event: command\ndata: ${JSON.stringify(c)}\n\n`);
      return;
    }
    let body = "";
    req.on("data", (d) => (body += d));
    req.on("end", () => {
      answers.push(JSON.parse(body));
      res.end("{}");
      if (answers.length === 2) done();
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const stop = followCommands({ origin: `http://127.0.0.1:${srv.address().port}`, token: "secret" }, async ({ n }) => {
    if (!n) throw new Error("no such window");
    return { opened: n };
  });
  await all;
  stop();
  srv.closeAllConnections();
  srv.close();
  assert.deepEqual(answers, [{ id: "1", result: { opened: 1 } }, { id: "2", error: "no such window" }]);
});
