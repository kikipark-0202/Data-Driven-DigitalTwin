import assert from 'node:assert/strict'
import { setTimeout as wait } from 'node:timers/promises'
import { test } from 'node:test'
import { createTwinSession } from '../src/domain/twin.ts'
import { PHYSICAL_WORKSPACE, toWorld } from '../src/domain/coordinates.ts'
import { createLivePositionAdapter, pollLivePositions } from '../src/ui/live-position.ts'

const epoch = Date.parse('2026-12-14T04:00:00.000Z')
const anchors = ['DT_ANCHOR_01', 'DT_ANCHOR_02', 'DT_ANCHOR_04']

function response(changes: Record<string, unknown> = {}, now = epoch + 100) {
  return {
    now,
    latest_attempt: {
      worker_id: 'WORKER_A', boot_id: 'boot', session_id: 'session', valid: true,
      x_m: 2.25, y_m: 1.5, outside_workspace: false, observation_timestamp: epoch - 500,
      evaluation_timestamp: epoch, observation_window_ms: 3000, calibration_status: 'PRELIMINARY',
      anchors_used: anchors,
      observation_ages_ms: { DT_ANCHOR_01: 500, DT_ANCHOR_02: 800, DT_ANCHOR_04: 900 },
      range_rmse_m: 0.125,
      range_residuals_m: { DT_ANCHOR_01: -0.25, DT_ANCHOR_02: 0.01, DT_ANCHOR_04: 0.05 },
      ...changes,
    },
    last_valid: null,
  }
}

function fusionResponse(changes: Record<string, unknown> = {}, now = epoch + 100) {
  const raw = response().latest_attempt
  const value = response({
    x_m: 3.5, y_m: 2, observation_timestamp: epoch - 1500, position_updated_timestamp: epoch - 50,
    position_status: 'fresh', position_fresh: true, on_workspace_boundary: true, acquisition_generation: 2,
    imu_state: 0, imu_valid: true, decision: 'update', decision_reason: 'plausible_ble_during_non_stationary',
    models: { model_b: { ...raw, reference_timestamp: epoch - 1250, observation_timestamp: epoch - 1750 } },
    ...changes,
  }, now)
  return { ...value, selected_model: 'model_f', positioning_run_id: 'test-fusion-server' }
}

test('a real fused-position update and a raw BLE observation create separate events and no movement', () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  adapter.accept(fusionResponse(), 100)
  const view = adapter.getView()
  assert.equal(view.imuState, 0)
  assert.equal(view.quality, 'boundary')
  assert.deepEqual(toWorld(view.sample!.position), [3.5, 0, -2])
  const first = live.getSnapshot()
  assert.deepEqual(first.events.map(({ type }) => type), ['system.ready', 'worker.position_observed', 'worker.position_fused'])
  const held = fusionResponse({
    evaluation_timestamp: epoch + 1000, position_status: 'held', position_fresh: false, imu_state: 1,
  }, epoch + 1020)
  adapter.accept(held, 1100)
  assert.equal(adapter.getView().quality, 'held')
  assert.equal(adapter.getView().imuState, 1)
  assert.equal(adapter.getView().observedAt, view.observedAt)
  assert.equal(live.getSnapshot(), first)
  adapter.accept(fusionResponse({
    evaluation_timestamp: epoch + 4000, position_status: 'stale', position_fresh: false, imu_state: null, imu_valid: false,
  }, epoch + 4020), 4100)
  assert.equal(adapter.getView().quality, 'stale')
  assert.equal(adapter.getView().imuState, null)
  assert.equal(adapter.getView().observedAt, view.observedAt)
  assert.equal(live.getSnapshot().workers['worker-a'].trajectory.length, 0)
  assert.equal(live.getSnapshot().workers['worker-a'].motionState, 'UNKNOWN')
})

test('historic fusion hydrates the marker and a new streamed update after a hold is reported once', () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  adapter.accept(fusionResponse({ position_status: 'held', position_fresh: false }), 100)
  assert.equal(adapter.getView().quality, 'held')
  assert.equal(live.getSnapshot().workers['worker-a'].fusedObservation, null)
  const next = fusionResponse({
    x_m: 4, observation_timestamp: epoch - 500, position_updated_timestamp: epoch + 950,
    evaluation_timestamp: epoch + 1000, position_status: 'held', position_fresh: false,
  }, epoch + 1010)
  adapter.accept(next, 1100)
  adapter.accept(next, 1200)
  assert.deepEqual(adapter.getView().sample?.position, { x: 4, y: 2 })
  assert.equal(live.getSnapshot().events.filter(e => e.type === 'worker.position_fused').length, 1)
  adapter.accept(fusionResponse({
    valid: false, x_m: null, y_m: null, acquisition_generation: 3, boot_id: 'new-boot',
    position_status: 'unavailable', position_fresh: false, imu_valid: false,
  }), 1300)
  assert.equal(adapter.getView().sample, null)
  assert.equal(adapter.getView().quality, 'unavailable')
  const simulation = createTwinSession('simulation')
  const fused = live.getSnapshot().workers['worker-a'].fusedObservation!
  assert.deepEqual(simulation.observeFusedPosition('worker-a', fused), { ok: false, reason: 'invalid-input' })
})

