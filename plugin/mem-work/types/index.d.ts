export type WorkRow = {
  id: string
  title: string
  link: string | null
  status: 'working' | 'idle' | 'merged'
  ticket: string | null
  pr: string | null
  stands: string
  lastActivity: string
  project: string | null
}

export type Snapshot = { rows: WorkRow[]; fetchedAt: number; ok: boolean }

declare module 'claude-code' {
  interface PluginState {
    'mem-work': { snapshot: Shaped<Snapshot | null>; hidden: boolean }
  }
}
