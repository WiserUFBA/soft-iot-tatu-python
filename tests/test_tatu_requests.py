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
import threading
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src", "tatu", "tatu.py")
DEV = "rpi-test"
RES, ERR = "dev/rpi-test/RES", "dev/rpi-test/ERR"
LOG = []

# `time` of FLOW and EVENT: whole seconds. 5.0 is 5; nothing is truncated or converted.
REFUSED = [
    ("FLOW", {"collect": 1.9, "publish": 5}), ("FLOW", {"collect": 2, "publish": 5.9}),
    ("FLOW", {"collect": "2", "publish": 5}), ("FLOW", {"collect": 2, "publish": "5"}),
    ("FLOW", {"collect": True, "publish": 5}), ("FLOW", {"collect": None}),
    ("FLOW", {"collect": [2]}), ("FLOW", {"collect": float("inf")}), ("FLOW", {"collect": float("nan")}),
    ("FLOW", {"collect": 0}), ("FLOW", {"collect": -1, "publish": 5}), ("FLOW", {"collect": 5, "publish": 2}),
    ("EVENT", {"collect": 1.5}), ("EVENT", {"collect": 1, "publish": 0.5}), ("EVENT", {"collect": 1, "publish": False}),
    ("EVENT", {"collect": 1, "publish": -1}), ("EVENT", {"collect": 5, "publish": 2}), ("EVENT", {"collect": 0}),
]
ACCEPTED = [  # request, (collect, publish)
    ("FLOW", {}, (1, 1)), ("FLOW", {"collect": 5}, (5, 5)), ("FLOW", {"collect": 5.0, "publish": 10.0}, (5, 10)),
    ("EVENT", {}, (1, 0)), ("EVENT", {"collect": 2, "publish": 0}, (2, 0)), ("EVENT", {"collect": 2.0, "publish": 4}, (2, 4)),
]


class Client:
    """The connection of the device: down from `down[0]` to `down[1]` seconds."""

    def __init__(self, clock, down=(0, 0)):
        self.clock, self.down = clock, down

    def is_connected(self):
        return not self.down[0] <= self.clock.now < self.down[1]

    def publish(self, topic, payload):
        assert self.is_connected()
        LOG.append((topic, json.loads(payload)))
        return types.SimpleNamespace(rc=0)