test('fresh WORKER_A estimates preserve acquisition time and use the existing XY-to-XZ mapping', () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  assert.equal(adapter.accept(response(), 100), 2100)
  assert.equal(adapter.getView().quality, 'inside')
  const worker = live.getSnapshot().workers['worker-a']
  assert.deepEqual(worker.bleObservation, {
    position: { x: 2.25, y: 1.5 }, observedAt: new Date(epoch - 500).toISOString(), model: 'model_a',
    evaluationTimestampMs: epoch, valid: true, freshUntilMs: epoch + 2100, observationWindowMs: 3000,
    observationAgesMs: { DT_ANCHOR_01: 500, DT_ANCHOR_02: 800, DT_ANCHOR_04: 900 },
    outsideWorkspace: false, onWorkspaceBoundary: null, rangeRmseM: 0.125,
    rangeResidualsM: { DT_ANCHOR_01: -0.25, DT_ANCHOR_02: 0.01, DT_ANCHOR_04: 0.05 },
  })
  assert.deepEqual(toWorld(worker.bleObservation!.position), [2.25, 0, -1.5])
  assert.equal(worker.position, null)
  assert.deepEqual(worker.trajectory, [])
  assert.equal(worker.motionState, 'UNKNOWN')
  assert.equal(live.getSnapshot().events.at(-1)?.type, 'worker.position_observed')
  assert.equal(live.getSnapshot().workers['worker-b'].bleObservation, null)
  assert.equal(live.getSnapshot().workers['worker-b'].position, null)
  assert.equal(live.getSnapshot().assets['task-1'].position, null)
})

test('outside estimates preserve coordinates and repeated replies do not duplicate observations', () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  const outside = response({ x_m: 9.125, y_m: -0.45, outside_workspace: true })
  adapter.accept(outside, 100)
  const snapshot = live.getSnapshot()
  assert.equal(adapter.getView().quality, 'outside')
  assert.deepEqual(snapshot.workers['worker-a'].bleObservation?.position, { x: 9.125, y: -0.45 })
  assert.equal(adapter.accept(outside, 500), 2100)
  assert.equal(live.getSnapshot(), snapshot)
  assert.deepEqual(snapshot.workers['worker-a'].trajectory, [])
  assert.equal(snapshot.events.length, 2)
})

test('invalid and expired responses retain the displayed sample and never append movement', () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  adapter.accept(response(), 100)
  const snapshot = live.getSnapshot()
  const original = snapshot.workers['worker-a'].bleObservation
  const invalid = response({ valid: false, x_m: null, y_m: null, evaluation_timestamp: epoch + 1000,
    observation_timestamp: null }, epoch + 1100)
  assert.equal(adapter.accept(invalid, 1100), null)
  assert.equal(adapter.getView().quality, 'stale')
  assert.equal(adapter.getView().sample, original)
  assert.equal(adapter.getView().observedAt, original?.observedAt)
  assert.equal(live.getSnapshot(), snapshot)

  const expired = response({ x_m: 7, evaluation_timestamp: epoch + 2000,
    observation_ages_ms: { DT_ANCHOR_01: 2500, DT_ANCHOR_02: 2900, DT_ANCHOR_04: 2950 } }, epoch + 2100)
  assert.equal(adapter.accept(expired, 2100), null)
  assert.equal(adapter.getView().sample, original)
  assert.equal(live.getSnapshot(), snapshot)
})

test('server history on a fresh page is reported as stale without placing a historical marker', () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  const history = response().latest_attempt
  const unavailable = response({ valid: false, observation_timestamp: null, x_m: null, y_m: null })
  adapter.accept(unavailable, 100)
  assert.equal(adapter.getView().quality, 'unavailable')
  adapter.accept({ ...unavailable, last_valid: history }, 1100)
  assert.deepEqual(adapter.getView(), {
    quality: 'stale', sample: null, observedAt: new Date(epoch - 500).toISOString(),
    selectedModel: 'model_a', workspaceBounds: PHYSICAL_WORKSPACE,
  })
  assert.deepEqual(live.getSnapshot().workers['worker-a'].trajectory, [])
})

test('old replies, malformed coordinates, and other workers do not overwrite live state', () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  adapter.accept(response({ evaluation_timestamp: epoch + 1000 }, epoch + 1100), 1100)
  const snapshot = live.getSnapshot()
  adapter.accept(response({ x_m: 7 }), 1200)
  adapter.accept(response({ worker_id: 'WORKER_B', x_m: 7 }), 1300)
  adapter.accept(response({ x_m: '7', evaluation_timestamp: epoch + 2000 }, epoch + 2100), 2100)
  assert.equal(live.getSnapshot(), snapshot)
})

