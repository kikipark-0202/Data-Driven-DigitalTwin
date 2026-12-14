const anchorIds = ['01', '02', '03', '04'] as const
type AnchorId = typeof anchorIds[number]
type Vector = [number, number, number]

interface Reading {
  receivedAt: number
  monotonic_ms: number
  unix_ms: number | null
}

export interface WorkerTelemetry {
  workerId: string
  sessionId: string
  receivedAt: number
  imu: (Reading & {
    accel_counts: Vector
    gyro_counts: Vector
    accel_g?: Vector
    gyro_dps?: Vector
    imu_configuration?: { accel_full_scale_g: number; gyro_full_scale_dps: number }
  }) | null
  anchors: Partial<Record<AnchorId, Reading & { rssi_dbm: number }>>
  status: { clock_synced?: boolean }
  quality: { imu_who_am_i?: number; imu_errors?: number }
}

export interface TelemetrySnapshot {
  now: number
  state: string
  workers: WorkerTelemetry[]
}

const telemetryMessages: Readonly<Record<string, string>> = {
  connecting: 'Connecting to the MQTT broker…',
  error: 'MQTT connection unavailable',
  unconfigured: 'MQTT receiver is not configured',
  offline: 'Live telemetry requires the local MQTT receiver',
}
const workerFreshMs = 5_000
const anchorFreshMs = 10_000
const clock = new Intl.DateTimeFormat('en-GB', { timeStyle: 'medium' })

function isRecent(sample: Reading, now: number, maxAge: number) {
  const observedAt = Math.min(sample.unix_ms ?? sample.receivedAt, sample.receivedAt)
  return now - observedAt <= maxAge
}

export function isTracking(worker: WorkerTelemetry | undefined, snapshot: TelemetrySnapshot | undefined) {
  return !!worker && snapshot?.state === 'connected' && snapshot.now - worker.receivedAt <= workerFreshMs
}

