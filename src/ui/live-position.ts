import { outsidePhysicalWorkspace, PHYSICAL_WORKSPACE } from '../domain/coordinates.ts'
import type { PhysicalWorkspaceBounds } from '../domain/coordinates.ts'
import type { BlePositionObservation, FusedPositionObservation, PositioningModel, TwinSession } from '../domain/types.ts'

const workerId = 'worker-a'
const wearableId = 'WORKER_A'
const localizationAnchors = ['DT_ANCHOR_01', 'DT_ANCHOR_02', 'DT_ANCHOR_04']
const pollIntervalMs = 1000

export type LivePositionQuality = 'inside' | 'boundary' | 'outside' | 'held' | 'stale' | 'unavailable'
export interface LivePositionView {
  readonly quality: LivePositionQuality
  readonly sample: BlePositionObservation | FusedPositionObservation | null
  readonly observedAt: string | null
  readonly selectedModel: PositioningModel
  readonly workspaceBounds: PhysicalWorkspaceBounds
  readonly imuState?: 0 | 1 | null
  readonly positionAgeMs?: number | null
  readonly decisionReason?: string
}

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined
}

function timestamp(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 && value <= 253_402_300_799_999
}

function workspaceFromApi(value: unknown, fallback: PhysicalWorkspaceBounds): PhysicalWorkspaceBounds {
  const bounds = record(value)
  const { x_min: minX, x_max: maxX, y_min: minY, y_max: maxY } = bounds ?? {}
  if (typeof minX !== 'number' || typeof maxX !== 'number' || typeof minY !== 'number' || typeof maxY !== 'number'
    || !Number.isFinite(maxX - minX) || !Number.isFinite(maxY - minY) || minX >= maxX || minY >= maxY) return fallback
  if (minX === fallback.minX && maxX === fallback.maxX && minY === fallback.minY && maxY === fallback.maxY) return fallback
  return { minX, maxX, minY, maxY }
}

function validAttempt(value: Record<string, unknown> | undefined, bounds: PhysicalWorkspaceBounds) {
  if (!value || value.worker_id !== wearableId || value.valid !== true
    || typeof value.x_m !== 'number' || !Number.isFinite(value.x_m)
    || typeof value.y_m !== 'number' || !Number.isFinite(value.y_m)
    || !timestamp(value.observation_timestamp) || !timestamp(value.evaluation_timestamp)
    || value.observation_timestamp > value.evaluation_timestamp || typeof value.outside_workspace !== 'boolean'
    || value.calibration_status !== 'PRELIMINARY') return undefined

  return {
    position: { x: value.x_m, y: value.y_m },
    observedAt: new Date(value.observation_timestamp).toISOString(),
    outsideWorkspace: value.outside_workspace || outsidePhysicalWorkspace({ x: value.x_m, y: value.y_m }, bounds),
    onWorkspaceBoundary: typeof value.on_workspace_boundary === 'boolean' ? value.on_workspace_boundary : null,
  }
}

function observationTiming(attempt: Record<string, unknown>, evaluation: number) {
  const ages = record(attempt.observation_ages_ms)
  const windowMs = attempt.observation_window_ms
  const used = attempt.anchors_used
  if (!ages || typeof windowMs !== 'number' || !Number.isSafeInteger(windowMs) || windowMs <= 0
    || !Array.isArray(used) || used.length !== localizationAnchors.length
    || !localizationAnchors.every((anchor) => used.includes(anchor))) return undefined

  const observationAgesMs: Record<string, number> = {}
  let oldestAge = 0
  for (const anchor of localizationAnchors) {
    const age = ages[anchor]
    if (typeof age !== 'number' || !Number.isSafeInteger(age) || age < 0 || age > windowMs) return undefined
    observationAgesMs[anchor] = age
    oldestAge = Math.max(oldestAge, age)
  }
  return { observationAgesMs, observationWindowMs: windowMs, freshUntilMs: evaluation + windowMs - oldestAge }
}

