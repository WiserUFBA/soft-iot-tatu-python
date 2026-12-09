# sensors.py: nós Raspberry da Fase 1 (perfis pi-ambiental e pi-seguranca), RPi4 e
# Pi Zero 2 W com Grove Base HAT
#
# O run.sh dos dois perfis liga este arquivo como src/tatu/sensors.py. Os módulos
# montados no nó vêm do config.json: o instalar_no.sh do iot-infrastructure grava os
# campos "modulos", "pendentes" e "temperatureOffset" a partir do devices/inventory.yml.
#
# Cada módulo tem uma porta fixa, a mesma no HAT do RPi4 e no do Zero:
#
#   módulo            porta     variáveis TATU
#   flame             D5        flameSensor: 1 com chama, 0 sem chama
#   dht22             D16       temperatureSensor (°C) e humiditySensor (%), pelo driver do kernel
#   light             A0        lightSensor: contagem do ADC, de 0 a 4095
#   loudness          A2        loudnessSensor: pico da contagem do ADC em cerca de 1 s, de 0 a 4095
#   temperature-v1.2  A2        temperatureSensor (°C), com o temperatureOffset da unidade
#   mq2               A4        gasSensor: contagem do ADC, de 0 a 4095
#   sgp41             I2C 0x59  vocSensor e noxSensor: SRAW de 0 a 65535 (-1 durante o aquecimento)
#
# loudness e temperature-v1.2 usam a mesma porta, e dht22 e temperature-v1.2 publicam a
# mesma variável: um nó com uma dessas combinações não inicia.
#
# Dependências: smbus2, o grove.py (só para o flame) e, para o dht22, o driver dht11 do
# kernel, ativado por dtoverlay=dht11,gpiopin=16 no /boot/firmware/config.txt (o
# instalar_no.sh acrescenta a linha; vale depois de um reboot). O sgp41 precisa do I2C em
# 10 kHz (dtparam=i2c_arm_baudrate=10000, também pelo instalar_no.sh).
#
# Módulo pendente (no config.json, mas ainda não montado): as variáveis dele lançam
# exceção, e o TATU publica lista vazia e SENSOR_READ_ERROR. Sem isso, um módulo
# analógico ausente publicaria o valor do pino solto, que parece leitura de verdade.
#
# Falha de comunicação (DHT22, ADC do HAT, SGP41) lança exceção, e o TATU publica
# SENSOR_READ_ERROR. Um módulo analógico desconectado e fora de "pendentes" não é
# detectável: o ADC lê o pino flutuando.
#
# Config sem "modulos" (nó instalado antes deste arquivo): os módulos saem dos nomes
# em "sensors", com o dht22 para temperatureSensor e humiditySensor.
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
# HAT do Zero); o endereço é detectado na primeira leitura. Cada leitura grava o número
# do registrador e depois lê: só o read_word_data devolve o último registrador gravado.
# Outro processo lendo o ADC ao mesmo tempo mistura as leituras dos dois.
#
# Validação em hardware: WiserUFBA/iot-infrastructure#29 (pi-ambiental), #34
# (pi-seguranca) e #25 (Temperature v1.2 no HAT em 3,3 V, sem travar até 34 °C).

import glob
import json
import math
import os
import threading
import time

import smbus2

__all__ = [
    "flameSensor", "temperatureSensor", "humiditySensor", "lightSensor",
    "loudnessSensor", "gasSensor", "vocSensor", "noxSensor",
]

# ── Módulos do nó ────────────────────────────────────────────────────────────

MODULOS = {  # módulo -> (porta, variáveis TATU)
    "flame": ("D5", ("flameSensor",)),
    "dht22": ("D16", ("temperatureSensor", "humiditySensor")),
    "light": ("A0", ("lightSensor",)),
    "loudness": ("A2", ("loudnessSensor",)),
    "temperature-v1.2": ("A2", ("temperatureSensor",)),
    "mq2": ("A4", ("gasSensor",)),
    "sgp41": ("I2C 0x59", ("vocSensor", "noxSensor")),
}

# Config sem "modulos": variável TATU -> módulo
_MODULO_DA_VARIAVEL = {
    "flameSensor": "flame", "temperatureSensor": "dht22", "humiditySensor": "dht22",
    "lightSensor": "light", "loudnessSensor": "loudness", "gasSensor": "mq2",
    "vocSensor": "sgp41", "noxSensor": "sgp41",
}

_modulos = set()
_pendentes = set()
_temperature_offset = 0.0


