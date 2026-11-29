import type { PhysicalPosition } from './types.ts'

/** Physical XY in meters maps to the scene floor; scene Y is elevation. */
export function toWorld(position: PhysicalPosition, elevation = 0): [number, number, number] {
  return [position.x, elevation, position.y]
}
