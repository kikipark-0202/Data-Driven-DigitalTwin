import * as THREE from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import { PHYSICAL_WORKSPACE, toWorld } from '../domain/coordinates.ts'
import type { PhysicalWorkspaceBounds } from '../domain/coordinates.ts'
import { WORKER_IDS } from '../domain/types.ts'
import type { PositioningModel, PositionSample, WorkerId, WorkerSnapshot } from '../domain/types.ts'
import { loadGltfModel } from './models.ts'
import type { LivePositionQuality, LivePositionView } from '../ui/live-position.ts'

type View = 'orbit' | 'top'
interface Grid { size: number; step: number }
interface Marker {
  group: THREE.Group
  placeholder: THREE.Group
  label: HTMLElement
  labelHeight?: number
  trail: THREE.Line
  samples?: readonly PositionSample[]
}

type GridColor = 'floor' | 'minor' | 'major' | 'edge' | 'axis-x' | 'axis-y' | 'origin'
const workspaceScanUrl = new URL('../assets/woojungwon1.glb', import.meta.url).href
const workerBenchUrl = new URL('../assets/workshop-bench.glb', import.meta.url).href

function buildGrid({ size, step }: Grid, color: (role: GridColor) => string) {
  const group = new THREE.Group()
  const groundMaterials: THREE.Material[] = []
  const edge = size / 2
  const floor = new THREE.Mesh(new THREE.BoxGeometry(size, 0.10, size), new THREE.MeshBasicMaterial({ color: color('floor') }))
  groundMaterials.push(floor.material)
  floor.position.y = -0.056
  group.add(floor)

  const minor: number[] = []
  const major: number[] = []
  const count = Math.floor(edge / step)
  for (let i = -count; i <= count; i++) {
    if (i === 0) continue
    const at = i * step
    if (Math.abs(at) >= edge) continue
    const lines = i % 5 === 0 ? major : minor
    lines.push(at, 0, -edge, at, 0, edge, -edge, 0, at, edge, 0, at)
  }

  function addLines(values: number[], role: GridColor, ground = false) {
    const geometry = new THREE.BufferGeometry().setAttribute('position', new THREE.Float32BufferAttribute(values, 3))
    const material = new THREE.LineBasicMaterial({ color: color(role) })
    if (ground) groundMaterials.push(material)
    group.add(new THREE.LineSegments(geometry, material))
  }

  addLines(minor, 'minor', true)
  addLines(major, 'major', true)
  addLines([
    -edge, 0, -edge, edge, 0, -edge, edge, 0, -edge, edge, 0, edge,
    edge, 0, edge, -edge, 0, edge, -edge, 0, edge, -edge, 0, -edge,
  ], 'edge')
  const tip = size * 0.023
  addLines([-edge, 0, 0, edge, 0, 0, edge - tip, 0, -tip / 2, edge, 0, 0, edge - tip, 0, tip / 2, edge, 0, 0], 'axis-x')
  const yArrow = toWorld({ x: 0, y: edge })
  addLines([
    ...toWorld({ x: 0, y: -edge }), ...yArrow,
    ...toWorld({ x: -tip / 2, y: edge - tip }), ...yArrow,
    ...toWorld({ x: tip / 2, y: edge - tip }), ...yArrow,
  ], 'axis-y')

  const origin = new THREE.Mesh(new THREE.RingGeometry(size * 0.011, size * 0.014, 32), new THREE.MeshBasicMaterial({ color: color('origin') }))
  origin.rotation.x = -Math.PI / 2
  origin.position.y = 0.012
  group.add(origin)
  return { group, groundMaterials }
}

function markerShape(color: string, baseColor: string) {
  const group = new THREE.Group()
  const solid = new THREE.MeshStandardMaterial({ color, roughness: 0.48 })
  const dark = new THREE.MeshStandardMaterial({ color: baseColor, roughness: 0.65 })

  function mesh(geometry: THREE.BufferGeometry, material: THREE.Material, y: number) {
    const object = new THREE.Mesh(geometry, material)
    object.position.y = y
    group.add(object)
  }

  mesh(new THREE.CylinderGeometry(0.43, 0.47, 0.07, 32), dark, 0.045)
  mesh(new THREE.CylinderGeometry(0.22, 0.29, 0.56, 16), solid, 0.40)
  mesh(new THREE.SphereGeometry(0.23, 16, 12), solid, 0.86)
  return group
}

function boundsGeometry({ minX, maxX, minY, maxY }: PhysicalWorkspaceBounds) {
  return new THREE.BufferGeometry().setFromPoints([
    { x: minX, y: minY }, { x: maxX, y: minY }, { x: maxX, y: maxY }, { x: minX, y: maxY },
  ].map((corner) => new THREE.Vector3(...toWorld(corner, 0.018))))
}