def configurar(modulos, pendentes=(), temperature_offset=0.0):
    """Define os módulos do nó. ValueError para módulo desconhecido ou combinação inválida."""
    global _modulos, _pendentes, _temperature_offset
    modulos, pendentes = set(modulos), set(pendentes)
    desconhecidos = sorted((modulos | pendentes) - set(MODULOS))
    if desconhecidos:
        raise ValueError("módulo desconhecido: %s (válidos: %s)"
                         % (", ".join(desconhecidos), ", ".join(sorted(MODULOS))))
    if not pendentes <= modulos:
        raise ValueError("pendente fora dos módulos: %s" % ", ".join(sorted(pendentes - modulos)))
    portas, variaveis = {}, {}
    for m in sorted(modulos):
        porta, nomes = MODULOS[m]
        if porta in portas:
            raise ValueError("%s e %s usam a mesma porta (%s)" % (portas[porta], m, porta))
        portas[porta] = m
        for n in nomes:
            if n in variaveis:
                raise ValueError("%s e %s publicam a mesma variável (%s)" % (variaveis[n], m, n))
            variaveis[n] = m
    _modulos, _pendentes = modulos, pendentes
    _temperature_offset = float(temperature_offset)
    if "sgp41" in modulos and "sgp41" not in pendentes:
        _iniciar_sgp41()


def _ler_config(caminho):
    """(modulos, pendentes, temperatureOffset) do config.json do TATU."""
    with open(caminho) as f:
        cfg = json.load(f)
    if "modulos" in cfg:
        modulos = cfg["modulos"]
    else:
        modulos = {_MODULO_DA_VARIAVEL[s["name"]] for s in cfg.get("sensors", [])
                   if s["name"] in _MODULO_DA_VARIAVEL}
    return modulos, cfg.get("pendentes", []), cfg.get("temperatureOffset", 0.0)


def _exige(modulo):
    if modulo in _pendentes:
        raise RuntimeError("%s pendente: módulo ainda não montado neste nó (ver o inventário)" % modulo)
    if modulo not in _modulos:
        raise RuntimeError("%s não está nos módulos deste nó (campo modulos do config.json)" % modulo)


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


# ── Flame ────────────────────────────────────────────────────────────────────

_flame = None  # GPIO da D5, criado na primeira leitura
# A saída do Grove Flame Sensor vai para nível baixo quando detecta chama.
# Confirmar com a chama de um isqueiro (#25) e trocar para False se for o contrário.
_FLAME_ACTIVE_LOW = True


# ── DHT22 ────────────────────────────────────────────────────────────────────

_DHT_IIO = "/sys/bus/iio/devices"  # o driver dht11 cria aqui um iio:deviceN cujo name contém "dht11"
_dht_dir = None      # pasta do DHT22 no IIO, achada na primeira leitura
_dht_lock = threading.Lock()
_DHT_TTL = 3.0       # s; o GET e o FLOW pedem temperatura e umidade em sequência: uma leitura serve às duas
_DHT_INTERVAL = 2.0  # s; o DHT22 pede 2 s entre medições, e uma tentativa feita antes disso falha de novo
_DHT_ATTEMPTS = 3    # com o intervalo, cerca de 4,5 s no pior caso, dentro da coleta de 5 s ou 10 s do FLOW
_dht_cache = {"humi": None, "temp": None, "ts": 0.0, "erro": None, "ts_erro": 0.0, "tentativa": None}


def _dht_find():
    for pasta in sorted(glob.glob(_DHT_IIO + "/*")):
        try:
            with open(pasta + "/name") as f:
                if "dht11" in f.read():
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


# ── Temperature Sensor v1.2 ──────────────────────────────────────────────────
#
# Termistor NTC (B = 4275, R0 = 100 kohm) num divisor com 100 kohm e um LM358 como
# seguidor. Fórmula da Seeed, com 4095 no lugar de 1023:
#   R = R0 * (4095 / leitura - 1)
#   T = 1 / (log(R / R0) / B + 1 / 298.15) - 273.15
# Mesma conversão e mesmo temperatureOffset do perfil esp-temperatura do
# soft-iot-tatu-upython. O offset de cada unidade é medido ao lado de um DHT22.

_NTC_B = 4275
_NTC_R0 = 100000
_NTC_SAMPLES = 8      # média de 8 leituras do A2, para reduzir o ruído
_NTC_MIN_COUNT = 74   # cerca de -40 °C, limite inferior do sensor
_NTC_MAX_COUNT = 3986  # cerca de 125 °C, limite superior do sensor


