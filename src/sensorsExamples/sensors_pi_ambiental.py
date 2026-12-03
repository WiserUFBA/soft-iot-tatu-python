# sensors.py: perfil pi-ambiental (Fase 1), RPi4 e Pi Zero 2 W com Grove Base HAT
#
# O run.sh do perfil liga este arquivo como src/tatu/sensors.py.
# Dependências: smbus2 e o driver dht11 do kernel, ativado por
# dtoverlay=dht11,gpiopin=16 no /boot/firmware/config.txt (o instalar_no.sh do
# iot-infrastructure acrescenta a linha; vale depois de um reboot).
#
# Ligações (porta do HAT -> sensor):
#   D16 (GPIO16) -> DHT22       temperatureSensor (°C) e humiditySensor (%), pelo driver do kernel
#   A0           -> Light v1.2  lightSensor, contagem do ADC de 0 a 4095
#   A2           -> Loudness    loudnessSensor, pico da contagem do ADC em cerca de 1 s, de 0 a 4095
#   I2C 0x59     -> SGP41       vocSensor e noxSensor, SRAW de 0 a 65535 (-1 durante o aquecimento)
#
# O módulo do A2 é o Grove Loudness Sensor, o que tem o trimpot de ganho: em silêncio
# ele lê perto de 20. O Grove Sound Sensor, parecido e sem trimpot, entrega a onda do
# som e lê cerca de 2000 em silêncio; não serve para este perfil. Os nós só ficam
# comparáveis entre si com o trimpot na mesma posição.
#
# Sensores no config.json do perfil:
#   temperatureSensor, humiditySensor, lightSensor, loudnessSensor, vocSensor, noxSensor
#
# Falha de comunicação (DHT22, ADC do HAT, SGP41) lança exceção, e o TATU publica
# SENSOR_READ_ERROR. Um sensor analógico desconectado não é detectável: o ADC lê
# o pino flutuando.
#
# Por que o ADC e o DHT22 não usam as classes da Seeed (grove.py):
#   - grove.adc.ADC chama sys.exit(2) quando a leitura I2C falha, o que derruba o
#     TATU inteiro; aqui o registrador é lido com smbus2, e a falha vira exceção.
#   - grove_temperature_humidity_sensor.DHT mede os pulsos do DHT22 contando voltas
#     de laço em Python, e qualquer pausa de microssegundos estraga a leitura. Lendo
#     isolado (sem o TATU), falhou em 22 a 42% das tentativas no RPi4 e no Zero em
#     03/12/2026; com o driver do kernel, que marca cada pulso por interrupção, falhou
#     em 1 de 240 leituras, a cada 5 s, nos mesmos nós e sensores.
#
# O ADC do HAT responde em 0x08 (MM32, o do nó de referência) ou 0x04 (STM32 e
# HAT do Zero); o endereço é detectado na primeira leitura.
#
# Base: sensors_rpi4_grove.py (DHT22 e SGP41 validados no IC em 2026-09-09).
# Validação em hardware: WiserUFBA/iot-infrastructure#29.

import glob
import threading
import time

import smbus2

_I2C_BUS = 1
_i2c_lock = threading.Lock()  # uma transação I2C por vez (ADC e SGP41)

# ── ADC do Grove Base HAT ────────────────────────────────────────────────────

_ADC_ADDRS = (0x08, 0x04)
_ADC_MAX = 4095
_adc_addr = None


def _adc_read_register(addr, reg):
    """Lê um registrador de 16 bits do ADC, como grove.adc.ADC.read_register."""
    with smbus2.SMBus(_I2C_BUS) as bus:
        bus.write_byte(addr, reg)
        return bus.read_word_data(addr, reg)


def _detect_adc():
    for addr in _ADC_ADDRS:
        try:
            _adc_read_register(addr, 0x00)  # registrador 0x00: ID do HAT
            return addr
        except OSError:
            pass
    raise RuntimeError("ADC do Grove Base HAT não respondeu em 0x08 nem em 0x04")


def _adc_read_raw(channel):
    """Contagem bruta do canal analógico (A0 = 0, A2 = 2, A4 = 4), de 0 a 4095."""
    global _adc_addr
    with _i2c_lock:
        if _adc_addr is None:
            _adc_addr = _detect_adc()
        value = _adc_read_register(_adc_addr, 0x10 + channel)
    if not 0 <= value <= _ADC_MAX:
        raise RuntimeError("ADC devolveu %d no canal %d, fora de 0 a 4095" % (value, channel))
    return value


# ── DHT22 ────────────────────────────────────────────────────────────────────

_DHT_IIO = "/sys/bus/iio/devices"  # o driver dht11 cria aqui um iio:deviceN com name "dht11@10"
_dht_dir = None      # pasta do DHT22 no IIO, achada na primeira leitura
_dht_lock = threading.Lock()
_DHT_TTL = 3.0       # s; o GET e o FLOW pedem temperatura e umidade em sequência: uma leitura serve às duas
_DHT_INTERVAL = 2.0  # s; o DHT22 pede 2 s entre medições, e uma tentativa feita antes disso falha de novo
_DHT_ATTEMPTS = 3    # com o intervalo, cerca de 4,5 s no pior caso, dentro da coleta de 10 s do FLOW
_dht_cache = {"humi": None, "temp": None, "ts": 0.0, "erro": None, "ts_erro": 0.0, "tentativa": None}


def _dht_find():
    for pasta in sorted(glob.glob(_DHT_IIO + "/*")):
        try:
            with open(pasta + "/name") as f:
                if f.read().startswith("dht11"):
                    return pasta
        except OSError:
            pass
    raise RuntimeError("DHT22: driver dht11 do kernel não carregado; falta dtoverlay=dht11,gpiopin=16 "
                       "no /boot/firmware/config.txt e um reboot")