export function createWorkspace(host: HTMLElement, labels: HTMLElement, status: HTMLElement) {
  const style = getComputedStyle(host)
  function color(role: GridColor | WorkerId | 'marker-base' | 'light' | 'light-ground'): string {
    const value = style.getPropertyValue(`--map-${role}`).trim()
    if (!value) throw new Error(`Missing workspace color token --map-${role}`)
    return value
  }

  const renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true })
  renderer.localClippingEnabled = true
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2))
  renderer.domElement.setAttribute('aria-label', '3D operating map canvas')
  host.prepend(renderer.domElement)

  const scene = new THREE.Scene()
  const camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.01, 4000)
  const controls = new OrbitControls(camera, renderer.domElement)
  controls.minZoom = 0.15
  controls.maxZoom = 14
  controls.maxPolarAngle = Math.PI / 2 - 0.04
  controls.screenSpacePanning = true
  const sun = new THREE.DirectionalLight(color('light'), 1.75)
  sun.position.set(-8, 14, 10)
  scene.add(new THREE.HemisphereLight(color('light'), color('light-ground'), 1.2), sun)

  let grid: Grid = { size: 20, step: 1 }
  let board = buildGrid(grid, color)
  scene.add(board.group)
  let physicalBounds = PHYSICAL_WORKSPACE
  const scanPlanes = [
    new THREE.Plane(new THREE.Vector3(1, 0, 0)),
    new THREE.Plane(new THREE.Vector3(-1, 0, 0)),
    new THREE.Plane(new THREE.Vector3(0, 0, 1)),
    new THREE.Plane(new THREE.Vector3(0, 0, -1)),
  ]
  const groundCutout = scanPlanes.map((plane) => plane.clone().negate())
  let workspaceScan: THREE.Object3D | undefined
  let workerBench: { model: THREE.Object3D; height: number } | undefined
  let workerBenchRequested = false
  const bounds = new THREE.LineLoop(
    boundsGeometry(physicalBounds),
    new THREE.LineDashedMaterial({ color: color('origin'), dashSize: 0.24, gapSize: 0.14 }),
  )
  bounds.computeLineDistances()
  scene.add(bounds)
  let view: View = 'orbit'
  let showTrails = true
  let width = 1
  let height = 1
  let framePending = false
  const project = new THREE.Vector3()
  const markers = new Map<WorkerId, Marker>()
  const labelsByPosition = new Map<string, Marker>()

  function makeLabel(text: string, className: string, color?: string) {
    const label = document.createElement('span')
    label.className = className
    label.textContent = text
    if (color) label.style.setProperty('--marker-color', color)
    labels.append(label)
    return label
  }

  const axisX = makeLabel('+X', 'map-label axis-label axis-x')
  const axisY = makeLabel('+Y', 'map-label axis-label axis-y')
  const origin = makeLabel('0, 0', 'map-label origin-label')

  function positionLabel(label: HTMLElement, x: number, y: number, z: number) {
    project.set(x, y, z).project(camera)
    const inView = Math.abs(project.x) < 0.99 && Math.abs(project.y) < 0.98 && Math.abs(project.z) <= 1
    label.hidden = !inView
    if (inView) {
      label.style.left = `${((project.x + 1) * width) / 2}px`
      label.style.top = `${((1 - project.y) * height) / 2}px`
    }
  }

  function draw() {
    framePending = false
    renderer.render(scene, camera)
    positionLabel(axisX, grid.size * 0.549, 0, 0)
    positionLabel(axisY, ...toWorld({ x: 0, y: grid.size * 0.549 }))
    if (workspaceScan) {
      if (axisX.hidden) positionLabel(axisX, ...toWorld({ x: physicalBounds.maxX + 0.65, y: 0 }))
      if (axisY.hidden) positionLabel(axisY, ...toWorld({ x: 0, y: physicalBounds.maxY + 0.65 }))
    }
    positionLabel(origin, ...toWorld({ x: grid.size * 0.047, y: grid.size * 0.039 }))

    for (const { group, label, labelHeight = 1.25 } of labelsByPosition.values()) {
      positionLabel(label, group.position.x, group.position.y + labelHeight, group.position.z)
    }
  }

  function updateMarkerLabels() {
    labelsByPosition.clear()
    for (const marker of markers.values()) {
      const { group, label } = marker
      if (!group.parent) {
        label.hidden = true
        continue
      }
      const point = `${group.position.x},${group.position.z}`
      if (labelsByPosition.has(point)) label.hidden = true
      else labelsByPosition.set(point, marker)
    }
  }

  function invalidate() {
    if (framePending) return
    framePending = true
    requestAnimationFrame(draw)
  }

  function registerWorkspaceScan({ minX, maxX, minY, maxY }: PhysicalWorkspaceBounds) {
    const limits = [-minX, maxX, maxY, -minY]
    scanPlanes.forEach((plane, index) => {
      plane.constant = limits[index]
      groundCutout[index].copy(plane).negate()
    })
    if (!workspaceScan) return

    // The scan's long wall gives the horizontal reference. Its proportions
    // stay intact while the surveyed bounds crop away the rest of the room.
    const scale = (maxX - minX) / 8.25
    workspaceScan.rotation.y = THREE.MathUtils.degToRad(21.3)
    workspaceScan.scale.setScalar(scale)
    workspaceScan.position.set(minX + 1.6 * scale, 1.185 * scale, -maxY + 3.65 * scale)
  }

  function updateGroundCutout() {
    const visible = workspaceScan !== undefined
    host.dataset.workspaceModelVisible = String(visible)
    for (const material of board.groundMaterials) {
      if ((material.clippingPlanes !== null) === visible) continue
      material.clippingPlanes = visible ? groundCutout : null
      material.clipIntersection = visible
      material.needsUpdate = true
    }
  }

  host.dataset.workspaceModel = 'loading'
  void (async () => {
    try {
      const scan = await loadGltfModel(workspaceScanUrl)
      scan.traverse((node) => {
        if (!(node instanceof THREE.Mesh)) return
        for (const material of Array.isArray(node.material) ? node.material : [node.material]) {
          material.clippingPlanes = scanPlanes
        }
      })
      workspaceScan = scan
      registerWorkspaceScan(physicalBounds)
      updateGroundCutout()
      scene.add(scan)
      host.dataset.workspaceModel = 'ready'
      reset()
    } catch (error) {
      host.dataset.workspaceModel = 'unavailable'
      console.warn('Unable to load the Workspace GLB', error)
    }
  })()

  function updateFrustum() {
    const aspect = width / height
    const span = view === 'top' ? Math.max(1.22, 1.22 / aspect) : Math.max(1.0, 1.51 / aspect)
    const halfHeight = grid.size * span / 2
    camera.left = -halfHeight * aspect
    camera.right = halfHeight * aspect
    camera.top = halfHeight
    camera.bottom = -halfHeight
    camera.updateProjectionMatrix()
  }

  function reset() {
    controls.target.set(0, 0, 0)
    const frameScan = workspaceScan !== undefined
    if (frameScan) {
      const { minX, maxX, minY, maxY } = physicalBounds
      controls.target.set(...toWorld({ x: (minX + maxX) / 2, y: (minY + maxY) / 2 }, 0.55))
    }
    if (view === 'top') camera.position.set(0, grid.size * 1.5, 0.00001)
    else camera.position.set(grid.size * 0.77, grid.size * 0.71, grid.size * 0.94)
    camera.position.add(controls.target)
    camera.zoom = frameScan ? Math.min(2.15, (1.22 * grid.size) / (physicalBounds.maxX - physicalBounds.minX + 1.5)) : 1
    updateFrustum()
    controls.update()
    invalidate()
  }

  function reuseMarker(id: WorkerId) {
    const existing = markers.get(id)
    if (existing) return existing
    const markerColor = color(id)
    const group = new THREE.Group()
    const placeholder = markerShape(markerColor, color('marker-base'))
    group.add(placeholder)
    const name = `Worker ${id.slice(-1).toUpperCase()}`
    const label = makeLabel(name, 'map-label entity-label', markerColor)
    label.hidden = true
    label.dataset.entity = id
    const trail = new THREE.Line(new THREE.BufferGeometry(), new THREE.LineBasicMaterial({ color: markerColor }))
    const marker: Marker = { group, placeholder, label, trail }
    markers.set(id, marker)
    return marker
  }

  function trailVisible(marker: Marker) {
    const quality = marker.label.dataset.positionQuality
    return showTrails && (marker.samples?.length ?? 0) > 1 && quality !== 'outside' && quality !== 'stale'
  }

  function paintMarker(
    id: WorkerId, sample: PositionSample | null, samples: readonly PositionSample[], quality?: LivePositionQuality,
    model?: PositioningModel,
  ) {
    const marker = sample ? reuseMarker(id) : markers.get(id)
    if (!marker) return
    const { group, label, trail } = marker
    label.dataset.positionQuality = quality ?? ''
    label.dataset.positionModel = model ?? ''
    if (!sample) {
      group.removeFromParent()
      trail.removeFromParent()
      delete label.dataset.worldPosition
      delete label.dataset.observedAt
      return
    }
    group.position.set(...toWorld(sample.position))
    label.dataset.worldPosition = group.position.toArray().join(',')
    label.dataset.observedAt = sample.observedAt
    if (!group.parent) scene.add(group)
    if (marker.samples !== samples) {
      trail.geometry.dispose()
      trail.geometry = new THREE.BufferGeometry().setFromPoints(samples.map(({ position }) => new THREE.Vector3(...toWorld(position, 0.033))))
      marker.samples = samples
    }
    trail.visible = trailVisible(marker)
    if (!trail.parent) scene.add(trail)
  }

  function updateWorkerBench() {
    const marker = markers.get('worker-a')
    if (!marker) return
    const useBench = marker.group.parent === scene
    if (useBench && !workerBenchRequested) {
      workerBenchRequested = true
      void loadGltfModel(workerBenchUrl).then((model) => {
        model.scale.multiplyScalar(0.5)
        const bounds = new THREE.Box3().setFromObject(model)
        if (bounds.isEmpty()) throw new Error('Workspace bench has no mesh bounds')
        const base = bounds.getCenter(new THREE.Vector3())
        base.y = bounds.min.y
        model.position.sub(base)
        workerBench = { model, height: bounds.max.y - bounds.min.y }
        updateWorkerBench()
        invalidate()
      }).catch((error) => console.warn('Unable to load the Worker A GLB', error))
    }
    if (!workerBench) return

    const { model, height } = workerBench
    if (useBench && model.parent !== marker.group) marker.group.add(model)
    model.visible = useBench
    marker.placeholder.visible = !useBench
    marker.labelHeight = useBench ? height + 0.22 : undefined
    marker.label.dataset.workerVisual = useBench ? 'workshop-bench' : 'marker'
  }

  controls.addEventListener('change', invalidate)
  new ResizeObserver(([entry]) => {
    width = Math.max(1, entry.contentRect.width)
    height = Math.max(1, entry.contentRect.height)
    renderer.setSize(width, height, false)
    updateFrustum()
    invalidate()
  }).observe(host)
  renderer.domElement.addEventListener('webglcontextlost', (event) => {
    event.preventDefault()
    status.textContent = '3D rendering paused · WebGL context lost'
    status.hidden = false
  })
  renderer.domElement.addEventListener('webglcontextrestored', () => {
    status.hidden = true
    invalidate()
  })
  reset()

  return {
    render(snapshot: WorkerSnapshot, livePosition: LivePositionView) {
      const workspaceBounds = livePosition.workspaceBounds
      if (workspaceBounds !== physicalBounds) {
        physicalBounds = workspaceBounds
        bounds.geometry.dispose()
        bounds.geometry = boundsGeometry(physicalBounds)
        bounds.computeLineDistances()
        registerWorkspaceScan(physicalBounds)
      }
      for (const id of WORKER_IDS) {
        const { position, trajectory } = snapshot.workers[id]
        const observation = id === 'worker-a' ? livePosition.sample : undefined
        paintMarker(id, observation ?? position, trajectory, observation ? livePosition.quality : undefined,
          observation ? livePosition.selectedModel : undefined)
      }
      updateWorkerBench()
      updateMarkerLabels()
      invalidate()
    },
    setGrid(next: Grid) {
      const resize = next.size !== grid.size
      grid = next
      board.group.removeFromParent()
      board.group.traverse((child) => {
        if (child instanceof THREE.Mesh || child instanceof THREE.LineSegments) {
          child.geometry.dispose()
          if (child.material instanceof THREE.Material) child.material.dispose()
        }
      })
      board = buildGrid(grid, color)
      updateGroundCutout()
      scene.add(board.group)
      if (resize) reset()
      invalidate()
    },
    setView(next: View) {
      view = next
      controls.enableRotate = view === 'orbit'
      controls.mouseButtons.LEFT = view === 'top' ? THREE.MOUSE.PAN : THREE.MOUSE.ROTATE
      controls.touches.ONE = view === 'top' ? THREE.TOUCH.PAN : THREE.TOUCH.ROTATE
      reset()
    },
    zoom(factor: number) {
      camera.zoom = THREE.MathUtils.clamp(camera.zoom * factor, controls.minZoom, controls.maxZoom)
      camera.updateProjectionMatrix()
      invalidate()
    },
    reset,
    setTrails(visible: boolean) {
      showTrails = visible
      markers.forEach((marker) => { marker.trail.visible = trailVisible(marker) })
      invalidate()
    },
  }
}
