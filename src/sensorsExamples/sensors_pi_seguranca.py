# sensors.py: perfil pi-seguranca (Fase 1), RPi4 e Pi Zero 2 W com Grove Base HAT
#
# O run.sh do perfil liga este arquivo como src/tatu/sensors.py.
# Dependências: seeed-python-grove (instalado pelo setup-node.sh) e smbus2.
#
# Ligações (porta do HAT -> sensor):
#   D5 (GPIO5) -> Flame   flameSensor, 1 com chama e 0 sem chama
#   A4         -> MQ2     gasSensor, contagem do ADC de 0 a 4095
#
# Sensores no config.json do perfil:
#   flameSensor, gasSensor
#
# Falha de comunicação com o ADC do HAT lança exceção, e o TATU publica
# SENSOR_READ_ERROR. Um sensor desconectado não é detectável: o pino digital e o
# canal analógico leem o valor do pino solto.
#
# O ADC é lido com smbus2, e não com grove.adc.ADC, porque a classe da Seeed chama
# sys.exit(2) quando a leitura I2C falha, o que derruba o TATU inteiro. O ADC
# responde em 0x08 (MM32) ou 0x04 (STM32 e HAT do Zero); o endereço é detectado
# na primeira leitura.
#
# O MQ2 precisa de pré-aquecimento antes de a leitura estabilizar; o tempo medido
# fica no README do perfil.
#
# Validação em hardware: WiserUFBA/iot-infrastructure#34.

import threading

import smbus2
from grove.gpio import GPIO

_I2C_BUS = 1
_i2c_lock = threading.Lock()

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

_flame = GPIO(5, GPIO.IN)  # Flame na D5 (GPIO 5)
# A saída do Grove Flame Sensor vai para nível baixo quando detecta chama.
# Confirmar com o multímetro na checagem elétrica (#25) e trocar para False se
# for o contrário.
_FLAME_ACTIVE_LOW = True


# ── Funções TATU (nome = nome do sensor no config.json) ──────────────────────

def flameSensor():
    level = _flame.read()
    detected = (level == 0) if _FLAME_ACTIVE_LOW else (level == 1)
    return 1 if detected else 0


def gasSensor():
    return _adc_read_raw(4)
