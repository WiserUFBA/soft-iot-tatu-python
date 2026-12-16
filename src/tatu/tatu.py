import paho.mqtt.client as pub
import sensors
import json
import threading
import time
import traceback

# You don't need to change this file. Just change sensors.py and config.json

_NO_VALUE = object()  # marks a sample skipped because the sensor read failed


class StopEvent(threading.Event):
    """Ends a FLOW or EVENT task.

    stop() and the publishes of the task exclude each other: when stop() returns,
    the task publishes nothing else, even if it was in the middle of a read.
    """

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()

    def stop(self):
        with self._lock:
            self.set()

    def unless_stopped(self, publish, *args):
        with self._lock:
            if not self.is_set():
                publish(*args)


class virtualSensor():
    def __init__(self, idP, deviceName, sensorName, sensorsList, met, topic,
                 topicError, pub_client, collectTime, publishTime, stop_event,
                 post_value=None):
        self.processID = idP
        self.deviceName = deviceName
        self.sensorName = sensorName
        self.sensorsList = sensorsList
        self.met = met
        self.topic = topic
        self.topicError = topicError
        self.pub_client = pub_client
        self.publishTime = publishTime
        self.collectTime = collectTime
        self.stop_event = stop_event
        self.post_value = post_value

    def _pub_err(self, code, message=''):
        payload = {'code': code}
        if message:
            payload['message'] = message
        self._publish(self.topicError, payload)

    def _publish(self, topic, obj):
        self.stop_event.unless_stopped(self.pub_client.publish, topic, json.dumps(obj))

    def _advance(self, deadline, period, now):
        diff = now - deadline
        return deadline + (int(diff / period) + 1) * period

    def run(self):
        print("Starting virtual sensor " + self.processID)
        if self.met == "EVENT":
            self.buildEventAnswerDevice()
        elif self.met == "GET":
            self.buildGetAnswerDevice()
        elif self.met == "FLOW":
            self.buildFlowAnswerDevice()
        elif self.met == "POST":
            self.buildPostAnswerDevice()
        print("Stopping thread " + self.processID)

    def _read_sensor(self, name, failed):
        """Read one sensor for GET, FLOW or EVENT.

        A read error hides no other sensor and never ends a task (FLOW and EVENT
        run until STOP): the sample is skipped and SENSOR_READ_ERROR is published,
        once per sensor until the caller takes the name out of `failed`.
        """
        try:
            return getattr(sensors, name)()
        except Exception as e:
            if name not in failed:
                failed.add(name)
                print(traceback.format_exc())
                self._pub_err("SENSOR_READ_ERROR", f"{name}: {e}")
            return _NO_VALUE

    def buildFlowAnswerDevice(self):
        try:
            sensor_dict = {x["name"]: [] for x in self.sensorsList}
            failed = set()  # sensors already reported in this window
            collect_deadline = time.monotonic() + self.collectTime
            publish_deadline = time.monotonic() + self.publishTime

            while True:
                now = time.monotonic()
                wait_s = max(0.0, min(collect_deadline, publish_deadline) - now)
                if self.stop_event.wait(timeout=wait_s):
                    break

                now = time.monotonic()

                if now >= collect_deadline:
                    for i in self.sensorsList:
                        sn = i["name"]
                        value = self._read_sensor(sn, failed)
                        if value is not _NO_VALUE:
                            sensor_dict[sn].append(value)
                    collect_deadline = self._advance(collect_deadline, self.collectTime, now)

                if now >= publish_deadline:
                    header = {
                        "method": "FLOW",
                        "device": self.deviceName,
                        "sensor": self.sensorName,
                        "time": {"collect": self.collectTime, "publish": self.publishTime},
                    }
                    payload = {"sensors": [{n: list(v)} for n, v in sensor_dict.items()]}
                    self._publish(self.topic, {"header": header, "payload": payload})
                    publish_deadline = self._advance(publish_deadline, self.publishTime, now)
                    for name in sensor_dict:
                        sensor_dict[name] = []
                    failed.clear()

        except Exception:
            print(traceback.format_exc())
            self._pub_err("SENSOR_READ_ERROR", "Error in FLOW task")

    def buildEventAnswerDevice(self):
        try:
            names = [x["name"] for x in self.sensorsList]
            last = {}  # last good value of each sensor
            failed = set()  # sensors already reported, until their next good read
            header = {
                "method": "EVENT",
                "device": self.deviceName,
                "sensor": self.sensorName,
                "time": {"collect": self.collectTime, "publish": self.publishTime},
            }

            def changes():
                # {sensor: value} of those that changed; the first good read counts
                changed = {}
                for name in names:
                    value = self._read_sensor(name, failed)
                    if value is _NO_VALUE:
                        continue
                    failed.discard(name)
                    if name not in last or value != last[name]:
                        last[name] = changed[name] = value
                return changed

            def publish(values):
                payload = {"sensors": [{n: v} for n, v in values.items()]}
                self._publish(self.topic, {"header": header, "payload": payload})

            # publica o valor inicial como referência (um sensor que falhou na leitura
            # inicial sai na primeira leitura boa, como mudança)
            initial = changes()
            if initial:
                publish({n: [v] for n, v in initial.items()})

            if self.publishTime == 0:
                # modo imediato: publica na mudança
                deadline = time.monotonic() + self.collectTime
                while not self.stop_event.wait(timeout=max(0.0, deadline - time.monotonic())):
                    deadline = self._advance(deadline, self.collectTime, time.monotonic())
                    changed = changes()
                    if changed:
                        publish({n: [v] for n, v in changed.items()})
            else:
                # modo janela: bufferiza mudanças, publica em lote
                buf = {n: [] for n in names}
                collect_deadline = time.monotonic() + self.collectTime
                publish_deadline = time.monotonic() + self.publishTime

                while True:
                    now = time.monotonic()
                    wait_s = max(0.0, min(collect_deadline, publish_deadline) - now)
                    if self.stop_event.wait(timeout=wait_s):
                        break

                    now = time.monotonic()

                    if now >= collect_deadline:
                        for name, value in changes().items():
                            if len(buf[name]) < 30:
                                buf[name].append(value)
                        collect_deadline = self._advance(collect_deadline, self.collectTime, now)

                    if now >= publish_deadline:
                        window = {n: v for n, v in buf.items() if v}
                        if window:
                            publish(window)
                            buf = {n: [] for n in names}
                        publish_deadline = self._advance(publish_deadline, self.publishTime, now)

        except Exception:
            print(traceback.format_exc())
            self._pub_err("SENSOR_READ_ERROR", f"Error reading {self.sensorName}")

    def buildGetAnswerDevice(self):
        try:
            values = {}
            for x in self.sensorsList:
                value = self._read_sensor(x["name"], set())
                if value is not _NO_VALUE:
                    values[x["name"]] = [value]
            if values:
                header = {"method": "GET", "device": self.deviceName, "sensor": self.sensorName}
                payload = {"sensors": [{n: v} for n, v in values.items()]}
                self._publish(self.topic, {"header": header, "payload": payload})
        except Exception:
            print(traceback.format_exc())
            self._pub_err("SENSOR_READ_ERROR", f"Error reading {self.sensorName}")

    def buildPostAnswerDevice(self):
        try:
            method_fn = getattr(sensors, self.sensorName)
            result = method_fn(self.post_value)
            header = {
                "method": "POST",
                "device": self.deviceName,
                "sensor": self.sensorName,
                "value": result,
            }
            self._publish(self.topic, {"header": header, "payload": {"value": result}})
        except Exception:
            print(traceback.format_exc())
            self._pub_err("SENSOR_READ_ERROR", f"Error in POST for {self.sensorName}")


