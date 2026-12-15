/**
 * The desktop agent panel's behaviour, apart from how it looks.
 *
 * - The State comes from `GET /api/computer-use/desktop-agent` and every
 *   `desktop_agent_state` frame; the panel window makes the desktop chat its
 *   active chat (`useOwnSlotChat`), so its rows stream into this window.
 * - A send asks the gateway to ready the desktop chat (`ask`), then sends the
 *   words with the same `sendTurn` every composer uses. A Stop pressed while
 *   `ask` is out wins: nothing is sent and the words stay in the field.
 * - The shortcut: a live run stops, listening sends what was heard, anything
 *   else starts input (listening in voice mode, the field in typing mode). A
 *   shortcut press never asks macOS for the microphone: without the grant the
 *   panel shows the Allow microphone step.
 * - Command+D switches voice and typing. Escape hides the panel while nothing
 *   runs; it never stops a run.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client'
import type { DesktopAgentState } from '../../api/client/browserAndComputerUse'
import { useAppDispatch, useAppSelector } from '../../store'
import { appendSlotMessage, confirmOptimisticSend, resolveOptimisticSteer, selectSlotMessages, selectSlotTurnRunning } from '../../store/chatSlice'
import { abortPendingSends, holdForStop, mintSendId, sendTurn } from '../../chat-core/transport/sendTurn'
import { useComposerVoice } from '../../chat-core/composer/useComposerVoice'
import { ESCAPE_PRIORITY, useEscapeLayer } from '../../hooks/useEscapeLayer'
import { useOwnSlotChat } from '../../hooks/useOwnSlotChat'
import { desktopAgentBridge, useDesktopAgentState } from '../../hooks/useDesktopAgent'
import { DESKTOP_AGENT_STATE_QUERY_KEY, readDesktopAgentState } from '../../api/desktopAgentStateQuery'
import { chordLetter } from '../../lib/shortcutRegistry'
import { safeGetItem, safeSetItem } from '../../utils/safeStorage'
import { speakText } from '../chat/speakReply'
import { desktopAgentFeed, type DesktopAgentFeed } from './desktopAgentSteps'
import { i18nT } from '../../i18n/t'

export type DesktopAgentInputMode = 'voice' | 'typing'

export const INPUT_MODE_STORAGE_KEY = 'mc-desktop-agent-input'

/** The panel's mode toggle, matched on the letter the layout types. */
export const MODE_TOGGLE_LETTER = 'd'

const EMPTY_FEED: DesktopAgentFeed = { steps: [], reply: '', streaming: false }

/** The catalog key for an `ask` refusal. */
export function askErrorKey(code: string): string {
  if (code === 'desktop_agent_busy') return 'desktopAgent.panel.busy'
  if (code === 'computer_use_off') return 'desktopAgent.panel.computer_use_off'
  return 'desktopAgent.panel.send_failed'
}

/** Whether *e* is Command+D (the mode toggle) with no other modifier. */
export function isModeToggle(e: Pick<KeyboardEvent, 'key' | 'code' | 'metaKey' | 'ctrlKey' | 'altKey' | 'shiftKey'>): boolean {
  return e.metaKey && !e.ctrlKey && !e.altKey && !e.shiftKey && chordLetter(e.key, e.code) === MODE_TOGGLE_LETTER
}

/** The status line's catalog key, or null for none. `hasFeed`: the panel shows
 *  steps or a reply, so an idle run that ended reads as Done. */
export function panelStatusKey(state: DesktopAgentState | null, live: boolean, listening: boolean, hasFeed: boolean): string | null {
  if (listening) return 'desktopAgent.panel.status_listening'
  if (!state) return null
  if (!state.available) {
    return state.reason === 'computer_use_off' ? 'desktopAgent.panel.computer_use_off' : 'desktopAgent.panel.status_unavailable'
  }
  const { state: runState, reason, target_app: app } = state.run
  // A pause reads Paused whoever made it: the person's own input to the app
  // (a takeover) or their Pause. Resume and Stop show beside it.
  if (runState === 'paused') return 'desktopAgent.panel.status_paused'
  if (live || runState === 'running') return app ? 'desktopAgent.panel.status_working_in' : 'desktopAgent.panel.status_working'
  if (runState === 'stopped') {
    if (reason === 'computer_use_off') return 'desktopAgent.panel.computer_use_off'
    return 'desktopAgent.panel.status_stopped'
  }
  return hasFeed && reason === 'done' ? 'desktopAgent.panel.status_done' : null
}

function readMode(): DesktopAgentInputMode {
  return safeGetItem(INPUT_MODE_STORAGE_KEY) === 'typing' ? 'typing' : 'voice'
}

