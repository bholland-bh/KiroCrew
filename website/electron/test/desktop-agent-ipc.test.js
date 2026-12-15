"use strict";

// The desktop agent's IPC channels (runtime/desktop-agent/ipc.js) and its
// microphone owner (mic-owner.js): every channel refuses a sender outside the
// local dashboard and a frame inside it, the panel's own sends are honored only
// from the panel and in order, the setup step asks macOS for the microphone
// only from a real click, and a mic claim tells every other dashboard document
// to stop its voice input.

const { test } = require("node:test");
const assert = require("node:assert/strict");

const { BACKEND_URL, BOUNDED, fakeWebContents, harness } = require("./desktop-agent-test-helpers");
const { registerDesktopAgentIpc, refusedConfig } = require("../runtime/desktop-agent/ipc");
const { createMicOwner, MIC_STATUSES } = require("../runtime/desktop-agent/mic-owner");
const { SUGGESTED_HOTKEY } = require("../runtime/desktop-agent/hotkey");
const { ENABLED_KEY, HOTKEY_KEY } = require("../runtime/desktop-agent/index");

const INVOKES = {
  "desktop-agent:get-config": { args: [], refusal: refusedConfig() },
  "desktop-agent:set-config": {
    args: [{ enabled: true, hotkey: SUGGESTED_HOTKEY }],
    refusal: { ok: false, error: "unavailable" },
  },
  "desktop-agent:mic-status": { args: [], refusal: "unknown" },
  "desktop-agent:ask-mic": { args: [], refusal: { granted: false, error: "unavailable" } },
};
const SENDS = ["desktop-agent:state", "desktop-agent:hide", "desktop-agent:claim-mic"];

const click = (wc, type = "mouseDown") => wc.emit("input-event", {}, { type });

/** A panel that is shown and has loaded, and the harness around it. */
async function withPanel(options) {
  const h = harness(options);
  assert.deepEqual(
    await h.invoke("desktop-agent:set-config", h.dashboard(), { enabled: true, hotkey: SUGGESTED_HOTKEY }),
    { ok: true, error: "" },
  );
  h.globalShortcut.registered.get(SUGGESTED_HOTKEY)();
  const panel = h.panel();
  await panel.webContents.loaded;
  panel.webContents.emit("did-finish-load");
  return { h, panel, wc: panel.webContents };
}

test("the owner registers exactly the contract's channels", () => {
  const h = harness();
  assert.deepEqual([...h.handlers.keys()].sort(), Object.keys(INVOKES).sort());
  assert.deepEqual([...h.listeners.keys()].sort(), [...SENDS].sort());
});

test("every invoke refuses a sender outside the local dashboard with its own no, and changes nothing", BOUNDED, async () => {
  const h = harness({ micStatus: "granted" });
  const outsider = h.dashboard({ admit: false, url: "https://example.com/" });
  click(outsider);
  for (const [channel, { args, refusal }] of Object.entries(INVOKES)) {
    assert.deepEqual(await h.invoke(channel, outsider, ...args), refusal, channel);
    assert.ok(h.gated.includes(channel), `${channel} went through the gate`);
  }
  assert.deepEqual(await h.handlers.get("desktop-agent:get-config")({}), refusedConfig(), "no sender at all");
  assert.deepEqual(await h.handlers.get("desktop-agent:get-config")(undefined), refusedConfig());
  assert.deepEqual(h.store.writes, []);
  assert.equal(h.globalShortcut.registered.size, 0);
  assert.deepEqual(h.asks, []);
});

test("every invoke refuses a frame inside a dashboard window", BOUNDED, async () => {
  const h = harness({ micStatus: "granted" });
  const settings = h.dashboard();
  click(settings);
  const frame = { url: `${BACKEND_URL}/frame` };
  for (const [channel, { args, refusal }] of Object.entries(INVOKES)) {
    const answer = await h.handlers.get(channel)(h.eventFor(settings, { senderFrame: frame }), ...args);
    assert.deepEqual(answer, refusal, channel);
    const none = await h.handlers.get(channel)(h.eventFor(settings, { senderFrame: null }), ...args);
    assert.deepEqual(none, refusal, `${channel} without a frame`);
  }
  assert.deepEqual(h.store.writes, []);
  assert.equal(h.globalShortcut.registered.size, 0);
});