def _read_ntc():
    reading = sum(_adc_read_raw(2) for _ in range(_NTC_SAMPLES)) / _NTC_SAMPLES
    if reading < _NTC_MIN_COUNT:
        raise RuntimeError("A2 em %d, abaixo de -40 °C: Temperature v1.2 desconectado" % int(reading))
    if reading > _NTC_MAX_COUNT:
        raise RuntimeError("A2 em %d, acima de 125 °C: fora da faixa do sensor" % int(reading))
    r = _NTC_R0 * (_ADC_MAX / reading - 1)
    t = 1 / (math.log(r / _NTC_R0) / _NTC_B + 1 / 298.15) - 273.15
    return round(t + _temperature_offset, 2)


# ── SGP41 ────────────────────────────────────────────────────────────────────

_SGP41_ADDR = 0x59
_SGP41_CONDITIONING = (0x26, 0x12)
_SGP41_MEASURE_RAW = (0x26, 0x19)
_SGP41_RETRY_S = 5.0
_sgp41_ready = False
_sgp41_thread = None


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


def _iniciar_sgp41():
    """Só nos nós com o SGP41 montado: sem ele, a thread tentaria o I2C para sempre."""
    global _sgp41_thread
    if _sgp41_thread is None:
        _sgp41_thread = threading.Thread(target=_sgp41_warmup, daemon=True)
        _sgp41_thread.start()


# ── Funções TATU (nome = nome do sensor no config.json) ──────────────────────

def flameSensor():
    global _flame
    _exige("flame")
    if _flame is None:
        from grove.gpio import GPIO
        _flame = GPIO(5, GPIO.IN)  # Flame na D5 (GPIO 5)
    level = _flame.read()
    detected = (level == 0) if _FLAME_ACTIVE_LOW else (level == 1)
    return 1 if detected else 0


def temperatureSensor():
    """°C do DHT22 ou da Temperature v1.2, conforme o módulo do nó."""
    if "temperature-v1.2" in _modulos:
        _exige("temperature-v1.2")
        return _read_ntc()
    _exige("dht22")
    _, temp = _read_dht()
    return temp


def humiditySensor():
    _exige("dht22")
    humi, _ = _read_dht()
    return humi


def lightSensor():
    _exige("light")
    return _adc_read_raw(0)


_LOUDNESS_SAMPLES = 20     # leituras do A2 a cada coleta, em cerca de 1 s
_LOUDNESS_INTERVAL = 0.05  # s entre as leituras


def loudnessSensor():
    """Pico do ruído em cerca de 1 s: a maior das 20 leituras do A2, de 0 a 4095.

    O Grove Loudness Sensor (o que tem o trimpot de ganho) entrega o envelope do som:
    em silêncio lê perto de 20, e um som curto (uma palma, uma porta) aparece em poucas
    leituras. Uma leitura só, no instante da coleta, quase nunca o pega. O Grove Sound
    Sensor, parecido e sem trimpot, entrega a onda do som e lê cerca de 2000 em silêncio;
    não serve. Os nós só ficam comparáveis entre si com o trimpot na mesma posição.
    """
    _exige("loudness")
    pico = 0
    for i in range(_LOUDNESS_SAMPLES):
        if i:
            time.sleep(_LOUDNESS_INTERVAL)
        pico = max(pico, _adc_read_raw(2))
    return pico


def gasSensor():
    """MQ2 na A4. Precisa de alguns minutos de aquecimento depois de ligar."""
    _exige("mq2")
    return _adc_read_raw(4)


def vocSensor():
    """SRAW_VOC de 0 a 65535; -1 enquanto o SGP41 aquece (cerca de 10 s depois do boot)."""
    _exige("sgp41")
    if not _sgp41_ready:
        return -1
    return _sgp41_command(_SGP41_MEASURE_RAW, 2)[0]


def noxSensor():
    """SRAW_NOX de 0 a 65535; -1 enquanto o SGP41 aquece."""
    _exige("sgp41")
    if not _sgp41_ready:
        return -1
    return _sgp41_command(_SGP41_MEASURE_RAW, 2)[1]


# O TATU roda com o diretório do config.json (src/tatu) como diretório de trabalho.
_CONFIG = os.environ.get("TATU_CONFIG", "config.json")
if os.path.exists(_CONFIG):
    configurar(*_ler_config(_CONFIG))
