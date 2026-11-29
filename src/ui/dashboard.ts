import { TASK_IDS, WORKER_IDS } from '../domain/types.ts'
import type { Mode, PhysicalPosition, PositionSample, TwinEvent, TwinSnapshot } from '../domain/types.ts'

export function element<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id)
  if (!node) throw new Error(`Dashboard is missing #${id}`)
  return node as T
}

export function labelFor(id: string): string {
  const suffix = id.slice(-1).toUpperCase()
  return id.startsWith('worker-') ? `Worker ${suffix}` : `Task ${suffix}`
}

export function formatPosition({ x, y }: PhysicalPosition): string {
  return `(${x}, ${y}) m`
}

const clock = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'medium' })

function eventRow(event: TwinEvent): HTMLTableRowElement {
  const row = document.createElement('tr')
  const observed = document.createElement('time')
  observed.dateTime = event.observedAt
  observed.title = event.observedAt
  observed.textContent = clock.format(new Date(event.observedAt))
  row.insertCell().append(observed)

  const source = document.createElement('span')
  source.className = event.mode === 'live' ? 'event-source' : 'event-source simulation-source'
  source.textContent = event.mode === 'live' ? 'Live' : 'Simulation'
  row.insertCell().append(source)
  const title = row.insertCell()
  const details = row.insertCell()
  if (event.type === 'system.ready') {
    title.textContent = 'System ready'
    details.textContent = event.mode === 'live' ? 'Waiting for external coordinates' : 'Manual test inputs enabled'
    return row
  }

  const id = 'workerId' in event ? event.workerId : event.taskId
  title.textContent = `${labelFor(id)} ${event.type.endsWith('.placed') ? 'placed' : 'moved'}`
  const current = formatPosition(event.current.position)
  details.textContent = event.previous ? `${formatPosition(event.previous.position)} → ${current}` : current
  return row
}

function addInventoryRow(list: HTMLElement, id: string, worker: boolean) {
  const row = document.createElement('li')
  row.dataset.id = id
  const symbol = document.createElement('span')
  symbol.className = worker ? 'entity-symbol' : 'entity-symbol asset'
  symbol.setAttribute('aria-hidden', 'true')
  if (worker) symbol.textContent = id.slice(-1).toUpperCase()

  const copy = document.createElement('span')
  copy.className = 'entity-copy'
  const title = document.createElement('span')
  title.className = 'entity-name'
  title.textContent = labelFor(id)
  const state = document.createElement('span')
  state.className = 'entity-state'
  copy.append(title, state)
  row.append(symbol, copy)
  list.append(row)

  return (sample: PositionSample | null, empty: string) => {
    row.dataset.positioned = String(sample !== null)
    state.textContent = sample ? formatPosition(sample.position) : empty
  }
}

export function createDashboard(onModeChange: (mode: Mode) => void) {
  const root = document.querySelector<HTMLElement>('main')!
  const sessionStatus = element('session-status')
  const simulation = element('simulation')
  const mapMode = element('map-mode')
  const workerCount = element('worker-count')
  const assetCount = element('asset-count')
  const eventCount = element('event-count')
  const events = element('events')
  const workers = element('workers')
  const assets = element('assets')
  const workerRows = WORKER_IDS.map((id) => addInventoryRow(workers, id, true))
  const assetRows = TASK_IDS.map((id) => addInventoryRow(assets, id, false))
  const buttons = [...document.querySelectorAll<HTMLButtonElement>('.mode-switch button')]
  let previousEvents: TwinSnapshot['events'] | undefined

  for (const button of buttons) {
    button.addEventListener('click', () => onModeChange(button.dataset.mode === 'simulation' ? 'simulation' : 'live'))
  }

  return (snapshot: TwinSnapshot) => {
    const { mode, events: log } = snapshot
    let positionedWorkers = 0
    let placedAssets = 0
    WORKER_IDS.forEach((id, index) => {
      const sample = snapshot.workers[id].position
      workerRows[index](sample, 'Awaiting position')
      if (sample) positionedWorkers++
    })
    TASK_IDS.forEach((id, index) => {
      const sample = snapshot.assets[id].position
      assetRows[index](sample, mode === 'live' ? 'Undiscovered' : 'Unplaced')
      if (sample) placedAssets++
    })

    const status = mode === 'simulation' ? 'Simulation session · Manual test inputs'
      : positionedWorkers || placedAssets ? 'Live session · External coordinates displayed'
      : 'Live session · Waiting for external coordinates'
    if (sessionStatus.textContent !== status) sessionStatus.textContent = status
    root.dataset.mode = mode
    simulation.hidden = mode !== 'simulation'
    for (const button of buttons) button.setAttribute('aria-pressed', String(button.dataset.mode === mode))
    mapMode.textContent = mode === 'live' ? 'Live' : 'Simulation'
    workerCount.textContent = `${positionedWorkers} / ${WORKER_IDS.length}`
    assetCount.textContent = `${placedAssets} / ${TASK_IDS.length}`

    if (log !== previousEvents) {
      if (previousEvents && log[0] === previousEvents[0]) {
        for (const event of log.slice(previousEvents.length)) events.prepend(eventRow(event))
      } else {
        events.replaceChildren(...Array.from(log).reverse().map(eventRow))
      }
      eventCount.textContent = `${log.length} ${log.length === 1 ? 'event' : 'events'}`
      previousEvents = log
    }
  }
}