export function createTelemetryCard() {
  const card = document.createElement('article')
  card.className = 'telemetry-card'
  card.innerHTML = `
    <header class="telemetry-card-heading">
      <h4 data-field="id"></h4><span class="telemetry-worker-state" data-field="state">Waiting</span>
    </header>
    <dl class="telemetry-imu">
      <dt>Accel X / Y / Z</dt><dd data-field="accel">—</dd>
      <dt>Gyro X / Y / Z</dt><dd data-field="gyro">—</dd>
    </dl>
    <p class="telemetry-note" data-field="sample">IMU raw counts</p>
    <div class="telemetry-rssi-heading"><span>BLE RSSI · dBm</span><span data-field="coverage">0 / 4 recent</span></div>
    <dl class="telemetry-anchors">
      ${anchorIds.map((anchor) => `<div><dt title="DT_ANCHOR_${anchor}">Anchor ${anchor}</dt><dd data-field="${anchor}">—</dd></div>`).join('')}
    </dl>
    <p class="telemetry-note" data-field="quality" hidden></p>
    <p class="telemetry-note telemetry-session" data-field="session" hidden></p>`
  const field = (name: string) => card.querySelector<HTMLElement>(`[data-field="${name}"]`)!
  const id = field('id')
  const state = field('state')
  const accel = field('accel')
  const gyro = field('gyro')
  const sample = field('sample')
  const coverage = field('coverage')
  const anchors = anchorIds.map((anchor) => ({ id: anchor, value: field(anchor) }))
  const quality = field('quality')
  const session = field('session')

  function update(wearableId: string, worker: WorkerTelemetry | undefined, snapshot: TelemetrySnapshot | undefined) {
    const now = snapshot?.now ?? Date.now()
    const active = isTracking(worker, snapshot)
    id.textContent = wearableId
    state.textContent = active ? 'Live' : worker ? 'Stale' : telemetryMessages[snapshot?.state ?? 'connecting'] ?? 'Waiting'
    state.dataset.live = String(active)

    const imu = worker?.imu
    const imuRecent = !!imu && isRecent(imu, now, workerFreshMs)
    accel.textContent = imu?.accel_counts.join(' / ') ?? '—'
    gyro.textContent = imu?.gyro_counts.join(' / ') ?? '—'
    if (imu?.accel_g && imu.gyro_dps) {
      accel.textContent += ` · ${imu.accel_g.map(value => value.toFixed(3)).join(' / ')} g`
      gyro.textContent += ` · ${imu.gyro_dps.map(value => value.toFixed(2)).join(' / ')} °/s`
    }
    accel.dataset.stale = gyro.dataset.stale = String(!!imu && !imuRecent)
    const acquired = imu?.unix_ms != null ? clock.format(imu.unix_ms) : imu ? `${imu.monotonic_ms} ms since boot` : ''
    sample.textContent = imu ? `IMU raw counts · ${imuRecent ? 'Sampled' : 'Last sampled'} ${acquired}` : 'IMU raw counts'
    if (imu?.imu_configuration) {
      const { accel_full_scale_g, gyro_full_scale_dps } = imu.imu_configuration
      sample.textContent += ` · ±${accel_full_scale_g} g / ±${gyro_full_scale_dps} °/s`
    }
    sample.title = imu?.unix_ms != null ? new Date(imu.unix_ms).toISOString() : ''

    let recentAnchors = 0
    for (const anchor of anchors) {
      const reading = worker?.anchors[anchor.id]
      const recent = !!reading && isRecent(reading, now, anchorFreshMs)
      if (recent) recentAnchors += 1
      anchor.value.textContent = reading ? `${reading.rssi_dbm}${recent ? '' : ' stale'}` : '—'
      anchor.value.dataset.stale = String(!recent)
      anchor.value.title = reading ? `Last observation: ${clock.format(reading.unix_ms ?? reading.receivedAt)}` : 'No observation received'
    }
    coverage.textContent = `${recentAnchors} / ${anchorIds.length} recent`

    quality.hidden = session.hidden = !worker
    if (worker) {
      const details = [worker.status.clock_synced ? 'Clock synced' : 'Clock unsynced']
      if (worker.quality.imu_who_am_i === 0x72) details.push('IMU 0x72 · bench profile')
      if (worker.quality.imu_errors) details.push(`IMU errors ${worker.quality.imu_errors}`)
      quality.textContent = details.join(' · ')
      session.textContent = `Session ${worker.sessionId}`
    }
  }

  return { card, update }
}

export function createWearableTelemetry(onSnapshot: (snapshot: TelemetrySnapshot) => void) {
  let poller: AbortController | undefined
  let timer: number | undefined
  let lastSnapshot: TelemetrySnapshot | undefined
  let receivedAt = 0

  function status(state: string) {
    const now = lastSnapshot ? lastSnapshot.now + performance.now() - receivedAt : Date.now()
    onSnapshot({ now, state, workers: lastSnapshot?.workers ?? [] })
  }

  async function poll(controller: AbortController) {
    try {
      const response = await fetch(`${import.meta.env.BASE_URL}api/wearables`, {
        cache: 'no-store', signal: AbortSignal.any([controller.signal, AbortSignal.timeout(3500)]),
      })
      if (!response.ok) throw new Error('Telemetry request failed')
      const snapshot: TelemetrySnapshot = await response.json()
      if (!controller.signal.aborted) {
        lastSnapshot = snapshot
        receivedAt = performance.now()
        onSnapshot(snapshot)
      }
    } catch {
      if (!controller.signal.aborted) status('offline')
    }
    if (!controller.signal.aborted) timer = window.setTimeout(() => { void poll(controller) }, 1000)
  }

  return (active: boolean) => {
    if (!active) {
      poller?.abort()
      poller = undefined
      window.clearTimeout(timer)
    } else if (!poller) {
      status('connecting')
      poller = new AbortController()
      void poll(poller)
    }
  }
}
