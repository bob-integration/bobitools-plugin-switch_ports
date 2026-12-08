from common import *
from .sim import SimDriver
from .nxapi import NxapiDriver
from .routeros import RouterosDriver
from .swos import SwosDriver
from .catalyst import CatalystDriver
from .snmp import SnmpDriver
from .netgear import NetgearDriver

# Transports que CE conteneur sait piloter. L'interface est servie depuis les fichiers du plugin,
# le serveur depuis l'IMAGE Docker : après une mise à jour non migrée, l'écran propose des
# vendeurs que le conteneur ignore. Mesuré le 2026-10-02 sur une autre installation : un
# Catalyst ajouté devenait un « Nexus 93180YC-EX (simulé) », parce qu'un transport inconnu
# retombait en silence sur le simulateur. Le simulateur ne se choisit plus que par son nom.
TRANSPORTS = {"nxapi": NxapiDriver, "ros_rest": RouterosDriver, "swos": SwosDriver,
              "ios_ssh": CatalystDriver, "snmp": SnmpDriver, "netgear_ssh": NetgearDriver,
              "sim": SimDriver}


def transport_inconnu(t):
    """Message d'un transport que ce conteneur ne connaît pas — ou None s'il le connaît."""
    t = (t or "sim").lower()
    if t in TRANSPORTS:
        return None
    return ("Pilote « %s » inconnu de ce conteneur. L'interface est plus récente que le "
            "conteneur de l'outil : migrez l'outil (barre d'état → Migrer) pour reconstruire "
            "son image, puis réessayez." % t)


def _driver(sw):
    t = (sw.get("transport") or "sim").lower()
    msg = transport_inconnu(t)
    if msg:
        raise DriverError(msg)
    return TRANSPORTS[t](sw)
