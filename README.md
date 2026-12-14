# Data Twin

8 × 2 m 실험 공간에서 발목에 찬 웨어러블의 신호를 받아, 브라우저의 3D 작업공간에 Worker A의 추정 위치를 띄운다. 출발점은 작업자의 움직임을 통해 작업대 위치까지 알아낼 수 있을까 하는 질문이었다. 지금까지 완성한 범위는 한 작업자의 센서 데이터를 받아 위치를 추정하고 그 결과를 화면에 반영하는 데까지다.

[공개 대시보드](https://kikipark-0202.github.io/Data-Driven-DigitalTwin/)에서 3D 공간과 화면 구성을 볼 수 있다. 실제 센서 데이터와 Worker A의 위치를 보려면 실험 공간의 Mac에서 수신 서버를 실행해야 한다.

## 화면에서 할 수 있는 일

- **Workspace**에서 실제 공간을 담은 GLB를 둘러볼 수 있다. Worker A의 위치는 작업대 모양의 작은 GLB 마커로 표시한다. 이 마커는 작업자를 나타낸다. `Orbit`과 `Top`으로 시점을 바꿀 수 있고, `Beacon locations`에서 비콘 좌표와 작업공간 범위를 확인할 수 있다.
- **Workers**에서 Worker A에 마우스를 올리거나 클릭하면 위치 좌표와 관측 시각, 위치 상태, 3축 가속도와 자이로, 앵커별 RSSI가 열린다. 마지막 위치를 유지 중이거나 관측이 오래된 경우에는 마지막 관측 시각도 함께 표시한다.
- **Event log**에는 BLE 위치 관측과 실제로 수용한 융합 위치 갱신이 각각 기록된다. 그 아래에서 Mac이 직접 수신한 네 비콘의 신호 세기와 수신 이력을 보고, 비콘을 선택해 차트와 로그를 좁혀 볼 수 있다.

## 위치를 계산하는 방법

```text
WORKER_A의 ESP32-S3 · BLE RSSI와 MPU6050 표본
  → Wi-Fi / MQTT → Mac의 Python 수신 서버
  → BLE 위치 추정과 IMU 정지 판정 → Model F
  → /api/positions → Three.js의 Worker A 마커
```

위치 계산에는 **웨어러블이 측정한** Anchor 01·02·04의 RSSI를 쓴다. 획득 시각 기준으로 최근 3초 표본의 중앙값을 앵커마다 구하고, 보정값으로 거리를 환산해 1초마다 BLE 위치를 계산한다. Anchor 03의 RSSI도 상세 패널에서 볼 수 있다. Mac이 별도로 수신하는 RSSI는 하단 비콘 진단용이다. [앵커 좌표](tools/ble-anchor-map/anchor_config.json) · [RSSI 보정값](reports/step-03-e/candidate-calibration.json)

Model A는 BLE 거리로 제약 없는 위치를 구하고, Model B는 같은 거리를 써서 8 × 2 m 범위 안에서 해를 구한다. 현재 화면의 기본값인 **Model F**는 Model B에 IMU의 정지 판정과 직전 위치를 함께 사용한다. 정지 중에는 기존 위치를 우선 유지한다. 비정지 중 새 위치가 들어오면 가능한 변위 범위에 있는지 확인한 뒤 받아들인다. IMU 표본을 사용할 수 없으면 새 갱신을 보류한다. 표본은 작업자, 부팅, 세션별로 처리한다. [라이브 위치 처리](tools/ble-anchor-map/live_positions.py) · [동결된 융합 설정](reports/step-06-c/fusion-config.json)

| 서버 주소 | 응답 |
| --- | --- |
| `/api/state` | Mac에서 수신한 비콘 광고와 RSSI 이력 |
| `/api/wearables` | 웨어러블의 최신 BLE·IMU 관측 |
| `/api/positions` | Model A·B·F의 추정 결과, IMU 판정, 위치의 획득 시각과 갱신 상태 |

## 만들면서 바꾼 것

**보정식보다 비콘 실물부터 확인해야 했다.** 첫 보정에서 일부 비콘은 거리가 멀어질수록 RSSI가 오히려 강해졌다. 현장을 다시 보니 01번과 04번이 설정과 서로 바뀐 위치에 놓여 있었다. 배치를 바로잡고 비콘을 하나씩 껐다 켜면서 실제 ID를 확인했다. 오른쪽 비콘에 가까운 지점에서도 다시 측정했다. 그 결과 01·02·04번이 예비 보정 기준을 통과했고, 03번은 수집과 진단에만 남겼다.

**BLE만으로는 정지한 사람의 위치도 크게 흔들렸다.** 보정에 쓰지 않은 네 지점에서 위치를 검증했을 때 오차 중앙값은 **2.898 m**였다. 240번의 평가 중 71번에서 좌표를 얻었고, 그중 64번은 작업공간 밖이었다. 같은 기록을 공통 유효 시각으로 다시 비교했을 때 작업공간 제약을 넣은 Model B의 중앙 오차는 **2.859 m에서 1.816 m**로 줄었다. 다만 유효 해의 **87.5%**가 경계에 몰렸고, 폭 방향인 Y축의 이동은 여전히 구분하기 어려웠다. 스캔 시간을 늘린 실험에서도 라이브 유효율이 첫 회 **88.3%**, 반복 회 **66.7%**로 달라 사전에 정한 기준을 충족하지 못했다.

**좌표 변화와 실제 이동을 따로 기록하기로 했다.** 장치를 30초 동안 움직이지 않았는데 연속한 유효 BLE 좌표는 최대 **3.436 m**까지 뛰었다. 기존 화면은 좌표가 바뀔 때마다 이동으로 기록해 그동안 `worker.moved`를 12번 남겼다. 이후 BLE 좌표는 관측으로 저장하고, 융합에서 받아들인 새 좌표는 위치 갱신으로 남기도록 바꿨다.

**보행 분류는 접고 정지 여부만 쓰기로 했다.** 발목에 착용한 초기 보행 기록에서는 평가 창의 **72.79%**에서 IMU가 측정 범위 끝에 닿았다. 실제 레지스터와 원시값을 확인하고 가속도 범위를 ±8 g, 자이로 범위를 ±1000 °/s로 넓혔다. 다음 파일럿에서는 포화가 사라졌지만, 기존 분류기의 보행 재현율은 **85.29%**로 목표인 90%에 못 미쳤다. 지금은 IMU의 역할을 정지 여부를 판단하는 데로 좁혔다. 센서 표본이 부족하거나 오래되면 판정을 보류한다.

## 어디까지 확인했나

실제 WORKER_A에서 받은 **1,243개 MQTT 패킷**으로 130초 동안 라이브 데이터 흐름을 확인했다. 그 사이 Model F가 수용한 **29번의 위치 갱신**이 3D 마커에 반영됐다. 갱신 29건은 모두 작업공간 경계에 있었다. 이때는 센서에서 화면까지 이어지는 과정을 확인하는 데 집중했고, 실제 이동 경로의 정답 좌표는 별도로 측정하지 않았다.

실험의 원본 MQTT 기록과 상세 보고서는 로컬에 보관한다. 공개 저장소에는 실행에 필요한 보정과 융합 설정을 포함했다.

## 실행하기

### 화면 개발

Node.js 22.18 이상과 WebGL 2를 지원하는 브라우저가 필요하다.

```sh
npm ci
npm run dev
```

루트의 `index.html`과 `src/styles.css`를 수정하면 개발 화면에 반영된다. 색상과 간격 토큰은 [DESIGN.md](DESIGN.md)의 YAML 헤더에 있다. `npm run build`로 배포용 `dist/`를 만들고 `npm run preview`로 확인할 수 있다.

### 실제 센서 연결

Mac에 Xcode Command Line Tools와 Python 3 환경이 필요하다. Python 환경에는 NumPy, SciPy, `paho-mqtt` 2.x를 설치한다. `--mqtt-config-dir`에는 기존 `mqtt_config.py`, 비공개 `mqtt_config_local.py`, TLS CA 파일이 있는 디렉터리를 지정한다. 실행 후 터미널에 표시된 로컬 주소를 연다. [비콘 수신기 설정](firmware/ble_anchor/README.md#live-data-map-on-macos) · [웨어러블 설정](firmware/wearable/README.md)

```sh
npm run start:ble -- --mqtt-config-dir /path/to/esp32
```

비교가 필요하면 로컬 서버에 `--positioning-model model_a` 또는 `--positioning-model model_b`를 지정할 수 있다. 기본값은 `model_f`다. 브라우저에서 외부 위치를 연결할 때는 `window.digitalTwin.updateWorker`를 사용할 수 있다.

### 테스트와 배포

```sh
npm test
python3 -B -m unittest discover -s tools/ble-anchor-map -p 'test_*.py'
npm run build -- --base=/Data-Driven-DigitalTwin/
```

웹 테스트는 17개, 원본 기록을 포함한 로컬 Python 테스트는 83개를 통과했다. 공개 저장소에서 Python 테스트를 돌리면 `calibration-R-P05.jsonl`과 `step-06-b-W01-R03-*.jsonl`이 필요한 재생 테스트 3개는 건너뛴다. GitHub Pages는 `gh-pages` 브랜치의 루트에서 `dist/` 내용과 `.nojekyll`을 제공한다.

### 코드 위치

| 경로 | 역할 |
| --- | --- |
| [`firmware/`](firmware/) | 고정 비콘 광고와 ESP32 웨어러블 센서 수집 |
| [`tools/ble-anchor-map/`](tools/ble-anchor-map/) | Mac 수신 서버, BLE 위치 계산, IMU 판정과 융합 |
| [`src/domain/`](src/domain/) | 좌표 변환과 작업자 상태·이벤트 |
| [`src/scene/`](src/scene/) · [`src/ui/`](src/ui/) | 3D 공간과 대시보드 표시 |
