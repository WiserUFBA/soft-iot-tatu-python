"""Unit tests of GET and POST in src/tatu/tatu.py, with a fake MQTT client and fake
sensors. No broker, no hardware and no dependencies:

    python tests/test_tatu_requests.py
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import threading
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


def fake_modules():
    client = types.ModuleType("paho.mqtt.client")
    client.Client, client.MQTTv31 = Client, 3
    client.CallbackAPIVersion = types.SimpleNamespace(VERSION1=1)
    paho, mqtt = types.ModuleType("paho"), types.ModuleType("paho.mqtt")
    paho.mqtt, mqtt.client = mqtt, client
    return {"paho": paho, "paho.mqtt": mqtt, "paho.mqtt.client": client}


class GetAndPost(unittest.TestCase):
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
        self.cfg = {
            "deviceName": DEV, "mqttBroker": "localhost", "mqttPort": 1883, "mqttUsername": "", "mqttPassword": "",
            "topicPrefix": "dev/", "topicReq": "/REQ", "topicRes": "/RES", "topicErr": "/ERR",
            "sensors": [{"name": "temperatureSensor"}, {"name": "flameSensor"}, {"name": "ledActuator"}]}

    def req(self, **msg):
        LOG.clear()
        request = types.SimpleNamespace(topic="dev/rpi-test/REQ", payload=json.dumps(msg).encode())
        with contextlib.redirect_stdout(io.StringIO()):
            self.t.main(self.cfg, request, threading.Event())
        return list(LOG)

    def test_get_one_sensor(self):
        self.assertEqual(self.req(method="GET", sensor="temperatureSensor"), [(RES, {
            "header": {"method": "GET", "device": DEV, "sensor": "temperatureSensor"},
            "payload": {"sensors": [{"temperatureSensor": [25.0]}]}})])

    def test_get_device(self):
        for msg in ({"method": "GET"}, {"method": "GET", "sensor": DEV}):
            (topic, m), = self.req(**msg)
            self.assertEqual((topic, m["header"]["sensor"]), (RES, DEV))
            self.assertEqual([list(x)[0] for x in m["payload"]["sensors"]],
                             ["temperatureSensor", "flameSensor", "ledActuator"])

    def test_get_sensor_error(self):
        for error in (OSError(110, "ETIMEDOUT"), RuntimeError("x")):
            self.v["temperatureSensor"] = error
            (topic, e), = self.req(method="GET", sensor="temperatureSensor")
            self.assertEqual((topic, e["code"]), (ERR, "SENSOR_READ_ERROR"))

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


if __name__ == "__main__":
    unittest.main()
