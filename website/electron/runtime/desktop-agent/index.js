"use strict";

// The desktop agent's shell side: a global shortcut that shows a small panel
// over whatever app is in front, the panel itself, its tray items, its IPC
// channels and the microphone hand-off. main.js composes it once, after the
// IPC registrar, and disposes it at quit.
//
// It is offered only on macOS and only while this app runs the gateway it
// spawned (the ownership test computer-use-grant.js uses): only then does the
// gateway act under this app's grants. Until the person turns it on in setup,
// nothing is registered.
//
// Settings live in the app's electron-store: `desktopAgent.enabled` (only a
// stored true is on) and `desktopAgent.hotkey` (an accelerator, "" for none).

const { createDesktopAgentHotkey, SUGGESTED_HOTKEY } = require("./hotkey");
const { createPanelWindow } = require("./panel-window");
const { desktopAgentTrayItems } = require("./tray-items");
const { registerDesktopAgentIpc } = require("./ipc");
const { createMicOwner } = require("./mic-owner");
const { ownsSpawnedGateway } = require("../../computer-use-grant");

const ENABLED_KEY = "desktopAgent.enabled";
const HOTKEY_KEY = "desktopAgent.hotkey";

/**
 * @param {object} deps
 * @param {object} deps.electron `ipcMain`, `globalShortcut`, `BrowserWindow`,
 *   `screen`, `webContents` and `systemPreferences`
 * @param {{ get: Function, set: Function }} deps.store the app's electron-store
 * @param {string} deps.platform `process.platform`
 * @param {string} deps.backendUrl
 * @param {string} deps.preloadPath the dashboard preload
 * @param {(url: string) => Promise<string>} deps.mintLocalToken
 * @param {(event: object, channel: string) => Promise<void>} deps.assertLocalDashboard
 * @param {(webContents: object, win: object) => () => void} deps.admitLocalSurface
 * @param {(win: object) => boolean} deps.isLocalSurface
 * @param {() => string} deps.getGatewayOwnership
 * @param {() => Promise<boolean>} deps.ownsLocalListener
 * @param {{ arrival: Function }} deps.inputWatch computer-use-grant.js `watchRealInput`
 * @param {(value: unknown) => (string|null)} deps.parseRecordedHotkey
 * @param {{ reserve: Function, isReserved: Function }} deps.reservations
 * @param {() => void} deps.refreshTrayMenu
 * @param {(url: string) => void} [deps.openExternal]
 * @param {(line: string) => void} [deps.log]
 * @returns {{ refresh: () => Promise<void>, trayItems: () => object[],
 *   isPanelContents: (webContents: object) => boolean, dispose: () => void }}
 */
