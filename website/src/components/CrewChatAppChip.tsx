import { AppWindow } from 'lucide-react'
import { i18nT } from '../i18n/t'
import type { CrewChatApp } from '../types'

/** Which app opened this chat on the Crew API (`crew_api_chat_conversations`): its
 *  name, on the sidebar row and in the chat header. A keyboard stop, so the whole
 *  sentence a cut name hides is read out and shown on focus as on hover. The row
 *  caps it at 9rem; the header passes `full`. */
export default function CrewChatAppChip({ app, full = false }: { app: CrewChatApp; full?: boolean }) {
  const label = i18nT('pages.chatSidebar.crew_chat_opened_by', { name: app.name })
  return (
    <span
      role="note"
      // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- a keyboard stop, so a cut name is read in full
      tabIndex={0}
      aria-label={label}
      title={label}
      data-testid="crew-chat-app-chip"
      className={`inline-flex min-w-0 shrink items-center gap-0.5 rounded border border-border px-1 text-[10px] leading-4 text-muted focus-visible:outline focus-visible:outline-1 focus-visible:outline-accent ${full ? '' : 'max-w-[9rem]'}`}
    >
      <AppWindow size={10} className="shrink-0" aria-hidden />
      <span className="truncate">{app.name}</span>
    </span>
  )
}
