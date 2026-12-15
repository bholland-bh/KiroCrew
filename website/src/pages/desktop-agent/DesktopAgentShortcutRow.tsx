import { Btn } from '../../components/ui'
import ErrorNotice from '../../components/ErrorNotice'
import { ShortcutRecordButton } from '../../components/ShortcutRecordButton'
import { formatAcceleratorKeys } from '../../lib/globalHotkey'
import { isMac } from '../../utils/platform'
import { SHORTCUT_ERROR_KEY, useDesktopAgentConfig, useDesktopAgentShortcutRecorder } from '../../hooks/useDesktopAgent'
import { i18nT } from '../../i18n/t'

/**
 * The desktop agent's shortcut: the chord the app holds (the suggested one until
 * a person picks), recorded with the same button as every other shortcut, and
 * Turn on or Clear. Renders nothing outside the desktop app that runs this
 * gateway. Settings > Shortcuts and the Computer Use setup card both mount it.
 */
export function DesktopAgentShortcutRow({ label, primary = false }: { label: string; primary?: boolean }) {
  const config = useDesktopAgentConfig()
  const recorder = useDesktopAgentShortcutRecorder()
  if (!config?.offered) return null
  const chord = config.hotkey || config.suggested
  const on = config.enabled && !!config.hotkey
  return (
    <div data-testid="desktop-agent-shortcut-row" data-enabled={on ? 'true' : 'false'}>
      <div className="flex items-center justify-between gap-2">
        {/* A block label: separate catalog units from the button captions. */}
        <div className="text-[13px] text-text">{label}</div>
        <span className="flex items-center gap-2">
          <ShortcutRecordButton
            recording={recorder.recording}
            caps={formatAcceleratorKeys(chord, isMac)}
            onClick={recorder.recording ? recorder.cancelRecording : recorder.startRecording}
          />
          {!recorder.recording && (on ? (
            <Btn onClick={recorder.turnOff} disabled={recorder.saving} data-testid="desktop-agent-shortcut-clear">
              {i18nT('pages.settings.shortcutsPanel.clear_shortcut')}
            </Btn>
          ) : (
            <Btn primary={primary} onClick={() => recorder.save(chord)} disabled={recorder.saving || !chord} busy={recorder.saving} data-testid="desktop-agent-shortcut-turn-on">
              {i18nT('desktopAgent.shortcut.turn_on')}
            </Btn>
          ))}
        </span>
      </div>
      {recorder.error && (
        <ErrorNotice variant="inline" message={i18nT(SHORTCUT_ERROR_KEY[recorder.error])} testId="desktop-agent-shortcut-error" className="pt-1" />
      )}
    </div>
  )
}
