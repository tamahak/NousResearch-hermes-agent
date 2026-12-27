// Whose chats the primary session aggregate holds: naming the gateway that served them and tagging the rows.

import type { createGlobalRemoteSessionRoute } from './global-remote-session-route'
import { fetchPrimaryProfileSessions, tagPrimarySessionRows } from './profile-session-routing'

/** The saved connection a backend URL belongs to, or undefined (see `connectionIdForBackendUrl`). */
export type SavedConnectionForUrl = (url: unknown, kind: 'cloud' | 'remote') => string | undefined

/** Which registry connection the primary session aggregate reads: the registry id stamped on a
 *  remote primary's descriptor, or this device when the descriptor is a local backend. A remote
 *  primary with no registry id (`HERMES_DESKTOP_REMOTE_URL`) or an unreadable descriptor is
 *  `null`: its rows stay untagged rather than being sent to a local backend that lacks them.
 *  `resolve` must be passive, so a sidebar refresh never spawns or dials for it. An app-global
 *  remote carries no registry id by design; `savedConnectionFor` names the one saved connection on
 *  its URL. */
export async function primaryAggregateConnectionId(
  resolve: () => Promise<unknown>,
  savedConnectionFor?: SavedConnectionForUrl
): Promise<null | string> {
  try {
    const descriptor = (await resolve()) as { baseUrl?: unknown; connectionId?: unknown; mode?: unknown; remoteKind?: unknown } | null
    const connectionId = String(descriptor?.connectionId || '').trim()

    if (connectionId) {
      return connectionId
    }

    if (!descriptor) {
      return null
    }

    if (String(descriptor.mode || 'local') === 'local') {
      return 'local'
    }

    return savedConnectionFor?.(descriptor.baseUrl, descriptor.remoteKind === 'cloud' ? 'cloud' : 'remote') ?? null
  } catch {
    return null
  }
}

/** Tag the primary aggregate's rows for a window pinned to another gateway, when the primary's
 *  owner is known (see `primaryAggregateConnectionId`). Returns that owner. */
export async function tagPrimaryAggregateRows(
  data: unknown,
  resolve: () => Promise<unknown>,
  pinnedConnectionId: string,
  savedConnectionFor?: SavedConnectionForUrl
): Promise<null | string> {
  const owner = await primaryAggregateConnectionId(resolve, savedConnectionFor)

  if (owner) {
    tagPrimarySessionRows(data, owner, pinnedConnectionId)
  }

  return owner
}

/** One profile's page from the primary, with its rows tagged like the aggregate's. */
export async function fetchOwnedPrimarySessions(
  searchParams: URLSearchParams,
  fetchJson: Parameters<typeof fetchPrimaryProfileSessions>[1],
  sessions: Pick<ReturnType<typeof createGlobalRemoteSessionRoute>, 'aggregateOwner' | 'fetchOptions'>,
  pinnedConnectionId: null | string,
  savedConnectionFor: SavedConnectionForUrl
) {
  const data = await fetchPrimaryProfileSessions(searchParams, fetchJson, { aggregate: sessions.fetchOptions() })
  await tagPrimaryAggregateRows(data, sessions.aggregateOwner, pinnedConnectionId ?? '', savedConnectionFor)

  return data
}