export function createLivePositionAdapter(session: TwinSession, onChange: () => void) {
  if (session.getSnapshot().mode !== 'live') throw new Error('Live positions require a live session')
  let selectedModel: PositioningModel = 'model_a'
  let workspaceBounds = PHYSICAL_WORKSPACE
  let view: LivePositionView = { quality: 'unavailable', sample: null, observedAt: null, selectedModel, workspaceBounds }
  let displayedSample: BlePositionObservation | null = null
  let lastObservedAt: string | null = null
  let lastEvaluation = 0
  let appliedEvaluation = 0
  let appliedModel: PositioningModel | undefined
  let appliedQuality: LivePositionQuality = 'unavailable'
  let expiresAt = 0
  let fusionStream = ''
  let fusionSeen = false
  let lastFusedUpdate = 0
  let lastRawEvaluation = 0
  let fusedSample: FusedPositionObservation | null = null

  function remember(observedAt: string) {
    if (lastObservedAt === null || observedAt > lastObservedAt) lastObservedAt = observedAt
  }

  function publish(quality: LivePositionQuality) {
    const sample = session.getSnapshot().workers[workerId].bleObservation === displayedSample ? displayedSample : null
    const observedAt = sample?.observedAt ?? lastObservedAt
    if (quality === view.quality && sample === view.sample && observedAt === view.observedAt
      && selectedModel === view.selectedModel && workspaceBounds === view.workspaceBounds) return
    view = { quality, sample, observedAt, selectedModel, workspaceBounds }
    onChange()
  }

  function unavailable(): null {
    if (selectedModel === 'model_f') {
      const quality = fusedSample ? 'stale' : 'unavailable'
      if (view.quality !== quality || view.imuState !== null || view.decisionReason !== 'connection_unavailable') {
        view = { ...view, sample: fusedSample, quality, imuState: null, decisionReason: 'connection_unavailable' }
        onChange()
      }
      return null
    }
    publish(lastObservedAt ? 'stale' : 'unavailable')
    return null
  }

  function observeRawModelB(latest: Record<string, unknown>, now: number) {
    const models = record(latest.models)
    const raw = record(models?.model_b)
    if (!raw || !timestamp(raw.evaluation_timestamp) || !timestamp(raw.reference_timestamp)
      || raw.evaluation_timestamp <= lastRawEvaluation) return
    lastRawEvaluation = raw.evaluation_timestamp
    const estimate = validAttempt(raw, workspaceBounds)
    const timing = observationTiming(raw, raw.reference_timestamp)
    if (!estimate || !timing || timing.freshUntilMs <= now) return
    const rmse = raw.range_rmse_m
    const rangeResidualsM = Object.fromEntries(Object.entries(record(raw.range_residuals_m) ?? {})
      .filter((entry): entry is [string, number] => typeof entry[1] === 'number' && Number.isFinite(entry[1])))
    session.observeBlePosition(workerId, {
      ...estimate, ...timing, streamId: fusionStream, model: 'model_b', valid: true,
      evaluationTimestampMs: raw.reference_timestamp,
      rangeRmseM: typeof rmse === 'number' && Number.isFinite(rmse) ? rmse : null, rangeResidualsM,
    })
  }

  function acceptFusion(latest: Record<string, unknown>, evaluation: number, now: number,
    receivedAt: number, requestDurationMs: number): number | null {
    const remaining = 2 * pollIntervalMs - Math.max(0, now + requestDurationMs - evaluation)
    if (remaining <= 0) return unavailable()
    observeRawModelB(latest, now)
    const imuState = latest.imu_valid === true && (latest.imu_state === 0 || latest.imu_state === 1) ? latest.imu_state : null
    const estimate = validAttempt(latest, workspaceBounds)
    const updated = latest.position_updated_timestamp
    const fresh = latest.position_status === 'fresh' && latest.position_fresh === true
    let quality: LivePositionQuality = 'unavailable'
    if (estimate && timestamp(latest.observation_timestamp) && timestamp(updated)
      && updated >= latest.observation_timestamp && updated <= evaluation && updated >= lastFusedUpdate) {
      if (updated > lastFusedUpdate) {
        const next: FusedPositionObservation = {
          position: estimate.position, observedAt: estimate.observedAt, updatedAtMs: updated, streamId: fusionStream,
          onWorkspaceBoundary: estimate.onWorkspaceBoundary === true,
        }
        if (fresh || fusionSeen) session.observeFusedPosition(workerId, next)
        fusedSample = next
        lastFusedUpdate = updated
      }
      quality = latest.position_status === 'stale' ? 'stale' : !fresh ? 'held'
        : estimate.onWorkspaceBoundary ? 'boundary' : 'inside'
    } else if (fusedSample) {
      quality = 'stale'
    }
    fusionSeen = true
    view = {
      quality, sample: fusedSample, observedAt: fusedSample?.observedAt ?? null, selectedModel, workspaceBounds, imuState,
      positionAgeMs: fusedSample ? Math.max(0, now - Date.parse(fusedSample.observedAt)) : null,
      decisionReason: typeof latest.decision_reason === 'string' ? latest.decision_reason : undefined,
    }
    onChange()
    return receivedAt + remaining
  }

  function accept(response: unknown, receivedAt: number, requestDurationMs = 0): number | null {
    const snapshot = record(response)
    const latest = record(snapshot?.latest_attempt)
    if (!latest || latest.worker_id !== wearableId || !timestamp(snapshot?.now)
      || !timestamp(latest.evaluation_timestamp)) return unavailable()
    const evaluation = latest.evaluation_timestamp
    const activeModel = snapshot.selected_model === 'model_f' ? 'model_f' : snapshot.selected_model === 'model_b' ? 'model_b' : 'model_a'
    if (activeModel === 'model_f') {
      const stream = JSON.stringify([snapshot.positioning_run_id, latest.acquisition_generation, latest.boot_id, latest.session_id])
      if (selectedModel !== 'model_f' || stream !== fusionStream) {
        fusionStream = stream
        fusionSeen = false
        fusedSample = null
        lastEvaluation = lastFusedUpdate = lastRawEvaluation = 0
      }
      if (evaluation < lastEvaluation || evaluation > snapshot.now + pollIntervalMs) return unavailable()
      lastEvaluation = evaluation
      selectedModel = activeModel
      workspaceBounds = workspaceFromApi(snapshot.workspace_bounds_m, workspaceBounds)
      return acceptFusion(latest, evaluation, snapshot.now, receivedAt, requestDurationMs)
    }
    if (selectedModel === 'model_f') lastEvaluation = 0
    if (evaluation < lastEvaluation || evaluation > snapshot.now + pollIntervalMs) return unavailable()
    lastEvaluation = evaluation
    selectedModel = activeModel
    workspaceBounds = workspaceFromApi(snapshot.workspace_bounds_m, workspaceBounds)
    const historical = validAttempt(record(snapshot.last_valid), workspaceBounds)
    if (historical) remember(historical.observedAt)

    const estimate = validAttempt(latest, workspaceBounds)
    if (!estimate) return unavailable()
    remember(estimate.observedAt)
    const timing = observationTiming(latest, evaluation)
    if (!timing) return unavailable()
    const remaining = timing.freshUntilMs - Math.max(evaluation, snapshot.now + requestDurationMs)
    if (remaining <= 0) return unavailable()

    const deadline = receivedAt + remaining
    if (evaluation !== appliedEvaluation || selectedModel !== appliedModel) {
      const rmse = latest.range_rmse_m
      const rangeResidualsM = Object.fromEntries(Object.entries(record(latest.range_residuals_m) ?? {})
        .filter((entry): entry is [string, number] => typeof entry[1] === 'number' && Number.isFinite(entry[1])))
      const result = session.observeBlePosition(workerId, {
        ...estimate, ...timing, model: selectedModel, valid: true, evaluationTimestampMs: evaluation,
        rangeRmseM: typeof rmse === 'number' && Number.isFinite(rmse) ? rmse : null, rangeResidualsM,
      })
      if (!result.ok) return unavailable()
      displayedSample = session.getSnapshot().workers[workerId].bleObservation
      appliedEvaluation = evaluation
      appliedModel = selectedModel
      appliedQuality = estimate.outsideWorkspace ? 'outside'
        : selectedModel === 'model_b' && estimate.onWorkspaceBoundary ? 'boundary' : 'inside'
      expiresAt = deadline
    } else {
      expiresAt = Math.min(expiresAt, deadline)
    }
    if (expiresAt <= receivedAt || session.getSnapshot().workers[workerId].bleObservation !== displayedSample) return unavailable()

    publish(appliedQuality)
    return expiresAt
  }

  return { accept, unavailable, getView: () => view }
}

