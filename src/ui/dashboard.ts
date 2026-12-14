import anchors from '../../tools/ble-anchor-map/anchor_config.json' with { type: 'json' }
import { WORKER_IDS } from '../domain/types.ts'
import type { PhysicalPosition, PositionSample, WorkerEvent, WorkerId, WorkerSnapshot } from '../domain/types.ts'
import type { LivePositionView } from './live-position.ts'
import { isTracking } from './wearable-telemetry.ts'
import type { TelemetrySnapshot } from './wearable-telemetry.ts'
import { createWorkerDetails } from './worker-details.ts'

export function element<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id)
  if (!node) throw new Error(`Dashboard is missing #${id}`)
  return node as T
}

function workerLabel(id: WorkerId): string {
  return `Worker ${id.slice(-1).toUpperCase()}`
}

export function formatPosition({ x, y }: PhysicalPosition): string {
  return `(${x}, ${y}) m`
}

function renderAnchorLocations(list: HTMLElement) {
  for (const [id, { x_m: x, y_m: y }] of Object.entries(anchors)) {
    const row = document.createElement('div')
    const name = document.createElement('dt')
    name.textContent = `Anchor ${id.slice(-2)}`
    const coordinates = document.createElement('dd')
    coordinates.className = 'anchor-coordinates'
    coordinates.textContent = formatPosition({ x, y })
    row.append(name, coordinates)
    list.append(row)
  }
}

const clock = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'medium' })
const trackingClock = new Intl.DateTimeFormat('en-GB', { timeStyle: 'medium', hourCycle: 'h23' })

function eventRow(event: WorkerEvent): HTMLTableRowElement {
  const row = document.createElement('tr')
  const observed = document.createElement('time')
  observed.dateTime = event.observedAt
  observed.title = event.observedAt
  observed.textContent = clock.format(new Date(event.observedAt))
  row.insertCell().append(observed)

  const source = document.createElement('span')
  source.className = 'event-source'
  source.textContent = 'Live'
  row.insertCell().append(source)
  const title = row.insertCell()
  const details = row.insertCell()
  if (event.type === 'system.ready') {
    title.textContent = 'System ready'
    details.textContent = 'Waiting for external coordinates'
    return row
  }

  if (event.type === 'worker.position_observed' || event.type === 'worker.position_fused') {
    title.textContent = `${workerLabel(event.workerId)} ${event.type === 'worker.position_fused' ? 'fused position updated' : 'BLE position observed'}`
    details.textContent = formatPosition(event.current.position)
    return row
  }

  title.textContent = `${workerLabel(event.workerId)} ${event.type === 'worker.placed' ? 'placed' : 'moved'}`
  const current = formatPosition(event.current.position)
  details.textContent = event.previous ? `${formatPosition(event.previous.position)} → ${current}` : current
  return row
}

function addWorkerRow(list: HTMLElement, id: WorkerId, details: ReturnType<typeof createWorkerDetails>) {
  const row = document.createElement('li')
  row.dataset.id = id
  const button = document.createElement('button')
  button.type = 'button'
  button.className = 'worker-toggle'
  const symbol = document.createElement('span')
  symbol.className = 'entity-symbol'
  symbol.setAttribute('aria-hidden', 'true')
  symbol.textContent = id.slice(-1).toUpperCase()

  const copy = document.createElement('span')
  copy.className = 'entity-copy'
  const title = document.createElement('span')
  title.className = 'entity-name'
  title.textContent = workerLabel(id)
  const state = document.createElement('span')
  state.className = 'entity-state'
  const status = document.createElement('span')
  const observed = document.createElement('time')
  observed.hidden = true
  state.append(status, observed)
  copy.append(title, state)
  button.append(symbol, copy)
  row.append(button)
  list.append(row)

  const wearableId = id.replace('-', '_').toUpperCase()
  const updateDetails = details.bind(button, workerLabel(id), wearableId)

  return (sample: PositionSample | null, live: LivePositionView | undefined, telemetry?: TelemetrySnapshot) => {
    const worker = telemetry?.workers.find((item) => item.workerId === wearableId)
    const tracking = isTracking(worker, telemetry)
    row.dataset.tracking = String(tracking)
    const stamp = live?.observedAt ?? sample?.observedAt ?? worker?.imu?.unix_ms ?? worker?.receivedAt
    const at = stamp === undefined ? null : new Date(stamp)
    status.textContent = tracking ? 'Tracking' : worker ? 'Last seen' : at ? 'Observed' : 'Awaiting data'
    observed.hidden = !at
    if (at) {
      observed.dateTime = observed.title = at.toISOString()
      observed.textContent = trackingClock.format(at)
    }
    updateDetails({ sample, live, worker, telemetry })
  }
}

export function createDashboard() {
  const coordinateReference = element('coordinate-reference')
  const workerCount = element('worker-count')
  const eventCount = element('event-count')
  const events = element('events')
  const workers = element('workers')
  const details = createWorkerDetails(element('worker-details'))
  const workerRows = WORKER_IDS.map((id) => addWorkerRow(workers, id, details))
  renderAnchorLocations(element('anchor-locations'))
  let previousEvents: WorkerSnapshot['events'] | undefined

  function render(snapshot: WorkerSnapshot, livePosition: LivePositionView, telemetry?: TelemetrySnapshot) {
    const { events: log } = snapshot
    let positionedWorkers = 0
    WORKER_IDS.forEach((id, index) => {
      const position = id === 'worker-a' ? livePosition : undefined
      const sample = position?.sample ?? snapshot.workers[id].position
      workerRows[index](sample, position, telemetry)
      if (sample) positionedWorkers++
    })

    const { minX, maxX, minY, maxY } = livePosition.workspaceBounds
    coordinateReference.textContent = `Origin (${minX}, ${minY}) · Surveyed bounds X ${minX}–${maxX} m · Y ${minY}–${maxY} m`
    workerCount.textContent = `${positionedWorkers} / ${WORKER_IDS.length}`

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

  return render
}
