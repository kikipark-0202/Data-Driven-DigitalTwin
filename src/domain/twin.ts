import { TASK_IDS, WORKER_IDS } from './types.ts'
import type {
  AssetPositionChange, AssetState, BlePositionObservation, FusedPositionObservation, Mode, PhysicalPosition, PositionInput, PositionSample,
  TaskId, TwinEvent, TwinSession, TwinSnapshot, WorkerId, WorkerState, WriteResult,
} from './types.ts'

type EventDetails =
  | { type: 'worker.placed' | 'worker.moved'; workerId: WorkerId; previous: PositionSample | null; current: PositionSample }
  | { type: 'worker.position_observed'; workerId: WorkerId; current: BlePositionObservation }
  | { type: 'worker.position_fused'; workerId: WorkerId; current: FusedPositionObservation }
  | { type: 'asset.placed' | 'asset.moved'; taskId: TaskId; assetId: AssetState['id']; previous: PositionSample | null; current: PositionSample }

function readSample(input: PositionInput): PositionSample | null {
  const { position, observedAt } = input ?? {}
  if (!position || !Number.isFinite(position.x) || !Number.isFinite(position.y)) return null
  if (typeof observedAt !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(observedAt)) return null
  const time = Date.parse(observedAt)
  if (!Number.isFinite(time)) return null
  return Object.freeze({
    position: Object.freeze({ x: position.x, y: position.y }),
    observedAt: new Date(time).toISOString(),
  })
}

function samePosition(a: PhysicalPosition, b: PhysicalPosition): boolean {
  return a.x === b.x && a.y === b.y
}

function makeRegistry<Id extends string, State>(ids: readonly Id[], create: (id: Id) => State) {
  const registry = {} as Record<Id, State>
  for (const id of ids) registry[id] = create(id)
  return Object.freeze(registry)
}

