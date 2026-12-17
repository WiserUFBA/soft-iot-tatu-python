# soft-iot-tatu-python

CPython implementation of the TATU protocol for Linux single-board computers (Raspberry Pi, Intel Galileo, etc.).

TATU is a lightweight IoT protocol built on top of MQTT that lets a gateway or broker send commands to devices to read sensors (GET, FLOW, EVENT) and write actuators (POST), and stop ongoing operations (STOP). This implementation follows [version 1.2 of the specification](https://github.com/WiserUFBA/soft-iot-tatu-spec/blob/main/PROTOCOL.md).

It uses **paho-mqtt** with a single connection to the broker, for requests and responses, and one thread per task in FLOW and EVENT operations.

---

## Requirements

- Python 3.8+
- `paho-mqtt` — see `requirements.txt`
- An MQTT broker reachable from the device (e.g. Mosquitto)

```bash
pip install -r requirements.txt
```

---

## Quick start

### 1. Configure the device

Edit `config.json`:

```json
{
    "deviceName": "rpi4-grove-01",
    "mqttBroker": "192.168.1.100",
    "mqttPort": 1883,
    "mqttUsername": "",
    "mqttPassword": "",
    "topicPrefix": "dev/",
    "topicReq": "/REQ",
    "topicRes": "/RES",
    "topicErr": "/ERR",
    "sensors": [
        {"type": "float", "name": "temperatureSensor"},
        {"type": "float", "name": "humiditySensor"}
    ]
}
```

Optional key in the items of `sensors`: `"actuator": true` leaves the function out of the requests for the whole device, so a GET, FLOW or EVENT of all sensors does not call it. It only answers to its own name:

```json
{"type": "bool", "name": "ledActuator", "actuator": true}
```

#### Default flows (optional)

Specified in [TATU v1.1, Default flows](https://github.com/WiserUFBA/soft-iot-tatu-spec/blob/main/PROTOCOL.md#default-flows).

`defaultFlows` lists FLOW or EVENT requests that the device starts by itself after the first successful connection to the broker, without any external request. Each item is exactly a TATU request payload; an item without `sensor` covers the whole device (one task with all sensors, same as `"sensor": "<deviceName>"`).

```json
"defaultFlows": [
    {"method": "FLOW", "time": {"collect": 2, "publish": 10}},
    {"method": "EVENT", "sensor": "flameSensor", "time": {"collect": 1}}
]
```

- Started once per process run (once per boot). Broker reconnections do not restart or duplicate them.
- Messages on `RES` are identical to those of a requested FLOW or EVENT. Invalid items publish the usual errors on `ERR` (`INVALID_PARAMS`, `SENSOR_NOT_FOUND`); items with another method are ignored.
- A FLOW or EVENT request for the same sensor replaces the default task, and STOP ends it, until the next boot.
- Without `defaultFlows`, nothing starts until a request arrives.

The end-to-end test runs `main.py` against a minimal local broker: `python3 tests/test_default_flows.py` (needs `paho-mqtt`). The rules of each request have unit tests with no dependencies: `python3 tests/test_tatu_requests.py`.

#### Presence (HEARTBEAT)

Specified in [TATU v1.1, Presence](https://github.com/WiserUFBA/soft-iot-tatu-spec/blob/main/PROTOCOL.md#presence-heartbeat). TATU does not publish [HEALTH](https://github.com/WiserUFBA/soft-iot-tatu-spec/blob/main/PROTOCOL.md#health-health) here: on the Raspberry nodes, a separate service of iot-infrastructure does.

After each connection to the broker, the device publishes on `{topicPrefix}{deviceName}/HEARTBEAT`, retained and with QoS 1:

```json
{"device": "rpi4-grove-01", "status": "ok"}
```

The same connection carries the requests, the responses and the data of the tasks, so `ok` covers them all. On it the device leaves a Last Will on the same topic, also retained and with QoS 1:

```json
{"device": "rpi4-grove-01", "status": "error", "reason": "offline"}
```

- The broker publishes the Last Will when the connection ends without DISCONNECT: process killed, device hung, no power or no network. With the 60 s keepalive it comes at most 90 s after the failure; if the process dies and the system closes the socket, right away (`systemctl stop`, `kill -9`).
- On the next connection the `ok` replaces the retained `offline`. A subscriber to `dev/+/HEARTBEAT` gets the current state of every device as soon as it subscribes.
- The optional key `topicHeartbeat` changes the suffix (default `/HEARTBEAT`), like `topicReq`, `topicRes` and `topicErr`.
- To clear the retained state of a device taken out of service: `mosquitto_pub -r -n -t dev/<deviceName>/HEARTBEAT`.

### 2. Implement your sensors

Each name in `sensors` must match a function in `sensors.py`. See `sensorsExamples/` for hardware-specific examples.

`sensors_pi_grove.py`, the file of the Raspberry nodes of iot-infrastructure, has a test with fake hardware (no Raspberry Pi needed): `python3 tests/test_sensors_pi_grove.py`.

### 3. Run

```bash
python3 main.py
```

---

## TATU protocol reference

All requests are JSON published to `{topicPrefix}{deviceName}{topicReq}/...`.
All responses are published to `{topicPrefix}{deviceName}{topicRes}`.
Errors are published to `{topicPrefix}{deviceName}{topicErr}`.
Presence is published to `{topicPrefix}{deviceName}/HEARTBEAT` (see Presence above).

### GET — one-shot read

```json
{"method": "GET", "sensor": "temperatureSensor"}
```

Response:
```json
{
  "header": {"method": "GET", "device": "rpi4-grove-01", "sensor": "temperatureSensor"},
  "payload": {"sensors": [{"temperatureSensor": [24.2]}]}
}
```

Use `"sensor": "rpi4-grove-01"` (the device name), or leave `sensor` out, to read all sensors at once. If one of them fails, the response carries the others, and `SENSOR_READ_ERROR` (`<sensor>: <error>`) is published on `/ERR` for each one that failed. If all fail, there is no response.

---

### FLOW — periodic collection

Collects values every `collect` seconds and publishes a batch every `publish` seconds.

**Constraints:** `collect` and `publish` must be positive integers, and `publish` ≥ `collect` ([time values](https://github.com/WiserUFBA/soft-iot-tatu-spec/blob/main/PROTOCOL.md#time-values)). `1.9`, `"5"` and `true` are refused; `5.0` is 5. There is no maximum period.

```json
{"method": "FLOW", "sensor": "temperatureSensor", "time": {"collect": 5, "publish": 30}}
```

Response (every `publish` seconds):
```json
{
  "header": {
    "method": "FLOW", "device": "rpi4-grove-01", "sensor": "temperatureSensor",
    "time": {"collect": 5, "publish": 30}
  },
  "payload": {"sensors": [{"temperatureSensor": [24.2, 24.5, 24.5, 24.8, 24.5, 24.5]}]}
}
```

A read error does not end the task: the sample is left out of the batch, and `SENSOR_READ_ERROR` is published on `/ERR` once per sensor per batch.

A batch has no limit of samples. EVENT in windowed mode keeps at most 30 changes per sensor per window ([buffer limits](https://github.com/WiserUFBA/soft-iot-tatu-spec/blob/main/PROTOCOL.md#buffer-limits)).

---

### EVENT — change detection

Polls the sensor every `collect` seconds and publishes when the value changes. The current value is published immediately on creation as a reference baseline.

**Constraints:** `collect` must be a positive integer and `publish` (if given) must be `0` or an integer ≥ `collect`.

#### Immediate mode (`publish` omitted or `0`)

Publishes as soon as a change is detected.

```json
{"method": "EVENT", "sensor": "soundSensor", "time": {"collect": 1}}
```

Response on creation (initial value):
```json
{
  "header": {"method": "EVENT", "device": "rpi4-grove-01", "sensor": "soundSensor", "time": {"collect": 1, "publish": 0}},
  "payload": {"sensors": [{"soundSensor": [4]}]}
}
```

#### Windowed mode (`publish` > 0)

Buffers only changed values and publishes them in a batch every `publish` seconds. Skips the publish if nothing changed in the window.

```json
{"method": "EVENT", "sensor": "soundSensor", "time": {"collect": 1, "publish": 30}}
```

Response every 30 s (only if changes occurred):
```json
{
  "header": {"method": "EVENT", "device": "rpi4-grove-01", "sensor": "soundSensor", "time": {"collect": 1, "publish": 30}},
  "payload": {"sensors": [{"soundSensor": [6, 4, 5, 61, 72, 4]}]}
}
```

For the whole device (`sensor` with the device name, or absent), the initial response carries all the sensors, and each of the next ones only those that changed.

A read error does not end the task: the sensor keeps its last value, and `SENSOR_READ_ERROR` is published on `/ERR` once, until the next good read.

---

### POST — actuator write

```json
{"method": "POST", "sensor": "ledActuator", "value": true}
```

`sensor` is required and must be in `sensors`: POST never covers the whole device.

Response:
```json
{
  "header": {"method": "POST", "device": "rpi4-grove-01", "sensor": "ledActuator", "value": true},
  "payload": {"value": true}
}
```

---

### STOP — stop an ongoing operation

```json
{"method": "STOP", "sensor": "temperatureSensor", "target": "FLOW"}
```

- `target`: `"FLOW"` or `"EVENT"`. Defaults to `"FLOW"` if omitted.
- `sensor`: required. Omitting it produces an `INVALID_PARAMS` error. If the target task is not running, produces a `STOP_NOT_FOUND` error.

---

### Error response

Published to `/ERR` when a request cannot be fulfilled:
```json
{"code": "SENSOR_NOT_FOUND", "message": "unknownSensor"}
```

| Code | Cause |
|---|---|
| `SENSOR_NOT_FOUND` | Sensor name not in `config.json`; POST without `sensor` or with the device name |
| `INVALID_PARAMS` | Missing or invalid `time` fields; STOP without `sensor` |
| `UNKNOWN_METHOD` | Unrecognised `method` value |
| `STOP_NOT_FOUND` | STOP target task is not running |
| `SENSOR_READ_ERROR` | Exception while reading or writing the sensor |

---

## Related projects

- [soft-iot-tatu-spec](https://github.com/WiserUFBA/soft-iot-tatu-spec) — canonical protocol specification
- [soft-iot-tatu-upython](https://github.com/WiserUFBA/soft-iot-tatu-upython) — MicroPython version (ESP8266, Raspberry Pi Pico W)