test("every send is ignored from outside the dashboard, from a frame, and from a dashboard window that is not the panel", BOUNDED, async () => {
  const { h, panel, wc } = await withPanel();
  const other = h.dashboard();
  const outsider = h.dashboard({ admit: false, url: "https://example.com/" });
  const frameEvent = h.eventFor(wc, { senderFrame: { url: `${BACKEND_URL}/frame` } });
  for (const sender of [outsider, other, null]) {
    for (const channel of SENDS) await h.send(channel, sender, { live: true, listening: true });
  }
  for (const channel of SENDS) await h.listeners.get(channel)(frameEvent, { live: true });
  assert.equal(panel.visible, true, "hide from anyone but the panel does nothing");
  assert.equal(h.agent.trayItems().length, 1, "a state from anyone but the panel does nothing");
  assert.deepEqual(other.sent, [], "a claim from anyone but the panel stops nobody");
  assert.deepEqual(wc.sent.map(([channel]) => channel), ["desktop-agent:shortcut"], "only the press reached the panel");
});

test("the panel's own sends are honored", BOUNDED, async () => {
  const { h, panel, wc } = await withPanel();
  const other = h.dashboard();
  await h.send("desktop-agent:state", wc, { live: true, listening: true });
  assert.equal(h.agent.trayItems().length, 2);
  await h.send("desktop-agent:claim-mic", wc);
  assert.deepEqual(other.sent, [["desktop-agent:stop-other-voice"]]);
  await h.send("desktop-agent:hide", wc);
  assert.equal(panel.visible, false);
});

test("a malformed state is ignored", BOUNDED, async () => {
  const { h, wc } = await withPanel();
  await h.send("desktop-agent:state", wc, { live: true });
  for (const state of [null, undefined, "live", 1, true]) {
    await h.send("desktop-agent:state", wc, state);
    assert.equal(h.agent.trayItems().length, 2, String(state));
  }
  // Only a true live is live.
  await h.send("desktop-agent:state", wc, { live: "true" });
  assert.equal(h.agent.trayItems().length, 1);
});

test("the panel's sends apply in the order they arrived, whatever the gate's timing", BOUNDED, async () => {
  const applied = [];
  const handlers = new Map();
  const listeners = new Map();
  const panel = fakeWebContents();
  const gates = [];
  let onGate = null;
  const gateCalled = (i) => (gates.length > i
    ? Promise.resolve()
    : new Promise((resolve) => { onGate = resolve; }));
  registerDesktopAgentIpc({
    ipcMain: { handle: (c, fn) => handlers.set(c, fn), on: (c, fn) => listeners.set(c, fn) },
    // Each check waits until the test answers it.
    assertLocalDashboard: () => new Promise((resolve) => {
      gates.push(resolve);
      if (onGate) {
        onGate();
        onGate = null;
      }
    }),
    inputWatch: { arrival: () => ({ arrived: 0, input: undefined }) },
    agent: {
      reportState: (state) => applied.push(state.live ? "live" : "idle"),
      hidePanel: () => applied.push("hide"),
      claimMic: () => applied.push("claim"),
      isPanelContents: (wc) => wc === panel,
    },
  });
  const event = { sender: panel, senderFrame: panel.mainFrame };
  const turns = [
    listeners.get("desktop-agent:state")(event, { live: true }),
    listeners.get("desktop-agent:claim-mic")(event),
    listeners.get("desktop-agent:state")(event, { live: false }),
    listeners.get("desktop-agent:hide")(event),
  ];
  await gateCalled(0);
  // One macrotask turn drains every microtask: a later send that did not wait
  // its turn would have reached the gate by now.
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(gates.length, 1, "a later send's check waits for the earlier one");
  for (let i = 0; i < turns.length; i += 1) {
    await gateCalled(i);
    gates[i]();
    await turns[i];
  }
  assert.deepEqual(applied, ["live", "claim", "idle", "hide"]);
});

test("a gate or an owner that fails answers the channel's no and never rejects", BOUNDED, async () => {
  const handlers = new Map();
  const listeners = new Map();
  const lines = [];
  const sender = fakeWebContents();
  registerDesktopAgentIpc({
    ipcMain: { handle: (c, fn) => handlers.set(c, fn), on: (c, fn) => listeners.set(c, fn) },
    assertLocalDashboard: async () => {},
    inputWatch: { arrival: () => { throw new Error("watch gone"); } },
    agent: {
      getConfig: () => { throw new Error("store gone"); },
      setConfig: async () => { throw new Error("store gone"); },
      micStatus: () => { throw new Error("prefs gone"); },
      askMic: async () => { throw new Error("prefs gone"); },
      reportState: () => { throw new Error("tray gone"); },
      hidePanel: () => { throw new Error("panel gone"); },
      claimMic: () => { throw new Error("list gone"); },
      isPanelContents: () => true,
    },
    log: (line) => lines.push(line),
  });
  const event = { sender, senderFrame: sender.mainFrame };
  for (const [channel, { args, refusal }] of Object.entries(INVOKES)) {
    assert.deepEqual(await handlers.get(channel)(event, ...args), refusal, channel);
  }
  for (const channel of SENDS) await listeners.get(channel)(event, { live: true });
  assert.ok(lines.length >= 7, "every failure is logged");
});