export function createTwinSession(mode: Mode, runId = crypto.randomUUID()): TwinSession {
  const workers = makeRegistry(WORKER_IDS, (id): WorkerState => Object.freeze({
    id, position: null, trajectory: Object.freeze([]), bleObservation: null, fusedObservation: null,
    motionState: mode === 'live' ? 'UNKNOWN' : null,
  }))
  const assets = makeRegistry(TASK_IDS, (taskId): AssetState => Object.freeze({
    id: `asset-${taskId}`, taskId, position: null, history: Object.freeze([]),
  }))
  const ready: TwinEvent = Object.freeze({
    sequence: 1, runId, mode, type: 'system.ready', observedAt: new Date().toISOString(),
  })
  let snapshot: TwinSnapshot = Object.freeze({
    mode, runId, workers, assets, events: Object.freeze([ready]),
  })
  const listeners = new Set<() => void>()

  function publish(next: TwinSnapshot, details?: EventDetails): WriteResult {
    const events = details ? Object.freeze([...next.events, Object.freeze({
      ...details, sequence: next.events.length + 1, runId, mode, observedAt: details.current.observedAt,
    })]) : next.events
    snapshot = Object.freeze({ ...next, events })
    listeners.forEach((listener) => listener())
    return { ok: true, changed: Boolean(details) }
  }

  function updateWorker(workerId: WorkerId, input: PositionInput): WriteResult {
    if (!WORKER_IDS.includes(workerId)) return { ok: false, reason: 'unknown-id' }
    const sample = readSample(input)
    if (!sample) return { ok: false, reason: 'invalid-input' }
    const worker = snapshot.workers[workerId]
    const previous = worker.position
    if (previous && sample.observedAt < previous.observedAt) return { ok: false, reason: 'stale' }

    const changed = !previous || !samePosition(previous.position, sample.position)
    if (!changed && previous.observedAt === sample.observedAt) return { ok: true, changed: false }
    const nextWorker = Object.freeze({
      ...worker, position: sample,
      trajectory: changed ? Object.freeze([...worker.trajectory, sample]) : worker.trajectory,
    })
    const details = changed ? {
      type: previous ? 'worker.moved' as const : 'worker.placed' as const,
      workerId, previous, current: sample,
    } : undefined
    return publish({ ...snapshot, workers: Object.freeze({ ...snapshot.workers, [workerId]: nextWorker }) }, details)
  }

  function observeBlePosition(workerId: WorkerId, input: BlePositionObservation): WriteResult {
    if (!WORKER_IDS.includes(workerId)) return { ok: false, reason: 'unknown-id' }
    const sample = readSample(input)
    if (mode !== 'live' || !sample || input.valid !== true || !Number.isSafeInteger(input.evaluationTimestampMs)
      || input.evaluationTimestampMs < Date.parse(sample.observedAt) || !Number.isFinite(input.freshUntilMs)
      || input.freshUntilMs <= input.evaluationTimestampMs) return { ok: false, reason: 'invalid-input' }

    const worker = snapshot.workers[workerId]
    const previous = worker.bleObservation?.streamId === input.streamId ? worker.bleObservation : null
    if (previous && (sample.observedAt < previous.observedAt
      || input.evaluationTimestampMs < previous.evaluationTimestampMs)) return { ok: false, reason: 'stale' }
    if (previous?.evaluationTimestampMs === input.evaluationTimestampMs && previous.model === input.model) {
      return { ok: true, changed: false }
    }

    const observation = Object.freeze({
      ...input, ...sample,
      observationAgesMs: Object.freeze({ ...input.observationAgesMs }),
      rangeResidualsM: Object.freeze({ ...input.rangeResidualsM }),
    })
    const nextWorker = Object.freeze({ ...worker, bleObservation: observation })
    return publish({ ...snapshot, workers: Object.freeze({ ...snapshot.workers, [workerId]: nextWorker }) },
      { type: 'worker.position_observed', workerId, current: observation })
  }

  function observeFusedPosition(workerId: WorkerId, input: FusedPositionObservation): WriteResult {
    if (!WORKER_IDS.includes(workerId)) return { ok: false, reason: 'unknown-id' }
    const sample = readSample(input)
    if (mode !== 'live' || !sample || !input.streamId || !Number.isSafeInteger(input.updatedAtMs)
      || input.updatedAtMs < Date.parse(sample.observedAt)) return { ok: false, reason: 'invalid-input' }
    const worker = snapshot.workers[workerId]
    const previous = worker.fusedObservation
    if (previous?.streamId === input.streamId) {
      if (input.updatedAtMs < previous.updatedAtMs || sample.observedAt < previous.observedAt) return { ok: false, reason: 'stale' }
      if (input.updatedAtMs === previous.updatedAtMs) return { ok: true, changed: false }
    }
    const observation = Object.freeze({ ...input, ...sample })
    const nextWorker = Object.freeze({ ...worker, fusedObservation: observation })
    return publish({ ...snapshot, workers: Object.freeze({ ...snapshot.workers, [workerId]: nextWorker }) },
      { type: 'worker.position_fused', workerId, current: observation })
  }

  function writeAsset(taskId: TaskId, input: PositionInput, operation: 'create' | 'update'): WriteResult {
    if (!TASK_IDS.includes(taskId)) return { ok: false, reason: 'unknown-id' }
    const sample = readSample(input)
    if (!sample) return { ok: false, reason: 'invalid-input' }
    const asset = snapshot.assets[taskId]
    const previous = asset.position
    if (operation === 'create' && previous) return { ok: false, reason: 'already-placed' }
    if (operation === 'update' && !previous) return { ok: false, reason: 'unplaced' }
    if (previous && sample.observedAt < previous.observedAt) return { ok: false, reason: 'stale' }

    const changed = !previous || !samePosition(previous.position, sample.position)
    if (!changed && previous.observedAt === sample.observedAt) return { ok: true, changed: false }
    const change: AssetPositionChange = Object.freeze({ previous, current: sample })
    const nextAsset = Object.freeze({
      ...asset, position: sample,
      history: changed ? Object.freeze([...asset.history, change]) : asset.history,
    })
    const details = changed ? {
      type: previous ? 'asset.moved' as const : 'asset.placed' as const,
      taskId, assetId: asset.id, ...change,
    } : undefined
    return publish({ ...snapshot, assets: Object.freeze({ ...snapshot.assets, [taskId]: nextAsset }) }, details)
  }

  return {
    getSnapshot: () => snapshot,
    getAsset: (taskId) => TASK_IDS.includes(taskId) ? snapshot.assets[taskId] : undefined,
    subscribe(listener) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
    updateWorker,
    observeBlePosition,
    observeFusedPosition,
    createAsset: (taskId, input) => writeAsset(taskId, input, 'create'),
    updateAsset: (taskId, input) => writeAsset(taskId, input, 'update'),
  }
}
