/**
 * Settings > Computer Use: the desktop agent's setup card. It shows only in the
 * desktop app that started this gateway, and each step calls what it names.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { api } from '../../api/client'
import type { DesktopAgentState } from '../../api/client/browserAndComputerUse'
import { renderWithProviders } from '../../test/helpers'
import { grants } from '../../test/computerUseSetupFixtures'
import { DESKTOP_AGENT_CONFIG_QUERY_KEY } from '../../hooks/useDesktopAgent'
import DesktopAgentCard, { type DesktopAgentCardProps } from './DesktopAgentCard'

const STATE: DesktopAgentState = {
  available: true,
  reason: '',
  screenshots: false,
  speak_replies: false,
  mode: 'background',
  slot: '',
  session_key: '',
  run: { state: 'idle', reason: '', target_app: '' },
}

type Bridge = { [K in keyof DesktopAgentAPI]: ReturnType<typeof vi.fn> }

function installBridge({ offered = true, mic = 'not-determined' as DesktopAgentMicStatus } = {}): Bridge {
  const bridge: Bridge = {
    getConfig: vi.fn(async () => ({ enabled: false, hotkey: '', suggested: 'Alt+Space', offered })),
    setConfig: vi.fn(async () => ({ ok: true, error: '' })),
    onShortcut: vi.fn(() => () => {}),
    reportState: vi.fn(),
    hidePanel: vi.fn(),
    getMicStatus: vi.fn(async () => mic),
    askMic: vi.fn(async () => ({ granted: false, error: 'no_recent_input' })),
    onTrayStop: vi.fn(() => () => {}),
    onStopOtherVoice: vi.fn(() => () => {}),
    claimMic: vi.fn(),
  }
  window.desktopAgentAPI = bridge as unknown as DesktopAgentAPI
  return bridge
}

function renderCard(props: Partial<DesktopAgentCardProps> = {}, state: DesktopAgentState = STATE) {
  vi.spyOn(api, 'getDesktopAgentState').mockResolvedValue(state)
  const all: DesktopAgentCardProps = {
    computerUseOn: true,
    permissions: grants(),
    configReadAt: 0,
    saving: false,
    onSave: vi.fn(),
    onShowSwitch: vi.fn(),
    onOpenSystemSettings: vi.fn(),
    ...props,
  }
  return { props: all, ...renderWithProviders(<DesktopAgentCard {...all} />) }
}

beforeEach(() => {
  vi.spyOn(api, 'patchConfig').mockResolvedValue({ ok: true } as never)
})

afterEach(() => {
  delete window.desktopAgentAPI
  vi.restoreAllMocks()
})

describe('DesktopAgentCard: where it shows', () => {
  it('renders nothing in a browser', async () => {
    const spy = vi.spyOn(api, 'getDesktopAgentState')
    renderCard()
    await Promise.resolve()
    expect(screen.queryByTestId('desktop-agent-card')).toBeNull()
    expect(spy).not.toHaveBeenCalled()
  })

  it('renders nothing when the app did not start this gateway', async () => {
    installBridge({ offered: false })
    const { queryClient } = renderCard()
    await waitFor(() => expect(queryClient.getQueryData(DESKTOP_AGENT_CONFIG_QUERY_KEY)).toMatchObject({ offered: false }))
    expect(screen.queryByTestId('desktop-agent-card')).toBeNull()
    expect(api.getDesktopAgentState).not.toHaveBeenCalled()
  })

  it('renders the steps when offered', async () => {
    installBridge()
    renderCard()
    expect(await screen.findByTestId('desktop-agent-card')).toBeInTheDocument()
    expect(screen.getByText('Pick a shortcut')).toBeInTheDocument()
    expect(screen.getByText('Allow microphone')).toBeInTheDocument()
    expect(screen.getByText('Allow accessibility')).toBeInTheDocument()
  })
})

describe('DesktopAgentCard: each step', () => {
  it('Turn on Computer Use: Show switch brings the switch into view', async () => {
    installBridge()
    const { props } = renderCard({ computerUseOn: false })
    fireEvent.click(await screen.findByTestId('desktop-agent-show-switch'))
    expect(props.onShowSwitch).toHaveBeenCalledTimes(1)
  })

  it('Turn on Computer Use reads as done once it is on', async () => {
    installBridge()
    renderCard({ computerUseOn: true })
    expect(await screen.findByTestId('desktop-agent-step-computer-use')).toHaveAttribute('data-done', 'true')
    expect(screen.queryByTestId('desktop-agent-show-switch')).toBeNull()
  })

  it('Pick a shortcut: Turn on saves the suggested chord, a refusal shows short text', async () => {
    const bridge = installBridge()
    bridge.setConfig.mockResolvedValue({ ok: false, error: 'reserved' })
    renderCard()
    fireEvent.click(await screen.findByTestId('desktop-agent-shortcut-turn-on'))
    expect(bridge.setConfig).toHaveBeenCalledWith({ hotkey: 'Alt+Space', enabled: true })
    expect(await screen.findByTestId('desktop-agent-shortcut-error')).toHaveTextContent('Another shortcut already uses this')
  })

  it('Allow microphone asks macOS from the click and says what to do next', async () => {
    const bridge = installBridge()
    renderCard()
    fireEvent.click(await screen.findByTestId('desktop-agent-ask-mic'))
    expect(bridge.askMic).toHaveBeenCalledTimes(1)
    expect(await screen.findByTestId('desktop-agent-mic-error')).toHaveTextContent('Click Allow again')
    // Mounting read the status; the answer reads it again. Neither asks.
    await waitFor(() => expect(bridge.getMicStatus).toHaveBeenCalledTimes(2))
  })

  it('Allow microphone reads as done once granted, and is never asked on mount', async () => {
    const bridge = installBridge({ mic: 'granted' })
    renderCard()
    await waitFor(() => expect(screen.getByTestId('desktop-agent-step-mic')).toHaveAttribute('data-done', 'true'))
    expect(screen.queryByTestId('desktop-agent-ask-mic')).toBeNull()
    expect(bridge.askMic).not.toHaveBeenCalled()
  })

  it('Allow accessibility shows the existing step until granted', async () => {
    installBridge()
    const { props } = renderCard({ permissions: grants({ accessibility: 'missing' }) })
    expect(await screen.findByTestId('desktop-agent-step-accessibility')).toHaveAttribute('data-done', 'false')
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    fireEvent.click(screen.getByTestId('desktop-agent-open-accessibility'))
    expect(open).toHaveBeenCalledTimes(1)
    expect(props.onOpenSystemSettings).toHaveBeenCalledTimes(1)
  })

  it('Share screenshots is off by default and writes the keystone leaf', async () => {
    installBridge()
    const { props } = renderCard({ permissions: grants({ screen_recording: 'missing' }) })
    const toggle = await screen.findByRole('switch', { name: 'Share screenshots' })
    await waitFor(() => expect(toggle).not.toBeDisabled())
    expect(toggle).toHaveAttribute('aria-checked', 'false')
    expect(screen.queryByTestId('desktop-agent-step-screen-recording')).toBeNull()
    fireEvent.click(toggle)
    expect(props.onSave).toHaveBeenCalledWith({ desktop_agent_screenshots: true })
    // On: the Screen Recording grant, with its pane button and run check.
    expect(await screen.findByTestId('desktop-agent-step-screen-recording')).toBeInTheDocument()
    const run = vi.spyOn(api, 'runComputerUseSetupAction').mockResolvedValue({} as never)
    fireEvent.click(screen.getByTestId('desktop-agent-run-check'))
    await waitFor(() => expect(run).toHaveBeenCalledWith('verify'))
    expect(screen.getByTestId('desktop-agent-open-screen-recording')).toBeInTheDocument()
  })

  it('Speak replies writes its config key', async () => {
    installBridge()
    renderCard()
    const toggle = await screen.findByRole('switch', { name: 'Speak replies' })
    await waitFor(() => expect(toggle).not.toBeDisabled())
    fireEvent.click(toggle)
    await waitFor(() => expect(api.patchConfig).toHaveBeenCalledWith('computer_use.desktop_agent.speak_replies', true))
  })
})
