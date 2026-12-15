"use strict";

// The desktop agent's panel (runtime/desktop-agent/panel-window.js) and what a
// shortcut press or a tray item does with it: a non-activating, content
// protected panel at the top center of the display under the pointer, signed
// in to the dashboard's /desktop-agent route, shown without activating the app
// and made the key window so the person's typing reaches it.

const { test } = require("node:test");
const assert = require("node:assert/strict");

const { BACKEND_URL, BOUNDED, fakeBrowserWindowClass, harness } = require("./desktop-agent-test-helpers");
const {
  createPanelWindow, panelBounds, PANEL_HEIGHT, PANEL_PATH, PANEL_TITLE, PANEL_WIDTH,
} = require("../runtime/desktop-agent/panel-window");
const { SUGGESTED_HOTKEY } = require("../runtime/desktop-agent/hotkey");

const SET = "desktop-agent:set-config";

async function turnedOn(options) {
  const h = harness(options);
  const result = await h.invoke(SET, h.dashboard(), { enabled: true, hotkey: SUGGESTED_HOTKEY });
  assert.deepEqual(result, { ok: true, error: "" });
  // The handler as registered, kept so a test can press it after a release.
  const press = h.globalShortcut.registered.get(SUGGESTED_HOTKEY);
  return { h, press };
}

const sentChannels = (wc) => wc.sent.map(([channel]) => channel);

test("the panel is a hidden, frameless, non-activating macOS panel on top of every Space", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  assert.equal(h.made.length, 0, "no panel exists before the first press");
  press();
  assert.equal(h.made.length, 1);
  const win = h.panel();
  assert.equal(win.options.type, "panel");
  assert.equal(win.options.show, false);
  assert.equal(win.options.frame, false);
  assert.equal(win.options.alwaysOnTop, true);
  assert.equal(win.options.title, PANEL_TITLE);
  assert.equal(PANEL_TITLE, "Kiro Crew");
  assert.equal(win.options.skipTaskbar, true);
  assert.deepEqual(win.options.webPreferences, {
    preload: "/virtual/electron/preload.js",
    contextIsolation: true,
    nodeIntegration: false,
    backgroundThrottling: false,
  });
  const calls = win.calls.map(([name]) => name);
  assert.deepEqual(win.calls.find(([name]) => name === "setContentProtection"), ["setContentProtection", true]);
  assert.deepEqual(win.calls.find(([name]) => name === "setAlwaysOnTop"), ["setAlwaysOnTop", true, "floating"]);
  assert.deepEqual(
    win.calls.find(([name]) => name === "setVisibleOnAllWorkspaces"),
    ["setVisibleOnAllWorkspaces", true, { visibleOnFullScreen: true }],
  );
  assert.ok(calls.includes("showInactive"));
  assert.ok(!calls.includes("show"), "never the activating show");
  assert.ok(calls.indexOf("setContentProtection") < calls.indexOf("showInactive"), "protected before it is ever shown");
  // Key after it is shown, so the field, Enter, Escape and Command+D hear the
  // person instead of the app in front.
  assert.equal(calls.at(-1), "focus");
  assert.ok(calls.indexOf("showInactive") < calls.indexOf("focus"), "shown inactive, then made key");
});

test("a press on the visible, idle panel makes it key again without showing it again", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const win = h.panel();
  const count = (name) => win.calls.filter(([call]) => call === name).length;
  assert.equal(count("focus"), 1);
  // The person clicked back into the app in front; the panel stays on top.
  press();
  assert.equal(count("showInactive"), 1);
  assert.equal(count("focus"), 2, "typing after the press reaches the panel again");
});

test("a press during a run is the stop: the panel shows if hidden but never takes the keys", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const win = h.panel();
  await win.webContents.loaded;
  win.webContents.emit("did-finish-load");
  await h.send("desktop-agent:state", win.webContents, { live: true });
  const focusBefore = win.calls.filter(([call]) => call === "focus").length;
  press();
  await h.send("desktop-agent:hide", win.webContents);
  press();
  assert.equal(win.visible, true, "a hidden panel still shows for the stop");
  assert.equal(win.calls.filter(([call]) => call === "focus").length, focusBefore);
  assert.deepEqual(sentChannels(win.webContents), ["desktop-agent:shortcut", "desktop-agent:shortcut", "desktop-agent:shortcut"]);
});

