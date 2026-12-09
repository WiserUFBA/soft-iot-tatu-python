# sensors.py: perfil pi-ambiental (Fase 1). Compatibilidade.
#
# O código dos dois perfis Raspberry está em sensors_pi_grove.py, e o run.sh atual do
# iot-infrastructure liga aquele arquivo como sensors.py. Este arquivo fica para os nós
# instalados antes: o run.sh antigo ainda liga sensors_pi_ambiental.py. O config.json
# desses nós não tem o campo "modulos", e o sensors_pi_grove.py tira os módulos dos
# nomes em "sensors" (DHT22, Light, Loudness e SGP41).

import os
import sys

# O TATU importa este arquivo por um link em src/tatu; o sensors_pi_grove.py fica ao
# lado do arquivo real, em src/sensorsExamples.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from sensors_pi_grove import *  # noqa: E402,F401,F403