def _dht_read_iio():
    """(umidade, temperatura) de uma medição do driver; OSError quando a medição falha."""
    global _dht_dir
    if _dht_dir is None:
        _dht_dir = _dht_find()
    # Os valores vêm em milésimos. A umidade lida logo depois da temperatura é da mesma
    # medição: o driver guarda o resultado por 2 s.
    with open(_dht_dir + "/in_temp_input") as f:
        temp = int(f.read()) / 1000
    with open(_dht_dir + "/in_humidityrelative_input") as f:
        humi = int(f.read()) / 1000
    return humi, temp


def _read_dht():
    """(umidade, temperatura) do DHT22. O resultado, sucesso ou falha, vale por _DHT_TTL."""
    with _dht_lock:
        agora = time.monotonic()
        if _dht_cache["temp"] is not None and agora - _dht_cache["ts"] < _DHT_TTL:
            return _dht_cache["humi"], _dht_cache["temp"]
        if _dht_cache["erro"] is not None and agora - _dht_cache["ts_erro"] < _DHT_TTL:
            raise RuntimeError(_dht_cache["erro"])
        motivo = ""
        for _ in range(_DHT_ATTEMPTS):
            if _dht_cache["tentativa"] is not None:
                espera = _DHT_INTERVAL - (time.monotonic() - _dht_cache["tentativa"])
                if espera > 0:
                    time.sleep(espera)
            _dht_cache["tentativa"] = time.monotonic()
            try:
                humi, temp = _dht_read_iio()
            except OSError as e:  # ETIMEDOUT: o sensor não respondeu; EIO: dados ou checksum inválidos
                motivo = e.strerror or str(e)
                continue
            _dht_cache.update({"humi": round(humi, 1), "temp": round(temp, 1),
                               "ts": time.monotonic(), "erro": None})
            return _dht_cache["humi"], _dht_cache["temp"]
        erro = "DHT22 sem leitura válida em %d tentativas: %s" % (_DHT_ATTEMPTS, motivo)
        _dht_cache.update({"erro": erro, "ts_erro": time.monotonic()})
        raise RuntimeError(erro)


# ── SGP41 ────────────────────────────────────────────────────────────────────

_SGP41_ADDR = 0x59
_SGP41_CONDITIONING = (0x26, 0x12)
_SGP41_MEASURE_RAW = (0x26, 0x19)
_SGP41_RETRY_S = 5.0
_sgp41_ready = False


def _crc8(data):
    """CRC-8 da Sensirion: polinômio 0x31, valor inicial 0xFF."""
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
    return crc


def _sgp41_command(cmd, n_words):
    """Envia o comando com umidade 50 % e 25 °C padrão e lê n_words palavras com CRC."""
    rh = [0x80, 0x00]
    temp = [0x66, 0x66]
    payload = list(cmd) + rh + [_crc8(rh)] + temp + [_crc8(temp)]
    with _i2c_lock, smbus2.SMBus(_I2C_BUS) as bus:
        bus.i2c_rdwr(smbus2.i2c_msg.write(_SGP41_ADDR, payload))
        time.sleep(0.055)
        res = smbus2.i2c_msg.read(_SGP41_ADDR, 3 * n_words)
        bus.i2c_rdwr(res)
    data = list(res)
    words = []
    for i in range(0, 3 * n_words, 3):
        if _crc8(data[i:i + 2]) != data[i + 2]:
            raise RuntimeError("SGP41: CRC inválido na resposta")
        words.append((data[i] << 8) | data[i + 1])
    return words


def _sgp41_warmup():
    """Condicionamento (10 x 1 s) em background; tenta de novo depois de erro de I/O."""
    global _sgp41_ready
    while not _sgp41_ready:
        try:
            for _ in range(10):
                _sgp41_command(_SGP41_CONDITIONING, 1)
                time.sleep(0.945)
            _sgp41_ready = True
        except (OSError, RuntimeError):
            time.sleep(_SGP41_RETRY_S)


threading.Thread(target=_sgp41_warmup, daemon=True).start()


# ── Funções TATU (nome = nome do sensor no config.json) ──────────────────────

def temperatureSensor():
    _, temp = _read_dht()
    return temp


def humiditySensor():
    humi, _ = _read_dht()
    return humi


def lightSensor():
    return _adc_read_raw(0)


_LOUDNESS_SAMPLES = 20     # leituras do A2 a cada coleta, em cerca de 1 s
_LOUDNESS_INTERVAL = 0.05  # s entre as leituras


def loudnessSensor():
    """Pico do ruído em cerca de 1 s: a maior das 20 leituras do A2, de 0 a 4095.

    O Loudness Sensor entrega o envelope do som, e um som curto (uma palma, uma porta)
    aparece em poucas leituras. Uma leitura só, no instante da coleta, quase nunca o pega.
    """
    pico = 0
    for i in range(_LOUDNESS_SAMPLES):
        if i:
            time.sleep(_LOUDNESS_INTERVAL)
        pico = max(pico, _adc_read_raw(2))
    return pico


def vocSensor():
    """SRAW_VOC de 0 a 65535; -1 enquanto o SGP41 aquece (cerca de 10 s depois do boot)."""
    if not _sgp41_ready:
        return -1
    return _sgp41_command(_SGP41_MEASURE_RAW, 2)[0]


def noxSensor():
    """SRAW_NOX de 0 a 65535; -1 enquanto o SGP41 aquece."""
    if not _sgp41_ready:
        return -1
    return _sgp41_command(_SGP41_MEASURE_RAW, 2)[1]