function init({
  electron,
  store,
  platform,
  backendUrl,
  preloadPath,
  mintLocalToken,
  assertLocalDashboard,
  admitLocalSurface,
  isLocalSurface,
  getGatewayOwnership,
  ownsLocalListener,
  inputWatch,
  parseRecordedHotkey,
  reservations,
  refreshTrayMenu,
  openExternal = () => {},
  log = () => {},
}) {
  const { ipcMain, globalShortcut, BrowserWindow, screen, webContents, systemPreferences } = electron;

  let offered = false;
  let live = false;
  let disposed = false;

  const rebuildTray = () => {
    try {
      refreshTrayMenu();
    } catch (err) {
      log(`desktop agent: tray rebuild failed: ${err && err.message}`);
    }
  };

  const panel = createPanelWindow({
    BrowserWindow,
    screen,
    platform,
    backendUrl,
    preloadPath,
    mintLocalToken,
    isLocalSurface,
    admitLocalSurface,
    openExternal,
    log,
    onGone: () => setLive(false),
  });
  const mic = createMicOwner({ webContents, systemPreferences, platform, backendUrl, log });
  const hotkey = createDesktopAgentHotkey({
    globalShortcut,
    reservations,
    parseRecordedHotkey,
    onPress: () => press(),
    log,
  });

  function setLive(next) {
    if (live === next) return;
    live = next;
    rebuildTray();
    hideIfUnusable();
  }

  // The agent turned off, or this app no longer runs its gateway: the panel
  // goes away, except during a run, whose Stop stays in reach until it ends.
  function hideIfUnusable() {
    if (!live && !usable()) panel.hide();
  }

  /** The stored settings, read fail-closed: a bad chord reads as none. */
  function stored() {
    let enabled = false;
    let chord = "";
    try {
      enabled = store.get(ENABLED_KEY) === true;
      chord = hotkey.parse(store.get(HOTKEY_KEY)) || "";
    } catch (err) {
      log(`desktop agent: settings read failed: ${err && err.message}`);
    }
    return { enabled, hotkey: chord };
  }

  const configured = (settings) => (settings.enabled && settings.hotkey ? settings.hotkey : "");

  async function readOffered() {
    const next = !disposed && platform === "darwin"
      && (await ownsSpawnedGateway(getGatewayOwnership, ownsLocalListener)) === true;
    if (next !== offered) {
      offered = next;
      rebuildTray();
    }
    return offered;
  }

  // Settings changes and re-checks run one at a time, so two overlapping
  // calls never interleave a release and a register.
  let queue = Promise.resolve();
  function serial(fn) {
    const run = queue.then(fn);
    queue = run.catch(() => {});
    return run;
  }

  /** Match what is registered to the stored settings and the gateway's owner. Never rejects. */
  function refresh() {
    return serial(async () => {
      if (disposed) return;
      const active = await readOffered();
      const settings = stored();
      hotkey.apply({ configured: configured(settings), active });
      rebuildTray();
      hideIfUnusable();
    }).catch((err) => log(`desktop agent: refresh failed: ${err && err.message}`));
  }

  /** The request `setConfig` may apply, or null when it is malformed. */
  function parseRequest(cfg) {
    if (!cfg || typeof cfg !== "object" || Array.isArray(cfg)) return null;
    const own = (key) => Object.prototype.hasOwnProperty.call(cfg, key);
    if (Object.keys(cfg).some((key) => key !== "enabled" && key !== "hotkey")) return null;
    const request = {};
    if (own("enabled")) {
      if (typeof cfg.enabled !== "boolean") return null;
      request.enabled = cfg.enabled;
    }
    if (own("hotkey")) {
      const chord = hotkey.parse(cfg.hotkey);
      if (chord === null) return null;
      request.hotkey = chord;
    }
    return request;
  }

  async function getConfig() {
    await refresh();
    const settings = stored();
    return { enabled: settings.enabled, hotkey: settings.hotkey, suggested: SUGGESTED_HOTKEY, offered };
  }

  function setConfig(cfg) {
    return serial(async () => {
      const request = parseRequest(cfg);
      if (!request) return { ok: false, error: "invalid" };
      if (disposed) return { ok: false, error: "unavailable" };
      const before = stored();
      const next = { ...before, ...request };
      // A change that leaves no chord to hold (turning the agent off, clearing
      // its chord) registers nothing, so it applies whoever runs the gateway:
      // the person can always give a reserved chord back.
      const holds = configured(next) !== "";
      if (holds && !(await readOffered())) {
        hotkey.apply({ configured: configured(before), active: false });
        return { ok: false, error: "unavailable" };
      }
      const error = hotkey.apply({ configured: configured(next), active: holds, previous: configured(before) });
      if (error) return { ok: false, error };
      store.set(ENABLED_KEY, next.enabled);
      store.set(HOTKEY_KEY, next.hotkey);
      rebuildTray();
      hideIfUnusable();
      return { ok: true, error: "" };
    });
  }

  /** May the panel be shown now: the agent is on and offered. */
  const usable = () => !disposed && offered && stored().enabled;

  // Shows the panel when it is hidden. With nothing live it also takes key, so
  // the field, Enter, Escape and Command+D hear the person's keys instead of
  // the app in front. During a run a press means stop, and the keys stay where
  // they are.
  function present() {
    panel.show({ focus: !live });
  }

  // What the press means (listen, send, stop) is the panel document's to decide.
  function press() {
    if (!usable()) return;
    present();
    panel.send("desktop-agent:shortcut");
  }

  function trayItems() {
    return desktopAgentTrayItems({
      shown: usable(),
      accelerator: hotkey.live(),
      live,
      onAsk: () => {
        if (!usable()) return;
        present();
        // During a run the tray's own Stop is the stop; Ask only shows the panel.
        if (!live) panel.send("desktop-agent:shortcut");
      },
      onStop: () => {
        if (live) panel.send("desktop-agent:tray-stop");
      },
    });
  }

  registerDesktopAgentIpc({
    ipcMain,
    assertLocalDashboard,
    inputWatch,
    log,
    agent: {
      getConfig,
      setConfig,
      micStatus: () => mic.status(),
      askMic: async (arrival) => {
        if (!(await readOffered())) return { granted: false, error: "unavailable" };
        return mic.ask(arrival);
      },
      reportState: ({ live: running }) => setLive(running === true),
      hidePanel: () => panel.hide(),
      claimMic: (sender) => mic.claim(sender),
      isPanelContents: (wc) => panel.isPanelContents(wc),
    },
  });

  return {
    refresh,
    trayItems,
    isPanelContents: (wc) => panel.isPanelContents(wc),
    /** Release the chord and close the panel; for the app's quit. */
    dispose() {
      disposed = true;
      offered = false;
      try {
        hotkey.dispose();
      } catch (err) {
        log(`desktop agent: hotkey release failed: ${err && err.message}`);
      }
      try {
        panel.dispose();
      } catch (err) {
        log(`desktop agent: panel close failed: ${err && err.message}`);
      }
    },
  };
}

module.exports = { init, ENABLED_KEY, HOTKEY_KEY };
