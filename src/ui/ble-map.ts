import { element } from './dashboard.ts'

const names = ['DT_ANCHOR_01', 'DT_ANCHOR_02', 'DT_ANCHOR_03', 'DT_ANCHOR_04'] as const
type AnchorName = typeof names[number]
const seriesColors = ['--color-primary', '--status-success', '--chart-anchor-blue', '--status-warning'] as const
const windowMs = 60_000
const freshMs = 10_000
const number = new Intl.NumberFormat('en-GB')
const clock = new Intl.DateTimeFormat('en-GB', { timeStyle: 'medium' })
const messages: Readonly<Record<string, string>> = {
  starting: 'Connecting to the Mac BLE receiver…',
  powered_off: 'Bluetooth is off on the Mac receiver.',
  unauthorized: 'Allow Digital Twin BLE Map in the Mac Bluetooth privacy settings.',
  unsupported: 'The Mac receiver does not support BLE scanning.',
  resetting: 'The Mac Bluetooth receiver is restarting…',
  stopped: 'The Mac BLE receiver has stopped.',
  error: 'The Mac BLE receiver reported an error.',
  offline: 'Run npm run start:ble on the Mac to connect the live receiver.',
}

interface Observation {
  number: number
  name: AnchorName
  receivedAt: number
  rssi: number | null
  connectable: boolean | null
}

interface BleSnapshot {
  now: number
  state: string
  count: number
  anchors: Array<{ name: AnchorName; last: Observation | null }>
  recent: Observation[]
}

function formatRssi(value: number | null | undefined) {
  return value == null ? '—' : `${String(value).replace('-', '−')} dBm`
}

function pulse(node: HTMLElement) {
  node.classList.remove('ble-pulse')
  void node.offsetWidth
  node.classList.add('ble-pulse')
}

function eventRow(event: Observation) {
  const row = document.createElement('tr')
  const advertising = event.connectable === null ? 'Unknown' : event.connectable ? 'Connectable' : 'Non-connectable'
  for (const value of [clock.format(event.receivedAt), event.name, advertising, formatRssi(event.rssi)]) {
    row.insertCell().textContent = value
  }
  return row
}