test("the panel itself passes the gate, and reads the settings", BOUNDED, async () => {
  const { h, wc } = await withPanel();
  assert.deepEqual(await h.invoke("desktop-agent:get-config", wc), {
    enabled: true, hotkey: SUGGESTED_HOTKEY, suggested: SUGGESTED_HOTKEY, offered: true,
  });
});

test("askMic refuses without a recent real click, and never asks macOS", BOUNDED, async () => {
  const h = harness();
  const settings = h.dashboard();
  const ask = () => h.invoke("desktop-agent:ask-mic", settings);
  assert.deepEqual(await ask(), { granted: false, error: "no_recent_input" }, "no input at all");
  click(settings, "mouseMove");
  assert.deepEqual(await ask(), { granted: false, error: "no_recent_input" }, "a pointer move is not a click");
  click(settings);
  h.advance(2001);
  assert.deepEqual(await ask(), { granted: false, error: "no_recent_input" }, "a click too long ago");
  // A click in another window says nothing about this one.
  const other = h.dashboard();
  click(other);
  assert.deepEqual(await ask(), { granted: false, error: "no_recent_input" });
  assert.deepEqual(h.asks, []);
});

test("askMic after a real click asks macOS once, and overlapping asks share the prompt", BOUNDED, async () => {
  let answer;
  const pending = new Promise((resolve) => { answer = resolve; });
  let asked;
  const prompted = new Promise((resolve) => { asked = resolve; });
  const h = harness({
    askAnswer: () => {
      asked();
      return pending;
    },
  });
  const settings = h.dashboard();
  click(settings);
  h.advance(500);
  const first = h.invoke("desktop-agent:ask-mic", settings);
  await prompted;
  click(settings, "keyDown");
  const second = h.invoke("desktop-agent:ask-mic", settings);
  // One macrotask turn drains every microtask: the second ask reaches the
  // owner while the first prompt is still open.
  await new Promise((resolve) => setImmediate(resolve));
  answer(true);
  assert.deepEqual(await first, { granted: true, error: "" });
  assert.deepEqual(await second, { granted: true, error: "" });
  assert.deepEqual(h.asks, ["microphone"]);
});

test("askMic answers a decided grant without a prompt", BOUNDED, async () => {
  for (const [micStatus, expected] of [
    ["granted", { granted: true, error: "" }],
    ["denied", { granted: false, error: "" }],
    ["restricted", { granted: false, error: "" }],
    ["unknown", { granted: false, error: "unavailable" }],
    ["something-new", { granted: false, error: "unavailable" }],
  ]) {
    const h = harness({ micStatus });
    const settings = h.dashboard();
    click(settings);
    assert.deepEqual(await h.invoke("desktop-agent:ask-mic", settings), expected, micStatus);
    assert.deepEqual(h.asks, [], micStatus);
  }
});

test("askMic is unavailable when the gateway is not this app's, or macOS fails the ask", BOUNDED, async () => {
  for (const options of [{ ownership: "reused-local" }, { platform: "linux" }]) {
    const h = harness(options);
    const settings = h.dashboard();
    click(settings);
    assert.deepEqual(await h.invoke("desktop-agent:ask-mic", settings), { granted: false, error: "unavailable" });
    assert.deepEqual(h.asks, []);
  }
  const h = harness({ askAnswer: () => Promise.reject(new Error("tcc")) });
  const settings = h.dashboard();
  click(settings);
  assert.deepEqual(await h.invoke("desktop-agent:ask-mic", settings), { granted: false, error: "unavailable" });
  // The failed ask does not stick: the next click asks again.
  h.state.askAnswer = false;
  click(settings);
  assert.deepEqual(await h.invoke("desktop-agent:ask-mic", settings), { granted: false, error: "" });
  assert.deepEqual(h.asks, ["microphone", "microphone"]);
});

