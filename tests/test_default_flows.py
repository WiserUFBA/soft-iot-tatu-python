"""End-to-end test of defaultFlows: runs the real src/tatu/main.py against a
minimal local MQTT broker, with fake sensors.

    python3 tests/test_default_flows.py

Needs paho-mqtt in the same Python. Takes about 80 s. Exit code 1 on failure.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TATU_DIR = os.path.join(os.path.dirname(HERE), "src", "tatu")
sys.path.insert(0, HERE)
from mini_broker import MiniBroker  # noqa: E402

DEV = "test-node"
RES, REQ, ERR = "dev/%s/RES" % DEV, "dev/%s/REQ" % DEV, "dev/%s/ERR" % DEV
HB = "dev/%s/HEARTBEAT" % DEV
ONLINE = {"device": DEV, "status": "ok"}
OFFLINE = {"device": DEV, "status": "error", "reason": "offline"}
FAILS = []

SENSORS = '''
import os
import time

def temperatureSensor():
    if os.path.exists("temp_slow.txt"):
        time.sleep(1)
    if os.path.exists("temp_fail.txt"):
        raise RuntimeError("simulated read failure")
    return 25.0

def flameSensor():
    try:
        with open("flame.txt") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0

def ledActuator(value=None):
    open("led_called.txt", "w").close()
    return bool(value)
'''

PROFILE = [{"method": "FLOW", "time": {"collect": 1, "publish": 2}},
           {"method": "EVENT", "sensor": "flameSensor", "time": {"collect": 1}}]


def check(name, cond, extra=""):
    print(("ok    " if cond else "FAIL  ") + name + ("" if cond else "  " + extra))
    if not cond:
        FAILS.append(name)


def make_node(port, default_flows, extra=None):
    d = tempfile.mkdtemp(prefix="tatu-py-")
    for f in ("main.py", "tatu.py"):
        shutil.copy(os.path.join(TATU_DIR, f), d)
    with open(os.path.join(d, "sensors.py"), "w") as f:
        f.write(SENSORS)
    cfg = {
        "deviceName": DEV,
        "sensors": [{"type": "float", "name": "temperatureSensor"},
                    {"type": "int", "name": "flameSensor"}],
        "mqttBroker": "127.0.0.1", "mqttPort": port,
        "mqttUsername": "", "mqttPassword": "",
        "topicPrefix": "dev/", "topicReq": "/REQ", "topicRes": "/RES", "topicErr": "/ERR",
    }
    if default_flows is not None:
        cfg["defaultFlows"] = default_flows
    cfg.update(extra or {})
    with open(os.path.join(d, "config.json"), "w") as f:
        json.dump(cfg, f)
    return d


def start(d):
    out = open(os.path.join(d, "stdout.txt"), "w")
    return subprocess.Popen([sys.executable, "-u", "main.py"], cwd=d,
                            stdout=out, stderr=subprocess.STDOUT)


def stop(p):
    p.kill()
    p.wait()


def stdout(d):
    with open(os.path.join(d, "stdout.txt")) as f:
        return f.read()


def set_flame(d, v):
    with open(os.path.join(d, "flame.txt"), "w") as f:
        f.write(str(v))


def set_temp_fail(d, on):
    path = os.path.join(d, "temp_fail.txt")
    if on:
        open(path, "w").close()
    elif os.path.exists(path):
        os.remove(path)


def samples(msg, name):
    for s in msg["payload"]["sensors"]:
        if name in s:
            return s[name]
    return None


def main():
    broker = MiniBroker(0)

    def res(since):
        return [json.loads(p) for t, p in broker.messages(RES) if t >= since]

    def flows(msgs):
        return [m for m in msgs if m["header"]["method"] == "FLOW"]

    def events(msgs):
        return [m for m in msgs if m["header"]["method"] == "EVENT"]

    print("== device with defaultFlows (whole-device FLOW + EVENT on flameSensor)")
    d = make_node(broker.port, PROFILE)
    t0 = time.monotonic()
    p = start(d)
    time.sleep(6)
    m = res(t0)
    fl = flows(m)
    check("FLOW published with no external request (%d messages in 6 s)" % len(fl), len(fl) >= 2)
    check("whole-device FLOW: header.sensor is the deviceName",
          bool(fl) and all(x["header"]["sensor"] == DEV for x in fl))
    check("FLOW carries both sensors",
          bool(fl) and {list(s)[0] for s in fl[-1]["payload"]["sensors"]} == {"temperatureSensor", "flameSensor"})
    check("FLOW header has collect 1 and publish 2",
          bool(fl) and fl[-1]["header"]["time"] == {"collect": 1, "publish": 2})
    ev = events(m)
    check("EVENT publishes the initial value once",
          len(ev) == 1 and ev[0]["payload"]["sensors"] == [{"flameSensor": [0]}], str(ev))

    t1 = time.monotonic()
    set_flame(d, 1)
    time.sleep(2.5)
    set_flame(d, 0)
    time.sleep(2.5)
    vals = [x["payload"]["sensors"][0]["flameSensor"][0] for x in events(res(t1))]
    check("EVENT publishes on flame on and off (%s)" % vals, vals == [1, 0])

    print("== sensor read error during FLOW (the task must go on until STOP)")
    t_err = time.monotonic()
    set_temp_fail(d, True)
    time.sleep(4.5)
    set_temp_fail(d, False)
    time.sleep(4.5)
    errs = [json.loads(x) for t, x in broker.messages(ERR) if t >= t_err]
    read_errs = [e for e in errs if e["code"] == "SENSOR_READ_ERROR" and "temperatureSensor" in e.get("message", "")]
    fl = flows(res(t_err))
    check("SENSOR_READ_ERROR published for the failing sensor", len(read_errs) >= 1, str(errs))
    check("error reported once per window, not on every sample (%d)" % len(read_errs), len(read_errs) <= 3)
    check("FLOW keeps publishing during and after the failure (%d messages)" % len(fl), len(fl) >= 3)
    check("other sensors keep their samples during the failure",
          bool(fl) and all(samples(x, "flameSensor") for x in fl))
    check("temperature samples come back after recovery",
          bool(fl) and samples(fl[-1], "temperatureSensor") == [25.0] * len(samples(fl[-1], "temperatureSensor") or [0]))

    print("== broker connection dropped (reconnection)")
    check("subscriber connection dropped", broker.drop(DEV + "_sub") == 1)
    t2 = time.monotonic()
    for _ in range(50):
        time.sleep(0.2)
        if (DEV + "_sub") in broker.client_ids():
            break
    time.sleep(4)
    out = stdout(d)
    check("device reconnected (subscription renewed)", out.count("Topic device subscribed") == 2, out[-500:])
    check("defaultFlows started only once per process", out.count("defaultFlows: starting") == 2)
    check("no repeated EVENT initial value after reconnection", events(res(t2)) == [])
    n = len(flows(res(t2)))
    check("FLOW keeps the same rate (%d messages in ~4 s)" % n, 1 <= n <= 3)

    print("== invalid requests do not touch the tasks in progress")
    t_i = time.monotonic()
    broker.publish(REQ, json.dumps({"method": "FLOW", "time": {"collect": 5, "publish": 2}}).encode())
    broker.publish(REQ, json.dumps({"method": "FLOW", "time": {"collect": 0}}).encode())
    broker.publish(REQ, json.dumps({"method": "EVENT", "sensor": "flameSensor", "time": {"collect": 0}}).encode())
    time.sleep(1)
    set_flame(d, 1)
    time.sleep(4)
    set_flame(d, 0)
    time.sleep(1.5)
    errs = [json.loads(x) for t, x in broker.messages(ERR) if t >= t_i]
    check("each one publishes INVALID_PARAMS once", [e["code"] for e in errs] == ["INVALID_PARAMS"] * 3, str(errs))
    n = len(flows(res(t_i + 1)))
    check("the default FLOW goes on (%d messages in 5.5 s)" % n, n >= 2)
    vals = [x["payload"]["sensors"][0]["flameSensor"][0] for x in events(res(t_i))]
    check("the default EVENT goes on (%s)" % vals, vals == [1, 0])

    print("== requests that arrive during a read")
    open(os.path.join(d, "temp_slow.txt"), "w").close()
    t_g = time.monotonic()
    for _ in range(2):
        broker.publish(REQ, json.dumps({"method": "GET", "sensor": "temperatureSensor"}).encode())
        time.sleep(0.3)
    time.sleep(2.5)
    n = len([m for m in res(t_g) if m["header"]["method"] == "GET"])
    check("two GET of the same sensor are both answered (%d)" % n, n == 2)
    os.remove(os.path.join(d, "temp_slow.txt"))
    time.sleep(1.5)

    print("== one connection for requests, answers and tasks")
    check("the device has a single connection", broker.client_ids() == [DEV + "_sub"], str(broker.client_ids()))
    broker.refuse(True)
    t_n = time.monotonic()
    broker.publish(REQ, json.dumps({"method": "GET", "sensor": "temperatureSensor"}).encode())
    time.sleep(1)
    n = len([m for m in res(t_n) if m["header"]["method"] == "GET"])
    check("a GET is answered even if the broker refuses new connections", n == 1)
    broker.refuse(False)
    for payload in (b"[]", b"1", b"{"):
        broker.publish(REQ, payload)
    time.sleep(2.5)
    check("a payload that is not a JSON object is ignored",
          "Traceback" not in stdout(d).split("ignoring message.")[-1] and broker.client_ids() == [DEV + "_sub"])

    print("== flame changes while the broker is out of reach")
    broker.refuse(True)
    broker.drop(DEV + "_sub")
    time.sleep(1)
    set_flame(d, 1)
    time.sleep(3)
    broker.refuse(False)
    t_f = time.monotonic()
    time.sleep(12)
    vals = [x["payload"]["sensors"][0]["flameSensor"][0] for x in events(res(t_f))]
    check("the change is published when the connection is back (%s)" % vals, vals == [1])
    n = len(flows(res(t_f)))
    check("and the FLOW goes on (%d messages)" % n, n >= 2)
    set_flame(d, 0)
    time.sleep(2)

    print("== external request and STOP over the default task")
    t3 = time.monotonic()
    broker.publish(REQ, json.dumps({"method": "FLOW", "time": {"collect": 1, "publish": 1}}).encode())
    time.sleep(4)
    fl = flows(res(t3 + 1.5))
    check("external whole-device FLOW replaces the default",
          bool(fl) and all(x["header"]["time"]["publish"] == 1 for x in fl), str([x["header"]["time"] for x in fl]))
    broker.publish(REQ, json.dumps({"method": "STOP", "sensor": DEV}).encode())
    time.sleep(1.5)
    t4 = time.monotonic()
    time.sleep(3)
    check("STOP with sensor = deviceName stops the device FLOW", flows(res(t4)) == [])

    print("== reboot (process restarted)")
    stop(p)
    t5 = time.monotonic()
    p = start(d)
    time.sleep(4)
    m = res(t5)
    check("after reboot the FLOW starts again by itself", len(flows(m)) >= 1)
    check("after reboot the EVENT publishes the initial value again", len(events(m)) == 1)
    stop(p)
    shutil.rmtree(d, ignore_errors=True)

    print("== presence (HEARTBEAT with Last Will)")

    def retained(topic):
        x = broker.retained.get(topic)
        return json.loads(x) if x else None

    d = make_node(broker.port, None)
    p = start(d)
    time.sleep(3)
    check("HEARTBEAT ok retained after connecting", retained(HB) == ONLINE, str(retained(HB)))
    t_hb = time.monotonic()
    check("subscriber connection dropped", broker.drop(DEV + "_sub") == 1)
    for _ in range(50):
        time.sleep(0.2)
        if stdout(d).count("Topic device subscribed") >= 2:
            break
    time.sleep(1)
    seq = [json.loads(x) for t, x in broker.messages(HB) if t >= t_hb]
    check("dropped connection: broker publishes offline, then the device publishes ok",
          seq == [OFFLINE, ONLINE], str(seq))
    check("after reconnecting: HEARTBEAT ok retained", retained(HB) == ONLINE, str(retained(HB)))
    stop(p)  # like kill -9 or a power cut: the connection ends without DISCONNECT
    time.sleep(0.5)
    check("process killed: Last Will offline retained", retained(HB) == OFFLINE, str(retained(HB)))
    p = start(d)
    time.sleep(3)
    check("restarted: HEARTBEAT ok again", retained(HB) == ONLINE, str(retained(HB)))
    stop(p)
    shutil.rmtree(d, ignore_errors=True)

    d = make_node(broker.port, None, {"topicHeartbeat": "/PRESENCE"})
    p = start(d)
    time.sleep(3)
    check("topicHeartbeat in config.json changes the topic",
          retained("dev/%s/PRESENCE" % DEV) == ONLINE, str(broker.retained))
    stop(p)
    shutil.rmtree(d, ignore_errors=True)

    print("== device without defaultFlows")
    d = make_node(broker.port, None)
    t6 = time.monotonic()
    p = start(d)
    time.sleep(4)
    check("without defaultFlows nothing is published", res(t6) == [])
    check("without defaultFlows the device subscribes to REQ as before", "Topic device subscribed" in stdout(d))
    stop(p)
    shutil.rmtree(d, ignore_errors=True)

    print("== invalid items")
    d = make_node(broker.port, [
        {"method": "GET"},
        {"method": "FLOW", "time": {"collect": 5, "publish": 2}},
        {"method": "FLOW", "sensor": "noSuchSensor", "time": {"collect": 1}},
        {"method": "EVENT", "sensor": "flameSensor", "time": {"collect": 1}},
    ])
    t7 = time.monotonic()
    p = start(d)
    time.sleep(4)
    out = stdout(d)
    errs = [json.loads(x) for t, x in broker.messages(ERR) if t >= t7]
    check("GET item ignored with a log line", "ignoring item" in out and '"GET"' in out)
    check("FLOW with publish < collect publishes INVALID_PARAMS",
          any(e["code"] == "INVALID_PARAMS" for e in errs), str(errs))
    check("unknown sensor publishes SENSOR_NOT_FOUND",
          any(e["code"] == "SENSOR_NOT_FOUND" for e in errs), str(errs))
    check("the next valid item still starts", len(events(res(t7))) == 1)
    stop(p)
    shutil.rmtree(d, ignore_errors=True)

    print("== requests for the whole device (no sensor field), with an actuator in sensors")
    d = make_node(broker.port, [{"method": "EVENT", "time": {"collect": 1}}], {
        "sensors": [{"name": "temperatureSensor"}, {"name": "flameSensor"},
                    {"name": "ledActuator", "actuator": True}]})

    def data(since, method):
        return [m["payload"]["sensors"] for m in res(since) if m["header"]["method"] == method]

    def errors(since):
        return [json.loads(x) for t, x in broker.messages(ERR) if t >= since]

    def request(**msg):
        broker.publish(REQ, json.dumps(msg).encode())

    t8 = time.monotonic()
    p = start(d)
    time.sleep(4)
    set_flame(d, 1)
    time.sleep(2.5)
    got = data(t8, "EVENT")
    check("EVENT: all sensors first, then only the one that changed",
          got == [[{"temperatureSensor": [25.0]}, {"flameSensor": [0]}], [{"flameSensor": [1]}]], str(got))
    request(method="STOP", target="EVENT", sensor=DEV)
    time.sleep(1.5)
    set_temp_fail(d, True)
    t9 = time.monotonic()
    request(method="GET")
    time.sleep(1.5)
    check("GET with one failing sensor returns the others", data(t9, "GET") == [[{"flameSensor": [1]}]],
          str(data(t9, "GET")))
    check("GET publishes one error, with the name of the sensor", errors(t9) == [
        {"code": "SENSOR_READ_ERROR", "message": "temperatureSensor: simulated read failure"}], str(errors(t9)))
    check("the actuator is not called", not os.path.exists(os.path.join(d, "led_called.txt")))
    request(method="POST", sensor="ledActuator", value=True)
    time.sleep(1.5)
    check("the actuator answers to its own name", [m["payload"] for m in res(t9) if m["header"]["method"] == "POST"]
          == [{"value": True}])
    stop(p)
    shutil.rmtree(d, ignore_errors=True)

    broker.close()
    print("\n%d failure(s)" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
