"use strict";

// The desktop agent's items in the tray menu (close-hide-notice.js places
// them). Main-process text is English-only, like the rest of the tray.

/**
 * @param {object} o
 * @param {boolean} o.shown whether the agent is on and this app runs its gateway
 * @param {string} o.accelerator the chord registered now, "" when none is
 * @param {boolean} o.live whether the panel reports a run or a turn in progress
 * @param {() => void} o.onAsk
 * @param {() => void} o.onStop
 * @returns {object[]} no items when the agent is not shown
 */
function desktopAgentTrayItems({ shown, accelerator, live, onAsk, onStop }) {
  if (shown !== true) return [];
  const ask = { label: "Ask Kiro Crew", click: () => onAsk() };
  // Shown beside the item only: the global shortcut already holds the chord.
  if (accelerator) Object.assign(ask, { accelerator, registerAccelerator: false });
  return live === true ? [ask, { label: "Stop", click: () => onStop() }] : [ask];
}

module.exports = { desktopAgentTrayItems };
