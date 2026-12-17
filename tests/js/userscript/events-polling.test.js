/**
 * @jest-environment-options {"url": "https://xdcc-search.com/"}
 *
 * Tests for /events long polling in the userscript's fallback mode. An http
 * endpoint on an https page is mixed-content-blocked, so the userscript
 * cannot use its WebSocket path and instead long-polls /events, which
 * delivers the same payloads (log entries, transfer/queue snapshots).
 * Servers too old for /events degrade to the legacy /info short poll.
 * The GM_xmlhttpRequest stub captures requests so tests can drive onload
 * with controlled responses.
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
  // MutationObserver callbacks are queued as microtasks.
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

function countRequestsFor(path) {
  return window.GM_xmlhttpRequest.mock.calls.filter((c) =>
    c[0].url.includes(path)
  ).length;
}

function eventsResponse(events, extra) {
  const latestSeq = events.reduce((m, e) => Math.max(m, e.seq || 0), 0);
  return {
    status: 200,
    responseText: JSON.stringify({
      events,
      latest_seq: latestSeq,
      truncated: false,
      ...extra,
    }),
  };
}

const L = (seq, level, message) => ({
  seq,
  type: "log",
  level,
  message,
  timestamp: "2026-12-17 10:00:00",
});

const T = (seq, transfers) => ({ seq, type: "transfers", transfers });

const EMPTY_STATE = [
  { type: "transfers", transfers: [] },
  { type: "queues", queues: [] },
];

describe("event long polling (fallback mode)", () => {
  beforeEach(() => {
    jest.useFakeTimers();
    document.body.innerHTML = "";
    // Default endpoint is http://localhost:8080 -> mixed content -> fallback.
    installGmStubs();
    window.GM_xmlhttpRequest = jest.fn(() => {});
    createdNotices = [];
    noticeWatcher();
    loadScript();
    // The fallback streams by default. Complete the initial stream request
    // without any progressive data so the userscript degrades to long
    // polling - the mode these tests exercise.
    lastRequestFor("/events/stream").onload({
      status: 200,
      responseText: JSON.stringify({ type: "boot", boot: "boot-test", seq: 0 }) + "\n",
    });
    jest.advanceTimersByTime(0);
  });

  afterEach(() => {
    observer.disconnect();
    jest.useRealTimers();
  });

  test("starts with an instant backlog drain, then long-polls", () => {
    const first = lastRequestFor("/events");
    expect(first).toBeTruthy();
    expect(first.url).toMatch(/\/events\?since=0&timeout=0&boot=/);
    expect(first.timeout).toBe(15000);

    first.onload(
      eventsResponse([L(1, "INFO", "old entry"), L(2, "INFO", "older"), ...EMPTY_STATE])
    );
    jest.advanceTimersByTime(0);

    const second = lastRequestFor("/events");
    expect(second.url).toMatch(/\/events\?since=2&timeout=30&boot=/);
    expect(second.timeout).toBe(45000);
  });

  test("backlog seed produces no notices, fresh entries do", async () => {
    const first = lastRequestFor("/events");
    first.onload(eventsResponse([L(1, "WARNING", "old warning"), ...EMPTY_STATE]));
    await flushNotices();
    expect(createdNotices).toEqual([]);

    jest.advanceTimersByTime(0);
    lastRequestFor("/events").onload(
      eventsResponse([L(2, "WARNING", "fresh warning")])
    );
    await flushNotices();
    expect(createdNotices).toEqual(["[DCCBOT] fresh warning"]);
  });

  test("polled entries fill the log modal and dedupe by seq", async () => {
    lastRequestFor("/events").onload(
      eventsResponse([L(1, "INFO", "seeded entry"), L(2, "INFO", "another"), ...EMPTY_STATE])
    );
    jest.advanceTimersByTime(0);

    // Overlapping seq values are ignored on the next poll.
    lastRequestFor("/events").onload(
      eventsResponse([L(2, "INFO", "another"), L(3, "ERROR", "new failure")])
    );

    document
      .querySelector(".dccbot-show-log")
      .dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    const lines = document.querySelectorAll(".dccbot-log-line");
    expect(lines).toHaveLength(3);
    expect(lines[2].textContent).toContain("new failure");
    await flushNotices();
    expect(createdNotices).toEqual(["[DCCBOT] new failure"]);
  });

  test("truncated responses insert a gap marker", () => {
    lastRequestFor("/events").onload(
      eventsResponse([L(42, "INFO", "visible entry")], { truncated: true, latest_seq: 42 })
    );
    document
      .querySelector(".dccbot-show-log")
      .dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    const lines = document.querySelectorAll(".dccbot-log-line");
    expect(lines).toHaveLength(2);
    expect(lines[0].textContent).toContain("event gap");
    expect(lines[1].textContent).toContain("visible entry");
  });

  test("transfer events from the stream render in the overlay", async () => {
    lastRequestFor("/events").onload(
      eventsResponse([
        ...EMPTY_STATE,
        T(3, [
          {
            filename: "Movie.2024.x264.mkv",
            nick: "Bot1",
            status: "in_progress",
            progress_percent: 40,
          },
        ]),
      ])
    );

    const body = document.querySelector(".dccbot-transfer-body");
    expect(body.textContent).toContain("Movie.2024.x264.mkv");
    await flushNotices();
    // First snapshot only seeds the baseline - no toasts.
    expect(createdNotices).toEqual([]);
  });

  test("server restart resyncs the log cursor without duplicate notices", async () => {
    // Seed a long-running session: log entries up to seq 100 have been seen.
    lastRequestFor("/events").onload(
      eventsResponse([L(100, "INFO", "pre-restart entry"), ...EMPTY_STATE], { latest_seq: 100 })
    );
    jest.advanceTimersByTime(0);

    // The server restarted: its seq counter restarted at 1, so latest_seq
    // drops below the client cursor. New entries carry small seqs again.
    lastRequestFor("/events").onload(
      eventsResponse(
        [L(1, "INFO", "post-restart entry"), L(2, "WARNING", "downtime warning"), ...EMPTY_STATE],
        { latest_seq: 2 }
      )
    );
    await flushNotices();

    // Backlog entries must reach the modal despite their low seqs...
    document
      .querySelector(".dccbot-show-log")
      .dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    const text = document.querySelector(".dccbot-log-body").textContent;
    expect(text).toContain("post-restart entry");
    expect(text).toContain("downtime warning");
    // ...but they are downtime backlog, so no notices fire.
    expect(createdNotices).toEqual([]);

    // The cursor follows the restarted stream, and fresh entries notify again.
    expect(lastRequestFor("/events")).toBeTruthy();
    jest.advanceTimersByTime(0);
    lastRequestFor("/events").onload(
      eventsResponse([L(3, "WARNING", "live warning")], { latest_seq: 3 })
    );
    await flushNotices();
    expect(createdNotices).toEqual(["[DCCBOT] live warning"]);
  });

  test("404 degrades to legacy /info polling", () => {
    lastRequestFor("/events").onload({ status: 404, responseText: "" });
    jest.advanceTimersByTime(6000);
    expect(countRequestsFor("/events?")).toBe(1);
    expect(countRequestsFor("/info")).toBeGreaterThanOrEqual(2);

    document
      .querySelector(".dccbot-show-log")
      .dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    expect(document.querySelector(".dccbot-log-body").textContent).toContain(
      "Live log not supported by this server version."
    );
  });

  test("request errors retry after a delay", () => {
    lastRequestFor("/events").onerror({ error: "network error" });
    expect(countRequestsFor("/events?")).toBe(1);
    jest.advanceTimersByTime(5000);
    expect(countRequestsFor("/events?")).toBe(2);
  });
});
