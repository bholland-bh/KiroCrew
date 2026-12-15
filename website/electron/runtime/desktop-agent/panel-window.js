"use strict";

// The desktop agent's panel: a small window at the top center of the display
// under the pointer, shown without activating Kiro Crew, so the app the person
// was using stays in front and stays the agent's target.
//
// - `type: "panel"` on macOS makes it a non-activating panel; it is shown with
//   `showInactive()` and is on every Space, above ordinary windows. A shortcut
//   press or the tray's Ask also makes it the key window, so typing reaches it
//   while the app in front stays in front.
// - It is content-protected, so it never shows in a screenshot, a recording or
//   a screen share, as the desktop window host's windows are.
// - Its title stays "Kiro Crew" whatever the page sets, which the Computer Use
//   self denylist matches, so the panel is never a target.
// - It loads the dashboard's `/desktop-agent` route on the dashboard's own
//   origin, signed in the way the dashboard window is (the token exchange in
//   token-retry.js, on the default session every dashboard window shares).
// - It is created on first use and reused; a renderer that dies is replaced on
//   the next show.
//
// Electron, the preload path and the token mint are injected, so this file
// loads in plain Node.

const { createTokenRetryHandler, dashboardUrlFor, loadDashboardWithToken } = require("../../token-retry");

const PANEL_WIDTH = 560;
const PANEL_HEIGHT = 420;
/** The gap between the top of the display's work area and the panel. */
const PANEL_TOP_MARGIN = 48;
const PANEL_TITLE = "Kiro Crew";
const PANEL_PATH = "/desktop-agent";

/**
 * Where the panel goes: centered horizontally on the display under the
 * pointer, near the top of its work area, never wider than it. Pure.
 *
 * @param {{x: number, y: number, width: number, height: number}} workArea
 * @returns {{x: number, y: number, width: number, height: number}}
 */
function panelBounds(workArea) {
  const width = Math.min(PANEL_WIDTH, Math.max(1, Math.floor(workArea.width)));
  const height = Math.min(PANEL_HEIGHT, Math.max(1, Math.floor(workArea.height)));
  const x = Math.round(workArea.x + (workArea.width - width) / 2);
  const margin = Math.min(PANEL_TOP_MARGIN, Math.max(0, Math.floor(workArea.height - height)));
  return { x, y: Math.round(workArea.y + margin), width, height };
}

/** The scheme and host of `url`, or "" when it has none. */
function originOf(url) {
  try {
    return new URL(String(url)).origin;
  } catch {
    return "";
  }
}

/**
 * @param {object} deps
 * @param {Function} deps.BrowserWindow Electron's class
 * @param {{ getCursorScreenPoint: Function, getDisplayNearestPoint: Function }} deps.screen
 * @param {string} deps.platform `process.platform`
 * @param {string} deps.backendUrl the dashboard this app runs
 * @param {string} deps.preloadPath the dashboard preload, resolved by main.js
 * @param {(url: string) => Promise<string>} deps.mintLocalToken
 * @param {(win: object) => boolean} deps.isLocalSurface whether the window's
 *   gateway is this machine's (the window facade's check)
 * @param {(webContents: object, win: object) => () => void} deps.admitLocalSurface
 *   lets the local-dashboard gate resolve the panel's sender to the panel
 * @param {(url: string) => void} [deps.openExternal] for a link the page opens
 * @param {() => void} [deps.onGone] the panel's document went away (closed,
 *   reloading, its renderer died)
 * @param {(line: string) => void} [deps.log]
 */