test("the mic status is read without a prompt, and anything unreadable is unknown", BOUNDED, async () => {
  for (const status of ["granted", "denied", "not-determined", "restricted"]) {
    const h = harness({ micStatus: status });
    assert.equal(await h.invoke("desktop-agent:mic-status", h.dashboard()), status);
    assert.deepEqual(h.asks, []);
  }
  const odd = harness({ micStatus: "maybe" });
  assert.equal(await odd.invoke("desktop-agent:mic-status", odd.dashboard()), "unknown");
  const broken = harness({ micStatus: () => { throw new Error("prefs gone"); } });
  assert.equal(await broken.invoke("desktop-agent:mic-status", broken.dashboard()), "unknown");
  const linux = harness({ platform: "linux", micStatus: "granted" });
  assert.equal(await linux.invoke("desktop-agent:mic-status", linux.dashboard()), "unknown");
  assert.deepEqual(MIC_STATUSES, ["granted", "denied", "not-determined", "restricted", "unknown"]);
});

test("a mic claim tells every other dashboard document to stop, and never the claimant or another site", BOUNDED, async () => {
  const { h, wc } = await withPanel();
  const chat = h.dashboard({ url: `${BACKEND_URL}/chat` });
  const settings = h.dashboard();
  const elsewhere = h.dashboard({ admit: false, url: "https://example.com/" });
  const blank = h.dashboard({ admit: false, url: "about:blank" });
  const gone = h.dashboard();
  gone.destroyed = true;
  const broken = h.dashboard();
  broken.send = () => { throw new Error("mid teardown"); };
  await h.send("desktop-agent:claim-mic", wc);
  assert.deepEqual(chat.sent, [["desktop-agent:stop-other-voice"]]);
  assert.deepEqual(settings.sent, [["desktop-agent:stop-other-voice"]]);
  assert.deepEqual(wc.sent.filter(([c]) => c === "desktop-agent:stop-other-voice"), [], "never the claimant");
  assert.deepEqual(elsewhere.sent, []);
  assert.deepEqual(blank.sent, []);
  assert.deepEqual(gone.sent, []);
});

test("the mic holder is the last claimant until it goes away", () => {
  const all = [];
  const mic = createMicOwner({
    webContents: { getAllWebContents: () => all },
    systemPreferences: {},
    platform: "darwin",
    backendUrl: BACKEND_URL,
  });
  const a = fakeWebContents();
  const b = fakeWebContents();
  all.push(a, b);
  mic.claim(a);
  assert.equal(mic.holder(), a);
  assert.deepEqual(b.sent, [["desktop-agent:stop-other-voice"]]);
  mic.claim(b);
  assert.equal(mic.holder(), b);
  a.emit("destroyed");
  assert.equal(mic.holder(), b, "an earlier claimant going away leaves the holder");
  b.emit("destroyed");
  assert.equal(mic.holder(), null);
  mic.claim(null);
  mic.claim("not a renderer");
  assert.equal(mic.holder(), null);
});

test("a renderer that claims the mic again and again is watched for going away once", () => {
  const all = [];
  const mic = createMicOwner({
    webContents: { getAllWebContents: () => all },
    systemPreferences: {},
    platform: "darwin",
    backendUrl: BACKEND_URL,
  });
  const panel = fakeWebContents();
  const other = fakeWebContents();
  all.push(panel, other);
  // The panel claims on every listen and is reused for the app's whole run.
  for (let i = 0; i < 25; i += 1) mic.claim(panel);
  assert.equal(panel.listenerCount("destroyed"), 1);
  mic.claim(other);
  mic.claim(panel);
  assert.equal(panel.listenerCount("destroyed"), 1);
  assert.equal(other.listenerCount("destroyed"), 1);
  assert.equal(mic.holder(), panel);
  panel.emit("destroyed");
  assert.equal(mic.holder(), null, "the one watcher still clears the holder");
});

test("settings written through the channel are the contract's keys", BOUNDED, async () => {
  const h = harness();
  await h.invoke("desktop-agent:set-config", h.dashboard(), { enabled: true, hotkey: SUGGESTED_HOTKEY });
  assert.deepEqual(h.store.writes, [[ENABLED_KEY, true], [HOTKEY_KEY, SUGGESTED_HOTKEY]]);
  assert.equal(ENABLED_KEY, "desktopAgent.enabled");
  assert.equal(HOTKEY_KEY, "desktopAgent.hotkey");
});