def on_disconnect(mqttc, obj, msg):
    print("disconnected tatu!")


def check_request(data, msgJson):
    """Check a request against the device configuration.

    Returns (sensors, collect, publish, error). `error` is None or the (code, message)
    to publish on ERR; `collect` and `publish` are 0 in GET and POST.
    """
    deviceName = data["deviceName"]
    sensors_cfg = data.get("sensors", [])
    sensorName = msgJson.get("sensor", deviceName)
    met = msgJson.get("method", "")

    if sensorName != deviceName:
        sensorsList = [s for s in sensors_cfg if s.get("name") == sensorName]
    elif met == "POST":
        sensorsList = []  # POST writes one actuator, by its own name: never the whole device
    else:
        # whole device: an actuator only answers to its own name
        sensorsList = [s for s in sensors_cfg if not s.get("actuator")]
    if not sensorsList:
        return [], 0, 0, ("SENSOR_NOT_FOUND", sensorName)

    if met not in ("FLOW", "EVENT"):
        return sensorsList, 0, 0, None

    time_cfg = msgJson.get("time", {})
    try:
        collect = int(time_cfg.get("collect", 1))
        publish = int(time_cfg.get("publish", collect if met == "FLOW" else 0))
    except Exception:
        return sensorsList, 0, 0, ("INVALID_PARAMS", "Invalid time parameters")
    error = None
    if met == "FLOW":
        if collect <= 0 or publish < collect:
            error = ("INVALID_PARAMS", f"collect={collect} publish={publish}")
    elif collect <= 0:
        error = ("INVALID_PARAMS", "collect must be > 0")
    elif publish > 0 and publish < collect:
        error = ("INVALID_PARAMS", "publish must be >= collect")
    return sensorsList, collect, publish, error


def main(data, msg, stop_event):
    mqttBroker = data["mqttBroker"]
    mqttPort = data["mqttPort"]
    mqttUsername = data["mqttUsername"]
    mqttPassword = data["mqttPassword"]
    deviceName = data["deviceName"]
    topic = data["topicPrefix"] + deviceName + data["topicRes"]
    topicError = data["topicPrefix"] + deviceName + data["topicErr"]

    try:
        msgJson = json.loads(msg.payload)
    except Exception:
        print(f"Invalid JSON payload: {msg.payload!r}")
        return

    sensorName = msgJson.get("sensor", deviceName)
    met = msgJson.get("method", "")

    if not met:
        print("Message missing 'method' field, ignoring.")
        return

    print("-------------------------------------------------")
    print("| Topic: " + str(msg.topic))
    print("| Message: " + str(msg.payload))
    print("-------------------------------------------------")

    idP = met + "_" + deviceName + "_" + sensorName

    pub_client = pub.Client(pub.CallbackAPIVersion.VERSION1, client_id="", clean_session=True, protocol=pub.MQTTv31)
    pub_client.on_disconnect = on_disconnect
    pub_client.username_pw_set(mqttUsername, mqttPassword)
    pub_client.connect(mqttBroker, mqttPort, 60)
    pub_client.loop_start()

    def pub_err(code, message=''):
        payload = {'code': code}
        if message:
            payload['message'] = message
        pub_client.publish(topicError, json.dumps(payload))
        time.sleep(0.3)

    sensorsList, collect, publish, error = check_request(data, msgJson)
    if error:
        pub_err(*error)
        pub_client.loop_stop()
        return
    if met not in ("GET", "FLOW", "EVENT", "POST"):
        pub_client.loop_stop()
        return

    sensor = virtualSensor(idP, deviceName, sensorName, sensorsList, met,
                            topic, topicError, pub_client, collect, publish, stop_event,
                            post_value=msgJson.get("value"))
    sensor.run()
    pub_client.loop_stop()
    pub_client.disconnect()
