# Project: Zero-Blueprint Operational Digital Twin

## 1. Project Objective

Develop a web-based digital twin system that automatically discovers and updates the spatial positions of physical workstations using wearable sensor data.

The primary objective is to evaluate how accurately and reliably physical changes are automatically reflected in a digital twin.

Do not expand or modify the established experimental framework without explicit approval.

## 2. Experimental Configuration

- Three participants: Worker A, Worker B, and Worker C.
- Four sequential tasks: Task 1 → Task 2 → Task 3 → Task 4.
- Each participant independently repeats the entire sequence n times.
- Each participant carries an ESP32-based wearable device with BLE, IMU, and a physical completion button.
- The system knows the task sequence and asset types but does not know the physical workstation locations.
- Task completion events are combined with estimated worker positions to discover workstation locations.
- After initial discovery, the physical Task 2 workstation is relocated.
- The digital twin must automatically detect and reflect this spatial change.
- The final model must be quantitatively evaluated against independently measured ground-truth positions.

## 3. Core Computational Pipeline

1. Sensor Fusion: Combine location reference information with relative movement estimation.
2. Worker Trajectory Estimation: Estimate worker trajectories over time.
3. Task Completion + Position: Associate completion events with estimated worker positions.
4. 3D Asset Position Update: Automatically create and update workstation assets.

## 4. Reference Materials

### Communication

Refer to the provided compressed folder named `week-07-example.zip`.

Inspect its architecture, connection methods, protocols, dependencies, and existing implementations before developing the communication layer.

Reuse compatible existing implementations rather than unnecessarily redesigning the communication infrastructure.

### Sensor Processing

Relevant open-source implementations will be provided separately.

Do not finalize the sensor-processing or sensor-fusion algorithms before reviewing these materials.

### 3D Assets

Initially, use simple web-based 3D geometries as placeholder assets.

GLB files will be provided later.

Separate asset rendering from position estimation and state management so that placeholder geometries can be replaced without changing the computational pipeline.

## 5. Development Roadmap

- Phase 01: Digital Twin Operating Map Foundation
- Phase 02: Sensor Connection and Communication
- Phase 03: Sensor Data Refinement and Interpretation
- Phase 04: Sensor Fusion and Worker Trajectory Estimation
- Phase 05: Task Completion and Spatial Discovery
- Phase 06: Digital Twin Adaptation
- Phase 07: Experimental Validation

Develop and validate each phase independently.

Do not proceed to the next phase without reviewing the current phase's implementation and acceptance criteria.

## 6. System Architecture Requirements

Maintain clear separation between:

- Communication layer
- Raw sensor data
- Processed sensor data
- Position estimation
- Task state management
- Digital twin state
- 3D visualization
- Experimental evaluation

Use consistent worker IDs, task IDs, asset IDs, run IDs, and timestamps across the system.

Maintain separate interfaces for simulated and real sensor data while allowing both to use the same downstream processing pipeline.

## 7. Development Constraints

- Do not hardcode physical workstation positions.
- Do not use ground-truth coordinates as inputs to the estimation algorithm.
- Do not assume that BLE or IMU measurements provide perfectly accurate positions.
- Do not fabricate sensor readings or present simulated measurements as real observations.
- Do not introduce unnecessary features outside the agreed experimental scope.
- Prioritize functional reliability, modularity, and quantitative validation over visual complexity.

The immediate priority is Phase 01. Implement only the requested phase and prepare clean interfaces for future integration.

## 8. Run the Phase 01 operating map

Use Node.js 22.18 or later and a browser with WebGL 2.

```sh
npm ci
npm run dev
```

Open the local address printed by Vite. `npm test` runs the state and coordinate tests. `npm run build` checks TypeScript and produces `dist/`. `npm run preview` serves that production build locally.

For the GitHub Pages project URL, build with `npm run build -- --base=/Data-Driven-DigitalTwin/`. The publishing branch is `gh-pages`, with the contents of `dist/` at its root alongside an empty `.nojekyll` file. Rebuild and update that branch when publishing new changes.

