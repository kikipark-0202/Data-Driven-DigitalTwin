import * as THREE from 'three'
import type { TaskId } from '../domain/types.ts'

function disposeModel(model: THREE.Object3D) {
  const geometries = new Set<THREE.BufferGeometry>()
  const materials = new Set<THREE.Material>()
  const textures = new Set<THREE.Texture>()
  model.traverse((node) => {
    if (!(node instanceof THREE.Mesh)) return
    geometries.add(node.geometry)
    for (const material of Array.isArray(node.material) ? node.material : [node.material]) {
      materials.add(material)
      for (const value of Object.values(material)) {
        if (value instanceof THREE.Texture) textures.add(value)
      }
    }
  })
  geometries.forEach((geometry) => geometry.dispose())
  materials.forEach((material) => material.dispose())
  textures.forEach((texture) => texture.dispose())
}

export function createAssetModels(onChange: (taskId: TaskId) => void) {
  const entries = new Map<TaskId, { model?: THREE.Object3D }>()

  return {
    get: (taskId: TaskId) => entries.get(taskId)?.model,
    async set(taskId: TaskId, url: string | null): Promise<boolean> {
      const previous = entries.get(taskId)?.model
      const entry: { model?: THREE.Object3D } = {}
      entries.set(taskId, entry)
      if (previous) {
        previous.removeFromParent()
        disposeModel(previous)
      }
      onChange(taskId)
      if (url === null) return true

      try {
        const { GLTFLoader } = await import('three/addons/loaders/GLTFLoader.js')
        const { scene } = await new GLTFLoader().loadAsync(url)
        if (entries.get(taskId) !== entry) {
          disposeModel(scene)
          return false
        }
        entry.model = scene
        onChange(taskId)
        return true
      } catch {
        return false
      }
    },
  }
}
