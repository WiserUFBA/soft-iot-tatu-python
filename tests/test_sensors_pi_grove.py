"""Test of src/sensorsExamples/sensors_pi_grove.py with fake hardware.

    python3 tests/test_sensors_pi_grove.py

A stub replaces smbus2 and grove.gpio, a fake replaces each measurement of the
kernel dht11 driver (the real read is checked against a fake sysfs folder), and a
fake clock replaces time.sleep and time.monotonic in the main thread, so the test
needs no Raspberry Pi and takes under a second. Exit code 1 on failure.
"""
import importlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time as real_time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLES = os.path.join(os.path.dirname(HERE), "src", "sensorsExamples")
MODULE = os.path.join(EXAMPLES, "sensors_pi_grove.py")
FAILS = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


def raises(exc, fn, *args, **kwargs):
    """The message of the exception raised by fn, or None."""
    try:
        fn(*args, **kwargs)
    except exc as e:
        return str(e)
    return None


class FakeClock:
    """Fake time for the main thread; the SGP41 warm-up thread keeps the real one."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def _main(self):
        return threading.current_thread() is threading.main_thread()

    def monotonic(self):
        return self.now if self._main() else real_time.monotonic()

    def sleep(self, s):
        if not self._main():
            return real_time.sleep(s)
        self.sleeps.append(s)
        self.now += s


CLOCK = FakeClock()


class FakeBus:
    """I2C bus with only the ADC of the HAT at 0x08 (no SGP41)."""
    a2 = []      # values returned by the A2 register (0x12), in order
    reads = []   # registers read

    def __init__(self, n):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def write_byte(self, addr, reg):
        if addr != 0x08:
            raise OSError(121, "Remote I/O error")

    def read_word_data(self, addr, reg):
        if addr != 0x08:
            raise OSError(121, "Remote I/O error")
        FakeBus.reads.append(reg)
        if reg == 0x12 and FakeBus.a2:
            return FakeBus.a2.pop(0)
        return 4

    def i2c_rdwr(self, *msgs):
        raise OSError(121, "Remote I/O error")


class FakeDHT:
    """Stands for _dht_read_iio: one measurement of the kernel driver."""
    results = []  # (humi, temp) or an OSError, in order
    calls = []    # fake clock at each measurement

    @staticmethod
    def read():
        FakeDHT.calls.append(CLOCK.now)
        r = FakeDHT.results.pop(0) if FakeDHT.results else OSError(5, "Input/output error")
        if isinstance(r, OSError):
            raise r
        return r


class FakeGPIO:
    IN = "in"
    level = 1
    pin = None

    def __init__(self, pin, direction):
        FakeGPIO.pin = pin

    def read(self):
        return FakeGPIO.level


smbus2 = types.ModuleType("smbus2")
smbus2.SMBus = FakeBus
smbus2.i2c_msg = types.SimpleNamespace(write=lambda addr, data: None, read=lambda addr, n: None)
sys.modules["smbus2"] = smbus2
grove = types.ModuleType("grove")
grove.gpio = types.ModuleType("grove.gpio")
grove.gpio.GPIO = FakeGPIO
sys.modules["grove"] = grove
sys.modules["grove.gpio"] = grove.gpio

TMP = tempfile.mkdtemp()
os.environ["TATU_CONFIG"] = os.path.join(TMP, "nao-existe.json")  # no config at import

spec = importlib.util.spec_from_file_location("sensors_pi_grove", MODULE)
grv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(grv)
grv.time = CLOCK
real_dht_read_iio = grv._dht_read_iio
grv._dht_read_iio = FakeDHT.read

AMBIENTAL = ["dht22", "light", "loudness", "sgp41"]


def reset():
    CLOCK.now += 100.0  # past every cache
    CLOCK.sleeps.clear()
    FakeDHT.results, FakeDHT.calls = [], []
    FakeBus.a2, FakeBus.reads = [], []


check("without config.json no module is active", raises(RuntimeError, grv.lightSensor) is not None)

# pi-ambiental: loudnessSensor is the peak of 20 reads of A2, 50 ms apart
grv.configurar(AMBIENTAL)
reset()
FakeBus.a2 = [20, 25, 21, 980, 300, 22] + [20] * 14
peak = grv.loudnessSensor()
check("loudnessSensor returns the peak of the window", peak == 980)
check("loudnessSensor reads A2 (0x12) 20 times", FakeBus.reads.count(0x12) == 20)
check("loudnessSensor spreads the reads over about 1 s",
      len(CLOCK.sleeps) == 19 and abs(sum(CLOCK.sleeps) - 0.95) < 1e-9)

reset()
check("lightSensor still reads A0 (0x10) once", grv.lightSensor() == 4 and FakeBus.reads == [0x10])

# DHT22: a failed attempt is retried only 2 s later
reset()
FakeDHT.results = [OSError(110, "Connection timed out"), (55.04, 23.46)]
t = grv.temperatureSensor()
h = grv.humiditySensor()
check("DHT22 recovers on the second attempt", (t, h) == (23.5, 55.0))
check("DHT22 waits 2 s before the second attempt",
      len(FakeDHT.calls) == 2 and FakeDHT.calls[1] - FakeDHT.calls[0] >= 2.0)
check("humiditySensor uses the reading of temperatureSensor", len(FakeDHT.calls) == 2)

# DHT22: three failed attempts raise, and humidity gets the same error without new reads
reset()
err = raises(RuntimeError, grv.temperatureSensor)
check("DHT22 raises after 3 attempts, with the reason of the last one",
      err is not None and "3 tentativas" in err and err.endswith("Input/output error"))
check("DHT22 attempts are 2 s apart",
      len(FakeDHT.calls) == 3
      and all(b - a >= 2.0 for a, b in zip(FakeDHT.calls, FakeDHT.calls[1:])))
calls_before = len(FakeDHT.calls)
err2 = raises(RuntimeError, grv.humiditySensor)
check("humiditySensor reuses the failure without reading again",
      err2 == err and len(FakeDHT.calls) == calls_before)

# after the cache expires, a new reading happens
CLOCK.now += grv._DHT_TTL + 0.1
FakeDHT.results = [(60.0, 24.0)]
check("DHT22 reads again after the cache expires", grv.temperatureSensor() == 24.0)

# a sensor of another module is not read
reset()
err = raises(RuntimeError, grv.gasSensor)
check("gasSensor on a node without mq2 raises without touching the ADC",
      err is not None and "mq2" in err and FakeBus.reads == [])

# pi-ambiental with the mq2 extra
grv.configurar(AMBIENTAL + ["mq2"])
reset()
check("gasSensor reads A4 (0x14)", grv.gasSensor() == 4 and FakeBus.reads == [0x14])

# pi-seguranca with Temperature v1.2 and Light
grv.configurar(["flame", "mq2", "temperature-v1.2", "light"], temperature_offset=0.0)
reset()
FakeBus.a2 = [2129, 2131] * 4
t = grv.temperatureSensor()
check("Temperature v1.2: mean of 8 reads of A2 through the Seeed formula (2130 -> 26.69 °C)",
      t == 26.69 and FakeBus.reads == [0x12] * 8 and not FakeDHT.calls)
grv.configurar(["flame", "mq2", "temperature-v1.2", "light"], temperature_offset=-1.1)
reset()
FakeBus.a2 = [2483] * 8
check("Temperature v1.2 adds the temperatureOffset of the unit (2483 -> 34.26 - 1.1)",
      grv.temperatureSensor() == 33.16)
reset()
FakeBus.a2 = [20] * 8
err = raises(RuntimeError, grv.temperatureSensor)
check("Temperature v1.2 below -40 °C means disconnected", err is not None and "desconectado" in err)
check("humiditySensor on a node without dht22 raises", raises(RuntimeError, grv.humiditySensor) is not None)

FakeGPIO.level = 0
check("flameSensor: level 0 on D5 is a flame", grv.flameSensor() == 1 and FakeGPIO.pin == 5)
FakeGPIO.level = 1
check("flameSensor: level 1 on D5 is no flame", grv.flameSensor() == 0)

# pending modules raise instead of publishing the floating pin
grv.configurar(["flame", "mq2", "temperature-v1.2", "light"], pendentes=["light"])
reset()
err = raises(RuntimeError, grv.lightSensor)
check("a pending light raises 'pendente' without reading the ADC",
      err is not None and "pendente" in err and FakeBus.reads == [])
grv.configurar(["flame", "mq2", "dht22", "sgp41"], pendentes=["dht22", "sgp41"])
reset()
check("a pending dht22 raises 'pendente' without reading the driver",
      "pendente" in (raises(RuntimeError, grv.temperatureSensor) or "") and not FakeDHT.calls)
check("a pending sgp41 raises 'pendente' instead of -1",
      "pendente" in (raises(RuntimeError, grv.vocSensor) or ""))

# invalid module lists
check("loudness and temperature-v1.2 share A2",
      "A2" in (raises(ValueError, grv.configurar, ["loudness", "temperature-v1.2"]) or ""))
check("dht22 and temperature-v1.2 publish the same variable",
      "temperatureSensor" in (raises(ValueError, grv.configurar, ["dht22", "temperature-v1.2"]) or ""))
check("unknown module", "desconhecido" in (raises(ValueError, grv.configurar, ["bme280"]) or ""))
check("pending module outside the modules",
      raises(ValueError, grv.configurar, ["flame"], pendentes=["light"]) is not None)


# config.json
def write_config(name, cfg):
    path = os.path.join(TMP, name)
    with open(path, "w") as f:
        json.dump(cfg, f)
    return path


def sensors(*names):
    return [{"type": "int", "name": n} for n in names]


old_amb = write_config("amb.json", {"sensors": sensors("temperatureSensor", "humiditySensor", "lightSensor",
                                                       "loudnessSensor", "vocSensor", "noxSensor")})
m, p, off = grv._ler_config(old_amb)
check("old pi-ambiental config: modules from the sensor names",
      set(m) == set(AMBIENTAL) and not p and off == 0.0)
old_seg = write_config("seg.json", {"sensors": sensors("flameSensor", "gasSensor")})
check("old pi-seguranca config: modules from the sensor names",
      set(grv._ler_config(old_seg)[0]) == {"flame", "mq2"})
new = write_config("new.json", {
    "sensors": sensors("flameSensor", "gasSensor", "temperatureSensor", "lightSensor"),
    "modulos": ["flame", "mq2", "temperature-v1.2", "light"],
    "pendentes": ["light"], "temperatureOffset": 0.4})
check("new config: modulos, pendentes and temperatureOffset",
      grv._ler_config(new) == (["flame", "mq2", "temperature-v1.2", "light"], ["light"], 0.4))

# the real DHT22 read: finds the driver folder by its name and converts the thousandths
grv.configurar(AMBIENTAL)
with tempfile.TemporaryDirectory() as iio:
    # on the Pi the folders are iio:device0, iio:device1...; ':' is not valid in Windows names
    folders = {"device0": {"name": "other-adc\n"},
               "device1": {"name": "dht11@10\n", "in_temp_input": "25300\n",
                           "in_humidityrelative_input": "57100\n"}}
    for folder, files in folders.items():
        os.mkdir(os.path.join(iio, folder))
        for name, text in files.items():
            with open(os.path.join(iio, folder, name), "w") as f:
                f.write(text)
    grv._DHT_IIO, grv._dht_dir = iio, None
    check("driver read finds dht11 among the IIO devices and converts the thousandths",
          real_dht_read_iio() == (57.1, 25.3) and grv._dht_dir.endswith("device1"))

# no driver: a clear error that names the config.txt line, without retries
with tempfile.TemporaryDirectory() as iio:
    grv._DHT_IIO, grv._dht_dir = iio, None
    grv._dht_read_iio = real_dht_read_iio
    reset()
    err = raises(RuntimeError, grv.temperatureSensor)
    check("without the driver the error names dtoverlay=dht11,gpiopin=16",
          err is not None and "dtoverlay=dht11,gpiopin=16" in err and not CLOCK.sleeps)

# the old profile files still work on nodes installed before (old run.sh, no modulos)
sys.modules.pop("sensors_pi_grove", None)  # the wrapper must load a fresh copy
os.environ["TATU_CONFIG"] = old_seg
sys.path.insert(0, EXAMPLES)
seg = importlib.import_module("sensors_pi_seguranca")
check("sensors_pi_seguranca.py exposes the TATU functions of sensors_pi_grove.py",
      seg.flameSensor is sys.modules["sensors_pi_grove"].flameSensor and hasattr(seg, "gasSensor"))
check("sensors_pi_seguranca.py configures flame and mq2 from an old config.json",
      sys.modules["sensors_pi_grove"]._modulos == {"flame", "mq2"})

print("\n%d failure(s)" % len(FAILS) if FAILS else "\nall ok")
sys.exit(1 if FAILS else 0)
