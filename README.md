# Project: Zero-Blueprint Operational Digital Twin

## 1. Project Objective

Develop a web-based digital twin system that automatically discovers and updates the spatial positions of physical workstations using wearable sensor data.

The primary objective is to evaluate how accurately and reliably physical changes are automatically reflected in a digital twin.

Do not expand or modify the established experimental framework without explicit approval.

## 2. Experimental Configuration

- Three participants: Worker A, Worker B, and Worker C.
- Four sequential tasks: Task 1 → Task 2 → Task 3 → Task 4.
- Each participant independently repeats the entire sequence n times.
- Each participant carries an externally USB-powered ESP32-S3 wearable with an MPU6050 IMU, BLE scanning, and Wi-Fi/MQTT telemetry. Task completion will be inferred server-side from movement, dwell, and spatial transitions. [Wearable telemetry contract](firmware/wearable/README.md)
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

GitHub Pages hosts the dashboard and 3D assets. Live BLE reception, wearable telemetry, and worker positioning require the local Mac receiver described below.

The Live workspace starts with three registered workers awaiting a position. **Orbit** supports left drag to rotate, right drag to pan and scroll to zoom. **Top** locks the camera overhead and supports left drag to pan. Use **Area** and **Spacing** to adjust the grid, and **Trajectories** to show or hide worker paths. The default area is 20 × 20 m with 1 m spacing, centered on the origin.

Operating Map opens directly in Live mode. Reloading the page starts a fresh in-memory session.

### Live wearable telemetry

With `paho-mqtt` 2.x installed for Python, point the local server at the directory containing the existing `mqtt_config.py`, `mqtt_config_local.py`, and TLS CA file named in the config.

```sh
npm run start:ble -- --mqtt-config-dir /path/to/esp32
```

Open the printed address to view **Operating Map**. Hover over or select a worker to see position status, the latest IMU readings, and four anchor RSSI values. A worker becomes stale after five seconds without a new packet. Anchor readings age out of the recent count after ten seconds. The loopback server subscribes to the existing telemetry topic over TLS and serves the latest observations at `/api/wearables`. External worker coordinates are accepted through `window.digitalTwin`.

### Live BLE Data Map

On the Mac with the BLE receiver, run `npm run start:ble` and open the printed address. Scroll below the operating event log to see the four anchors, RSSI history, and reception log in **BLE Data Map**. Live BLE reception is available when the site is served by the local Mac receiver. [Receiver setup](firmware/ble_anchor/README.md#live-data-map-on-macos)

### Source layout

- `src/domain/` defines IDs, coordinates, session state and updates.
- `src/scene/` renders the grid, camera, entity markers, trajectories and GLB models.
- `src/ui/` binds the inventory, event log, live positions, wearable telemetry and BLE view.
- `src/main.ts` connects the application and exposes the browser input interface.
- `tests/` exercises the coordinate mapping, state changes and mode isolation.

Python tests run with `python3 -B -m unittest discover -s tools/ble-anchor-map -p 'test_*.py'`. Three replay tests require the original `calibration-R-P05.jsonl` and `step-06-b-W01-R03-*.jsonl` recordings under `captures/`. These recordings are kept locally. The replay tests skip when their recordings are unavailable.

### Design tokens

The YAML front matter in [DESIGN.md](DESIGN.md) supplies Vite with colors, typography, radii, spacing, motion, and breakpoint tokens. The stylesheet uses them for the dashboard and provides chart colors and font fallbacks. The 3D workspace reads its palette from that stylesheet. Editing the document reloads the page in development and starts a fresh session. Inter and JetBrains Mono are bundled locally.

### External inputs

External code on the page can supply worker positions in Live via `window.digitalTwin`. Run this example in the browser console on a fresh page without a wearable feed.

```js
const twin = window.digitalTwin
const start = Date.now()
const at = (x, y, offset = 0) => ({
  position: { x, y },
  observedAt: new Date(start + offset).toISOString(),
})

twin.updateWorker('worker-a', at(1, 0.6))
twin.updateWorker('worker-a', at(3, 1.4, 1))
twin.getSnapshot()
```

The registered IDs are `worker-a` through `worker-c`. Positions are finite meter coordinates and observation times are ISO 8601 strings with a time zone. The renderer maps physical `(x, y)` to scene `(x, 0, −y)`. `getSnapshot()` exposes worker positions and events. `subscribe(listener)` returns an unsubscribe function. Worker A uses the workshop bench GLB as its marker.

### Browser acceptance checks

1. Open Operating Map. Verify that the Live workspace and its 3D background render. If the receiver is running, confirm that wearable telemetry and available positions appear.
2. Orbit, pan, zoom, reset the camera, and switch to Top. Change spacing and area and confirm the grid changes.
3. Run the external-input example and confirm the Worker A marker and its path. Inspect `getSnapshot().workers` and the worker events in the event log.
4. Scroll to BLE Data Map below the event log, select an anchor filter, and return to the top of Operating Map. Verify that the same Live session, positions, and event log are still available.
