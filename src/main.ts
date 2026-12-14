import '@fontsource-variable/inter'
import '@fontsource/jetbrains-mono/latin-400.css'
import './styles.css'
import './ui/ble-map.css'
import './ui/wearable-telemetry.css'
import { createTwinSession } from './domain/twin.ts'
import type { TwinSession, TwinSnapshot, WorkerEvent, WorkerSnapshot } from './domain/types.ts'
import { createWorkspace } from './scene/workspace.ts'
import { createDashboard, element } from './ui/dashboard.ts'
import { createBleMap } from './ui/ble-map.ts'
import { createWearableTelemetry } from './ui/wearable-telemetry.ts'
import type { TelemetrySnapshot } from './ui/wearable-telemetry.ts'
import { createLivePositionAdapter, pollLivePositions } from './ui/live-position.ts'

interface LiveInterface extends Pick<TwinSession, 'subscribe' | 'updateWorker' | 'observeBlePosition' | 'observeFusedPosition'> {
  getSnapshot(): WorkerSnapshot
}

declare global {
  interface Window {
    digitalTwin: Readonly<LiveInterface>
  }
}

const liveSession = createTwinSession('live')
let telemetry: TelemetrySnapshot | undefined
const livePosition = createLivePositionAdapter(liveSession, render)
const showLivePositions = pollLivePositions(`${import.meta.env.BASE_URL}api/positions`, livePosition)
const status = element('map-status')
let workspace: ReturnType<typeof createWorkspace> | undefined
try {
  workspace = createWorkspace(element('viewport'), element('map-labels'), status)
} catch (error) {
  console.warn('Unable to start WebGL workspace', error)
  status.textContent = '3D workspace unavailable · WebGL 2 is required'
  status.hidden = false
  element('map-help').hidden = true
  document.querySelectorAll<HTMLButtonElement | HTMLSelectElement | HTMLInputElement>(
    '.view-switch button, .zoom-tools button, #map-options select, #map-options input',
  ).forEach((control) => { control.disabled = true })
}

let sourceSnapshot: TwinSnapshot | undefined
let workerSnapshot: WorkerSnapshot

function getWorkerSnapshot(): WorkerSnapshot {
  const source = liveSession.getSnapshot()
  if (source !== sourceSnapshot) {
    const { runId, mode, workers, events } = source
    const workerEvents = sourceSnapshot?.events === events ? workerSnapshot.events :
      Object.freeze(events.filter((event): event is WorkerEvent => !('taskId' in event)))
    workerSnapshot = Object.freeze({ runId, mode, workers, events: workerEvents })
    sourceSnapshot = source
  }
  return workerSnapshot
}

const { subscribe, updateWorker, observeBlePosition, observeFusedPosition } = liveSession
window.digitalTwin = Object.freeze({
  getSnapshot: getWorkerSnapshot,
  subscribe,
  updateWorker,
  observeBlePosition,
  observeFusedPosition,
})

const renderDashboard = createDashboard()
const showWearableTelemetry = createWearableTelemetry((snapshot) => {
  telemetry = snapshot
  renderDashboard(getWorkerSnapshot(), livePosition.getView(), telemetry)
})

function render() {
  const snapshot = getWorkerSnapshot()
  const position = livePosition.getView()
  renderDashboard(snapshot, position, telemetry)
  workspace?.render(snapshot, position)
}

liveSession.subscribe(render)
render()

const viewButtons = [...document.querySelectorAll<HTMLButtonElement>('.view-switch button')]
for (const button of viewButtons) {
  button.addEventListener('click', () => {
    const view = button.dataset.view === 'top' ? 'top' : 'orbit'
    workspace?.setView(view)
    for (const item of viewButtons) item.setAttribute('aria-pressed', String(item === button))
    const help = element('map-help')
    help.textContent = view === 'top' ? 'Drag to pan · Scroll to zoom' : 'Drag to orbit · Right drag to pan · Scroll to zoom'
  })
}

document.querySelector('[data-camera="in"]')?.addEventListener('click', () => workspace?.zoom(1.25))
document.querySelector('[data-camera="out"]')?.addEventListener('click', () => workspace?.zoom(0.8))
document.querySelector('[data-camera="reset"]')?.addEventListener('click', () => workspace?.reset())

const size = element<HTMLSelectElement>('grid-size')
const step = element<HTMLSelectElement>('grid-step')
function updateGrid() {
  workspace?.setGrid({ size: Number(size.value), step: Number(step.value) })
}
size.addEventListener('change', updateGrid)
step.addEventListener('change', updateGrid)
const trails = element<HTMLInputElement>('show-trails')
trails.addEventListener('change', () => workspace?.setTrails(trails.checked))

const bleMap = element('ble-data-map')
const showBleMap = createBleMap()
showWearableTelemetry(true)
showLivePositions(true)
new IntersectionObserver(([entry]) => showBleMap(entry.isIntersecting), { rootMargin: '0px 0px 160px 0px' }).observe(bleMap)