The Live workspace starts with three registered workers awaiting a position and four undiscovered task assets. **Orbit** supports left drag to rotate, right drag to pan and scroll to zoom. **Top** locks the camera overhead and supports left drag to pan. Use **Area** and **Spacing** to adjust the grid, and **Trajectories** to show or hide worker paths. The default area is 20 × 20 m with 1 m spacing, centered on the origin.

**Simulation** opens a form for manual test coordinates. Select a worker or task, enter X and Y in meters, and submit. The action changes from **Place** to **Update** once the selected entity has a position. Two distinct positions for a worker produce a visible path. Switching modes preserves each mode's state and displays its own log. Reloading the page starts fresh in-memory sessions.

### Source layout

- `src/domain/` defines IDs, coordinates, session state and updates.
- `src/scene/` renders the grid, camera, entity markers, trajectories and GLB models.
- `src/ui/` binds the inventory, log and manual simulation controls.
- `src/main.ts` connects the application and exposes the browser input interface.
- `tests/` exercises the coordinate mapping, state changes and mode isolation.

### Design tokens

Edit the YAML front matter in [DESIGN.md](DESIGN.md) to change the design system. Vite generates CSS variables for colors (`--color-*`), typography (`--type-*`), radii (`--radius-*`), spacing (`--space-*`), and components (`--component-*`). The 3D workspace reads its palette from the same stylesheet. The dev server reloads the page when DESIGN.md changes, starting a fresh session. The app bundles the document's Inter substitute and JetBrains Mono locally.

### External inputs

External code on the page can supply positions in Live via `window.digitalTwin`. In a browser console, the following are example manual calls for acceptance testing. Run them after verifying the empty startup state.

```js
const twin = window.digitalTwin
const start = Date.now()
const at = (x, y, offset = 0) => ({
  position: { x, y },
  observedAt: new Date(start + offset).toISOString(),
})

twin.updateWorker('worker-a', at(-3, 2))
twin.updateWorker('worker-a', at(1.5, 4, 1))
twin.createAsset('task-2', at(3, -2))
twin.updateAsset('task-2', at(4, -3, 1))
twin.getAsset('task-2')
twin.getSnapshot()
```

The registered IDs are `worker-a` through `worker-c` and `task-1` through `task-4`. Each task has a stable asset ID such as `asset-task-2`. Positions are finite meter coordinates and observation times are ISO 8601 strings with a time zone. The renderer maps physical `(x, y)` to scene `(x, 0, y)`. The asset API requires a create call before updates and rejects duplicate creates. Read the current position and previous changes through `getAsset(taskId)`. The optional `subscribe(listener)` returns an unsubscribe function. Event records include the run ID, mode, observation timestamp and old/new positions for movement events.

### GLB model replacement

Call `await window.digitalTwin.setAssetModel('task-2', './models/task-2.glb')` with the URL of a GLB served by the app. This sets the renderer's visual for Task 2 in both modes. Author models with Y up, one unit per meter and the origin at the floor contact point. The method returns `true` after a successful load. A failed load leaves the placeholder visible. Pass `null` to restore the placeholder. The model and its placeholder use the same placement and stable asset ID.

### Browser acceptance checks

1. Open the app fresh. Verify that Live shows three awaiting workers, four undiscovered tasks, and only the grid and axes on the map.
2. Orbit, pan, zoom, reset the camera, and switch to Top. Change spacing and area and confirm the grid changes.
3. Run the external-input example. Confirm one Worker A with a visible path and one Task 2 at its final coordinate. Repeat `createAsset` for Task 2 and confirm it returns `already-placed`. Inspect `getAsset('task-2').history` and the event log for both asset positions.
4. Switch to Simulation. Enter two distinct coordinates each for a worker and task. Verify the worker path, the asset's final position and the Simulation log labels. Switch to Live and confirm its earlier state and log are still visible.
5. When a GLB is available, register it for a placed task. Confirm the model displays at the same position, moves with the task and returns to the placeholder when cleared.
