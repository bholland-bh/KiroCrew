import { useEffect } from 'react'
import { Check, Keyboard, Loader2, Mic, MicOff } from 'lucide-react'
import { Btn, IconButton, Input, SendBtn } from '../../components/ui'
import ErrorNotice from '../../components/ErrorNotice'
import MarkdownRenderer from '../../components/MarkdownRenderer'
import { useToolApproval } from '../../components/chat-input/approval'
import { useImeGuard } from '../../hooks/useImeGuard'
import { useAppDispatch } from '../../store'
import { i18nT } from '../../i18n/t'
import { panelStatusKey, useDesktopAgentPanel, type DesktopAgentPanel } from './useDesktopAgentPanel'
import { stepLabel } from './desktopAgentSteps'

/** The step feed: one row per Computer Use step, then the reply. A paused run shows no step as current. */
function StepFeed({ panel }: { panel: DesktopAgentPanel }) {
  const { feed, live, run, slot } = panel
  const working = live && run !== 'paused' && !feed.reply
  return (
    <div className="flex-1 min-h-0 overflow-y-auto" aria-live="polite" data-testid="desktop-agent-feed">
      {feed.steps.length > 0 && (
        <ol className="m-0 p-0 list-none flex flex-col gap-1" aria-label={i18nT('desktopAgent.panel.steps')}>
          {feed.steps.map((step, i) => {
            const current = working && i === feed.steps.length - 1
            return (
              <li key={step.id} className="flex items-center gap-2 text-[13px] text-text" data-testid="desktop-agent-step" data-tool={step.tool} data-current={current ? 'true' : 'false'}>
                {current
                  ? <Loader2 size={14} className="shrink-0 text-accent animate-spin" aria-hidden="true" />
                  : <Check size={14} className="shrink-0 text-muted" aria-hidden="true" />}
                <span className="min-w-0 truncate">{stepLabel(step)}</span>
              </li>
            )
          })}
        </ol>
      )}
      {feed.reply && (
        <div className="pt-2 text-[13px] text-text" data-testid="desktop-agent-reply">
          <MarkdownRenderer content={feed.reply} streaming={feed.streaming} softBreaks slotKey={slot || undefined} />
        </div>
      )}
    </div>
  )
}

/** A permission the run waits on, answered here as in any chat. */
function ApprovalRow({ slot }: { slot: string }) {
  const dispatch = useAppDispatch()
  const approval = useToolApproval({ slotId: slot || null, slotApprovalChrome: true, dispatch })
  if (!approval.pendingApproval) {
    return approval.approvalNotice ? <div className="text-[12px] text-muted" role="status">{approval.approvalNotice}</div> : null
  }
  return (
    <div className="flex items-center gap-2 rounded-md border border-border bg-bg-elevated px-2 py-1.5" data-testid="desktop-agent-approval">
      <span className="min-w-0 flex-1 truncate text-[13px] text-text">{approval.approvalLabel}</span>
      <Btn onClick={() => approval.handleApprovalAction('rejected')} disabled={approval.approvalSubmitting} data-testid="desktop-agent-deny">
        {i18nT('desktopAgent.panel.deny')}
      </Btn>
      <Btn onClick={() => approval.handleApprovalAction('approved')} disabled={approval.approvalSubmitting} data-testid="desktop-agent-allow">
        {i18nT('desktopAgent.panel.allow')}
      </Btn>
    </div>
  )
}

/**
 * The desktop agent's panel (`/desktop-agent`): one chat, no dashboard chrome.
 * The desktop app opens it in its panel window from the shortcut or the tray.
 */
