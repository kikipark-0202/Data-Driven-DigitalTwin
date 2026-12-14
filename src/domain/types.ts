export const WORKER_IDS = ['worker-a', 'worker-b', 'worker-c'] as const
export const TASK_IDS = ['task-1', 'task-2', 'task-3', 'task-4'] as const

export type WorkerId = typeof WORKER_IDS[number]
export type TaskId = typeof TASK_IDS[number]
export type AssetId = `asset-${TaskId}`
export type Mode = 'live' | 'simulation'

export interface PhysicalPosition {
  readonly x: number
  readonly y: number
}

export interface PositionInput {
  readonly position: PhysicalPosition
  readonly observedAt: string
}

export type PositionSample = PositionInput

export type BlePositioningModel = 'model_a' | 'model_b'
export type PositioningModel = BlePositioningModel | 'model_f'

export interface BlePositionObservation extends PositionSample {
  readonly model: BlePositioningModel
  readonly streamId?: string
  readonly evaluationTimestampMs: number
  readonly valid: true
  readonly freshUntilMs: number
  readonly observationAgesMs: Readonly<Record<string, number>>
  readonly observationWindowMs: number
  readonly outsideWorkspace: boolean
  readonly onWorkspaceBoundary: boolean | null
  readonly rangeRmseM: number | null
  readonly rangeResidualsM: Readonly<Record<string, number>>
}

export interface FusedPositionObservation extends PositionSample {
  readonly streamId: string
  readonly updatedAtMs: number
  readonly onWorkspaceBoundary: boolean
}

export interface WorkerState {
  readonly id: WorkerId
  readonly position: PositionSample | null
  readonly trajectory: readonly PositionSample[]
  readonly bleObservation: BlePositionObservation | null
  readonly fusedObservation: FusedPositionObservation | null
  readonly motionState: 'UNKNOWN' | null
}

export interface AssetPositionChange {
  readonly previous: PositionSample | null
  readonly current: PositionSample
}

export interface AssetState {
  readonly id: AssetId
  readonly taskId: TaskId
  readonly position: PositionSample | null
  readonly history: readonly AssetPositionChange[]
}

export type TwinEvent = Readonly<{
  sequence: number
  runId: string
  mode: Mode
  observedAt: string
} & (
  | { type: 'system.ready' }
  | { type: 'worker.placed' | 'worker.moved'; workerId: WorkerId; previous: PositionSample | null; current: PositionSample }
  | { type: 'worker.position_observed'; workerId: WorkerId; current: BlePositionObservation }
  | { type: 'worker.position_fused'; workerId: WorkerId; current: FusedPositionObservation }
  | { type: 'asset.placed' | 'asset.moved'; taskId: TaskId; assetId: AssetId; previous: PositionSample | null; current: PositionSample }
)>

export interface TwinSnapshot {
  readonly runId: string
  readonly mode: Mode
  readonly workers: Readonly<Record<WorkerId, WorkerState>>
  readonly assets: Readonly<Record<TaskId, AssetState>>
  readonly events: readonly TwinEvent[]
}

export type WorkerEvent = Exclude<TwinEvent, { type: 'asset.placed' | 'asset.moved' }>

export type WorkerSnapshot = Pick<TwinSnapshot, 'runId' | 'mode' | 'workers'> & {
  readonly events: readonly WorkerEvent[]
}

export type WriteResult =
  | { readonly ok: true; readonly changed: boolean }
  | { readonly ok: false; readonly reason: 'unknown-id' | 'invalid-input' | 'already-placed' | 'unplaced' | 'stale' }

export interface TwinSession {
  getSnapshot(): TwinSnapshot
  getAsset(taskId: TaskId): AssetState | undefined
  subscribe(listener: () => void): () => void
  updateWorker(workerId: WorkerId, input: PositionInput): WriteResult
  observeBlePosition(workerId: WorkerId, input: BlePositionObservation): WriteResult
  observeFusedPosition(workerId: WorkerId, input: FusedPositionObservation): WriteResult
  createAsset(taskId: TaskId, input: PositionInput): WriteResult
  updateAsset(taskId: TaskId, input: PositionInput): WriteResult
}
