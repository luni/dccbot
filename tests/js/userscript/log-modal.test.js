/**
 * @jest-environment-options {"url": "https://xdcc-search.com/"}
 *
 * Tests for the scrollable transfer overlay list and the "Show log" modal
 * in the userscript. An https endpoint is not mixed-content-blocked on an
 * https page, so the userscript uses its WebSocket path; a stub captures
 * the socket so tests can emit the same payloads the dccbot server
 * broadcasts (mirrors the approach in log-notify.test.js).
 */

const { installGmStubs, loadScript } = require("./helpers");

let sockets;

class MockWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = MockWebSocket.OPEN;
    this.listeners = {};
    sockets.push(this);
  }

  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }

  emit(type, event) {
    (this.listeners[type] || []).slice().forEach((fn) => fn(event));
  }
}

MockWebSocket.CONNECTING = 0;
MockWebSocket.OPEN = 1;
MockWebSocket.CLOSING = 2;
MockWebSocket.CLOSED = 3;

function send(payload) {
  const socket = sockets[sockets.length - 1];
  socket.emit("message", { data: JSON.stringify(payload) });
}

function sendTransfers(transfers) {
  send({ type: "transfers", transfers });
}

function sendLog(level, message, timestamp) {
  send({ type: "log", level, message, timestamp });
}

function click(element) {
  element.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
}

const T = (status, filename) => ({
  server: "irc.rizon.net",
  nick: "BotNick",
  filename,
  status,
  size: 1000,
  received: 250,
  speed: 128,
});

describe("transfer overlay and log modal", () => {
  beforeEach(() => {
    jest.useFakeTimers();
    document.body.innerHTML = "";
    installGmStubs("https://dccbot.local:8443");
    sockets = [];
    window.WebSocket = MockWebSocket;
    loadScript();
    // The userscript opens the transfer stream on load.
    expect(sockets).toHaveLength(1);
    expect(sockets[0].url).toMatch(/^wss:\/\/dccbot\.local:8443\/ws$/);
  });

  afterEach(() => {
    delete window.WebSocket;
    jest.useRealTimers();
  });

  test("renders every active transfer, not just four", () => {
    sendTransfers([
      T("in_progress", "a.mkv"),
      T("in_progress", "b.mkv"),
      T("started", "c.mkv"),
      T("in_progress", "d.mkv"),
      T("in_progress", "e.mkv"),
      T("started", "f.mkv"),
      T("completed", "old.mkv"),
    ]);
    const rows = document.querySelectorAll(".dccbot-transfer-row");
    expect(rows).toHaveLength(6);
    const texts = Array.from(rows).map((row) => row.textContent);
    ["a.mkv", "b.mkv", "c.mkv", "d.mkv", "e.mkv", "f.mkv"].forEach((name) => {
      expect(texts.some((text) => text.includes(name))).toBe(true);
    });
    expect(texts.some((text) => text.includes("old.mkv"))).toBe(false);
  });

  test("transfer body scrolls when the list grows", () => {
    sendTransfers([T("in_progress", "a.mkv")]);
    const body = document.querySelector(".dccbot-transfer-body");
    expect(body).toBeTruthy();
    expect(body.style.overflowY).toBe("auto");
    expect(body.style.maxHeight).not.toBe("");
  });

  test("Show log opens a modal with buffered entries and live updates", () => {
    sendLog("INFO", "[BotNick] xdcc send #1", "2026-12-17 10:00:00");
    sendLog("WARNING", "Unable to join channel", "2026-12-17 10:00:01");

    const button = document.querySelector(".dccbot-show-log");
    expect(button).toBeTruthy();
    click(button);

    const modal = document.querySelector(".dccbot-log-modal");
    expect(modal).toBeTruthy();
    expect(modal.style.display).toBe("flex");

    let lines = document.querySelectorAll(".dccbot-log-line");
    expect(lines).toHaveLength(2);
    expect(lines[0].textContent).toContain("[BotNick] xdcc send #1");
    expect(lines[0].textContent).toContain("2026-12-17 10:00:00");
    expect(lines[1].textContent).toContain("Unable to join channel");

    // New entries append while the modal is open.
    sendLog("ERROR", "transfer failed", "2026-12-17 10:00:02");
    lines = document.querySelectorAll(".dccbot-log-line");
    expect(lines).toHaveLength(3);
    expect(lines[2].textContent).toContain("transfer failed");
    expect(["#ff0000", "rgb(255, 0, 0)"]).toContain(lines[2].style.color);
  });

  test("modal closes via X button, Escape and backdrop click", () => {
    const button = document.querySelector(".dccbot-show-log");

    click(button);
    let modal = document.querySelector(".dccbot-log-modal");
    click(modal.querySelector(".dccbot-log-close"));
    expect(modal.style.display).toBe("none");

    click(button);
    modal = document.querySelector(".dccbot-log-modal");
    expect(modal.style.display).toBe("flex");
    document.body.dispatchEvent(
      new window.KeyboardEvent("keydown", { key: "Escape", bubbles: true })
    );
    expect(modal.style.display).toBe("none");

    click(button);
    modal = document.querySelector(".dccbot-log-modal");
    expect(modal.style.display).toBe("flex");
    // Click inside the panel does not close; clicking the backdrop does.
    click(document.querySelector(".dccbot-log-body"));
    expect(modal.style.display).toBe("flex");
    click(modal);
    expect(modal.style.display).toBe("none");
  });

  test("entries received while closed appear on reopen", () => {
    sendLog("INFO", "first", "2026-12-17 10:00:00");

    const button = document.querySelector(".dccbot-show-log");
    click(button);
    const modal = document.querySelector(".dccbot-log-modal");
    click(modal.querySelector(".dccbot-log-close"));

    sendLog("INFO", "second", "2026-12-17 10:00:01");
    expect(document.querySelectorAll(".dccbot-log-line")).toHaveLength(1);

    click(button);
    const lines = document.querySelectorAll(".dccbot-log-line");
    expect(lines).toHaveLength(2);
    expect(lines[1].textContent).toContain("second");
  });

  test("empty log shows a placeholder", () => {
    click(document.querySelector(".dccbot-show-log"));
    const body = document.querySelector(".dccbot-log-body");
    expect(body.textContent).toContain("No log entries received yet.");
  });

  test("log buffer is capped and drops oldest entries", () => {
    for (let i = 0; i < 305; i += 1) {
      sendLog("INFO", "line " + i, "2026-12-17 10:00:00");
    }
    click(document.querySelector(".dccbot-show-log"));
    const lines = document.querySelectorAll(".dccbot-log-line");
    expect(lines).toHaveLength(300);
    expect(lines[0].textContent).toContain("line 5");
    expect(lines[299].textContent).toContain("line 304");
  });
});