export function pollLivePositions(
  endpoint: string, adapter: ReturnType<typeof createLivePositionAdapter>, request: typeof fetch = fetch,
) {
  let active = false
  let pending: AbortController | undefined
  let pollTimer: ReturnType<typeof setTimeout> | undefined
  let staleTimer: ReturnType<typeof setTimeout> | undefined

  async function poll() {
    if (!active || pending) return
    const controller = new AbortController()
    pending = controller
    const requestedAt = performance.now()
    try {
      const response = await request(endpoint, {
        cache: 'no-store', signal: AbortSignal.any([controller.signal, AbortSignal.timeout(3500)]),
      })
      if (!response.ok) throw new Error('Live position request failed')
      const snapshot: unknown = await response.json()
      if (active && !controller.signal.aborted) {
        clearTimeout(staleTimer)
        const receivedAt = performance.now()
        const expiresAt = adapter.accept(snapshot, receivedAt, receivedAt - requestedAt)
        if (expiresAt !== null) {
          staleTimer = setTimeout(adapter.unavailable, Math.ceil(Math.max(0, expiresAt - performance.now())))
        }
      }
    } catch {
      if (active && !controller.signal.aborted) {
        clearTimeout(staleTimer)
        adapter.unavailable()
      }
    } finally {
      pending = undefined
      if (active) pollTimer = setTimeout(() => { void poll() }, Math.max(0, pollIntervalMs - (performance.now() - requestedAt)))
    }
  }

  return (enabled: boolean) => {
    if (enabled === active) return
    active = enabled
    if (active) {
      void poll()
    } else {
      pending?.abort()
      clearTimeout(pollTimer)
      clearTimeout(staleTimer)
      adapter.unavailable()
    }
  }
}
