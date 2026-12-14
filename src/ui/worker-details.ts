import type { PositionSample } from '../domain/types.ts'
import type { LivePositionQuality, LivePositionView } from './live-position.ts'
import { createTelemetryCard } from './wearable-telemetry.ts'
import type { TelemetrySnapshot, WorkerTelemetry } from './wearable-telemetry.ts'

interface WorkerDetails {
  sample: PositionSample | null
  live?: LivePositionView
  worker?: WorkerTelemetry
  telemetry?: TelemetrySnapshot
}

const observedClock = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium', timeStyle: 'medium' })
const coordinate = new Intl.NumberFormat('en-GB', { maximumFractionDigits: 3 })
const qualityNames: Record<LivePositionQuality, string> = {
  inside: 'Inside workspace',
  boundary: 'Boundary estimate',
  outside: 'Outside workspace (unreliable)',
  held: 'Held',
  stale: 'Stale',
  unavailable: 'Unavailable',
}

export function createWorkerDetails(panel: HTMLElement) {
  const title = panel.querySelector<HTMLElement>('#worker-details-title')!
  const closeButton = panel.querySelector<HTMLButtonElement>('.worker-details-close')!
  const position = panel.querySelector<HTMLElement>('[data-position="coordinates"]')!
  const quality = panel.querySelector<HTMLElement>('[data-position="quality"]')!
  const time = panel.querySelector<HTMLElement>('[data-position="time"]')!
  const age = panel.querySelector<HTMLElement>('[data-position="age"]')!
  const telemetryCard = createTelemetryCard()
  panel.querySelector('.worker-telemetry')!.append(telemetryCard.card)
  let trigger: HTMLButtonElement | undefined
  let pinned = false
  let closeTimer: number | undefined

  function close(restoreFocus = false) {
    window.clearTimeout(closeTimer)
    if (!trigger) return
    const previous = trigger
    trigger = undefined
    pinned = false
    previous.setAttribute('aria-expanded', 'false')
    panel.hidePopover()
    if (restoreFocus) previous.focus({ preventScroll: true })
  }

  function place() {
    if (!trigger) return
    const anchor = trigger.getBoundingClientRect()
    const { clientWidth: width, clientHeight: height } = document.documentElement
    if (anchor.bottom <= 0 || anchor.top >= height || !anchor.width) {
      close()
      return
    }
    const margin = 12
    const gap = 8
    const { offsetWidth: popupWidth, offsetHeight: popupHeight } = panel
    const beside = anchor.right + gap + popupWidth <= width - margin
    const left = beside ? anchor.right + gap : anchor.left
    const top = beside ? anchor.top : anchor.bottom + gap + popupHeight <= height - margin
      ? anchor.bottom + gap : anchor.top - popupHeight - gap
    panel.style.left = `${Math.max(margin, Math.min(left, width - popupWidth - margin))}px`
    panel.style.top = `${Math.max(margin, Math.min(top, height - popupHeight - margin))}px`
  }

  function scheduleClose() {
    window.clearTimeout(closeTimer)
    if (!pinned) closeTimer = window.setTimeout(() => close(), 160)
  }

  closeButton.addEventListener('click', () => close(true))
  panel.addEventListener('pointerenter', () => window.clearTimeout(closeTimer))
  panel.addEventListener('pointerleave', scheduleClose)
  document.addEventListener('pointerdown', (event) => {
    if (trigger && event.target instanceof Node && !trigger.contains(event.target) && !panel.contains(event.target)) close()
  })
  document.addEventListener('keydown', (event) => {
    if (!trigger || event.key !== 'Escape') return
    event.preventDefault()
    close(panel.contains(document.activeElement))
  })
  window.addEventListener('resize', place, { passive: true })
  window.addEventListener('scroll', place, { passive: true })

  function bind(button: HTMLButtonElement, label: string, wearableId: string) {
    let data: WorkerDetails = { sample: null }
    button.setAttribute('aria-controls', panel.id)
    button.setAttribute('aria-expanded', 'false')

    function render() {
      const { sample, live, worker, telemetry } = data
      const xy = sample?.position
      const observedAt = live?.observedAt ?? sample?.observedAt
      const source = live ? `Model ${live.selectedModel.slice(-1).toUpperCase()}` : undefined
      position.textContent = xy ? `(${coordinate.format(xy.x)}, ${coordinate.format(xy.y)}) m` : 'Unavailable'
      position.title = xy ? `(${xy.x}, ${xy.y}) m` : ''
      const status = live ? qualityNames[live.quality] : sample ? 'External position' : 'Unavailable'
      quality.textContent = source ? `${source} · ${status}` : status
      time.textContent = observedAt ? observedClock.format(new Date(observedAt)) : '—'
      time.title = observedAt ?? ''
      const ageMs = live?.positionAgeMs ?? (observedAt ? Math.max(0, (telemetry?.now ?? Date.now()) - Date.parse(observedAt)) : null)
      age.textContent = ageMs === null ? '—' : `${(ageMs / 1000).toFixed(1)} s`
      telemetryCard.update(wearableId, worker, telemetry)
    }

    function open(stayOpen: boolean) {
      if (button.disabled || (!stayOpen && pinned)) return
      window.clearTimeout(closeTimer)
      if (trigger !== button) {
        close()
        trigger = button
        button.setAttribute('aria-expanded', 'true')
        title.textContent = label
        panel.showPopover()
      }
      pinned = stayOpen
      render()
      place()
    }

    button.addEventListener('pointerenter', (event) => {
      window.clearTimeout(closeTimer)
      if (event.pointerType === 'mouse') open(false)
    })
    button.addEventListener('pointerleave', () => {
      if (trigger === button) scheduleClose()
    })
    button.addEventListener('click', (event) => {
      if (trigger === button && pinned) close()
      else {
        open(true)
        if (event.detail === 0 && trigger === button) closeButton.focus({ preventScroll: true })
      }
    })

    return (next: WorkerDetails) => {
      data = next
      button.disabled = !data.worker && !data.sample && !data.live?.observedAt
      if (trigger !== button) return
      if (button.disabled) close()
      else {
        render()
        place()
      }
    }
  }

  return { bind }
}
