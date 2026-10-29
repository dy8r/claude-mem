import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Snapshot, WorkRow } from '../types'

// The work dashboard: what memd (the mem memory server) knows is in flight, one row per chat, each linking
// to its chat. A band above the prompt says how much is in flight; /work opens the pane.

const PANE = 'mem-work'
const WORK_URL = 'http://127.0.0.1:7077/work?days=3'
const REFRESH_MS = 30_000

// Change the shape tag when WorkRow changes: it declines what an earlier version stored.
const snapshot = atom({ plugin: 'mem-work', key: 'snapshot' } as const, null, { shape: 'snapshot-1' })
const hidden = atom({ plugin: 'mem-work', key: 'hidden' } as const, false)

type Raw = {
  id: string
  title: string
  status: WorkRow['status']
  ticket: string | null
  project: string | null
  last_activity: string
  where_it_stands: string | null
  task: string | null
  pr: { number: number | null; state: string | null } | null
  chat: { link: string | null } | null
}

function slim(r: Raw): WorkRow {
  return {
    id: r.id,
    title: r.title,
    link: r.chat?.link ?? null,
    status: r.status,
    ticket: r.ticket,
    pr: r.pr?.number ? `#${r.pr.number} ${(r.pr.state ?? '').toLowerCase()}`.trim() : null,
    stands: r.where_it_stands ?? r.task ?? '',
    lastActivity: r.last_activity,
    project: r.project,
  }
}

function ago(iso: string, now: number): string {
  const ms = now - Date.parse(iso)
  if (!Number.isFinite(ms) || ms < 0) return ''
  const min = Math.round(ms / 60_000)
  if (min < 60) return `${Math.max(min, 1)}m ago`
  const h = Math.round(min / 60)
  return h < 48 ? `${h}h ago` : `${Math.round(h / 24)}d ago`
}

function clip(text: string, width: number): string {
  const flat = text.replace(/\s+/g, ' ').trim()
  return flat.length > width ? `${flat.slice(0, Math.max(width - 1, 8))}…` : flat
}

let ticking: { cancel: () => void } | null = null

async function refresh($: EngineInterface): Promise<void> {
  const now = await $.clock.now()
  try {
    const res = await $.http.fetch(WORK_URL)
    if (!res.ok) throw new Error(`memd answered ${res.status}`)
    const rows = (JSON.parse(res.text).rows as Raw[]).map(slim)
    await update($, snapshot, () => ({ rows, fetchedAt: now, ok: true }))
  } catch {
    // memd is down or unreachable: keep the last rows, mark them stale; the band hides itself
    await update($, snapshot, prev => (prev ? { ...prev, ok: false } : { rows: [], fetchedAt: now, ok: false }))
  }
}

// Panes on the desktop make links only of https: and localhost addresses, so a chat opens through its claude://
// deep link handed to macOS `open`, from a button.
async function openChat($: EngineInterface, link: string): Promise<void> {
  const { exitCode } = await $.process.run(['open', link], { timeoutMs: 5000 })
  if (exitCode !== 0) $.ui.toast('Could not open that chat; find it in the sidebar.')
}

export const register: Register = on => {

  on('session.start', async ($, e, next) => {
    await $.command.register({ name: 'work', description: 'Open the work dashboard: every chat in flight, with links' })
    void refresh($)
    ticking?.cancel()
    ticking = $.clock.every(REFRESH_MS, () => refresh($))

    return next(e)
  })

  on('command.run', { command: 'work' }, async $ => {
    await update($, hidden, () => false)
    await refresh($)
    await $.ui.open({ id: PANE, title: 'Work' })

    return { text: 'Work dashboard opened.' }
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const snap = await read($, snapshot)
    if (e.props.hasSurvey || !snap?.ok || snap.rows.length === 0 || (await read($, hidden))) {
      return next(e)
    }
    const { Box, Button, Text } = $.ui.resolve(e)
    const working = snap.rows.filter(r => r.status === 'working').length
    const idle = snap.rows.filter(r => r.status === 'idle').length
    const openPrs = snap.rows.filter(r => r.pr?.endsWith('open')).length
    const parts = [working ? `${working} working` : null, `${idle} idle`, openPrs ? `${openPrs} PRs open` : null]

    return (
      <Box>
        <Text dimColor>Work: {parts.filter(Boolean).join(' · ')} </Text>
        <Button key="open" label="Dashboard" onPress={() => $.ui.open({ id: PANE, title: 'Work' })} />
        <Button key="hide" label="Hide" onPress={() => update($, hidden, () => true)} />
      </Box>
    )
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Button, Text } = $.ui.resolve(e)
    const snap = await read($, snapshot)
    const now = await $.clock.now()
    const width = Math.max(30, (e.props.bodyColumns ?? 60) - 2)

    if (!snap || snap.rows.length === 0) {
      return (
        <Box flexDirection="column">
          <Text dimColor>{snap && !snap.ok ? 'memd is not answering on 127.0.0.1:7077 (mem doctor).' : 'Nothing in flight.'}</Text>
          <Button key="refresh" label="Refresh" onPress={() => refresh($)} />
        </Box>
      )
    }

    const groups: [string, WorkRow[]][] = [
      ['Working', snap.rows.filter(r => r.status === 'working')],
      ['Idle', snap.rows.filter(r => r.status === 'idle')],
      ['Merged', snap.rows.filter(r => r.status === 'merged')],
    ]

    return (
      <Box flexDirection="column">
        {groups
          .filter(([, rows]) => rows.length > 0)
          .map(([name, rows]) => (
            <Box key={name} flexDirection="column" marginBottom={1}>
              <Text bold>{name}</Text>
              {rows.map(r => (
                <Box key={r.id} flexDirection="column">
                  <Box>
                    {r.link ? (
                      <Button key={r.id} label={clip(r.title, width - 24)} onPress={() => openChat($, r.link as string)} />
                    ) : (
                      <Text>{clip(r.title, width - 24)}</Text>
                    )}
                    <Text dimColor> {[r.ticket, r.pr, ago(r.lastActivity, now)].filter(Boolean).join(' · ')}</Text>
                  </Box>
                  {r.stands ? <Text dimColor>  {clip(r.stands, width - 2)}</Text> : null}
                </Box>
              ))}
            </Box>
          ))}
        <Text dimColor>
          {snap.ok ? `Updated ${ago(new Date(snap.fetchedAt).toISOString(), now) || 'just now'}` : 'memd not answering: showing the last rows'}
        </Text>
        <Button key="refresh" label="Refresh" onPress={() => refresh($)} />
      </Box>
    )
  })
}