export function useDesktopAgentPanel() {
  const bridge = desktopAgentBridge()
  const dispatch = useAppDispatch()
  const queryClient = useQueryClient()
  const { state, failed: stateFailed, refetch: refetchState } = useDesktopAgentState()
  const slot = state?.slot ?? ''
  const run = state?.run.state ?? 'idle'

  const onSessionGone = useCallback(() => { void refetchState() }, [refetchState])
  const own = useOwnSlotChat({ slotKey: slot || null, onSessionGone })

  const messages = useAppSelector(s => (slot ? selectSlotMessages(s, slot) : null))
  const turnRunning = useAppSelector(s => (slot ? selectSlotTurnRunning(s, slot) : false))

  const [mode, setModeState] = useState<DesktopAgentInputMode>(readMode)
  const [text, setText] = useState('')
  const textRef = useRef(text)
  textRef.current = text
  const [sending, setSending] = useState(false)
  const sendingRef = useRef(false)
  const [error, setError] = useState('')
  const [micBlocked, setMicBlocked] = useState(false)
  /** New was pressed: the feed is empty and the next ask starts a new chat. */
  const [fresh, setFresh] = useState(false)
  const fieldRef = useRef<HTMLInputElement | null>(null)
  /** A reply this panel asked for is still to be spoken. */
  const speakPendingRef = useRef(false)
  /** Counts the Stops, so a send that was waiting on `ask` sees one land. */
  const stopCountRef = useRef(0)

  const live = sending || run === 'running' || run === 'paused' || turnRunning
  const feed = useMemo(() => (fresh || !messages ? EMPTY_FEED : desktopAgentFeed(messages)), [fresh, messages])

  const focusField = useCallback(() => { fieldRef.current?.focus() }, [])

  const applyState = useCallback((value: unknown) => {
    const next = readDesktopAgentState(value)
    if (next) queryClient.setQueryData<DesktopAgentState>(DESKTOP_AGENT_STATE_QUERY_KEY, next)
  }, [queryClient])

  const submitRef = useRef<() => void>(() => {})
  const voice = useComposerVoice({
    sessionId: slot || null,
    inputRef: textRef,
    setInput: setText,
    onAutoSubmit: () => submitRef.current(),
  })
  const { disarmForSend, stopVoice, startVoice } = voice
  const listening = voice.voice.recording && voice.voiceOwned
  const liveRef = useRef(live)
  liveRef.current = live
  const listeningRef = useRef(listening)
  listeningRef.current = listening
  const modeRef = useRef(mode)
  modeRef.current = mode

  const submit = useCallback(async () => {
    const message = textRef.current.trim()
    if (!message || sendingRef.current) return
    disarmForSend()
    sendingRef.current = true
    setSending(true)
    setError('')
    setMicBlocked(false)
    let target = ''
    const stopsAtSend = stopCountRef.current
    try {
      const answer = await api.askDesktopAgent(fresh)
      if (!answer.ok) {
        setError(i18nT(askErrorKey(answer.error)))
        return
      }
      setFresh(false)
      if (stopCountRef.current !== stopsAtSend) {
        // Stop landed while `ask` was out, and its route may have run before
        // `ask` set the hold running. Nothing is sent, the words stay in the
        // field, and the hold is stopped once more.
        applyState(await api.stopDesktopAgent().catch(() => null))
        return
      }
      target = answer.slot
      // From here a Stop cancels the POST itself (sendTurn's stop hold).
      const stopHold = holdForStop(target)
      setText('')
      queryClient.setQueryData<DesktopAgentState>(DESKTOP_AGENT_STATE_QUERY_KEY, prev => (prev
        ? { ...prev, slot: answer.slot, session_key: answer.session_key, run: { ...prev.run, state: 'running', reason: '' } }
        : prev))
      const sendId = mintSendId()
      dispatch(appendSlotMessage({
        slot: target,
        message: { role: 'user', content: message, cls: 'msg msg-u', ts: new Date().toISOString(), meta: { optimistic: true, sendId } },
      }))
      speakPendingRef.current = true
      const receipt = await sendTurn({ message, slot: target, meta: { sendId }, stopHold })
      if (receipt.status === 'dispatched') {
        dispatch(confirmOptimisticSend({ slot: target, sendId }))
      } else if (receipt.status === 'refused' || receipt.status === 'transport-error' || receipt.status === 'queued') {
        // Nothing runs for this request: drop its row and hand the words back.
        dispatch(resolveOptimisticSteer({ slot: target, sendId, outcome: 'queued' }))
        speakPendingRef.current = false
        if (receipt.status !== 'queued') {
          setText(message)
          setError(receipt.reason || i18nT('desktopAgent.panel.send_failed'))
          // `ask` set the hold running; no turn will end it.
          applyState(await api.stopDesktopAgent().catch(() => null))
        }
      }
    } catch {
      setText(message)
      setError(i18nT('desktopAgent.panel.send_failed'))
    } finally {
      sendingRef.current = false
      setSending(false)
    }
  }, [disarmForSend, fresh, queryClient, dispatch, applyState])
  submitRef.current = () => { void submit() }

  const stop = useCallback(async () => {
    stopCountRef.current += 1
    if (listeningRef.current) stopVoice()
    if (slot) abortPendingSends(slot)
    speakPendingRef.current = false
    try {
      applyState(await api.stopDesktopAgent())
    } catch {
      setError(i18nT('desktopAgent.panel.action_failed'))
    }
  }, [stopVoice, slot, applyState])

  const pause = useCallback(async () => {
    try { applyState(await api.pauseDesktopAgent()) } catch { setError(i18nT('desktopAgent.panel.action_failed')) }
  }, [applyState])
  const resume = useCallback(async () => {
    try { applyState(await api.resumeDesktopAgent()) } catch { setError(i18nT('desktopAgent.panel.action_failed')) }
  }, [applyState])

  const startNew = useCallback(() => {
    setFresh(true)
    setText('')
    setError('')
    focusField()
  }, [focusField])

  const sttReadyRef = useRef(voice.sttReady)
  sttReadyRef.current = voice.sttReady
  const { setOpen: setVoiceSetupOpen } = voice.setup

  /** Listen, when macOS already lets the app use the microphone. Never asks.
   *  With voice off or unable to run, `startVoice` reads the setting again and
   *  opens `voice.setup`, which the panel shows as a status line. */
  const startListening = useCallback(async () => {
    const status = bridge ? await bridge.getMicStatus().catch(() => 'unknown' as const) : 'unknown'
    if (status !== 'granted') {
      setMicBlocked(true)
      focusField()
      return
    }
    setMicBlocked(false)
    if (!sttReadyRef.current) focusField()
    void startVoice()
  }, [bridge, startVoice, focusField])

  // The microphone is the panel's once its capture runs: every dashboard
  // window's dictation stops then, and not for a start that never recorded.
  useEffect(() => { if (listening) bridge?.claimMic() }, [bridge, listening])

  const startInput = useCallback(() => {
    setError('')
    setVoiceSetupOpen(false)
    if (modeRef.current === 'typing') {
      focusField()
      return
    }
    void startListening()
  }, [focusField, startListening, setVoiceSetupOpen])

  const setMode = useCallback((next: DesktopAgentInputMode) => {
    setModeState(next)
    safeSetItem(INPUT_MODE_STORAGE_KEY, next)
  }, [])

  const toggleMode = useCallback(() => {
    const next: DesktopAgentInputMode = modeRef.current === 'voice' ? 'typing' : 'voice'
    modeRef.current = next
    setMode(next)
    if (next === 'typing') {
      if (listeningRef.current) stopVoice()
      setMicBlocked(false)
      setVoiceSetupOpen(false)
      focusField()
    } else if (!liveRef.current) {
      void startListening()
    }
  }, [setMode, stopVoice, focusField, startListening, setVoiceSetupOpen])

  const onShortcut = useCallback(() => {
    if (liveRef.current) {
      void stop()
      return
    }
    if (listeningRef.current) {
      stopVoice('send')
      return
    }
    // The target hint is the app in front at the press, before the panel shows.
    void api.summonDesktopAgent().catch(() => null)
    startInput()
  }, [stop, stopVoice, startInput])

  // The app's shortcut and tray Stop.
  useEffect(() => bridge?.onShortcut(onShortcut), [bridge, onShortcut])
  useEffect(() => bridge?.onTrayStop(() => { void stop() }), [bridge, stop])

  // What the panel is doing, for the tray Stop item and the shortcut's meaning.
  useEffect(() => { bridge?.reportState({ live, listening }) }, [bridge, live, listening])

  // Command+D, inside the panel only.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || !isModeToggle(e)) return
      e.preventDefault()
      toggleMode()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [toggleMode])

  // Escape, through the page's Escape stack, as the panel layer: anything the
  // panel opens over itself answers first.
  useEscapeLayer(true, e => {
    if (e.isComposing) return 'yield'
    // A bare Escape never stops a run; while one runs it does nothing here.
    if (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey || liveRef.current) return 'pass'
    if (listeningRef.current) stopVoice()
    bridge?.hidePanel()
    return 'take'
  }, ESCAPE_PRIORITY.panel)

  // A finished reply this panel asked for, spoken when the person chose that.
  useEffect(() => {
    if (live || !speakPendingRef.current || !feed.reply || feed.streaming) return
    speakPendingRef.current = false
    if (state?.speak_replies === true && slot) speakText(dispatch, slot, feed.reply)
  }, [live, feed.reply, feed.streaming, state?.speak_replies, slot, dispatch])

  /** Why the last voice start did not record, or ''. */
  const voiceOff = voice.setup.open
    ? i18nT(voice.setup.reason === 'unavailable' ? 'desktopAgent.panel.voice_unavailable' : 'desktopAgent.panel.voice_off')
    : ''

  return {
    state,
    stateFailed,
    refetchState,
    slot,
    run,
    live,
    listening,
    sending,
    mode,
    toggleMode,
    text,
    setText,
    error,
    micBlocked,
    voiceOff,
    voiceError: voice.voice.error,
    feed,
    chatReady: own.showChat,
    chatFailure: own.failure,
    retryChat: own.retry,
    fieldRef,
    submit,
    stop,
    pause,
    resume,
    startNew,
    voice,
  }
}

export type DesktopAgentPanel = ReturnType<typeof useDesktopAgentPanel>
