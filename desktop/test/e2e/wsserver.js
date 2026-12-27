// A small WebSocket service for the tests: keeps what each connection sent and can send to it.
"use strict";
const { createHash } = require("node:crypto");
const http = require("node:http");

function frame(text) {
  const body = Buffer.from(text);
  const head = body.length < 126 ? Buffer.from([0x81, body.length]) : Buffer.from([0x81, 126, body.length >> 8, body.length & 255]);
  return Buffer.concat([head, body]);
}

/** Text frames of `buf`: calls `on(text)` for each whole one and returns what's left. */
function frames(buf, on) {
  for (;;) {
    if (buf.length < 2) return buf;
    let at = 2;
    let n = buf[1] & 127;
    if (n === 126) {
      if (buf.length < 4) return buf;
      n = buf.readUInt16BE(2);
      at = 4;
    }
    if (n === 127) throw new Error("frame too long for this test");
    if (buf.length < at + 4 + n) return buf;
    const mask = buf.subarray(at, at + 4);
    const body = Buffer.from(buf.subarray(at + 4, at + 4 + n)).map((b, i) => b ^ mask[i & 3]);
    if ((buf[0] & 15) === 1) on(body.toString());
    buf = buf.subarray(at + 4 + n);
  }
}

/** {url, connections: [{url, headers, got, send(msg), drop()}], close()}; `reply(msg, connection)` may answer. */
async function wsServer(reply = () => {}) {
  const connections = [];
  const srv = http.createServer();
  srv.on("upgrade", (req, socket) => {
    const accept = createHash("sha1").update(`${req.headers["sec-websocket-key"]}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest("base64");
    socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
    const c = { url: req.url, headers: req.headers, socket, got: [], send: (msg) => socket.write(frame(JSON.stringify(msg))), drop: () => socket.destroy() };
    connections.push(c);
    let rest = Buffer.alloc(0);
    socket.on("data", (chunk) => {
      rest = frames(Buffer.concat([rest, chunk]), (text) => {
        const msg = JSON.parse(text);
        c.got.push(msg);
        reply(msg, c);
      });
    });
    socket.on("error", () => {});
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  return {
    url: `ws://127.0.0.1:${srv.address().port}/ws?device=here`,
    connections,
    close: () => (connections.forEach((c) => c.drop()), srv.close()),
  };
}

module.exports = { wsServer };
