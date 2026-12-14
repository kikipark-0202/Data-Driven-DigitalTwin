import assert from 'node:assert/strict'
import { test } from 'node:test'
import { toWorld } from '../src/domain/coordinates.ts'
import { createTwinSession } from '../src/domain/twin.ts'
import { TASK_IDS, WORKER_IDS } from '../src/domain/types.ts'
import type { PositionInput, TaskId, WorkerId } from '../src/domain/types.ts'

const first = '2026-11-28T01:00:00.000Z'
const second = '2026-11-28T01:00:01.000Z'
const third = '2026-11-28T01:00:02.000Z'
const at = (x: number, y: number, observedAt = first): PositionInput => ({ position: { x, y }, observedAt })

test('live starts with three unpositioned workers and four undiscovered assets', () => {
  const live = createTwinSession('live', 'live-run').getSnapshot()
  assert.deepEqual(Object.keys(live.workers), WORKER_IDS)
  assert.deepEqual(Object.keys(live.assets), TASK_IDS)
  for (const worker of Object.values(live.workers)) {
    assert.equal(worker.position, null)
    assert.deepEqual(worker.trajectory, [])
  }
  for (const asset of Object.values(live.assets)) {
    assert.equal(asset.position, null)
    assert.deepEqual(asset.history, [])
  }
  assert.deepEqual(live.events.map(({ type, mode, runId }) => ({ type, mode, runId })), [
    { type: 'system.ready', mode: 'live', runId: 'live-run' },
  ])
})

test('physical +Y maps to scene −Z while preserving meter units and elevation', () => {
  assert.deepEqual(toWorld({ x: -2.5, y: 7.25 }), [-2.5, 0, -7.25])
  assert.deepEqual(toWorld({ x: 3, y: -5 }, 0.03), [3, 0.03, 5])
})

test('external coordinates place and move independent workers and record trajectories', () => {
  const live = createTwinSession('live')
  let notifications = 0
  const unsubscribe = live.subscribe(() => { notifications++ })
  assert.deepEqual(live.updateWorker('worker-a', at(-2, 4)), { ok: true, changed: true })
  assert.deepEqual(live.updateWorker('worker-b', at(3, 3)), { ok: true, changed: true })
  assert.deepEqual(live.updateWorker('worker-c', at(6, 0)), { ok: true, changed: true })
  assert.deepEqual(live.updateWorker('worker-a', at(-1, 5, second)), { ok: true, changed: true })
  unsubscribe()
  assert.deepEqual(live.updateWorker('worker-a', at(-1, 5, third)), { ok: true, changed: false })
  assert.equal(notifications, 4)

  const { workers, events } = live.getSnapshot()
  assert.deepEqual(workers['worker-a'].position, at(-1, 5, third))
  assert.deepEqual(workers['worker-a'].trajectory, [at(-2, 4), at(-1, 5, second)])
  assert.deepEqual(workers['worker-b'].position, at(3, 3))
  assert.deepEqual(workers['worker-c'].position, at(6, 0))
  assert.deepEqual(events.slice(1).map((event) => event.type), [
    'worker.placed', 'worker.placed', 'worker.placed', 'worker.moved',
  ])
})

test('task creation, repositioning and history preserve one stable asset ID', () => {
  const live = createTwinSession('live')
  assert.deepEqual(live.updateAsset('task-2', at(1, 2)), { ok: false, reason: 'unplaced' })
  assert.deepEqual(live.createAsset('task-2', at(1, 2)), { ok: true, changed: true })
  assert.deepEqual(live.createAsset('task-2', at(3, 4, second)), { ok: false, reason: 'already-placed' })
  assert.deepEqual(live.updateAsset('task-2', at(-3, 8, second)), { ok: true, changed: true })
  assert.deepEqual(live.updateAsset('task-2', at(-3, 8, third)), { ok: true, changed: false })
  assert.deepEqual(live.getAsset('task-2'), {
    taskId: 'task-2', id: 'asset-task-2', position: at(-3, 8, third), history: [
      { previous: null, current: at(1, 2) },
      { previous: at(1, 2), current: at(-3, 8, second) },
    ],
  })
  const snapshot = live.getSnapshot()
  assert.equal(Object.values(snapshot.assets).filter(({ position }) => position).length, 1)
  assert.deepEqual(snapshot.events.at(-1), {
    type: 'asset.moved', assetId: 'asset-task-2', taskId: 'task-2',
    previous: at(1, 2), current: at(-3, 8, second), observedAt: second,
    sequence: 3, runId: snapshot.runId, mode: 'live',
  })
})

test('stale and malformed observations leave current state and events unchanged', () => {
  const live = createTwinSession('live')
  live.updateWorker('worker-a', at(3, 3, second))
  live.createAsset('task-1', at(4, 4, second))
  const snapshot = live.getSnapshot()
  assert.deepEqual(live.updateWorker('worker-a', at(0, 0)), { ok: false, reason: 'stale' })
  assert.deepEqual(live.updateAsset('task-1', at(0, 0)), { ok: false, reason: 'stale' })
  assert.deepEqual(live.updateWorker('worker-a', at(NaN, 0)), { ok: false, reason: 'invalid-input' })
  assert.deepEqual(live.createAsset('task-2', at(0, 0, '2026-11-28')), { ok: false, reason: 'invalid-input' })
  assert.deepEqual(live.updateWorker('worker-d' as WorkerId, at(0, 0)), { ok: false, reason: 'unknown-id' })
  assert.deepEqual(live.createAsset('task-5' as TaskId, at(0, 0)), { ok: false, reason: 'unknown-id' })
  assert.equal(live.getSnapshot(), snapshot)
})

test('live inputs and manual simulation use the same operations on isolated sessions', () => {
  const live = createTwinSession('live')
  const simulation = createTwinSession('simulation')
  simulation.updateWorker('worker-a', at(4, 5, '2026-11-28T10:00:00+09:00'))
  simulation.createAsset('task-2', at(2, 6))
  live.updateWorker('worker-b', at(8, 9))
  assert.equal(live.getSnapshot().workers['worker-a'].position, null)
  assert.equal(live.getAsset('task-2')?.position, null)
  assert.equal(simulation.getSnapshot().workers['worker-b'].position, null)
  assert.deepEqual(simulation.getSnapshot().workers['worker-a'].position, at(4, 5))
  assert.ok(live.getSnapshot().events.every(({ mode }) => mode === 'live'))
  assert.ok(simulation.getSnapshot().events.every(({ mode }) => mode === 'simulation'))
  assert.notEqual(live.getSnapshot().runId, simulation.getSnapshot().runId)
})
