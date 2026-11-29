import * as THREE from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import { toWorld } from '../domain/coordinates.ts'
import { TASK_IDS, WORKER_IDS } from '../domain/types.ts'
import type { PositionSample, TaskId, TwinSnapshot, WorkerId } from '../domain/types.ts'
import { createAssetModels } from './models.ts'

type View = 'orbit' | 'top'
type EntityId = TaskId | WorkerId
interface Grid { size: number; step: number }
interface Marker {
  group: THREE.Group
  placeholder: THREE.Group
  label: HTMLElement
  trail?: THREE.Line
  samples?: readonly PositionSample[]
}

type GridColor = 'floor' | 'minor' | 'major' | 'edge' | 'axis-x' | 'axis-y' | 'origin'

function buildGrid({ size, step }: Grid, color: (role: GridColor) => string) {
  const group = new THREE.Group()
  const edge = size / 2
  const floor = new THREE.Mesh(new THREE.BoxGeometry(size, 0.10, size), new THREE.MeshBasicMaterial({ color: color('floor') }))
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

  function addLines(values: number[], role: GridColor) {
    const geometry = new THREE.BufferGeometry().setAttribute('position', new THREE.Float32BufferAttribute(values, 3))
    group.add(new THREE.LineSegments(geometry, new THREE.LineBasicMaterial({ color: color(role) })))
  }

  addLines(minor, 'minor')
  addLines(major, 'major')
  addLines([
    -edge, 0, -edge, edge, 0, -edge, edge, 0, -edge, edge, 0, edge,
    edge, 0, edge, -edge, 0, edge, -edge, 0, edge, -edge, 0, -edge,
  ], 'edge')
  const tip = size * 0.023
  addLines([-edge, 0, 0, edge, 0, 0, edge - tip, 0, -tip / 2, edge, 0, 0, edge - tip, 0, tip / 2, edge, 0, 0], 'axis-x')
  addLines([0, 0, -edge, 0, 0, edge, -tip / 2, 0, edge - tip, 0, 0, edge, tip / 2, 0, edge - tip, 0, 0, edge], 'axis-y')

  const origin = new THREE.Mesh(new THREE.RingGeometry(size * 0.011, size * 0.014, 32), new THREE.MeshBasicMaterial({ color: color('origin') }))
  origin.rotation.x = -Math.PI / 2
  origin.position.y = 0.012
  group.add(origin)
  return group
}

function markerShape(color: string, baseColor: string, worker: boolean) {
  const group = new THREE.Group()
  const solid = new THREE.MeshStandardMaterial({ color, roughness: 0.48 })
  const dark = new THREE.MeshStandardMaterial({ color: baseColor, roughness: 0.65 })

  function mesh(geometry: THREE.BufferGeometry, material: THREE.Material, y: number) {
    const object = new THREE.Mesh(geometry, material)
    object.position.y = y
    group.add(object)
  }

  if (worker) {
    mesh(new THREE.CylinderGeometry(0.43, 0.47, 0.07, 32), dark, 0.045)
    mesh(new THREE.CylinderGeometry(0.22, 0.29, 0.56, 16), solid, 0.40)
    mesh(new THREE.SphereGeometry(0.23, 16, 12), solid, 0.86)
  } else {
    mesh(new THREE.BoxGeometry(1.28, 0.09, 0.98), dark, 0.06)
    mesh(new THREE.BoxGeometry(1.04, 0.48, 0.74), solid, 0.34)
    mesh(new THREE.BoxGeometry(1.17, 0.12, 0.86), solid, 0.64)
  }
  return group
}

