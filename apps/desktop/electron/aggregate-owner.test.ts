import assert from 'node:assert/strict'

import { test } from 'vitest'

import { normalizeRegistry, REGISTRY_VERSION } from './connection-registry'
import { savedConnectionForUrl } from './desktop-remote-route'
import { tagPrimaryAggregateRows } from './primary-aggregate-owner'

function registry(connections: Record<string, unknown>[]) {
  return normalizeRegistry({
    version: REGISTRY_VERSION,
    primary: 'local',
    connections: [{ id: 'local', kind: 'local', label: 'This device' }, ...connections]
  })
}

const mini = { id: 'mini', kind: 'remote', label: 'Mini', url: 'http://127.0.0.1:49119' }

async function tagOneRow(descriptor: Record<string, unknown>, saved = registry([mini])) {
  const base: { sessions: { connection_id?: string; id: string; profile: string }[] } = {
    sessions: [{ id: 's1', profile: 'default' }]
  }
  const owner = await tagPrimaryAggregateRows(base, async () => descriptor, '', savedConnectionForUrl(() => saved))

  return { owner, row: base.sessions[0].connection_id }
}

test('an unpinned aggregate served by a saved remote is filed under that gateway; a local one stays bare', async () => {
  // The app-global remote (v1 connection.json mode: remote) can serve the aggregate while the window sits on
  // this machine. A bare row is filed under "This device" and resumed against a backend that never stored it.
  assert.deepEqual(await tagOneRow({ baseUrl: 'http://127.0.0.1:49119/', mode: 'remote' }), { owner: 'mini', row: 'mini' })
  assert.deepEqual(await tagOneRow({ mode: 'local' }), { owner: 'local', row: undefined })
})

test('a remote aggregate no single saved connection names keeps its rows untagged', async () => {
  const untagged = { owner: null, row: undefined }
  const sameUrlTwice = registry([mini, { ...mini, id: 'mini-copy', label: 'Mini copy' }])

  assert.deepEqual(await tagOneRow({ baseUrl: 'https://unregistered.test', mode: 'remote' }), untagged)
  assert.deepEqual(await tagOneRow({ baseUrl: mini.url, mode: 'remote' }, sameUrlTwice), untagged)
  // A saved remote is not the identity of a cloud aggregate on the same URL.
  assert.deepEqual(await tagOneRow({ baseUrl: mini.url, mode: 'remote', remoteKind: 'cloud' }), untagged)
})

test('an aggregate served by a saved Cloud agent is filed under that agent', async () => {
  // buildRemoteConnection says `mode: 'remote'` for Cloud too; only `remoteKind` tells them apart.
  const agent = { id: 'agent', kind: 'cloud', label: 'Agent', url: 'https://agent.example' }
  const descriptor = { baseUrl: agent.url, mode: 'remote', remoteKind: 'cloud' }

  assert.deepEqual(await tagOneRow(descriptor, registry([mini, agent])), { owner: 'agent', row: 'agent' })
})