test("show without focus leaves the key window where it is", () => {
  const { FakeBrowserWindow, made } = fakeBrowserWindowClass();
  const panel = createPanelWindow({
    BrowserWindow: FakeBrowserWindow,
    screen: {
      getCursorScreenPoint: () => ({ x: 0, y: 0 }),
      getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }),
    },
    platform: "darwin",
    backendUrl: BACKEND_URL,
    preloadPath: "/p.js",
    mintLocalToken: async () => "",
    isLocalSurface: () => true,
    admitLocalSurface: () => () => {},
  });
  panel.show();
  panel.show({ focus: "yes" });
  assert.deepEqual(made[0].calls.map(([name]) => name).filter((name) => name === "showInactive" || name === "focus"), ["showInactive"]);
  panel.show({ focus: true });
  assert.equal(made[0].calls.at(-1)[0], "focus");
  panel.dispose();
});

test("the panel sits at the top center of the display under the pointer", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const win = h.panel();
  // The harness's pointer is on a display whose work area starts at x 1440.
  const expected = { x: 1440 + (1920 - PANEL_WIDTH) / 2, y: 25 + 48, width: PANEL_WIDTH, height: PANEL_HEIGHT };
  assert.deepEqual(win.bounds, expected);
  assert.deepEqual({ x: win.options.x, y: win.options.y, width: win.options.width, height: win.options.height }, expected);
  assert.deepEqual(panelBounds({ x: 0, y: 0, width: 400, height: 300 }), { x: 0, y: 0, width: 400, height: 300 });
  assert.deepEqual(panelBounds({ x: -1920, y: 0, width: 1920, height: 1080 }), {
    x: -1920 + (1920 - PANEL_WIDTH) / 2, y: 48, width: PANEL_WIDTH, height: PANEL_HEIGHT,
  });
});

test("the panel signs in, then loads the dashboard's desktop agent route without the token", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const wc = h.panel().webContents;
  assert.equal(await wc.loaded, `${BACKEND_URL}${PANEL_PATH}`);
  assert.deepEqual(wc.fetches, [`${BACKEND_URL}${PANEL_PATH}?token=minted-token`]);
  assert.deepEqual(wc.loads, [`${BACKEND_URL}${PANEL_PATH}`]);
  assert.equal(h.panel()._mcBackendUrl, BACKEND_URL);
});

test("a shortcut press shows the hidden panel, then tells its document once it has loaded", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  press();
  const win = h.panel();
  assert.equal(h.made.length, 1, "the panel is reused");
  assert.deepEqual(win.webContents.sent, [], "nothing is sent before the document can hear it");
  await win.webContents.loaded;
  win.webContents.emit("did-finish-load");
  assert.deepEqual(sentChannels(win.webContents), ["desktop-agent:shortcut"], "presses before the load arrive once");
  press();
  assert.deepEqual(sentChannels(win.webContents), ["desktop-agent:shortcut", "desktop-agent:shortcut"]);
  const shows = win.calls.filter(([name]) => name === "showInactive").length;
  assert.equal(shows, 1, "a visible panel is not shown again");
  const moves = win.calls.filter(([name]) => name === "setBounds").length;
  assert.equal(moves, 1, "placed only when it was hidden");
});

test("a press while the agent is off or not offered shows nothing", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  h.state.ownership = "none";
  await h.agent.refresh();
  assert.equal(h.globalShortcut.registered.size, 0);
  press();
  assert.equal(h.made.length, 0);
});

test("the page cannot change the panel's title", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  let prevented = false;
  h.panel().emit("page-title-updated", { preventDefault: () => { prevented = true; } }, "Other");
  assert.equal(prevented, true);
});

test("the panel stays on the dashboard's origin and opens web links outside it", BOUNDED, async () => {
  const opened = [];
  const { FakeBrowserWindow, made } = fakeBrowserWindowClass();
  const panel = createPanelWindow({
    BrowserWindow: FakeBrowserWindow,
    screen: { getCursorScreenPoint: () => ({ x: 0, y: 0 }), getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }) },
    platform: "darwin",
    backendUrl: BACKEND_URL,
    preloadPath: "/p.js",
    mintLocalToken: async () => "",
    isLocalSurface: () => true,
    admitLocalSurface: () => () => {},
    openExternal: (url) => opened.push(url),
  });
  panel.show();
  const wc = made[0].webContents;
  const navigate = (name, url) => {
    let prevented = false;
    wc.emit(name, { preventDefault: () => { prevented = true; } }, url);
    return prevented;
  };
  for (const name of ["will-navigate", "will-redirect"]) {
    assert.equal(navigate(name, `${BACKEND_URL}/chat`), false, name);
    assert.equal(navigate(name, "https://example.com/"), true, name);
    assert.equal(navigate(name, "http://localhost:9999/"), true, name);
    assert.equal(navigate(name, "file:///etc/hosts"), true, name);
    assert.equal(navigate(name, "not a url"), true, name);
  }
  assert.equal(navigate("will-attach-webview", `${BACKEND_URL}/chat`), true);
  for (const url of ["https://example.com/a", "http://example.com/b", "file:///etc/hosts", "javascript:alert(1)", ""]) {
    assert.deepEqual(wc.windowOpenHandler({ url }), { action: "deny" }, url);
  }
  assert.deepEqual(opened, ["https://example.com/a", "http://example.com/b"]);
  // No token: the bare load, no sign-in request.
  assert.equal(await wc.loaded, `${BACKEND_URL}${PANEL_PATH}`);
  assert.deepEqual(wc.fetches, []);
});