test('the adapter only writes to a live session and simulation state stays independent', () => {
  const live = createTwinSession('live')
  const simulation = createTwinSession('simulation')
  simulation.updateWorker('worker-a', { position: { x: 7, y: 3 }, observedAt: new Date(epoch).toISOString() })
  simulation.updateWorker('worker-a', { position: { x: 6, y: 2 }, observedAt: new Date(epoch + 1000).toISOString() })
  const manual = simulation.getSnapshot()
  const adapter = createLivePositionAdapter(live, () => {})
  adapter.accept(response(), 100)
  assert.throws(() => createLivePositionAdapter(simulation, () => {}), /live session/)
  assert.equal(simulation.getSnapshot(), manual)
  assert.deepEqual(manual.events.map(event => event.type), ['system.ready', 'worker.placed', 'worker.moved'])
  assert.equal(manual.workers['worker-a'].trajectory.length, 2)
  assert.equal(manual.workers['worker-a'].bleObservation, null)
  assert.deepEqual(live.getSnapshot().workers['worker-a'].bleObservation?.position, { x: 2.25, y: 1.5 })
})

test('the selected bounded estimate uses API workspace bounds and preserves boundary quality', () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  const bounded = {
    ...response({
      x_m: 9.5, y_m: 2, on_workspace_boundary: true,
      models: { model_a: { valid: true, x_m: 11.5, y_m: 3.25 } },
    }),
    selected_model: 'model_b',
    workspace_bounds_m: { x_min: 1.5, x_max: 9.5, y_min: 0, y_max: 2 },
  }
  adapter.accept(bounded, 100)
  const worker = live.getSnapshot().workers['worker-a']
  assert.equal(adapter.getView().selectedModel, 'model_b')
  assert.equal(adapter.getView().quality, 'boundary')
  assert.deepEqual(adapter.getView().workspaceBounds, { minX: 1.5, maxX: 9.5, minY: 0, maxY: 2 })
  assert.deepEqual(toWorld(worker.bleObservation!.position), [9.5, 0, -2])
  assert.equal(worker.bleObservation?.onWorkspaceBoundary, true)
  adapter.accept(bounded, 500)
  assert.deepEqual(worker.trajectory, [])
  assert.equal(live.getSnapshot().workers['worker-a'], worker)

  adapter.accept({ ...bounded, now: epoch + 1100, last_valid: bounded.latest_attempt, latest_attempt: {
    ...bounded.latest_attempt, valid: false, x_m: null, y_m: null, evaluation_timestamp: epoch + 1000,
    observation_timestamp: null,
  } }, 1100)
  assert.equal(adapter.getView().quality, 'stale')
  assert.equal(adapter.getView().observedAt, worker.bleObservation?.observedAt)
  assert.equal(live.getSnapshot().workers['worker-a'], worker)
})

test('changed BLE coordinates and new observations at the same coordinates only emit observation events', () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  adapter.accept(response(), 100)
  adapter.accept(response({
    x_m: 7.5, y_m: 0, evaluation_timestamp: epoch + 1000, observation_timestamp: epoch + 500,
  }, epoch + 1100), 1100)
  adapter.accept(response({
    x_m: 7.5, y_m: 0, evaluation_timestamp: epoch + 2000, observation_timestamp: epoch + 1500,
  }, epoch + 2100), 2100)

  const { events, workers } = live.getSnapshot()
  assert.deepEqual(events.map(event => event.type), ['system.ready', ...Array(3).fill('worker.position_observed')])
  const last = events.at(-1)
  assert.equal(last?.type, 'worker.position_observed')
  assert.equal(last.current, workers['worker-a'].bleObservation)
  assert.equal(last.observedAt, new Date(epoch + 1500).toISOString())
  assert.equal(workers['worker-a'].position, null)
  assert.deepEqual(workers['worker-a'].trajectory, [])
  assert.equal(workers['worker-a'].motionState, 'UNKNOWN')
})

test('an in-flight poll cannot overlap a new poll when Live is toggled off and on', async () => {
  const live = createTwinSession('live')
  const adapter = createLivePositionAdapter(live, () => {})
  let calls = 0
  let resolveFirst: (response: Response) => void = () => {}
  const request: typeof fetch = () => new Promise<Response>((resolve) => {
    if (++calls === 1) resolveFirst = resolve
  })
  const enable = pollLivePositions('/api/positions', adapter, request)
  try {
    enable(true)
    enable(false)
    enable(true)
    assert.equal(calls, 1)
    resolveFirst(Response.json(response()))
    await wait(1100)
    assert.equal(calls, 2)
    assert.equal(live.getSnapshot().workers['worker-a'].bleObservation, null)
  } finally {
    enable(false)
  }
})