export function createBleMap() {
  const anchors = element('ble-anchors')
  const wires = element('ble-wires')
  const legend = element('ble-legend')
  const active = element('ble-active')
  const count = element('ble-count')
  const latest = element('ble-latest')
  const bridge = element('ble-bridge')
  const reset = element<HTMLButtonElement>('ble-reset')
  const filter = element('ble-filter-label')
  const events = element('ble-events')
  const updated = element('ble-updated')
  const canvas = element<HTMLCanvasElement>('ble-chart')

  let snapshot: BleSnapshot | undefined
  let selected: AnchorName | null = null
  let phase = 'starting'
  let totalSeen = 0
  let poller: AbortController | undefined
  let timer: number | undefined

  const cards = names.map((name, index) => {
    const entry = document.createElement('li')
    const button = document.createElement('button')
    button.type = 'button'
    button.className = 'ble-anchor'
    button.setAttribute('aria-pressed', 'false')
    button.innerHTML = `<span class="ble-anchor-name">${name}</span><span class="ble-anchor-rssi">—</span><span class="ble-anchor-state">Waiting</span><span class="ble-anchor-time">—</span>`
    button.onclick = () => select(selected === name ? null : name)
    entry.append(button)
    anchors.append(entry)

    const wire = document.createElement('span')
    wire.className = 'ble-wire'
    wires.append(wire)
    const key = document.createElement('li')
    key.textContent = `Anchor ${name.slice(-2)}`
    legend.append(key)
    for (const node of [button, wire, key]) node.style.setProperty('--ble-series', `var(${seriesColors[index]})`)
    const [, signal, state, time] = button.children
    return { name, button, wire, key, signal, state, time, lastNumber: 0 }
  })

  function visibleObservations() {
    return snapshot?.recent.filter(event => selected === null || event.name === selected) ?? []
  }

  function drawChart() {
    const { width, height } = canvas.getBoundingClientRect()
    const ctx = canvas.getContext('2d')
    if (!ctx || width < 80 || height < 80) return
    const scale = Math.min(window.devicePixelRatio || 1, 2)
    canvas.width = Math.round(width * scale)
    canvas.height = Math.round(height * scale)
    ctx.scale(scale, scale)
    const theme = getComputedStyle(canvas)
    const token = (name: string) => theme.getPropertyValue(name).trim()
    const left = 35
    const right = width - 9
    const top = 12
    const bottom = height - 24
    const now = snapshot?.now ?? Date.now()
    const readings = visibleObservations().filter(
      (event): event is Observation & { rssi: number } => event.rssi !== null,
    )
    const low = Math.min(-100, ...readings.map(({ rssi }) => Math.floor(rssi / 10) * 10))
    const high = Math.max(-30, ...readings.map(({ rssi }) => Math.ceil(rssi / 10) * 10))
    const x = (stamp: number) => right - (now - stamp) / windowMs * (right - left)
    const y = (rssi: number) => top + (high - rssi) / (high - low) * (bottom - top)

    ctx.font = `10px ${token('--font-mono-family')}`
    ctx.fillStyle = token('--text-secondary')
    ctx.strokeStyle = token('--color-border')
    ctx.textBaseline = 'middle'
    for (let tick = Math.ceil(low / 20) * 20; tick <= high; tick += 20) {
      ctx.textAlign = 'right'
      ctx.fillText(String(tick), left - 7, y(tick))
      ctx.beginPath()
      ctx.moveTo(left, y(tick))
      ctx.lineTo(right, y(tick))
      ctx.stroke()
    }
    for (const second of [60, 45, 30, 15, 0]) {
      ctx.textAlign = second === 60 ? 'left' : second === 0 ? 'right' : 'center'
      ctx.fillText(second === 0 ? 'Now' : `−${second}s`, x(now - second * 1000), height - 7)
    }
    ctx.save()
    ctx.beginPath()
    ctx.rect(left - 2, top - 3, right - left + 4, bottom - top + 6)
    ctx.clip()
    for (const [index, name] of names.entries()) {
      ctx.strokeStyle = ctx.fillStyle = token(seriesColors[index])
      ctx.lineWidth = 1.4
      let previous: (typeof readings)[number] | undefined
      for (const reading of readings.filter(event => event.name === name)) {
        const px = x(reading.receivedAt)
        const py = y(reading.rssi)
        if (previous && reading.receivedAt - previous.receivedAt < 4500) {
          ctx.beginPath()
          ctx.moveTo(x(previous.receivedAt), y(previous.rssi))
          ctx.lineTo(px, py)
          ctx.stroke()
        }
        ctx.beginPath()
        ctx.arc(px, py, 2, 0, Math.PI * 2)
        ctx.fill()
        previous = reading
      }
    }
    ctx.restore()
    if (!readings.length) {
      ctx.fillStyle = token('--text-secondary')
      ctx.textAlign = 'center'
      ctx.font = token('--font-caption')
      ctx.fillText('No recent RSSI observations', (left + right) / 2, (top + bottom) / 2)
    }
  }

  function render() {
    const scanning = phase === 'scanning'
    let activeCount = 0
    let lastTime: number | undefined
    for (const card of cards) {
      const last = snapshot?.anchors.find(anchor => anchor.name === card.name)?.last
      const recent = scanning && last && snapshot && snapshot.now - last.receivedAt < freshMs
      const reception = recent ? 'live' : last ? 'stale' : 'waiting'
      card.button.dataset.reception = card.wire.dataset.reception = reception
      card.button.setAttribute('aria-pressed', String(selected === card.name))
      card.key.dataset.muted = String(selected !== null && selected !== card.name)
      card.signal.textContent = formatRssi(last?.rssi)
      card.state.textContent = recent ? 'Receiving' : last ? scanning ? 'Stale' : 'Last seen' : 'Waiting'
      card.time.textContent = last ? clock.format(last.receivedAt) : '—'
      if (recent) {
        activeCount++
        if (last.number !== card.lastNumber) pulse(card.wire)
      }
      card.lastNumber = last?.number ?? 0
      if (last) lastTime = Math.max(lastTime ?? 0, last.receivedAt)
    }
    if (scanning && snapshot && snapshot.count !== totalSeen) pulse(bridge)
    totalSeen = snapshot?.count ?? 0
    active.textContent = scanning ? `${activeCount} / ${names.length}` : `— / ${names.length}`
    count.textContent = snapshot ? number.format(totalSeen) : '—'
    latest.textContent = lastTime === undefined ? '—' : clock.format(lastTime)
    filter.textContent = selected ?? 'All anchors'
    reset.disabled = selected === null

    const rows = visibleObservations().slice(-7).reverse().map(eventRow)
    if (!rows.length) {
      const empty = document.createElement('tr')
      const cell = empty.insertCell()
      cell.colSpan = 4
      cell.className = 'ble-empty'
      cell.textContent = 'No observations in the last 60 seconds.'
      rows.push(empty)
    }
    events.replaceChildren(...rows)
    updated.textContent = scanning && snapshot
      ? `Updated ${clock.format(snapshot.now)} · Select an anchor to filter the chart and log.`
      : messages[phase] ?? messages.error
    drawChart()
  }

  function select(anchor: AnchorName | null) {
    selected = anchor
    render()
  }

  async function poll(controller: AbortController) {
    try {
      const reply = await fetch(`${import.meta.env.BASE_URL}api/state`, {
        cache: 'no-store', signal: AbortSignal.any([controller.signal, AbortSignal.timeout(3500)]),
      })
      if (!reply.ok) throw new Error(`BLE endpoint returned ${reply.status}`)
      const next = await reply.json() as BleSnapshot
      if (!Number.isFinite(next.now) || !Array.isArray(next.anchors) || !Array.isArray(next.recent)) throw new Error('Invalid BLE snapshot')
      if (controller.signal.aborted) return
      snapshot = next
      phase = next.state
    } catch {
      if (controller.signal.aborted) return
      phase = 'offline'
    }
    render()
    timer = window.setTimeout(() => { void poll(controller) }, 1000)
  }

  reset.onclick = () => select(null)
  new ResizeObserver(drawChart).observe(canvas)

  return (visible: boolean) => {
    poller?.abort()
    window.clearTimeout(timer)
    if (!visible) return
    phase = 'starting'
    render()
    poller = new AbortController()
    void poll(poller)
  }
}
