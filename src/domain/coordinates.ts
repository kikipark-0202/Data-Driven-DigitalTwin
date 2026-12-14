import workspace from '../../tools/ble-anchor-map/workspace_bounds.json' with { type: 'json' }
import type { PhysicalPosition } from './types.ts'

export interface PhysicalWorkspaceBounds {
  readonly minX: number
  readonly maxX: number
  readonly minY: number
  readonly maxY: number
}

const [originX, originY] = workspace.origin_m
export const PHYSICAL_WORKSPACE: PhysicalWorkspaceBounds = Object.freeze({
  minX: originX, maxX: originX + workspace.x_length_m, minY: originY, maxY: originY + workspace.y_length_m,
})

export function outsidePhysicalWorkspace(
  { x, y }: PhysicalPosition, { minX, maxX, minY, maxY } = PHYSICAL_WORKSPACE,
): boolean {
  return x < minX || x > maxX || y < minY || y > maxY
}

/** Physical +Y maps to scene −Z so it points up in the top view. Scene Y is elevation. */
export function toWorld(position: PhysicalPosition, elevation = 0): [number, number, number] {
  return [position.x, elevation, -position.y]
}
