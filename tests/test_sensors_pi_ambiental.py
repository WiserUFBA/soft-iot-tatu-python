"""Test of src/sensorsExamples/sensors_pi_ambiental.py with fake hardware.

    python3 tests/test_sensors_pi_ambiental.py

Stubs replace smbus2 and grove, and a fake clock replaces time.sleep and
time.monotonic in the main thread, so the test needs no Raspberry Pi and takes
under a second. Exit code 1 on failure.
"""
import importlib.util
import os
import sys
import threading
import time as real_time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
MODULE = os.path.join(os.path.dirname(HERE), "src", "sensorsExamples", "sensors_pi_ambiental.py")
FAILS = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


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
    results = []  # (humi, temp) or (None, reason), in order
    calls = []    # fake clock at each _read

    def __init__(self, dht_type, pin):
        pass

    def _read(self):
        FakeDHT.calls.append(CLOCK.now)
        if FakeDHT.results:
            return FakeDHT.results.pop(0)
        return None, "checksum error!"


smbus2 = types.ModuleType("smbus2")
smbus2.SMBus = FakeBus
smbus2.i2c_msg = types.SimpleNamespace(write=lambda addr, data: None, read=lambda addr, n: None)
grove = types.ModuleType("grove")
grove_dht = types.ModuleType("grove.grove_temperature_humidity_sensor")
grove_dht.DHT = FakeDHT
sys.modules.update({"smbus2": smbus2, "grove": grove,
                    "grove.grove_temperature_humidity_sensor": grove_dht})

spec = importlib.util.spec_from_file_location("sensors_pi_ambiental", MODULE)
amb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(amb)
amb.time = CLOCK


def reset():
    CLOCK.now += 100.0  # past every cache
    CLOCK.sleeps.clear()
    FakeDHT.results, FakeDHT.calls = [], []
    FakeBus.a2, FakeBus.reads = [], []


# loudnessSensor: peak of 20 reads of A2, 50 ms apart
reset()
FakeBus.a2 = [20, 25, 21, 980, 300, 22] + [20] * 14
peak = amb.loudnessSensor()
check("loudnessSensor returns the peak of the window", peak == 980)
check("loudnessSensor reads A2 (0x12) 20 times", FakeBus.reads.count(0x12) == 20)
check("loudnessSensor spreads the reads over about 1 s",
      len(CLOCK.sleeps) == 19 and abs(sum(CLOCK.sleeps) - 0.95) < 1e-9)

reset()
check("lightSensor still reads A0 (0x10) once", amb.lightSensor() == 4 and FakeBus.reads == [0x10])

# DHT22: a failed attempt is retried only 2 s later
reset()
FakeDHT.results = [(None, "checksum error!"), (55.04, 23.46)]
t = amb.temperatureSensor()
h = amb.humiditySensor()
check("DHT22 recovers on the second attempt", (t, h) == (23.5, 55.0))
check("DHT22 waits 2 s before the second attempt",
      len(FakeDHT.calls) == 2 and FakeDHT.calls[1] - FakeDHT.calls[0] >= 2.0)
check("humiditySensor uses the reading of temperatureSensor", len(FakeDHT.calls) == 2)

# DHT22: three failed attempts raise, and humidity gets the same error without new reads
reset()
err = None
try:
    amb.temperatureSensor()
except RuntimeError as e:
    err = str(e)
check("DHT22 raises after 3 attempts", err is not None and "3 tentativas" in err)
check("DHT22 attempts are 2 s apart",
      len(FakeDHT.calls) == 3
      and all(b - a >= 2.0 for a, b in zip(FakeDHT.calls, FakeDHT.calls[1:])))
calls_before = len(FakeDHT.calls)
err2 = None
try:
    amb.humiditySensor()
except RuntimeError as e:
    err2 = str(e)
check("humiditySensor reuses the failure without reading again",
      err2 == err and len(FakeDHT.calls) == calls_before)

# after the cache expires, a new reading happens
CLOCK.now += amb._DHT_TTL + 0.1
FakeDHT.results = [(60.0, 24.0)]
check("DHT22 reads again after the cache expires", amb.temperatureSensor() == 24.0)

print("\n%d failure(s)" % len(FAILS) if FAILS else "\nall ok")
sys.exit(1 if FAILS else 0)