export default function DesktopAgentPage() {
  const panel = useDesktopAgentPanel()
  const ime = useImeGuard()
  const { run, live, listening, mode, state } = panel

  useEffect(() => { document.title = i18nT('desktopAgent.ask') }, [])

  const statusKey = panelStatusKey(state, live, listening, panel.feed.steps.length > 0 || !!panel.feed.reply)
  const status = statusKey
    ? i18nT(statusKey, { app: state?.run.target_app ?? '' })
    : ''
  const MicIcon = mode === 'typing' ? Keyboard : panel.micBlocked || panel.voiceOff ? MicOff : Mic

  return (
    <div className="h-screen supports-[height:100dvh]:h-dvh w-screen overflow-hidden bg-bg text-text flex flex-col gap-2 p-3" data-testid="desktop-agent-panel" data-live={live ? 'true' : 'false'}>
      <h1 className="sr-only">{i18nT('desktopAgent.ask')}</h1>
      <div className="flex items-center gap-2 min-h-8">
        <div className="min-w-0 flex-1 truncate text-[12px] text-muted" role="status" data-testid="desktop-agent-status">{status}</div>
        {run === 'running' && (
          <Btn onClick={() => void panel.pause()} data-testid="desktop-agent-pause">{i18nT('desktopAgent.panel.pause')}</Btn>
        )}
        {run === 'paused' && (
          <Btn onClick={() => void panel.resume()} data-testid="desktop-agent-resume">{i18nT('desktopAgent.panel.resume')}</Btn>
        )}
        {live ? (
          <Btn danger primary onClick={() => void panel.stop()} data-testid="desktop-agent-stop">{i18nT('desktopAgent.panel.stop')}</Btn>
        ) : (
          <Btn onClick={panel.startNew} data-testid="desktop-agent-new">{i18nT('desktopAgent.panel.new')}</Btn>
        )}
      </div>

      <StepFeed panel={panel} />

      {panel.slot && <ApprovalRow slot={panel.slot} />}

      <ErrorNotice variant="inline" message={panel.error} testId="desktop-agent-error" />
      <ErrorNotice variant="inline" message={panel.stateFailed ? i18nT('desktopAgent.panel.state_failed') : null} testId="desktop-agent-state-error" />
      <ErrorNotice variant="inline" message={panel.chatFailure} testId="desktop-agent-chat-error" />
      <ErrorNotice variant="inline" message={panel.voiceError} testId="desktop-agent-voice-error" />
      {(panel.micBlocked || panel.voiceOff) && (
        <div className="flex items-center gap-1.5 text-[12px] text-text" data-testid={panel.micBlocked ? 'desktop-agent-allow-mic' : 'desktop-agent-voice-off'}>
          <MicOff size={13} className="shrink-0 text-muted" aria-hidden="true" />
          <span>{panel.micBlocked ? i18nT('desktopAgent.panel.allow_mic') : panel.voiceOff}</span>
        </div>
      )}

      <div className="flex items-center gap-2">
        <IconButton
          aria-label={i18nT(mode === 'typing' ? 'desktopAgent.panel.typing' : 'desktopAgent.panel.voice')}
          aria-pressed={listening}
          variant={listening ? 'active' : 'default'}
          onClick={panel.toggleMode}
          data-testid="desktop-agent-mode"
          data-mode={mode}
        >
          <MicIcon size={16} aria-hidden="true" className={listening ? 'animate-pulse' : undefined} />
        </IconButton>
        <Input
          ref={panel.fieldRef}
          className="flex-1"
          aria-label={i18nT('desktopAgent.ask')}
          placeholder={i18nT('desktopAgent.ask')}
          value={panel.text}
          onChange={e => {
            panel.setText(e.target.value)
            panel.voice.noteComposerValue(e.target.value)
          }}
          onBeforeInput={() => panel.voice.noteUserInput()}
          {...ime.bindEnter<HTMLInputElement>({ onEnter: () => { void panel.submit() } })}
          data-testid="desktop-agent-field"
        />
        {!live && (
          <SendBtn onClick={() => void panel.submit()} disabled={!panel.text.trim()} busy={panel.sending} data-testid="desktop-agent-send">
            {i18nT('desktopAgent.panel.send')}
          </SendBtn>
        )}
      </div>
    </div>
  )
}
