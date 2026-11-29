import '@fontsource-variable/inter'
import '@fontsource/jetbrains-mono/latin-400.css'
import './styles.css'
import { createTwinSession } from './domain/twin.ts'
import { TASK_IDS } from './domain/types.ts'
import type { Mode, TaskId, TwinSession } from './domain/types.ts'
import { createWorkspace } from './scene/workspace.ts'
import { createDashboard, element } from './ui/dashboard.ts'
import { bindSimulation } from './ui/simulation.ts'

interface LiveInterface extends TwinSession {
  setAssetModel(taskId: TaskId, url: string | null): Promise<boolean>
}

declare global {
  interface Window {
    digitalTwin: Readonly<LiveInterface>
  }
}

const sessions = { live: createTwinSession('live'), simulation: createTwinSession('simulation') }
let mode: Mode = 'live'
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

window.digitalTwin = Object.freeze({
  ...sessions.live,
  setAssetModel: (taskId: TaskId, url: string | null) =>
    workspace && TASK_IDS.includes(taskId) ? workspace.setAssetModel(taskId, url) : Promise.resolve(false),
})

const renderDashboard = createDashboard((next) => {
  if (next === mode) return
  mode = next
  render()
})
bindSimulation(sessions.simulation)

function render() {
  const snapshot = sessions[mode].getSnapshot()
  renderDashboard(snapshot)
  workspace?.render(snapshot)
}

for (const session of Object.values(sessions)) {
  session.subscribe(() => { if (sessions[mode] === session) render() })
}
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
