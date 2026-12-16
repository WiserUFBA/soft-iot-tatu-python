"""Unit tests of the requests in src/tatu/tatu.py, with a fake MQTT client, a fake clock
and fake sensors. No broker, no hardware, no waiting and no dependencies:

    python tests/test_tatu_requests.py
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src", "tatu", "tatu.py")
DEV = "rpi-test"
RES, ERR = "dev/rpi-test/RES", "dev/rpi-test/ERR"
LOG = []


class Client:
    def __init__(self, *args, **kwargs):
        pass

    def publish(self, topic, payload):
        LOG.append((topic, json.loads(payload)))

    def _nothing(self, *args, **kwargs):
        pass

    username_pw_set = connect = loop_start = loop_stop = disconnect = _nothing


class Clock:
    """Replaces the time module inside tatu.py."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        pass


class Stop:
    """Replaces the stop event of a task: each wait() advances the clock, and the task
    ends after `seconds`. `script` maps a time to the sensor values that change then."""

    def __init__(self, clock, values, seconds, script):
        self.clock, self.values, self.end, self.script = clock, values, seconds, dict(script)

    def wait(self, timeout):
        self.clock.now += timeout
        if self.clock.now > self.end:
            return True
        for at in [x for x in self.script if x <= self.clock.now]:
            self.values.update(self.script.pop(at))
        return False


def fake_modules():
    client = types.ModuleType("paho.mqtt.client")
    client.Client, client.MQTTv31 = Client, 3
    client.CallbackAPIVersion = types.SimpleNamespace(VERSION1=1)
    paho, mqtt = types.ModuleType("paho"), types.ModuleType("paho.mqtt")
    paho.mqtt, mqtt.client = mqtt, client
    return {"paho": paho, "paho.mqtt": mqtt, "paho.mqtt.client": client}


class Base(unittest.TestCase):
    def setUp(self):
        self.v = {"temperatureSensor": 25.0, "flameSensor": 0}
        self.calls = []
        s = types.ModuleType("sensors")

        def sensor(name):
            def f():
                if isinstance(self.v[name], Exception):
                    raise self.v[name]
                return self.v[name]
            return f

        def led(value=None):
            self.calls.append(value)
            return bool(value)

        s.temperatureSensor, s.flameSensor, s.ledActuator = sensor("temperatureSensor"), sensor("flameSensor"), led
        s.notRegistered = led
        sys.modules.update(fake_modules(), sensors=s)
        spec = importlib.util.spec_from_file_location("tatu_cpython", SRC)
        self.t = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.t)
        self.t.time = self.clock = Clock()
        self.cfg = {
            "deviceName": DEV, "mqttBroker": "localhost", "mqttPort": 1883, "mqttUsername": "", "mqttPassword": "",
            "topicPrefix": "dev/", "topicReq": "/REQ", "topicRes": "/RES", "topicErr": "/ERR",
            "sensors": [{"name": "temperatureSensor"}, {"name": "flameSensor"}, {"name": "ledActuator", "actuator": True}]}

    def req(self, _seconds=0, _script=(), **msg):
        LOG.clear()
        self.clock.now = 0.0
        stop = Stop(self.clock, self.v, _seconds, _script)
        request = types.SimpleNamespace(topic="dev/rpi-test/REQ", payload=json.dumps(msg).encode())
        with contextlib.redirect_stdout(io.StringIO()):
            self.t.main(self.cfg, request, stop)
        return list(LOG)

    def data(self, log):
        return [m["payload"]["sensors"] for topic, m in log if topic == RES]

    def errors(self, log):
        self.assertEqual({m["code"] for topic, m in log if topic == ERR} - {"SENSOR_READ_ERROR"}, set())
        return [m["message"] for topic, m in log if topic == ERR]


