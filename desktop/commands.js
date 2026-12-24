// Commands from outside (docs/api.md § The desktop app): the app keeps `GET /api/app/events` open on its
// server and answers each `command` event with `POST /api/app/answer`. Plain Node, so it's testable.
"use strict";

/** Feeds server-sent-event text to `onEvent(name, data)`; returns the function that takes the chunks. */
function eventParser(onEvent) {
  let rest = "";
  return (chunk) => {
    rest += chunk;
    for (;;) {
      const end = rest.indexOf("\n\n");
      if (end < 0) return;
      const block = rest.slice(0, end);
      rest = rest.slice(end + 2);
      let name = "message";
      const data = [];
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) name = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
      }
      if (data.length) onEvent(name, data.join("\n"));
    }
  };
}

/**
 * Follows `server`'s commands until stopped: `run(command)` resolves to the result (or throws, and the
 * caller gets the message). Commands run one at a time. A dropped stream reconnects after `retryMs`; a
 * server without the route (an older pawtrace) is left alone. Returns the stop function.
 */
function followCommands(server, run, { retryMs = 3000 } = {}) {
  const stop = new AbortController();
  const headers = { "X-Pawtrace-Token": server.token };
  const answer = (body) =>
    fetch(`${server.origin}/api/app/answer`, {
      method: "POST",
      headers: { ...headers, "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: stop.signal,
    }).catch(() => {}); // the server went away: the caller has its own timeout
  let queue = Promise.resolve();
  const onEvent = (name, data) => {
    if (name !== "command") return;
    let command;
    try {
      command = JSON.parse(data);
    } catch {
      return;
    }
    queue = queue.then(async () => {
      if (stop.signal.aborted) return;
      try {
        await answer({ id: command.id, result: await run(command) });
      } catch (err) {
        await answer({ id: command.id, error: String((err && err.message) || err) });
      }
    });
  };
  void (async () => {
    while (!stop.signal.aborted) {
      try {
        const res = await fetch(`${server.origin}/api/app/events`, { headers, signal: stop.signal });
        if (res.status === 404) return;
        if (res.ok) {
          const feed = eventParser(onEvent);
          const text = new TextDecoder();
          for await (const chunk of res.body) feed(text.decode(chunk, { stream: true }));
        }
      } catch {
        /* dropped or stopped */
      }
      if (!stop.signal.aborted) await new Promise((r) => setTimeout(r, retryMs));
    }
  })();
  return () => stop.abort();
}

module.exports = { eventParser, followCommands };
