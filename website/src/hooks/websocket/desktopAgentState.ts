/**
 * The `desktop_agent_state` frame: the gateway's push of the desktop agent's
 * State to the owner's sockets, written into the query entry
 * `api/desktopAgentStateQuery.ts` owns.
 */
import type { QueryClient } from '@tanstack/react-query'
import { DESKTOP_AGENT_STATE_QUERY_KEY, readDesktopAgentState } from '../../api/desktopAgentStateQuery'

export const DESKTOP_AGENT_STATE_FRAME = 'desktop_agent_state'

/** Route one `desktop_agent_state` frame into the query cache. The gateway
 *  sends the whole frame as `{"type": "desktop_agent_state", "state": State}`
 *  (`deliver_ws_host_owners_frame`), so `state` sits beside `type`. */
export function handleDesktopAgentStateFrame(queryClient: QueryClient, msg: unknown): void {
  const raw = msg && typeof msg === 'object' ? (msg as { state?: unknown }).state : undefined
  const state = readDesktopAgentState(raw)
  if (state) queryClient.setQueryData(DESKTOP_AGENT_STATE_QUERY_KEY, state)
}
