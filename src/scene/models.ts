import type { Object3D } from 'three'

export async function loadGltfModel(url: string): Promise<Object3D> {
  const { GLTFLoader } = await import('three/addons/loaders/GLTFLoader.js')
  return (await new GLTFLoader().loadAsync(url)).scene
}
