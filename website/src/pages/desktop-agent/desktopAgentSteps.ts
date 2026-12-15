/**
 * The desktop agent panel's feed, read from the desktop chat's own rows: one
 * step per Computer Use tool call of the current request, and the reply text.
 * The current request is everything after the last row the person sent.
 *
 * A step names the verb, the app and, for a key press, the key. It never shows
 * the text a step types or sets: that stays in the chat's History.
 */
import type { ChatMessage } from '../../types'
import { isToolCallRow, stripToolCallLead } from '../../lib/toolRowContract'
import { parseToolArgs } from '../../utils/toolCallTitle'
import { extractInlineThinking } from '../../app-sdk/protocol/inlineThinking'
import { i18nT } from '../../i18n/t'

/** The Computer Use tools a step can name (`computer_use/types_tools.py`).
 *  `computer_end_turn` is the control plane and never shows. */
export const COMPUTER_TOOLS = [
  'computer_list_apps',
  'computer_launch_app',
  'computer_get_state',
  'computer_click',
  'computer_drag',
  'computer_type_text',
  'computer_press_key',
  'computer_set_value',
  'computer_scroll',
  'computer_perform_action',
  'computer_end_turn',
] as const

export type ComputerTool = (typeof COMPUTER_TOOLS)[number]

const TOOL_SET: ReadonlySet<string> = new Set(COMPUTER_TOOLS)
const PREFIX = 'computer_'
/** Characters a tool name is spelled with. */
const NAME_CHARS = 'abcdefghijklmnopqrstuvwxyz_'
/** What may stand before the name in a title or a qualified name
 *  (`@server/computer_click`, `mcp__server__computer_click`, `server.computer_click`). */
const NAME_BOUNDARY = ' /._:@'
/** Longest app or key text a step shows. */
const MAX_FIELD = 40

export interface DesktopAgentStep {
  /** Stable for the row it came from. */
  id: string
  tool: ComputerTool
  app: string
  key: string
}

export interface DesktopAgentFeed {
  steps: DesktopAgentStep[]
  /** The reply text so far, '' before it starts. */
  reply: string
  /** The reply is still streaming. */
  streaming: boolean
}

/** The Computer Use tool *text* names, or null. Plain string reads: the name is
 *  the last `computer_` word, standing alone or after a separator, and must be a
 *  tool the gateway ships. */
export function computerToolIn(text: string): ComputerTool | null {
  let at = text.lastIndexOf(PREFIX)
  while (at >= 0) {
    const before = at === 0 ? '' : text.charAt(at - 1)
    if (at === 0 || NAME_BOUNDARY.includes(before)) {
      let end = at + PREFIX.length
      while (end < text.length && NAME_CHARS.includes(text.charAt(end))) end += 1
      const name = text.slice(at, end)
      if (TOOL_SET.has(name)) return name as ComputerTool
    }
    at = at === 0 ? -1 : text.lastIndexOf(PREFIX, at - 1)
  }
  return null
}

function shortField(value: unknown): string {
  if (typeof value !== 'string') return ''
  const text = value.trim()
  return text.length > MAX_FIELD ? text.slice(0, MAX_FIELD - 1) + '…' : text
}

/** The step one tool row is, or null for any other row. A row that names its
 *  tool (`meta.tool_name`) is that tool only, so a shell call whose title
 *  mentions `computer_click` is no step; a row without the name is read from
 *  its title. */
export function stepFromRow(row: ChatMessage, index: number): DesktopAgentStep | null {
  if (row.role !== 'tool' || !isToolCallRow(row.content)) return null
  const meta = row.meta ?? {}
  const named = typeof meta.tool_name === 'string' && meta.tool_name !== ''
  const tool = computerToolIn(named ? meta.tool_name as string : stripToolCallLead(row.content))
  if (!tool || tool === 'computer_end_turn') return null
  const args = parseToolArgs(meta.input) ?? {}
  const callId = typeof meta.tool_call_id === 'string' && meta.tool_call_id ? meta.tool_call_id : ''
  return {
    id: callId || String(index),
    tool,
    app: shortField(args.app),
    key: tool === 'computer_press_key' ? shortField(args.key) : '',
  }
}

/** The feed of the request the person sent last. */
export function desktopAgentFeed(messages: readonly ChatMessage[]): DesktopAgentFeed {
  let start = 0
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    if (messages[i].role === 'user') { start = i + 1; break }
  }
  const steps: DesktopAgentStep[] = []
  let reply = ''
  let streaming = false
  for (let i = start; i < messages.length; i += 1) {
    const row = messages[i]
    const step = stepFromRow(row, i)
    if (step) { steps.push(step); continue }
    if (row.role === 'assistant' || row.role === 'streaming') {
      const text = extractInlineThinking(row.content ?? '', { hidePartial: true }).cleaned.trim()
      if (text) { reply = text; streaming = row.role === 'streaming' }
    }
  }
  return { steps, reply, streaming }
}

/** The words a step shows, in the reader's language. */
export function stepLabel(step: DesktopAgentStep): string {
  const app = step.app || i18nT('desktopAgent.step.an_app')
  switch (step.tool) {
    case 'computer_list_apps': return i18nT('desktopAgent.step.list_apps')
    case 'computer_launch_app': return i18nT('desktopAgent.step.launch_app', { app })
    case 'computer_get_state': return i18nT('desktopAgent.step.get_state', { app })
    case 'computer_click': return i18nT('desktopAgent.step.click', { app })
    case 'computer_drag': return i18nT('desktopAgent.step.drag', { app })
    case 'computer_type_text': return i18nT('desktopAgent.step.type_text', { app })
    case 'computer_press_key': return step.key
      ? i18nT('desktopAgent.step.press_key', { key: step.key, app })
      : i18nT('desktopAgent.step.press_a_key', { app })
    case 'computer_set_value': return i18nT('desktopAgent.step.set_value', { app })
    case 'computer_scroll': return i18nT('desktopAgent.step.scroll', { app })
    case 'computer_perform_action': return i18nT('desktopAgent.step.perform_action', { app })
    case 'computer_end_turn': return ''
  }
}