class GetAndPost(Base):
    def test_get_one_sensor(self):
        self.assertEqual(self.req(method="GET", sensor="temperatureSensor"), [(RES, {
            "header": {"method": "GET", "device": DEV, "sensor": "temperatureSensor"},
            "payload": {"sensors": [{"temperatureSensor": [25.0]}]}})])

    def test_get_device_reads_all_sensors_without_the_actuators(self):
        for msg in ({"method": "GET"}, {"method": "GET", "sensor": DEV}):
            (topic, m), = self.req(**msg)
            self.assertEqual((topic, m["header"]["sensor"]), (RES, DEV))
            self.assertEqual(m["payload"]["sensors"], [{"temperatureSensor": [25.0]}, {"flameSensor": [0]}])
        self.assertEqual(self.calls, [])

    def test_get_actuator_by_name(self):
        self.assertEqual(self.data(self.req(method="GET", sensor="ledActuator")), [[{"ledActuator": [False]}]])

    def test_actuator_without_the_key_is_read_with_the_device(self):
        self.cfg["sensors"][2] = {"name": "ledActuator"}
        self.assertEqual(self.data(self.req(method="GET")),
                         [[{"temperatureSensor": [25.0]}, {"flameSensor": [0]}, {"ledActuator": [False]}]])

    def test_device_with_actuators_only(self):
        self.cfg["sensors"] = self.cfg["sensors"][2:]
        for method in ("GET", "FLOW", "EVENT"):
            self.assertEqual(self.req(method=method), [(ERR, {"code": "SENSOR_NOT_FOUND", "message": DEV})])

    def test_get_sensor_error(self):
        for error in (OSError(110, "ETIMEDOUT"), RuntimeError("x")):
            self.v["temperatureSensor"] = error
            log = self.req(method="GET", sensor="temperatureSensor")
            self.assertEqual((self.errors(log), self.data(log)), ([f"temperatureSensor: {error}"], []))

    def test_get_device_with_one_failing_sensor_returns_the_others(self):
        self.v["temperatureSensor"] = RuntimeError("x")
        log = self.req(method="GET")
        self.assertEqual(self.errors(log), ["temperatureSensor: x"])
        self.assertEqual(self.data(log), [[{"flameSensor": [0]}]])

    def test_get_device_with_every_sensor_failing(self):
        self.v.update(temperatureSensor=RuntimeError("x"), flameSensor=OSError("y"))
        log = self.req(method="GET")
        self.assertEqual((self.errors(log), self.data(log)), (["temperatureSensor: x", "flameSensor: y"], []))

    def test_unknown_sensor(self):
        for method in ("GET", "FLOW", "EVENT"):
            self.assertEqual(self.req(method=method, sensor="unknown"),
                             [(ERR, {"code": "SENSOR_NOT_FOUND", "message": "unknown"})])

    def test_post(self):
        for value in (True, False):
            self.calls.clear()
            self.assertEqual(self.req(method="POST", sensor="ledActuator", value=value), [(RES, {
                "header": {"method": "POST", "device": DEV, "sensor": "ledActuator", "value": value},
                "payload": {"value": value}})])
            self.assertEqual(self.calls, [value])

    def test_post_only_reaches_registered_names(self):
        for sensor in ("notRegistered", "unknown", DEV):
            self.assertEqual(self.req(method="POST", sensor=sensor, value=1),
                             [(ERR, {"code": "SENSOR_NOT_FOUND", "message": sensor})])
        self.assertEqual(self.req(method="POST", value=1),
                         [(ERR, {"code": "SENSOR_NOT_FOUND", "message": DEV})])
        self.assertEqual(self.calls, [])


class Flow(Base):
    def test_device_leaves_the_actuators_out(self):
        log = self.req(_seconds=4, method="FLOW", time={"collect": 1, "publish": 2})
        self.assertEqual(self.data(log), [[{"temperatureSensor": [25.0, 25.0]}, {"flameSensor": [0, 0]}]] * 2)
        self.assertEqual((log[0][1]["header"]["sensor"], self.calls), (DEV, []))

    def test_read_error_once_per_window(self):
        self.v["temperatureSensor"] = RuntimeError("x")
        log = self.req(_seconds=4, method="FLOW", time={"collect": 1, "publish": 2})
        self.assertEqual(self.errors(log), ["temperatureSensor: x"] * 2)
        self.assertEqual(self.data(log), [[{"temperatureSensor": []}, {"flameSensor": [0, 0]}]] * 2)