class Clock:
    """Replaces the time module inside tatu.py."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        pass


def make_stop(tatu, clock, values, seconds, script):
    """The stop event of a task, with a fake wait(): it advances the clock, and the task
    ends after `seconds`. `script` maps a time to the sensor values that change then."""
    script = dict(script)

    class Stop(tatu.StopEvent):
        def wait(self, timeout=None):
            clock.now += timeout
            if self.is_set() or clock.now > seconds:
                return True
            for at in [x for x in script if x <= clock.now]:
                values.update(script.pop(at))
            return False

    return Stop()


class Base(unittest.TestCase):
    def setUp(self):
        self.v = {"temperatureSensor": 25.0, "flameSensor": 0}
        self.calls = []
        self.reads = []  # times of the reads
        self.on_read = lambda: None
        s = types.ModuleType("sensors")

        def sensor(name):
            def f():
                self.reads.append(round(self.clock.now, 3))
                self.on_read()
                if isinstance(self.v[name], Exception):
                    raise self.v[name]
                return self.v[name]
            return f

        def led(value=None):
            self.calls.append(value)
            return bool(value)

        s.temperatureSensor, s.flameSensor, s.ledActuator = sensor("temperatureSensor"), sensor("flameSensor"), led
        s.notRegistered = led
        sys.modules["sensors"] = s
        spec = importlib.util.spec_from_file_location("tatu_cpython", SRC)
        self.t = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.t)
        self.t.time = self.clock = Clock()
        self.cfg = {
            "deviceName": DEV, "mqttBroker": "localhost", "mqttPort": 1883, "mqttUsername": "", "mqttPassword": "",
            "topicPrefix": "dev/", "topicReq": "/REQ", "topicRes": "/RES", "topicErr": "/ERR",
            "sensors": [{"name": "temperatureSensor"}, {"name": "flameSensor"}, {"name": "ledActuator", "actuator": True}]}

    def req(self, _seconds=0, _script=(), _down=(0, 0), **msg):
        LOG.clear()
        self.clock.now = 0.0
        self.reads.clear()
        self.stop = stop = make_stop(self.t, self.clock, self.v, _seconds, _script)
        request = types.SimpleNamespace(topic="dev/rpi-test/REQ", payload=json.dumps(msg).encode())
        with contextlib.redirect_stdout(io.StringIO()):
            self.t.main(self.cfg, request, stop, Client(self.clock, _down))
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


class Schedule(Base):
    """The read time does not shift the schedule, in any of the three loops."""

    def slow(self, seconds):
        def advance():
            self.clock.now += seconds
        self.on_read = advance

    def test_no_drift(self):
        self.slow(0.1)
        for request in ({"method": "FLOW", "time": {"collect": 1, "publish": 2}},
                        {"method": "EVENT", "time": {"collect": 1, "publish": 2}},
                        {"method": "EVENT", "time": {"collect": 1}}):
            self.req(_seconds=20, sensor="flameSensor", **request)
            reads = self.reads[1:] if request["method"] == "EVENT" else self.reads  # initial value
            self.assertEqual([round(b - a, 3) for a, b in zip(reads, reads[1:])], [1.0] * (len(reads) - 1), request)
            self.assertGreaterEqual(len(reads), 19)

    def test_missed_deadlines_are_skipped(self):
        self.req(method="GET", sensor="flameSensor")  # nothing to skip: only warms up
        slow = iter([2.5])
        self.on_read = lambda: setattr(self.clock, "now", self.clock.now + (next(slow, 0) if self.clock.now >= 3 else 0))
        self.req(_seconds=9, method="EVENT", sensor="flameSensor", time={"collect": 1})
        self.assertEqual(self.reads, [0.0, 1.0, 2.0, 3.0, 5.5, 6.0, 7.0, 8.0, 9.0])


class ConnectionDown(Base):
    """Nothing goes out while the connection of the device is down, and no task ends."""

    def test_event_change_goes_out_when_the_connection_is_back(self):
        log = self.req(_seconds=9, _script={3: {"flameSensor": 1}}, _down=(2.5, 6), method="EVENT",
                       sensor="flameSensor", time={"collect": 1})
        self.assertEqual(self.data(log), [[{"flameSensor": [0]}], [{"flameSensor": [1]}]])

    def test_event_change_undone_during_the_outage_is_not_published(self):
        log = self.req(_seconds=9, _script={3: {"flameSensor": 1}, 5: {"flameSensor": 0}}, _down=(2.5, 6),
                       method="EVENT", sensor="flameSensor", time={"collect": 1})
        self.assertEqual(self.data(log), [[{"flameSensor": [0]}]])

    def test_event_initial_value_goes_out_when_the_connection_is_back(self):
        for time_cfg in ({"collect": 1}, {"collect": 1, "publish": 2}):
            log = self.req(_seconds=9, _down=(0, 3.5), method="EVENT", sensor="flameSensor", time=time_cfg)
            self.assertEqual(self.data(log), [[{"flameSensor": [0]}]])

    def test_windowed_event_keeps_the_window(self):
        log = self.req(_seconds=13, _script={2: {"flameSensor": 1}, 5: {"flameSensor": 2}}, _down=(3.5, 7),
                       method="EVENT", sensor="flameSensor", time={"collect": 1, "publish": 4})
        self.assertEqual(self.data(log), [[{"flameSensor": [0]}], [{"flameSensor": [1, 2]}]])

    def test_flow_goes_on_after_the_outage(self):
        log = self.req(_seconds=10, _down=(3.5, 7), method="FLOW", sensor="flameSensor",
                       time={"collect": 1, "publish": 2})
        self.assertEqual(self.data(log), [[{"flameSensor": [0, 0]}]] * 3)  # at 2, 8 and 10 s


class StopDuringARead(Base):
    def test_nothing_is_published_after_the_stop(self):
        for request in ({"method": "FLOW", "time": {"collect": 1, "publish": 1}},
                        {"method": "EVENT", "time": {"collect": 1}},
                        {"method": "EVENT", "time": {"collect": 1, "publish": 1}}):
            for value in (7, RuntimeError("x")):  # data and error
                self.v["flameSensor"] = 0

                def stop_at_3():
                    if self.clock.now >= 3:
                        self.v["flameSensor"] = value
                        self.stop.stop()
                self.on_read = stop_at_3
                log = self.req(_seconds=9, sensor="flameSensor", **request)
                self.assertEqual(self.errors(log), [], request)
                self.assertNotIn([{"flameSensor": [7]}], self.data(log), request)
                self.assertEqual(len(log), 2 if request["method"] == "FLOW" else 1, request)

    def test_stop_waits_for_the_publish_in_progress(self):
        stop, order = self.t.StopEvent(), []
        publishing, go_on = threading.Event(), threading.Event()

        def publish():
            publishing.set()
            go_on.wait(5)
            order.append("published")

        task = threading.Thread(target=stop.unless_stopped, args=(publish,))
        task.start()
        publishing.wait(5)
        stopper = threading.Thread(target=lambda: (stop.stop(), order.append("stopped")))
        stopper.start()
        stopper.join(0.2)
        self.assertTrue(stopper.is_alive())
        go_on.set()
        task.join(5)
        stopper.join(5)
        stop.unless_stopped(order.append, "late")
        self.assertEqual(order, ["published", "stopped"])


class Times(Base):
    def check(self, method, time_cfg):
        data = {"deviceName": DEV, "sensors": [{"name": "temperatureSensor"}]}
        return self.t.check_request(data, {"method": method, "sensor": "temperatureSensor", "time": time_cfg})[1:]

    def test_refused(self):
        for method, time_cfg in REFUSED:
            with self.subTest(method=method, time=time_cfg):
                error = self.check(method, time_cfg)[2]
                self.assertEqual(error and error[0], "INVALID_PARAMS")

    def test_accepted(self):
        for method, time_cfg, periods in ACCEPTED:
            with self.subTest(method=method, time=time_cfg):
                self.assertEqual(self.check(method, time_cfg), (*periods, None))
                self.assertTrue(all(type(x) is int for x in self.check(method, time_cfg)[:2]))

    def test_no_maximum(self):
        self.assertEqual(self.check("FLOW", {"collect": 60, "publish": 604800}), (60, 604800, None))


if __name__ == "__main__":
    unittest.main()
