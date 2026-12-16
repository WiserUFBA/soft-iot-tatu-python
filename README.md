# soft-iot-tatu-python

CPython implementation of the **TATU protocol** for Linux single-board computers (Raspberry Pi, Intel Galileo, etc.).

TATU is a lightweight IoT protocol built on top of MQTT for reading sensors and writing actuators. See [soft-iot-tatu-spec](https://github.com/WiserUFBA/soft-iot-tatu-spec) for the full protocol specification.

This implementation uses **paho-mqtt** with a single connection to the broker, for requests and responses, and one thread per task in FLOW and EVENT operations.

---

## Quick start

See [`src/tatu/README.md`](src/tatu/README.md) for requirements, configuration, sensor implementation, and the full protocol reference.

---

## Sensor examples

Ready-to-use `sensors.py` files for Grove hardware are in [`src/sensorsExamples/`](src/sensorsExamples/):

| File | Hardware | TATU variables |
|------|----------|----------------|
| [`sensors_rpi4_grove.py`](src/sensorsExamples/sensors_rpi4_grove.py) | RPi4 + Grove Base HAT | `temperatureSensor`, `humiditySensor`, `lightSensor`, `soundSensor`, `ultrasonicSensor`, `vocSensor`, `noxSensor` |
| [`sensors_rpi_zero_grove.py`](src/sensorsExamples/sensors_rpi_zero_grove.py) | RPi Zero W 2 + Grove Base HAT | `temperatureSensor`, `humiditySensor`, `lightSensor`, `soundSensor`, `ultrasonicSensor` |
| [`sensors_pi_grove.py`](src/sensorsExamples/sensors_pi_grove.py) | RPi4 or Pi Zero 2 W + Grove Base HAT (profiles `pi-ambiental` and `pi-seguranca`) | any of `flameSensor`, `temperatureSensor`, `humiditySensor`, `lightSensor`, `loudnessSensor`, `gasSensor`, `vocSensor`, `noxSensor`, by the modules of the node |
| [`sensors_pi_ambiental.py`](src/sensorsExamples/sensors_pi_ambiental.py), [`sensors_pi_seguranca.py`](src/sensorsExamples/sensors_pi_seguranca.py) | the same | thin wrappers of `sensors_pi_grove.py`, kept for nodes installed before it |

Install Grove HAT dependencies before using these examples:

```bash
pip install -r src/sensorsExamples/requirements-grove-hat.txt
```

> **If you use `iot-infrastructure`:** the `run.sh` for each device handles the symlink automatically — do not copy manually.

Validate each function before starting TATU (run from inside `src/tatu/`):

```bash
cd src/tatu
python3 -c "import sensors; print(sensors.temperatureSensor())"
```

---

## Hardware notes — Grove Base HAT (validated at IC/UFBA, 2026-09-09)

These issues are already resolved in the example files. Read this to avoid debugging known problems.

### ADC responds at 0x08, not 0x04

Seeed documentation says the Grove Base HAT ADC is at `0x04`. On the IC/UFBA hardware (and likely others) it responds at **`0x08`**. Always use `ADC(0x08)`:

```python
from grove.adc import ADC
_adc = ADC(0x08)   # 0x04 does not work on this hardware
```

### SGP41 does not appear in i2cdetect

`i2cdetect -y 1` does not show the SGP41 (address `0x59`) even when correctly connected. This is a known BCM2835 bug: the SGP41 clock-stretches during probe and the BCM2835 interprets it as NACK.

**The sensor communicates normally** — only the i2cdetect probe fails.

**Required workaround:** add to `/boot/firmware/config.txt` and reboot:

```ini
dtparam=i2c_arm_baudrate=10000
```

**Confirm the sensor is present:**

```bash
sudo i2ctransfer -y 1 w2@0x59 0x36 0x82 r9@0x59
```

9 bytes returned → sensor OK. Error → check cable/port.

Do **not** use `sensirion-i2c-sgp41` — the examples use `smbus2` directly with manual CRC-8, which is lighter and avoids the Sensirion library dependency.

### ultrasonicSensor — 1 s timeout

The Grove Ultrasonic Ranger driver can block indefinitely if no echo is received (object out of range or absent). The examples solve this with a daemon thread and timeout, returning `-1.0` if no echo arrives within 1 s. Safe to include in FLOW with nothing in front of the sensor.

### SGP41 — ~10 s warmup

The SGP41 needs ~10 s of conditioning before producing stable readings. Returns `-1` during warmup. TATU is not blocked — early FLOW readings will be `-1`.

SRAW values (0–65535) are raw signals. VOC/NOx indices (0–500) require the Sensirion Gas Index Algorithm, applied server-side.

### Modules of a node in `sensors_pi_grove.py`

One file serves every Raspberry node of the Phase 1. The `config.json` of the node lists the Grove modules mounted on it, and each module has a fixed port, the same on the RPi4 HAT and on the Zero HAT:

| Module | Port | TATU variables |
|---|---|---|
| `flame` | D5 | `flameSensor` (1 with a flame, 0 without) |
| `dht22` | D16 | `temperatureSensor` (°C), `humiditySensor` (%) |
| `light` | A0 | `lightSensor` (ADC count, 0 to 4095) |
| `loudness` | A2 | `loudnessSensor` (peak ADC count in about 1 s) |
| `temperature-v1.2` | A2 | `temperatureSensor` (°C, Seeed formula plus the `temperatureOffset` of the unit) |
| `mq2` | A4 | `gasSensor` (ADC count, 0 to 4095) |
| `sgp41` | I2C 0x59 | `vocSensor`, `noxSensor` (SRAW, 0 to 65535) |

```json
"modulos": ["flame", "mq2", "temperature-v1.2", "light"],
"pendentes": ["light"],
"temperatureOffset": 0.0
```

`pendentes` lists modules configured but not mounted yet: their variables raise, and TATU publishes an empty list and `SENSOR_READ_ERROR` instead of the value of a floating ADC pin. `loudness` and `temperature-v1.2` share A2, and `dht22` and `temperature-v1.2` publish the same variable, so a node with either pair does not start. The `instalar_no.sh` script of iot-infrastructure writes the three fields from its `devices/inventory.yml`. Without `modulos` (a node installed before this file), the modules come from the names in `sensors`, with the DHT22 for `temperatureSensor`.

The Temperature Sensor v1.2 uses the same conversion as the `esp-temperatura` profile of soft-iot-tatu-upython. On the HAT, at 3.3 V, it did not saturate up to 34 °C (iot-infrastructure#25).

### DHT22: kernel driver in `sensors_pi_grove.py`

`sensors_pi_grove.py` reads the DHT22 through the kernel `dht11` driver (it handles the DHT22 too), enabled by one line in `/boot/firmware/config.txt` and a reboot:

```
dtoverlay=dht11,gpiopin=16
```

GPIO 16 is port D16 of the HAT. The driver times each pulse by interrupt and exposes the reading in `/sys/bus/iio/devices/iio:deviceN/` (`in_temp_input` and `in_humidityrelative_input`, in thousandths). The `instalar_no.sh` script of iot-infrastructure adds the line on every Raspberry node.

The older examples (`sensors_rpi4_grove.py`, `sensors_rpi_zero_grove.py`) still use `grove.grove_temperature_humidity_sensor.DHT`, which times the pulses by counting loop iterations in Python. Read alone on an RPi4 and on a Pi Zero 2 W (IC/UFBA, 2026-12-03), it failed in 22 to 42% of the attempts, every 2 or 5 s; the kernel driver failed in 1 of 240 readings, every 5 s, on the same nodes and sensors. The adafruit library (`adafruit_dht`) is not used: it conflicts with Grove Base HAT GPIO on RPi.

---

## Related projects

- [soft-iot-tatu-spec](https://github.com/WiserUFBA/soft-iot-tatu-spec) — canonical protocol specification
- [soft-iot-tatu-upython](https://github.com/WiserUFBA/soft-iot-tatu-upython) — MicroPython version (ESP8266, Raspberry Pi Pico W)
- [docs/architecture.md](docs/architecture.md) — component architecture and design notes
