import { TASK_IDS, WORKER_IDS } from '../domain/types.ts'
import type { TwinSession, WriteResult } from '../domain/types.ts'
import { element, formatPosition, labelFor } from './dashboard.ts'

const failure: Record<Extract<WriteResult, { ok: false }>['reason'], string> = {
  'unknown-id': 'Select a registered entity.',
  'invalid-input': 'Enter finite X and Y coordinates.',
  'already-placed': 'This task asset is already placed.',
  unplaced: 'Place this task asset first.',
  stale: 'The observation is older than the current position.',
}

export function bindSimulation(session: TwinSession) {
  const form = element<HTMLFormElement>('simulation-form')
  const select = element<HTMLSelectElement>('sim-entity')
  const x = element<HTMLInputElement>('sim-x')
  const y = element<HTMLInputElement>('sim-y')
  const action = element<HTMLButtonElement>('sim-action')
  const feedback = element('sim-feedback')

  for (const [label, ids] of [['Workers', WORKER_IDS], ['Task assets', TASK_IDS]] as const) {
    const group = document.createElement('optgroup')
    group.label = label
    for (const id of ids) group.append(new Option(labelFor(id), id))
    select.append(group)
  }

  function selection() {
    const workerId = WORKER_IDS.find((id) => id === select.value)
    if (workerId) {
      return { type: 'worker', id: workerId, placed: Boolean(session.getSnapshot().workers[workerId].position) } as const
    }
    const taskId = TASK_IDS.find((id) => id === select.value)
    if (taskId) return { type: 'asset', id: taskId, placed: Boolean(session.getAsset(taskId)?.position) } as const
    return undefined
  }

  function refresh() {
    const entity = selection()
    action.disabled = !entity
    if (entity) action.textContent = `${entity.placed ? 'Update' : 'Place'} ${entity.type}`
  }

  select.addEventListener('change', () => {
    feedback.hidden = true
    refresh()
  })
  form.addEventListener('submit', (event) => {
    event.preventDefault()
    if (form.closest('[hidden]')) return
    const entity = selection()
    if (!entity) return

    const position = { x: x.valueAsNumber, y: y.valueAsNumber }
    const input = { position, observedAt: new Date().toISOString() }
    let result: WriteResult
    if (entity.type === 'worker') {
      result = session.updateWorker(entity.id, input)
    } else {
      result = entity.placed ? session.updateAsset(entity.id, input) : session.createAsset(entity.id, input)
    }

    feedback.textContent = result.ok ? `${labelFor(entity.id)} ${result.changed ? 'at' : 'remains at'} ${formatPosition(position)}.` : failure[result.reason]
    feedback.dataset.status = result.ok ? 'success' : 'error'
    feedback.hidden = false
    refresh()
  })
  refresh()
}