test("the panel answers the preload's remote check from the window's own locality", BOUNDED, async () => {
  let local = true;
  const { FakeBrowserWindow, made } = fakeBrowserWindowClass();
  const panel = createPanelWindow({
    BrowserWindow: FakeBrowserWindow,
    screen: { getCursorScreenPoint: () => ({ x: 0, y: 0 }), getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }) },
    platform: "darwin",
    backendUrl: BACKEND_URL,
    preloadPath: "/p.js",
    mintLocalToken: async () => "",
    isLocalSurface: (win) => {
      if (local === "throw") throw new Error("facade gone");
      return local && win === made[0];
    },
    admitLocalSurface: () => () => {},
  });
  panel.show();
  const wc = made[0].webContents;
  assert.equal(wc.askSync("dashboard:is-remote-gateway"), false);
  local = false;
  assert.equal(wc.askSync("dashboard:is-remote-gateway"), true);
  local = "throw";
  assert.equal(wc.askSync("dashboard:is-remote-gateway"), true, "a failed check reads as remote");
  local = true;
  panel.dispose();
  assert.equal(wc.askSync("dashboard:is-remote-gateway"), true, "a closed panel is never local");
});

test("off macOS the panel is an ordinary window", () => {
  const { FakeBrowserWindow, made } = fakeBrowserWindowClass();
  const panel = createPanelWindow({
    BrowserWindow: FakeBrowserWindow,
    screen: { getCursorScreenPoint: () => ({ x: 0, y: 0 }), getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }) },
    platform: "linux",
    backendUrl: BACKEND_URL,
    preloadPath: "/p.js",
    mintLocalToken: async () => "",
    isLocalSurface: () => true,
    admitLocalSurface: () => () => {},
  });
  panel.show();
  assert.equal("type" in made[0].options, false);
});

test("the panel is admitted to the local gate while it is open, and only then", BOUNDED, async () => {
  const admits = [];
  const { FakeBrowserWindow, made } = fakeBrowserWindowClass();
  const panel = createPanelWindow({
    BrowserWindow: FakeBrowserWindow,
    screen: { getCursorScreenPoint: () => ({ x: 0, y: 0 }), getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1440, height: 900 } }) },
    platform: "darwin",
    backendUrl: BACKEND_URL,
    preloadPath: "/p.js",
    mintLocalToken: async () => "",
    isLocalSurface: () => true,
    admitLocalSurface: (wc, win) => {
      const entry = { wc, win, admitted: true };
      admits.push(entry);
      return () => { entry.admitted = false; };
    },
  });
  panel.show();
  assert.equal(admits.length, 1);
  assert.equal(admits[0].wc, made[0].webContents);
  assert.equal(admits[0].win, made[0]);
  assert.equal(panel.isPanelContents(made[0].webContents), true);
  assert.equal(panel.isPanelContents({}), false);
  assert.equal(panel.isPanelContents(null), false);
  made[0].destroy();
  assert.equal(admits[0].admitted, false, "a closed panel leaves the gate");
  assert.equal(panel.isPanelContents(made[0].webContents), false);
});

test("a renderer that dies is replaced on the next show, and the run is no longer live", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const first = h.panel();
  await first.webContents.loaded;
  first.webContents.emit("did-finish-load");
  await h.send("desktop-agent:state", first.webContents, { live: true, listening: false });
  assert.deepEqual(h.agent.trayItems().map((item) => item.label), ["Ask Kiro Crew", "Stop"]);
  first.webContents.emit("render-process-gone", {}, { reason: "crashed" });
  assert.equal(first.destroyed, true);
  assert.deepEqual(h.agent.trayItems().map((item) => item.label), ["Ask Kiro Crew"]);
  press();
  assert.equal(h.made.length, 2);
  assert.notEqual(h.panel(), first);
});

