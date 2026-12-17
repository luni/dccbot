/**
 * @jest-environment-options {"url": "https://xdcc-search.com/"}
 *
 * Tests for /events/stream consumption in the userscript's fallback mode.
 * The server holds one connection and writes one NDJSON line per event;
 * the userscript splits arriving chunks incrementally. The GM stub captures
 * requests so tests can feed partial responseText like a streaming script
 * manager would.
 */

const { installGmStubs, loadScript } = require("./helpers");

let createdNotices;
let observer;

function noticeWatcher() {
  observer = new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      mutation.addedNodes.forEach((node) => {
        if (node.nodeType === 1 && node.classList.contains("dccbot-notice")) {
          createdNotices.push(node.textContent);
        }
      });
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
}

async function flushNotices() {
  await Promise.resolve();
  await Promise.resolve();
}

function lastRequestFor(path) {
  const calls = window.GM_xmlhttpRequest.mock.calls;
  for (let i = calls.length - 1; i >= 0; i -= 1) {
    if (calls[i][0].url.includes(path)) return calls[i][0];
  }
  return null;
}

function ndjson(frames) {
  return frames.map((f) => JSON.stringify(f) + "\n").join("");
}

function progress(req, responseText) {
  req.onprogress({ readyState: 3, status: 200, responseText });
}

const BOOT = { type: "boot", boot: "boot-aaa", seq: 10 };
const L = (seq, level, message, extra) => ({
  seq,
  type: "log",
  level,
  message,
  timestamp: "2026-12-17 10:00:00",
  ...extra,
});

describe("event streaming (fallback mode)", () => {
  beforeEach(() => {
    jest.useFakeTimers();
    document.body.innerHTML = "";
    installGmStubs();
    window.GM_xmlhttpRequest = jest.fn(() => {});
    createdNotices = [];
    noticeWatcher();
    loadScript();
  });

  afterEach(() => {
    observer.disconnect();
    jest.useRealTimers();
  });

  test("connects to the stream endpoint with cursor and boot params", () => {
    const req = lastRequestFor("/events/stream");
    expect(req).toBeTruthy();
    expect(req.url).toMatch(/\/events\/stream\?since=0&boot=$/);
    expect(req.timeout).toBe(150000);
  });

  test("splits chunks mid-line and dispatches completed frames", async () => {
    const req = lastRequestFor("/events/stream");
    const full = ndjson([BOOT, L(1, "WARNING", "live warning")]);
    const cut = Math.floor(full.length / 2);

    progress(req, full.slice(0, cut));
    await flushNotices();
    expect(createdNotices).toEqual([]);

    progress(req, full);
    await flushNotices();
    expect(createdNotices).toEqual(["[DCCBOT] live warning"]);
  });

  test("replayed log entries fill the modal without firing notices", async () => {
    const req = lastRequestFor("/events/stream");
    progress(
      req,
      ndjson([BOOT, L(1, "WARNING", "replayed warning", { replay: true }), L(2, "INFO", "replayed info", { replay: true })])
    );
    await flushNotices();
    expect(createdNotices).toEqual([]);

    document
      .querySelector(".dccbot-show-log")
      .dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    const text = document.querySelector(".dccbot-log-body").textContent;
    expect(text).toContain("replayed warning");
    expect(text).toContain("replayed info");
  });

  test("transfer frames render in the overlay", () => {
    const req = lastRequestFor("/events/stream");
    progress(
      req,
      ndjson([
        BOOT,
        {
          seq: 1,
          type: "transfers",
          replay: true,
          transfers: [{ filename: "Movie.2024.mkv", nick: "Bot1", status: "in_progress", progress_percent: 40 }],
        },
      ])
    );
    expect(document.querySelector(".dccbot-transfer-body").textContent).toContain("Movie.2024.mkv");
  });

  test("stream EOF reconnects with updated cursor and boot", () => {
    const req = lastRequestFor("/events/stream");
    progress(req, ndjson([BOOT, L(7, "INFO", "seen", { replay: true })]));
    req.onload({ status: 200, responseText: ndjson([BOOT, L(7, "INFO", "seen", { replay: true })]) });

    jest.advanceTimersByTime(0);
    const next = lastRequestFor("/events/stream");
    expect(next).not.toBe(req);
    expect(next.url).toMatch(/since=7&boot=boot-aaa/);
  });

  test("boot id change resets cursors; replays stay silent, live entries notify", async () => {
    const req = lastRequestFor("/events/stream");
    progress(req, ndjson([BOOT, L(51, "WARNING", "first incarnation")]));
    await flushNotices();
    expect(createdNotices).toEqual(["[DCCBOT] first incarnation"]);
    req.onload({ status: 200, responseText: ndjson([BOOT, L(51, "WARNING", "first incarnation")]) });

    jest.advanceTimersByTime(0);
    const next = lastRequestFor("/events/stream");
    const boot2 = { type: "boot", boot: "boot-bbb", seq: 3 };
    progress(
      next,
      ndjson([boot2, L(1, "WARNING", "post-restart backlog", { replay: true }), L(2, "INFO", "more backlog", { replay: true })])
    );
    await flushNotices();
    // backlog after restart must not toast again
    expect(createdNotices).toEqual(["[DCCBOT] first incarnation"]);

    // entries with small seqs reach the modal because the cursor was reset
    document
      .querySelector(".dccbot-show-log")
      .dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    const text = document.querySelector(".dccbot-log-body").textContent;
    expect(text).toContain("post-restart backlog");

    // live entries on the new incarnation notify again
    progress(next, ndjson([boot2, L(1, "WARNING", "post-restart backlog", { replay: true }), L(2, "INFO", "more backlog", { replay: true }), L(3, "WARNING", "live again")]));
    await flushNotices();
    expect(createdNotices).toEqual(["[DCCBOT] first incarnation", "[DCCBOT] live again"]);
  });

  test("404 degrades to legacy /info polling", () => {
    const req = lastRequestFor("/events/stream");
    req.onload({ status: 404, responseText: "" });
    jest.advanceTimersByTime(6000);
    expect(window.GM_xmlhttpRequest.mock.calls.filter((c) => c[0].url.includes("/events")).length).toBe(1);
    expect(window.GM_xmlhttpRequest.mock.calls.filter((c) => c[0].url.includes("/info")).length).toBeGreaterThanOrEqual(2);
  });

  test("managers without streaming degrade to long polling", () => {
    const req = lastRequestFor("/events/stream");
    // No progress events - the full body only materializes at completion.
    req.onload({
      status: 200,
      responseText: ndjson([BOOT, L(1, "INFO", "buffered")]),
    });

    jest.advanceTimersByTime(0);
    const pollReq = lastRequestFor("/events?");
    expect(pollReq).toBeTruthy();
    expect(pollReq.url).toMatch(/\/events\?since=\d+&timeout=\d+/);
  });
});
