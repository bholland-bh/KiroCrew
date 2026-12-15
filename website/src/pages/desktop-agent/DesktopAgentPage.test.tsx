/**
 * The desktop agent panel (`/desktop-agent`): the send order, Stop while a run
 * is live, Escape and Command+D, what the app's shortcut means in each state,
 * and that the shortcut never asks macOS for the microphone.
 *
 * The dictation engine is a fake that keeps `recording` and its setup state in
 * React state, so a start or a stop re-renders the panel the way the real
 * engine does. With STT off it opens its setup state and records nothing, as
 * the real `startVoice` does.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, renderHook, screen, waitFor } from '@testing-library/react'

const fx = vi.hoisted(() => ({
  startVoice: vi.fn(),
  stopVoice: vi.fn(),
  disarmForSend: vi.fn(),
  host: null as null | { setInput: (v: string) => void; onAutoSubmit: () => void },
  speakText: vi.fn(),
  sendTurn: vi.fn(),
  sttReady: true,
  sttReason: 'disabled' as 'disabled' | 'unavailable',
  voiceError: null as string | null,
}))

vi.mock('../../chat-core/composer/useComposerVoice', async () => {
  const React = await import('react')
  return {
    useComposerVoice: (host: { setInput: (v: string) => void; onAutoSubmit: () => void }) => {
      const [recording, setRecording] = React.useState(false)
      const [setupOpen, setSetupOpen] = React.useState(false)
      fx.host = host
      const startVoice = React.useCallback(async () => {
        fx.startVoice()
        if (!fx.sttReady) { setSetupOpen(true); return }
        setRecording(true)
      }, [])
      const stopVoice = React.useCallback((intent?: string) => { fx.stopVoice(intent); setRecording(false) }, [])
      return {
        startVoice,
        stopVoice,
        disarmForSend: fx.disarmForSend,
        noteComposerValue: () => {},
        noteUserInput: () => {},
        voice: { recording, error: fx.voiceError },
        voiceOwned: true,
        sttReady: fx.sttReady,
        setup: { open: setupOpen, setOpen: setSetupOpen, reason: fx.sttReason },
      }
    },
  }
})
vi.mock('../../chat-core/transport/sendTurn', () => ({
  sendTurn: (...args: unknown[]) => fx.sendTurn(...args),
  holdForStop: () => new AbortController(),
  abortPendingSends: () => false,
  mintSendId: () => 'send-1',
}))
vi.mock('../../hooks/useOwnSlotChat', () => ({
  useOwnSlotChat: () => ({ showChat: true, failure: null, retry: () => {} }),
}))
vi.mock('../../components/chat-input/approval', () => ({
  useToolApproval: () => ({ pendingApproval: null, approvalNotice: null, approvalLabel: '', approvalSubmitting: false, handleApprovalAction: () => {} }),
}))
vi.mock('../../components/MarkdownRenderer', () => ({
  default: ({ content }: { content: string }) => <div>{content}</div>,
}))
vi.mock('../chat/speakReply', () => ({
  speakText: (...args: unknown[]) => fx.speakText(...args),
}))

import { api } from '../../api/client'
import type { DesktopAgentState } from '../../api/client/browserAndComputerUse'
import { renderWithProviders } from '../../test/helpers'
import { appendSlotMessage } from '../../store/chatSlice'
import { DESKTOP_AGENT_STATE_QUERY_KEY } from '../../api/desktopAgentStateQuery'
import { ESCAPE_PRIORITY, useEscapeLayer } from '../../hooks/useEscapeLayer'
import DesktopAgentPage from './DesktopAgentPage'
import { INPUT_MODE_STORAGE_KEY } from './useDesktopAgentPanel'

const state = (run: DesktopAgentState['run']['state'], extra: Partial<DesktopAgentState> = {}): DesktopAgentState => ({
  available: true,
  reason: '',
  screenshots: false,
  speak_replies: false,
  mode: 'background',
  slot: 'desktop-1',
  session_key: 'session-1',
  run: { state: run, reason: '', target_app: run === 'running' ? 'Calculator' : '' },
  ...extra,
})

type Bridge = {
  [K in keyof DesktopAgentAPI]: ReturnType<typeof vi.fn>
}

let bridge: Bridge
let shortcut: () => void = () => {}
let trayStop: () => void = () => {}
const calls: string[] = []

function installBridge(mic: DesktopAgentMicStatus = 'granted') {
  bridge = {
    getConfig: vi.fn(async () => ({ enabled: true, hotkey: 'Alt+Space', suggested: 'Alt+Space', offered: true })),
    setConfig: vi.fn(async () => ({ ok: true, error: '' })),
    onShortcut: vi.fn((cb: () => void) => { shortcut = cb; return () => {} }),
    reportState: vi.fn(),
    hidePanel: vi.fn(),
    getMicStatus: vi.fn(async () => mic),
    askMic: vi.fn(async () => ({ granted: true, error: '' })),
    onTrayStop: vi.fn((cb: () => void) => { trayStop = cb; return () => {} }),
    onStopOtherVoice: vi.fn(() => () => {}),
    claimMic: vi.fn(() => { calls.push('claimMic') }),
  }
  window.desktopAgentAPI = bridge as unknown as DesktopAgentAPI
}

function mount(initial: DesktopAgentState) {
  vi.spyOn(api, 'getDesktopAgentState').mockResolvedValue(initial)
  return renderWithProviders(<DesktopAgentPage />, { route: '/desktop-agent' })
}

const field = () => screen.getByTestId('desktop-agent-field') as HTMLInputElement
const type = (text: string) => fireEvent.change(field(), { target: { value: text } })
const enter = () => fireEvent.keyDown(field(), { key: 'Enter', code: 'Enter' })
const press = (init: KeyboardEventInit) => act(() => { document.body.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init })) })
const commandD = () => press({ key: 'd', code: 'KeyD', metaKey: true })

beforeEach(() => {
  calls.length = 0
  fx.sttReady = true
  fx.sttReason = 'disabled'
  fx.voiceError = null
  fx.startVoice.mockReset().mockImplementation(() => { calls.push('startVoice') })
  fx.stopVoice.mockReset()
  fx.disarmForSend.mockReset()
  fx.speakText.mockReset()
  fx.sendTurn.mockReset().mockImplementation(async () => { calls.push('sendTurn'); return { status: 'dispatched', body: {} } })
  vi.spyOn(api, 'summonDesktopAgent').mockImplementation(async () => { calls.push('summon'); return { front_app: null } })
  vi.spyOn(api, 'askDesktopAgent').mockImplementation(async () => { calls.push('ask'); return { ok: true, slot: 'desktop-1', session_key: 'session-1' } })
  vi.spyOn(api, 'stopDesktopAgent').mockImplementation(async () => { calls.push('stop'); return state('stopped') })
  vi.spyOn(api, 'pauseDesktopAgent').mockResolvedValue(state('paused'))
  vi.spyOn(api, 'resumeDesktopAgent').mockResolvedValue(state('running'))
  installBridge()
})

afterEach(() => {
  delete window.desktopAgentAPI
  localStorage.removeItem(INPUT_MODE_STORAGE_KEY)
  vi.restoreAllMocks()
})

describe('desktop agent panel: sending', () => {
  it('summons on the shortcut, then asks, then sends the text in the desktop chat', async () => {
    localStorage.setItem(INPUT_MODE_STORAGE_KEY, 'typing')
    mount(state('idle'))
    await waitFor(() => expect(bridge.onShortcut).toHaveBeenCalled())
    act(() => shortcut())
    await waitFor(() => expect(api.summonDesktopAgent).toHaveBeenCalledTimes(1))
    expect(document.activeElement).toBe(field())

    type('press 3 in Calculator')
    enter()
    await waitFor(() => expect(fx.sendTurn).toHaveBeenCalledTimes(1))
    expect(calls).toEqual(['summon', 'ask', 'sendTurn'])
    expect(api.askDesktopAgent).toHaveBeenCalledWith(false)
    expect(fx.sendTurn).toHaveBeenCalledWith(expect.objectContaining({ message: 'press 3 in Calculator', slot: 'desktop-1', meta: { sendId: 'send-1' } }))
    expect(fx.disarmForSend).toHaveBeenCalled()
    await waitFor(() => expect(field().value).toBe(''))
  })

  it('asks for a new chat after New', async () => {
    mount(state('idle'))
    fireEvent.click(await screen.findByTestId('desktop-agent-new'))
    type('open Notes')
    enter()
    await waitFor(() => expect(api.askDesktopAgent).toHaveBeenCalledWith(true))
  })

  it('shows a busy refusal and sends nothing', async () => {
    vi.spyOn(api, 'askDesktopAgent').mockResolvedValue({ ok: false, error: 'desktop_agent_busy' })
    mount(state('idle'))
    await screen.findByTestId('desktop-agent-new')
    type('again')
    enter()
    expect(await screen.findByText('Still working on the last request')).toBeInTheDocument()
    expect(fx.sendTurn).not.toHaveBeenCalled()
    expect(field().value).toBe('again')
  })

  it('hands the words back and clears the run when the chat refuses the send', async () => {
    fx.sendTurn.mockResolvedValue({ status: 'refused', body: {}, reason: 'Session is gone' })
    mount(state('idle'))
    await screen.findByTestId('desktop-agent-new')
    type('scroll down')
    enter()
    expect(await screen.findByText('Session is gone')).toBeInTheDocument()
    expect(api.stopDesktopAgent).toHaveBeenCalledTimes(1)
    expect(field().value).toBe('scroll down')
  })

  it('a Stop while ask is out sends nothing, keeps the words and stops the hold again', async () => {
    let answerAsk: (value: { ok: true; slot: string; session_key: string }) => void = () => {}
    vi.spyOn(api, 'askDesktopAgent').mockImplementation(() => new Promise(resolve => { calls.push('ask'); answerAsk = resolve }))
    localStorage.setItem(INPUT_MODE_STORAGE_KEY, 'typing')
    mount(state('idle'))
    await screen.findByTestId('desktop-agent-new')
    type('press 3 in Calculator')
    enter()
    await waitFor(() => expect(api.askDesktopAgent).toHaveBeenCalledTimes(1))
    // Stop is on screen while the send waits, and the shortcut means stop.
    expect(screen.getByTestId('desktop-agent-stop')).toBeInTheDocument()
    await act(async () => { shortcut() })
    expect(api.stopDesktopAgent).toHaveBeenCalledTimes(1)

    await act(async () => { answerAsk({ ok: true, slot: 'desktop-1', session_key: 'session-1' }) })
    await waitFor(() => expect(api.stopDesktopAgent).toHaveBeenCalledTimes(2))
    expect(fx.sendTurn).not.toHaveBeenCalled()
    expect(calls).toEqual(['ask', 'stop', 'stop'])
    await screen.findByTestId('desktop-agent-new')
    expect(field().value).toBe('press 3 in Calculator')
    expect(screen.getByTestId('desktop-agent-status')).toHaveTextContent('Stopped')
  })

  it('speaks the finished reply when Speak replies is on', async () => {
    const view = mount(state('idle', { speak_replies: true }))
    await screen.findByTestId('desktop-agent-new')
    type('what is 2+2')
    enter()
    await waitFor(() => expect(fx.sendTurn).toHaveBeenCalled())
    act(() => {
      view.store.dispatch(appendSlotMessage({ slot: 'desktop-1', message: { role: 'assistant', content: 'It is 4.', cls: 'msg msg-a' } }))
      view.queryClient.setQueryData(DESKTOP_AGENT_STATE_QUERY_KEY, { ...state('idle', { speak_replies: true }), run: { state: 'idle', reason: 'done', target_app: '' } })
    })
    await waitFor(() => expect(fx.speakText).toHaveBeenCalledWith(expect.any(Function), 'desktop-1', 'It is 4.'))
  })
})

describe('desktop agent panel: live run', () => {
  it('shows Stop and Pause while running, and Stop calls the route', async () => {
    mount(state('running'))
    await screen.findByTestId('desktop-agent-stop')
    expect(screen.queryByTestId('desktop-agent-new')).toBeNull()
    expect(screen.queryByTestId('desktop-agent-send')).toBeNull()
    expect(screen.getByTestId('desktop-agent-status')).toHaveTextContent('Working in Calculator')
    fireEvent.click(screen.getByTestId('desktop-agent-pause'))
    await waitFor(() => expect(api.pauseDesktopAgent).toHaveBeenCalledTimes(1))
    await screen.findByTestId('desktop-agent-resume')
    expect(screen.getByTestId('desktop-agent-stop')).toBeInTheDocument()
    fireEvent.click(screen.getByTestId('desktop-agent-stop'))
    await waitFor(() => expect(api.stopDesktopAgent).toHaveBeenCalledTimes(1))
    await screen.findByTestId('desktop-agent-new')
  })

  it('a takeover pause reads Paused, with Resume and Stop', async () => {
    mount(state('paused', { run: { state: 'paused', reason: 'takeover', target_app: 'Notes' } }))
    await screen.findByTestId('desktop-agent-resume')
    expect(screen.getByTestId('desktop-agent-status')).toHaveTextContent(/^Paused$/)
    expect(screen.getByTestId('desktop-agent-stop')).toBeInTheDocument()
    expect(screen.queryByTestId('desktop-agent-pause')).toBeNull()
  })

  it('marks the last step current while running, and no step while paused', async () => {
    const step = { role: 'tool', content: 'Tool: computer_click', cls: 'msg msg-t', meta: { tool_name: 'computer_click', tool_call_id: 'call-1', input: { app: 'Notes' }, status: 'completed' } }
    const view = mount(state('running'))
    await screen.findByTestId('desktop-agent-pause')
    act(() => { view.store.dispatch(appendSlotMessage({ slot: 'desktop-1', message: step })) })
    expect((await screen.findByTestId('desktop-agent-step')).dataset.current).toBe('true')
    fireEvent.click(screen.getByTestId('desktop-agent-pause'))
    await screen.findByTestId('desktop-agent-resume')
    expect(screen.getByTestId('desktop-agent-step').dataset.current).toBe('false')
  })

  it('reports live to the app, and the tray Stop stops the run', async () => {
    mount(state('running'))
    await waitFor(() => expect(bridge.reportState).toHaveBeenLastCalledWith({ live: true, listening: false }))
    await act(async () => { trayStop() })
    expect(api.stopDesktopAgent).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(bridge.reportState).toHaveBeenLastCalledWith({ live: false, listening: false }))
  })
})

describe('desktop agent panel: Escape and Command+D', () => {
  it('Escape hides the panel when nothing runs', async () => {
    mount(state('idle'))
    await screen.findByTestId('desktop-agent-new')
    press({ key: 'Escape', code: 'Escape' })
    expect(bridge.hidePanel).toHaveBeenCalledTimes(1)
  })

  it('an Escape a surface opened over the panel takes leaves the panel open', async () => {
    mount(state('idle'))
    await screen.findByTestId('desktop-agent-new')
    const menu = renderHook(() => useEscapeLayer(true, () => 'take', ESCAPE_PRIORITY.menu))
    press({ key: 'Escape', code: 'Escape' })
    expect(bridge.hidePanel).not.toHaveBeenCalled()
    menu.unmount()
    press({ key: 'Escape', code: 'Escape' })
    expect(bridge.hidePanel).toHaveBeenCalledTimes(1)
  })

  it('an Escape that ends an IME composition does not hide the panel', async () => {
    mount(state('idle'))
    await screen.findByTestId('desktop-agent-new')
    press({ key: 'Escape', code: 'Escape', isComposing: true })
    expect(bridge.hidePanel).not.toHaveBeenCalled()
  })

  it('a bare Escape neither hides nor stops a live run', async () => {
    mount(state('running'))
    await screen.findByTestId('desktop-agent-stop')
    press({ key: 'Escape', code: 'Escape' })
    expect(bridge.hidePanel).not.toHaveBeenCalled()
    expect(api.stopDesktopAgent).not.toHaveBeenCalled()
  })

  it('Command+D switches between voice and typing and keeps the choice', async () => {
    mount(state('idle'))
    const mode = await screen.findByTestId('desktop-agent-mode')
    expect(mode).toHaveAttribute('data-mode', 'voice')
    commandD()
    expect(screen.getByTestId('desktop-agent-mode')).toHaveAttribute('data-mode', 'typing')
    expect(localStorage.getItem(INPUT_MODE_STORAGE_KEY)).toBe('typing')
    expect(document.activeElement).toBe(field())
    commandD()
    expect(screen.getByTestId('desktop-agent-mode')).toHaveAttribute('data-mode', 'voice')
    await waitFor(() => expect(fx.startVoice).toHaveBeenCalledTimes(1))
  })

  it('Command+Shift+D does not switch', async () => {
    mount(state('idle'))
    await screen.findByTestId('desktop-agent-mode')
    press({ key: 'D', code: 'KeyD', metaKey: true, shiftKey: true })
    expect(screen.getByTestId('desktop-agent-mode')).toHaveAttribute('data-mode', 'voice')
  })
})

describe('desktop agent panel: the shortcut', () => {
  it('idle in voice mode: listens, and claims the microphone once the capture runs', async () => {
    mount(state('idle'))
    await waitFor(() => expect(bridge.onShortcut).toHaveBeenCalled())
    act(() => shortcut())
    await waitFor(() => expect(bridge.claimMic).toHaveBeenCalledTimes(1))
    expect(calls).toEqual(['summon', 'startVoice', 'claimMic'])
    await waitFor(() => expect(bridge.reportState).toHaveBeenLastCalledWith({ live: false, listening: true }))
    expect(screen.getByTestId('desktop-agent-status')).toHaveTextContent('Listening')
  })

  it('voice off: says so, focuses the field and leaves the microphone to the dashboard', async () => {
    fx.sttReady = false
    mount(state('idle'))
    await waitFor(() => expect(bridge.onShortcut).toHaveBeenCalled())
    act(() => shortcut())
    expect(await screen.findByTestId('desktop-agent-voice-off')).toHaveTextContent('Turn on voice input in Settings')
    expect(document.activeElement).toBe(field())
    expect(bridge.claimMic).not.toHaveBeenCalled()
    expect(bridge.reportState).not.toHaveBeenCalledWith({ live: false, listening: true })
  })

  it('voice unable to run: points at its setup', async () => {
    fx.sttReady = false
    fx.sttReason = 'unavailable'
    mount(state('idle'))
    await waitFor(() => expect(bridge.onShortcut).toHaveBeenCalled())
    act(() => shortcut())
    expect(await screen.findByTestId('desktop-agent-voice-off')).toHaveTextContent('Set up voice input in Settings')
    expect(bridge.claimMic).not.toHaveBeenCalled()
  })

  it('shows the dictation engine\'s error', async () => {
    fx.voiceError = 'Microphone not found'
    mount(state('idle'))
    expect(await screen.findByText('Microphone not found')).toBeInTheDocument()
  })

  it('idle in typing mode: focuses the field and does not listen', async () => {
    localStorage.setItem(INPUT_MODE_STORAGE_KEY, 'typing')
    mount(state('idle'))
    await waitFor(() => expect(bridge.onShortcut).toHaveBeenCalled())
    act(() => shortcut())
    await waitFor(() => expect(document.activeElement).toBe(field()))
    expect(fx.startVoice).not.toHaveBeenCalled()
    expect(bridge.getMicStatus).not.toHaveBeenCalled()
  })

  it('listening: sends what was heard', async () => {
    mount(state('idle'))
    await waitFor(() => expect(bridge.onShortcut).toHaveBeenCalled())
    act(() => shortcut())
    await waitFor(() => expect(bridge.reportState).toHaveBeenLastCalledWith({ live: false, listening: true }))
    act(() => shortcut())
    expect(fx.stopVoice).toHaveBeenLastCalledWith('send')
    expect(api.summonDesktopAgent).toHaveBeenCalledTimes(1)

    // The engine hands over the transcript, then fires its release submit.
    act(() => fx.host?.setInput('open Safari'))
    act(() => fx.host?.onAutoSubmit())
    await waitFor(() => expect(fx.sendTurn).toHaveBeenCalledWith(expect.objectContaining({ message: 'open Safari' })))
  })

  it('live: stops the run', async () => {
    mount(state('running'))
    await screen.findByTestId('desktop-agent-stop')
    await act(async () => { shortcut() })
    expect(api.stopDesktopAgent).toHaveBeenCalledTimes(1)
    expect(api.summonDesktopAgent).not.toHaveBeenCalled()
    expect(fx.startVoice).not.toHaveBeenCalled()
  })

  it('never asks macOS for the microphone: shows Allow microphone instead', async () => {
    installBridge('not-determined')
    mount(state('idle'))
    await waitFor(() => expect(bridge.onShortcut).toHaveBeenCalled())
    act(() => shortcut())
    expect(await screen.findByTestId('desktop-agent-allow-mic')).toHaveTextContent('Allow microphone in Settings')
    expect(bridge.askMic).not.toHaveBeenCalled()
    expect(bridge.claimMic).not.toHaveBeenCalled()
    expect(fx.startVoice).not.toHaveBeenCalled()
  })
})
