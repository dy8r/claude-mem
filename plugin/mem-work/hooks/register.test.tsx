import { expect, test } from 'claude-code/testing'

const ROWS = [
  {
    id: 'local_a', title: 'Forms grouping and Enterprise workflows', status: 'working', ticket: 'HC-2784',
    project: 'acme/shop', last_activity: '2026-10-29T15:00:00.000Z', where_it_stands: 'PR #4276 is rebased onto main',
    task: null, pr: { number: 4276, state: 'OPEN' }, chat: { link: 'claude://claude.ai/epitaxy/local_a' },
  },
  {
    id: 'local_b', title: 'Merge queue and CI/CD performance', status: 'merged', ticket: null, project: 'acme/shop',
    last_activity: '2026-10-28T15:00:00.000Z', where_it_stands: 'Paul is not on board with the lock yet',
    task: null, pr: { number: 4245, state: 'MERGED' }, chat: { link: 'claude://claude.ai/epitaxy/local_b' },
  },
]

function engine(on: any, memdUp: boolean) {
  on('command.register', () => ({ value: { command: 'work' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('session.start', (_: unknown, e: any) => ({ cwd: e.cwd }))
  on('clock.every', () => ({ value: {} }))
  on('clock.now', () => ({ value: Date.parse('2026-10-29T16:00:00.000Z') }))
  on('http.fetch', () =>
    memdUp
      ? { value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ rows: ROWS }) } }
      : { value: { status: 502, ok: false, headers: {}, text: '' } },
  )
}

const BAND = { plugin: 'mem-work', component: 'AbovePrompt', props: { hasSurvey: false, bodyColumns: 80 } } as const
const PANE = {
  plugin: 'mem-work', component: 'Pane', requestId: 'mem-work',
  props: { title: 'Work', isFocused: false, bodyColumns: 70, placement: 'dock', scroll: { offset: 0, bodyRows: 30 }, view: {} },
} as const

test('the band counts the work in flight, and the pane opens each chat', async ($, on) => {
  engine(on, true)
  const opened: string[][] = []
  on('process.run', (_: unknown, e: any) => {
    opened.push([...e.argv])
    return { value: { exitCode: 0, stdout: '', stderr: '' } }
  })
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await $.command.run({ command: 'work', args: '' })

  for (const surface of ['terminal', 'desktop'] as const) {
    const band = await $.ui.mount({ ...BAND, surface })
    expect((await band.find({ type: 'Text', text: /Work:/ }))?.text).toContain('1 working')
    expect((await band.find({ type: 'Text', text: /Work:/ }))?.text).toContain('1 PRs open')
    await band.unmount()

    const pane = await $.ui.mount({ ...PANE, surface })
    expect((await pane.find({ type: 'Text', text: /^Working$/ }))?.text).toBe('Working')
    expect((await pane.find({ type: 'Button', key: 'local_a' }))?.props.label).toMatch(/Forms grouping/)
    await pane.press({ key: 'local_a' })
    expect(opened.at(-1)).toEqual(['open', 'claude://claude.ai/epitaxy/local_a'])
    expect((await pane.find({ type: 'Text', text: /rebased onto main/ }))).toBeTruthy()
    expect((await pane.find({ type: 'Text', text: /^Merged$/ }))?.text).toBe('Merged')
    await pane.unmount()
  }
})

test('with memd down the band stays out of the way and the pane says why', async ($, on) => {
  engine(on, false)
  // what the engine draws when the plugin steps aside
  on('ui.render', ($: any, e: any) => {
    const { Text } = $.ui.resolve(e)
    return <Text>engine</Text>
  })
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await $.command.run({ command: 'work', args: '' })

  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await band.find({ type: 'Text', text: /Work:/ })).toBeFalsy()
  expect((await band.find({ type: 'Text', text: /engine/ }))?.text).toBe('engine')
  await band.unmount()

  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await pane.find({ type: 'Text', text: /memd is not answering/ }))).toBeTruthy()
  await pane.unmount()
})
