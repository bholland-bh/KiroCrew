"use strict";

// The desktop agent's IPC channels (preload.js `desktopAgentAPI`).
//
// Every channel is behind the registrar's local-dashboard gate and answers only
// the top document of the window it came from: a frame inside the window shares
// the dashboard's origin. A refused or malformed call changes nothing. An invoke
// never rejects: a refusal resolves the channel's own "no" value, so a page
// never meets an unhandled rejection. The panel's own sends (its state, its
// hide, its mic claim) are honored only from the panel, and in the order they
// arrived.
//
// Main to renderer, no payload: `desktop-agent:shortcut` and
// `desktop-agent:tray-stop` to the panel, `desktop-agent:stop-other-voice` to
// every other dashboard document.

const { SUGGESTED_HOTKEY } = require("./hotkey");

/** What `get-config` answers a sender it refuses, or when the read fails. */
function refusedConfig() {
  return { enabled: false, hotkey: "", suggested: SUGGESTED_HOTKEY, offered: false };
}

/**
 * @param {object} deps
 * @param {{ handle: Function, on: Function }} deps.ipcMain
 * @param {(event: object, channel: string) => Promise<void>} deps.assertLocalDashboard
 * @param {{ arrival: (webContents: object) => object }} deps.inputWatch the shared
 *   real-input watch (computer-use-grant.js `watchRealInput`)
 * @param {object} deps.agent what each channel does once admitted:
 *   `getConfig()`, `setConfig(cfg)`, `micStatus()`, `askMic(arrival)`,
 *   `reportState(state)`, `hidePanel()`, `claimMic(sender)` and
 *   `isPanelContents(webContents)`
 * @param {(line: string) => void} [deps.log]
 */
function registerDesktopAgentIpc({ ipcMain, assertLocalDashboard, inputWatch, agent, log = () => {} }) {
  async function admitted(event, channel) {
    try {
      await assertLocalDashboard(event, channel);
    } catch {
      return false;
    }
    return Boolean(
      event && event.sender && event.senderFrame && event.senderFrame === event.sender.mainFrame,
    );
  }

  /** An invoke's answer: `run` once admitted, `refusal` otherwise or on any fault. */
  async function answer(event, channel, refusal, run) {
    try {
      if (!(await admitted(event, channel))) return refusal();
      return await run();
    } catch (err) {
      log(`${channel}: failed: ${err && err.message}`);
      return refusal();
    }
  }

  // The panel's sends apply one at a time, in arrival order: the gate awaits a
  // port probe, and a later state must never land before an earlier one. Each
  // answers the promise of its own turn, which never rejects (Electron ignores
  // it; a test awaits it).
  let panelQueue = Promise.resolve();
  function fromPanel(event, channel, run) {
    panelQueue = panelQueue.then(async () => {
      try {
        if (!(await admitted(event, channel))) return;
        if (agent.isPanelContents(event.sender) !== true) return;
        await run();
      } catch (err) {
        log(`${channel}: failed: ${err && err.message}`);
      }
    });
    return panelQueue;
  }

  ipcMain.handle("desktop-agent:get-config", async (event) => answer(
    event, "desktop-agent:get-config", refusedConfig, () => agent.getConfig(),
  ));

  ipcMain.handle("desktop-agent:set-config", async (event, cfg) => answer(
    event, "desktop-agent:set-config", () => ({ ok: false, error: "unavailable" }), () => agent.setConfig(cfg),
  ));

  ipcMain.handle("desktop-agent:mic-status", async (event) => answer(
    event, "desktop-agent:mic-status", () => "unknown", () => agent.micStatus(),
  ));

  ipcMain.handle("desktop-agent:ask-mic", async (event) => {
    // Read on arrival: an input during the gate's awaits says nothing about
    // what made this call.
    let arrival = { arrived: 0, input: undefined };
    try {
      arrival = inputWatch.arrival(event && event.sender);
    } catch {
      /* no reading: the ask below refuses without one */
    }
    return answer(
      event, "desktop-agent:ask-mic", () => ({ granted: false, error: "unavailable" }), () => agent.askMic(arrival),
    );
  });

  ipcMain.on("desktop-agent:state", (event, state) => {
    if (!state || typeof state !== "object") return panelQueue;
    const live = state.live === true;
    const listening = state.listening === true;
    return fromPanel(event, "desktop-agent:state", () => agent.reportState({ live, listening }));
  });

  ipcMain.on("desktop-agent:hide", (event) => fromPanel(event, "desktop-agent:hide", () => agent.hidePanel()));

  ipcMain.on("desktop-agent:claim-mic", (event) => fromPanel(
    event, "desktop-agent:claim-mic", () => agent.claimMic(event.sender),
  ));
}

module.exports = { registerDesktopAgentIpc, refusedConfig };