test("a main-frame navigation ends the panel's live run; an in-page one does not", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const wc = h.panel().webContents;
  await h.send("desktop-agent:state", wc, { live: true });
  wc.emit("did-start-navigation", {}, `${BACKEND_URL}${PANEL_PATH}#x`, true, true);
  wc.emit("did-start-navigation", {}, `${BACKEND_URL}/frame`, false, false);
  assert.equal(h.agent.trayItems().length, 2, "still live");
  wc.emit("did-start-navigation", {}, `${BACKEND_URL}${PANEL_PATH}`, false, true);
  assert.equal(h.agent.trayItems().length, 1);
});

test("a 403 load signs the panel in again", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const wc = h.panel().webContents;
  await wc.loaded;
  let reloaded;
  const again = new Promise((resolve) => { reloaded = resolve; });
  const loadURL = wc.loadURL;
  wc.loadURL = (target) => {
    loadURL(target);
    reloaded(target);
  };
  wc.emit("did-navigate", {}, `${BACKEND_URL}${PANEL_PATH}`, 403);
  assert.equal(await again, `${BACKEND_URL}${PANEL_PATH}`);
  assert.equal(wc.fetches.length, 2);
  assert.equal(wc.loads.length, 2);
});

test("the tray's Ask shows the panel and its Stop reaches the panel during a run", BOUNDED, async () => {
  const { h } = await turnedOn();
  const [ask] = h.agent.trayItems();
  assert.equal(ask.label, "Ask Kiro Crew");
  assert.equal(ask.accelerator, SUGGESTED_HOTKEY);
  assert.equal(ask.registerAccelerator, false, "the tray never registers the chord a second time");
  ask.click();
  const win = h.panel();
  const wc = win.webContents;
  const focused = () => win.calls.filter(([name]) => name === "focus").length;
  assert.equal(focused(), 1, "Ask makes the panel key, so the request can be typed");
  await wc.loaded;
  wc.emit("did-finish-load");
  assert.deepEqual(sentChannels(wc), ["desktop-agent:shortcut"]);
  await h.send("desktop-agent:state", wc, { live: true });
  const items = h.agent.trayItems();
  assert.deepEqual(items.map((item) => item.label), ["Ask Kiro Crew", "Stop"]);
  items[0].click();
  assert.deepEqual(sentChannels(wc), ["desktop-agent:shortcut"], "Ask during a run only shows the panel");
  assert.equal(focused(), 1, "and leaves the keys where they are");
  items[1].click();
  assert.deepEqual(sentChannels(wc), ["desktop-agent:shortcut", "desktop-agent:tray-stop"]);
  await h.send("desktop-agent:state", wc, { live: false });
  assert.deepEqual(h.agent.trayItems().map((item) => item.label), ["Ask Kiro Crew"]);
});

test("the panel's hide hides it, and quit closes it", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const win = h.panel();
  assert.equal(win.visible, true);
  await h.send("desktop-agent:hide", win.webContents);
  assert.equal(win.visible, false);
  press();
  assert.equal(win.visible, true);
  h.agent.dispose();
  assert.equal(win.destroyed, true);
  press();
  assert.equal(h.made.length, 1, "nothing opens after quit");
});

test("turning the agent off hides an idle panel; a live one stays until its run ends", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const win = h.panel();
  const dashboard = h.dashboard();
  assert.deepEqual(await h.invoke(SET, dashboard, { enabled: false }), { ok: true, error: "" });
  assert.equal(win.visible, false, "an idle panel goes with the agent");
  assert.deepEqual(await h.invoke(SET, dashboard, { enabled: true }), { ok: true, error: "" });
  press();
  assert.equal(win.visible, true);
  await h.send("desktop-agent:state", win.webContents, { live: true });
  assert.deepEqual(await h.invoke(SET, dashboard, { enabled: false }), { ok: true, error: "" });
  assert.equal(win.visible, true, "a live run keeps its Stop on screen");
  await h.send("desktop-agent:state", win.webContents, { live: false });
  assert.equal(win.visible, false, "and the panel goes when the run ends");
});

test("losing the gateway hides an idle panel", BOUNDED, async () => {
  const { h, press } = await turnedOn();
  press();
  const win = h.panel();
  assert.equal(win.visible, true);
  h.state.ownership = "none";
  await h.agent.refresh();
  assert.equal(win.visible, false);
});