class Event(Base):
    def test_one_sensor(self):
        log = self.req(_seconds=5, _script={2: {"flameSensor": 1}, 4: {"flameSensor": 0}},
                       method="EVENT", sensor="flameSensor", time={"collect": 1})
        self.assertEqual(log[0], (RES, {
            "header": {"method": "EVENT", "device": DEV, "sensor": "flameSensor", "time": {"collect": 1, "publish": 0}},
            "payload": {"sensors": [{"flameSensor": [0]}]}}))
        self.assertEqual(self.data(log), [[{"flameSensor": [0]}], [{"flameSensor": [1]}], [{"flameSensor": [0]}]])

    def test_one_sensor_window(self):
        log = self.req(_seconds=9, _script={1: {"flameSensor": 1}, 2: {"flameSensor": 2}},
                       method="EVENT", sensor="flameSensor", time={"collect": 1, "publish": 3})
        self.assertEqual(self.data(log), [[{"flameSensor": [0]}], [{"flameSensor": [1, 2]}]])
        self.assertEqual(log[1][1]["header"]["time"], {"collect": 1, "publish": 3})

    def test_device_publishes_only_what_changed(self):
        for msg in ({}, {"sensor": DEV}):
            self.v.update(temperatureSensor=25.0, flameSensor=0)
            log = self.req(_seconds=5, _script={2: {"flameSensor": 1}, 4: {"flameSensor": 0, "temperatureSensor": 26.0}},
                           method="EVENT", time={"collect": 1}, **msg)
            self.assertEqual(self.data(log), [
                [{"temperatureSensor": [25.0]}, {"flameSensor": [0]}],
                [{"flameSensor": [1]}],
                [{"temperatureSensor": [26.0]}, {"flameSensor": [0]}]])
            self.assertEqual({m["header"]["sensor"] for _, m in log}, {DEV})
            self.assertEqual(self.calls, [])

    def test_device_window(self):
        log = self.req(_seconds=9, _script={1: {"flameSensor": 1}, 2: {"flameSensor": 2}, 4: {"temperatureSensor": 26.0}},
                       method="EVENT", time={"collect": 1, "publish": 3})
        self.assertEqual(self.data(log), [
            [{"temperatureSensor": [25.0]}, {"flameSensor": [0]}],
            [{"flameSensor": [1, 2]}],
            [{"temperatureSensor": [26.0]}]])

    def test_window_buffer_limit(self):
        log = self.req(_seconds=40, _script={i: {"flameSensor": i} for i in range(1, 41)},
                       method="EVENT", sensor="flameSensor", time={"collect": 1, "publish": 40})
        self.assertEqual(self.data(log)[1], [{"flameSensor": list(range(1, 31))}])

    def test_read_error_once_until_a_good_read(self):
        x = RuntimeError("x")
        for sensor in ("flameSensor", DEV):
            self.v["flameSensor"] = 0
            log = self.req(_seconds=8, _script={1: {"flameSensor": x}, 3: {"flameSensor": 0}, 5: {"flameSensor": x},
                                                7: {"flameSensor": 1}},
                           method="EVENT", sensor=sensor, time={"collect": 1})
            self.assertEqual(self.errors(log), ["flameSensor: x"] * 2)
            self.assertEqual(self.data(log)[1:], [[{"flameSensor": [1]}]])

    def test_first_read_fails(self):
        self.v["flameSensor"] = RuntimeError("x")
        log = self.req(_seconds=4, _script={2: {"flameSensor": 0}}, method="EVENT", time={"collect": 1})
        self.assertEqual(self.errors(log), ["flameSensor: x"])
        self.assertEqual(self.data(log), [[{"temperatureSensor": [25.0]}], [{"flameSensor": [0]}]])


if __name__ == "__main__":
    unittest.main()
