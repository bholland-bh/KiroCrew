/**
 * The desktop agent panel's feed: which rows are steps, what each step says,
 * and where the current request starts.
 */
import { describe, expect, it } from 'vitest'
import type { ChatMessage } from '../../types'
import { computerToolIn, desktopAgentFeed, stepFromRow, stepLabel } from './desktopAgentSteps'

const tool = (title: string, meta: Record<string, unknown> = {}): ChatMessage =>
  ({ role: 'tool', content: `Tool: ${title}`, cls: 'msg msg-t', meta })
const user = (content: string): ChatMessage => ({ role: 'user', content, cls: 'msg msg-u' })
const assistant = (content: string, role = 'assistant'): ChatMessage => ({ role, content, cls: 'msg msg-a' })

describe('computerToolIn', () => {
  it('reads a bare or a qualified tool name', () => {
    expect(computerToolIn('computer_click')).toBe('computer_click')
    expect(computerToolIn('mcp__kirocrew__computer_press_key')).toBe('computer_press_key')
    expect(computerToolIn('@kirocrew/computer_get_state')).toBe('computer_get_state')
    expect(computerToolIn('server.computer_scroll')).toBe('computer_scroll')
    expect(computerToolIn('Running computer_type_text')).toBe('computer_type_text')
  })

  it('refuses a name glued to another word, or one the gateway does not ship', () => {
    expect(computerToolIn('mycomputer_click')).toBeNull()
    expect(computerToolIn('computer_clicks')).toBeNull()
    expect(computerToolIn('computer_')).toBeNull()
    expect(computerToolIn('shell')).toBeNull()
    expect(computerToolIn('')).toBeNull()
  })

  it('takes the last tool name when a title holds two', () => {
    expect(computerToolIn('computer_click then computer_scroll')).toBe('computer_scroll')
    expect(computerToolIn('computer_click then xcomputer_scroll')).toBe('computer_click')
  })
})

describe('stepFromRow', () => {
  it('names the tool, the app and, for a key press, the key', () => {
    const row = tool('computer_press_key', { tool_name: 'computer_press_key', tool_call_id: 'c1', input: { app: 'Calculator', key: '3' } })
    expect(stepFromRow(row, 4)).toEqual({ id: 'c1', tool: 'computer_press_key', app: 'Calculator', key: '3' })
  })

  it('trusts meta.tool_name over the title', () => {
    const row = tool('computer_click', { tool_name: 'computer_scroll', input: '{"app":"Notes"}' })
    expect(stepFromRow(row, 2)).toEqual({ id: '2', tool: 'computer_scroll', app: 'Notes', key: '' })
  })

  it('is no step when the row names another tool, whatever its title says', () => {
    expect(stepFromRow(tool('Running: grep computer_click src', { tool_name: 'shell' }), 0)).toBeNull()
    expect(stepFromRow(tool('Spawn: then computer_click in Notes', { tool_name: 'spawn_run' }), 0)).toBeNull()
  })

  it('reads the title when the row names no tool', () => {
    expect(stepFromRow(tool('computer_click', { tool_name: '' }), 1)?.tool).toBe('computer_click')
    expect(stepFromRow(tool('computer_click', { tool_name: 42 }), 1)?.tool).toBe('computer_click')
  })

  it('never carries typed text, and keeps a key only on a key press', () => {
    const row = tool('computer_type_text', { input: { app: 'Notes', text: 'a secret', key: 'x' } })
    expect(stepFromRow(row, 0)).toEqual({ id: '0', tool: 'computer_type_text', app: 'Notes', key: '' })
  })

  it('cuts a long app name', () => {
    const step = stepFromRow(tool('computer_click', { input: { app: 'A'.repeat(80) } }), 0)
    expect(step?.app).toHaveLength(40)
    expect(step?.app.endsWith('…')).toBe(true)
  })

  it('skips the end-turn call, other tools and rows that are not calls', () => {
    expect(stepFromRow(tool('computer_end_turn'), 0)).toBeNull()
    expect(stepFromRow(tool('shell'), 0)).toBeNull()
    expect(stepFromRow({ role: 'tool', content: 'Approved: computer_click', cls: '' }, 0)).toBeNull()
    expect(stepFromRow(assistant('computer_click'), 0)).toBeNull()
  })
})

describe('desktopAgentFeed', () => {
  it('reads only the request sent last, and its reply', () => {
    const feed = desktopAgentFeed([
      user('first'),
      tool('computer_click', { tool_call_id: 'old', input: { app: 'Mail' } }),
      assistant('old reply'),
      user('press 3'),
      tool('computer_launch_app', { tool_call_id: 'a', input: { app: 'Calculator' } }),
      tool('computer_press_key', { tool_call_id: 'b', input: { app: 'Calculator', key: '3' } }),
      tool('computer_end_turn', { tool_call_id: 'c' }),
      assistant('Pressed 3.'),
    ])
    expect(feed.steps.map(s => s.id)).toEqual(['a', 'b'])
    expect(feed.reply).toBe('Pressed 3.')
    expect(feed.streaming).toBe(false)
  })

  it('marks a reply that is still streaming', () => {
    const feed = desktopAgentFeed([user('hi'), assistant('Work', 'streaming')])
    expect(feed).toEqual({ steps: [], reply: 'Work', streaming: true })
  })

  it('is empty before anything was asked', () => {
    expect(desktopAgentFeed([])).toEqual({ steps: [], reply: '', streaming: false })
  })
})

describe('stepLabel', () => {
  it('says the verb, the app and the key', () => {
    expect(stepLabel({ id: '1', tool: 'computer_press_key', app: 'Calculator', key: '3' })).toBe('Press 3 in Calculator')
    expect(stepLabel({ id: '1', tool: 'computer_launch_app', app: 'Notes', key: '' })).toBe('Open Notes')
    expect(stepLabel({ id: '1', tool: 'computer_list_apps', app: '', key: '' })).toBe('Look at open apps')
  })

  it('falls back when the step named no app or key', () => {
    expect(stepLabel({ id: '1', tool: 'computer_click', app: '', key: '' })).toBe('Click in an app')
    expect(stepLabel({ id: '1', tool: 'computer_press_key', app: 'Notes', key: '' })).toBe('Press a key in Notes')
  })
})