export function createWorkspace(host: HTMLElement, labels: HTMLElement, status: HTMLElement) {
  const style = getComputedStyle(host)
  function color(role: GridColor | EntityId | 'marker-base' | 'light' | 'light-ground'): string {
    const value = style.getPropertyValue(`--map-${role}`).trim()
    if (!value) throw new Error(`Missing workspace color token --map-${role}`)
    return value
  }

  const renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true })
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
  scene.add(board)
  let view: View = 'orbit'
  let showTrails = true
  let width = 1
  let height = 1
  let framePending = false
  const project = new THREE.Vector3()
  const markers = new Map<EntityId, Marker>()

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
    positionLabel(axisY, 0, 0, grid.size * 0.549)
    positionLabel(origin, grid.size * 0.047, 0, -grid.size * 0.039)

    markers.forEach(({ group, label }) => {
      label.hidden = !group.parent
      if (group.parent) positionLabel(label, group.position.x, group.position.y + 1.25, group.position.z)
    })
  }

  function invalidate() {
    if (framePending) return
    framePending = true
    requestAnimationFrame(draw)
  }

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
    if (view === 'top') camera.position.set(0, grid.size * 1.5, 0.00001)
    else camera.position.set(grid.size * 0.77, grid.size * 0.71, grid.size * 0.94)
    camera.zoom = 1
    updateFrustum()
    controls.update()
    invalidate()
  }

  function reuseMarker(id: EntityId, worker: boolean) {
    const existing = markers.get(id)
    if (existing) return existing
    const markerColor = color(id)
    const group = new THREE.Group()
    const placeholder = markerShape(markerColor, color('marker-base'), worker)
    group.add(placeholder)
    const text = worker ? `Worker ${id.at(-1)?.toUpperCase()}` : `Task ${id.at(-1)}`
    const label = makeLabel(text, 'map-label entity-label', markerColor)
    label.hidden = true
    label.dataset.entity = id
    const trail = worker ? new THREE.Line(new THREE.BufferGeometry(), new THREE.LineBasicMaterial({ color: markerColor })) : undefined
    const marker: Marker = { group, placeholder, label, trail }
    markers.set(id, marker)
    return marker
  }

  function paintMarker(id: EntityId, sample: PositionSample | null, samples?: readonly PositionSample[]) {
    const marker = sample ? reuseMarker(id, Boolean(samples)) : markers.get(id)
    if (!marker) return
    const { group, trail } = marker
    if (!sample) {
      group.removeFromParent()
      trail?.removeFromParent()
      return
    }
    group.position.set(...toWorld(sample.position))
    if (!group.parent) scene.add(group)
    if (trail && samples) {
      if (marker.samples !== samples) {
        trail.geometry.dispose()
        trail.geometry = new THREE.BufferGeometry().setFromPoints(samples.map(({ position }) => new THREE.Vector3(...toWorld(position, 0.033))))
        marker.samples = samples
      }
      trail.visible = showTrails && samples.length > 1
      if (!trail.parent) scene.add(trail)
    }
  }

  function updateAssetModel(taskId: TaskId) {
    const marker = markers.get(taskId)
    if (!marker) return
    const model = models.get(taskId)
    marker.placeholder.visible = !model
    if (model && model.parent !== marker.group) marker.group.add(model)
    invalidate()
  }

  const models = createAssetModels(updateAssetModel)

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
    render(snapshot: TwinSnapshot) {
      for (const id of WORKER_IDS) {
        const { position, trajectory } = snapshot.workers[id]
        paintMarker(id, position, trajectory)
      }
      for (const id of TASK_IDS) {
        paintMarker(id, snapshot.assets[id].position)
        updateAssetModel(id)
      }
      invalidate()
    },
    setGrid(next: Grid) {
      const resize = next.size !== grid.size
      grid = next
      board.removeFromParent()
      board.traverse((child) => {
        if (child instanceof THREE.Mesh || child instanceof THREE.LineSegments) {
          child.geometry.dispose()
          if (child.material instanceof THREE.Material) child.material.dispose()
        }
      })
      board = buildGrid(grid, color)
      scene.add(board)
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
      markers.forEach(({ trail, samples }) => {
        if (trail) trail.visible = showTrails && (samples?.length ?? 0) > 1
      })
      invalidate()
    },
    setAssetModel: models.set,
  }
}
