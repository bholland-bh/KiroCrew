/**
 * The chip that names the app which opened a chat on the Crew API: the whole sentence
 * is its accessible name and its tooltip, and it is a keyboard stop, so a name cut on
 * the sidebar row is still read out in full. The row caps its width; the header does not.
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { i18nT } from '../i18n/t'
import CrewChatAppChip from './CrewChatAppChip'

const APP = { id: 'grt_0123456789abcdef', name: 'Notely' }

describe('CrewChatAppChip', () => {
  it('names the app in a sentence a screen reader and a keyboard reach', () => {
    render(<CrewChatAppChip app={APP} />)
    const chip = screen.getByTestId('crew-chat-app-chip')
    const sentence = i18nT('pages.chatSidebar.crew_chat_opened_by', { name: 'Notely' })
    expect(sentence).toContain('Notely')
    expect(sentence).not.toMatch(/crew_chat_opened_by/)
    expect(chip).toHaveAttribute('role', 'note')
    expect(chip).toHaveAttribute('aria-label', sentence)
    expect(chip).toHaveAttribute('title', sentence)
    expect(chip).toHaveAttribute('tabindex', '0')
    expect(chip).toHaveTextContent('Notely')
  })

  it('caps its width on the row and not in the header', () => {
    const { rerender } = render(<CrewChatAppChip app={APP} />)
    expect(screen.getByTestId('crew-chat-app-chip').className).toContain('max-w-[9rem]')
    rerender(<CrewChatAppChip app={APP} full />)
    expect(screen.getByTestId('crew-chat-app-chip').className).not.toContain('max-w-[9rem]')
  })
})
