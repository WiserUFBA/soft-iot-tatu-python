import paho.mqtt.client as mqtt
import json
import threading

from time import sleep

# You don't need to change this file. Just change sensors.py and config.json

_threads = {}  # thread_id -> (thread, stop_event)
_threads_lock = threading.Lock()
_default_flows_started = False


def _make_thread_id(method, device, sensor):
    return f"{method}_{device}_{sensor}"


class _LocalRequest:
    """A defaultFlows item shaped like the MQTT message tatu.main expects."""

    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload


def _heartbeat_topic(obj):
    return obj["topicPrefix"] + obj["deviceName"] + obj.get("topicHeartbeat", "/HEARTBEAT")


def _offline_payload(obj):
    return json.dumps({"device": obj["deviceName"], "status": "error", "reason": "offline"})


def start_default_flows(mqttc, obj):
    """Start the FLOW/EVENT requests listed in config.json's defaultFlows.

    Each item is handled as if it had arrived on the REQ topic; an item without
    "sensor" covers the whole device. Runs once per process (once per boot), not
    on every reconnection, so running windows are not reset.
    """
    global _default_flows_started
    if _default_flows_started:
        return
    topic = obj["topicPrefix"] + obj["deviceName"] + obj["topicReq"]
    for item in obj.get("defaultFlows", []):
        if not isinstance(item, dict) or item.get("method") not in ("FLOW", "EVENT"):
            print("defaultFlows: ignoring item (only FLOW and EVENT): " + json.dumps(item))
            continue
        print("defaultFlows: starting " + json.dumps(item))
        init_sensor(mqttc, obj, item, _LocalRequest(topic, json.dumps(item).encode()))
    _default_flows_started = True


def on_connect(mqttc, obj, flags, rc):
    topic = obj["topicPrefix"] + obj["deviceName"] + obj["topicReq"] + "/#"
    mqttc.subscribe(topic)
    print("Device's sensors:")
    for sensor in obj["sensors"]:
        print("\t" + sensor["name"])
    print("Topic device subscribed: " + topic)
    if rc == 0:
        # Presence: "ok" retained replaces the "offline" Last Will left by a previous connection.
        mqttc.publish(_heartbeat_topic(obj), json.dumps({"device": obj["deviceName"], "status": "ok"}),
                      qos=1, retain=True)
        start_default_flows(mqttc, obj)


def on_message(mqttc, obj, msg):
    if obj["topicReq"] not in msg.topic:
        return
    try:
        tatu_msg = json.loads(msg.payload)
    except Exception:
        tatu_msg = None
    if not isinstance(tatu_msg, dict):
        print("Invalid JSON payload, ignoring message.")
        return
    method = tatu_msg.get("method", "")
    if method == "STOP":
        stop_sensor(mqttc, obj, tatu_msg)
    elif method in ("GET", "FLOW", "EVENT", "POST"):
        init_sensor(mqttc, obj, tatu_msg, msg)
    else:
        topicError = obj["topicPrefix"] + obj["deviceName"] + obj["topicErr"]
        mqttc.publish(topicError, json.dumps({"code": "UNKNOWN_METHOD", "message": method}))


def on_disconnect(mqttc, obj, rc):
    if rc == 0:
        print("Disconnected cleanly.")
    else:
        print(f"Unexpected disconnect (rc={rc}), reconnecting...")


def init_sensor(mqttc, obj, tatu_msg, msg):
    import tatu
    sensor_name = tatu_msg.get("sensor", obj["deviceName"])
    thread_id = _make_thread_id(tatu_msg["method"], obj["deviceName"], sensor_name)
    stop_event = tatu.StopEvent()
    t = threading.Thread(target=tatu.main, args=(obj, msg, stop_event, mqttc), name=thread_id, daemon=True)
    # Only a valid FLOW or EVENT is a task: it replaces the previous one and can be
    # stopped. GET, POST and an invalid request (tatu.main publishes its error) just
    # answer and end, without touching the task in progress.
    if tatu_msg["method"] in ("FLOW", "EVENT") and tatu.check_request(obj, tatu_msg)[-1] is None:
        with _threads_lock:
            existing = _threads.pop(thread_id, None)
            if existing:
                _, old_stop = existing
                old_stop.stop()
            _threads[thread_id] = (t, stop_event)
    t.start()
    _cleanup_threads()


def stop_sensor(mqttc, obj, tatu_msg):
    topicError = obj["topicPrefix"] + obj["deviceName"] + obj["topicErr"]
    target_method = tatu_msg.get("target", "FLOW")
    sensor_name = tatu_msg.get("sensor", "")
    if not sensor_name:
        mqttc.publish(topicError, json.dumps({"code": "INVALID_PARAMS", "message": "STOP requires sensor field"}))
        return
    thread_id = _make_thread_id(target_method, obj["deviceName"], sensor_name)
    with _threads_lock:
        entry = _threads.pop(thread_id, None)
    if entry:
        t, stop_event = entry
        stop_event.stop()
        print(f"Stopping thread {thread_id}")
    else:
        mqttc.publish(topicError, json.dumps({"code": "STOP_NOT_FOUND", "message": f"{target_method} not found for sensor: {sensor_name}"}))
        print(f"No running thread found for {thread_id}")
    _cleanup_threads()


def _cleanup_threads():
    with _threads_lock:
        done = [tid for tid, (t, _) in _threads.items() if not t.is_alive()]
        for tid in done:
            del _threads[tid]


while True:
    with open("config.json") as f:
        data = json.load(f)

    mqttBroker = data["mqttBroker"]
    mqttPort = data["mqttPort"]
    mqttUsername = data["mqttUsername"]
    mqttPassword = data["mqttPassword"]
    deviceName = data["deviceName"]

    sub_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, deviceName + "_sub", protocol=mqtt.MQTTv31)
    sub_client.username_pw_set(mqttUsername, mqttPassword)
    # The broker publishes this if the connection ends without DISCONNECT
    # (process killed, device hung, no power or no network).
    sub_client.will_set(_heartbeat_topic(data), _offline_payload(data), qos=1, retain=True)
    sub_client.user_data_set(data)
    sub_client.on_connect = on_connect
    sub_client.on_message = on_message
    sub_client.on_disconnect = on_disconnect

    try:
        sub_client.connect(mqttBroker, mqttPort, 60)
        break
    except Exception:
        print("Broker unreachable on " + mqttBroker + " URL!")
        sleep(5)

# Every task publishes on this same connection, so the presence also covers the data.
# The paho network thread is the only one that writes to the socket (with loop_forever()
# here, each task would write to it directly), and it reconnects by itself. loop_start()
# does nothing while that thread runs, and starts it again if an exception ended it.
while True:
    sub_client.loop_start()
    sleep(5)