function createPanelWindow({
  BrowserWindow,
  screen,
  platform,
  backendUrl,
  preloadPath,
  mintLocalToken,
  isLocalSurface,
  admitLocalSurface,
  openExternal = () => {},
  onGone = () => {},
  log = () => {},
}) {
  const dashboardOrigin = originOf(backendUrl);
  let win = null;
  let loaded = false;
  /** Channels a send asked for before the document could hear them. */
  const pending = new Set();
  let unadmit = () => {};

  const alive = () => Boolean(win) && !win.isDestroyed();

  function flush() {
    if (!alive() || !loaded) return;
    for (const channel of [...pending]) {
      pending.delete(channel);
      try {
        win.webContents.send(channel);
      } catch (err) {
        log(`desktop agent panel: send ${channel} failed: ${err && err.message}`);
      }
    }
  }

  async function load() {
    if (!alive()) return;
    const wc = win.webContents;
    let token = "";
    try {
      token = (await mintLocalToken(backendUrl)) || "";
    } catch (err) {
      log(`desktop agent panel: sign-in token failed: ${err && err.message}`);
    }
    if (!alive() || wc !== win.webContents) return;
    await loadDashboardWithToken(wc, dashboardUrlFor(backendUrl, PANEL_PATH), token);
  }

  function create() {
    const bounds = boundsUnderPointer();
    const panel = new BrowserWindow({
      ...bounds,
      // "panel" is a macOS window type only; other platforms have no such value.
      ...(platform === "darwin" ? { type: "panel" } : {}),
      title: PANEL_TITLE,
      show: false,
      frame: false,
      alwaysOnTop: true,
      resizable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      hasShadow: true,
      backgroundColor: "#0f1117",
      webPreferences: {
        preload: preloadPath,
        contextIsolation: true,
        nodeIntegration: false,
        backgroundThrottling: false,
      },
    });
    win = panel;
    loaded = false;
    // The window facade's locality check reads the backend a window shows.
    panel._mcBackendUrl = backendUrl;
    panel.setAlwaysOnTop(true, "floating");
    panel.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
    // Never in the person's screenshots, recordings or screen shares.
    panel.setContentProtection(true);

    const wc = panel.webContents;
    unadmit = admitLocalSurface(wc, panel);
    // The dashboard preload asks this on every load; only an explicit false
    // exposes its local-only bridges, as for a dashboard window.
    wc.ipc.on("dashboard:is-remote-gateway", (event) => {
      let remote = true;
      try {
        remote = !(alive() && panel === win && isLocalSurface(panel) === true);
      } catch (err) {
        log(`desktop agent panel: locality check failed: ${err && err.message}`);
      }
      event.returnValue = remote;
    });
    panel.on("page-title-updated", (event) => event.preventDefault());
    wc.setWindowOpenHandler(({ url }) => {
      const target = String(url || "");
      if (target.startsWith("https://") || target.startsWith("http://")) {
        try {
          openExternal(target);
        } catch {
          /* a link that cannot open is not the panel's failure */
        }
      }
      return { action: "deny" };
    });
    const holdOrigin = (event, url) => {
      if (originOf(url) !== dashboardOrigin) event.preventDefault();
    };
    wc.on("will-navigate", holdOrigin);
    wc.on("will-redirect", holdOrigin);
    wc.on("will-attach-webview", (event) => event.preventDefault());
    wc.on("did-start-navigation", (_event, _url, isInPlace, isMainFrame) => {
      if (isMainFrame !== true || isInPlace) return;
      loaded = false;
      onGone();
    });
    wc.on("did-finish-load", () => {
      loaded = true;
      flush();
    });
    // A gateway that rotated its secret answers 403: sign in again, as the
    // dashboard window does.
    const retry = createTokenRetryHandler(() => load());
    wc.on("did-navigate", (_event, _url, httpCode) => {
      retry(httpCode).catch((err) => log(`desktop agent panel: sign-in retry failed: ${err && err.message}`));
    });
    wc.on("render-process-gone", (_event, details) => {
      log(`desktop agent panel: renderer gone (${details && details.reason})`);
      if (panel === win) win = null;
      loaded = false;
      onGone();
      try {
        panel.destroy();
      } catch {
        /* already torn down */
      }
    });
    panel.on("closed", () => {
      unadmit();
      if (panel === win) win = null;
      loaded = false;
      pending.clear();
      onGone();
    });
    load().catch((err) => log(`desktop agent panel: load failed: ${err && err.message}`));
    return panel;
  }

  function boundsUnderPointer() {
    const display = screen.getDisplayNearestPoint(screen.getCursorScreenPoint());
    return panelBounds(display.workArea);
  }

  function ensure() {
    return alive() ? win : create();
  }

  return {
    /**
     * Show the panel at the top center of the display under the pointer,
     * without activating the app. With `focus` it also becomes the key window,
     * so the person's typing reaches it: a "panel" window takes key without
     * activating the app (Electron skips the activation for this type), so the
     * app in front stays in front.
     */
    show({ focus = false } = {}) {
      const panel = ensure();
      if (!panel.isVisible()) {
        panel.setBounds(boundsUnderPointer());
        panel.showInactive();
      }
      if (focus === true) panel.focus();
      return panel;
    },
    hide() {
      if (alive() && win.isVisible()) win.hide();
    },
    isVisible: () => alive() && win.isVisible(),
    /** Deliver `channel` (no payload) to the panel's document, once it has loaded. */
    send(channel) {
      if (!alive()) return false;
      pending.add(channel);
      flush();
      return true;
    },
    /** Whether `webContents` is the panel's own document. */
    isPanelContents(webContents) {
      return alive() && Boolean(webContents) && webContents === win.webContents;
    },
    webContents: () => (alive() ? win.webContents : null),
    dispose() {
      pending.clear();
      if (alive()) {
        try {
          win.destroy();
        } catch {
          /* already torn down */
        }
      }
      win = null;
    },
  };
}

module.exports = {
  createPanelWindow,
  panelBounds,
  PANEL_WIDTH,
  PANEL_HEIGHT,
  PANEL_TITLE,
  PANEL_PATH,
};
