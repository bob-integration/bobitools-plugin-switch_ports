#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""
Service embarqué de l'outil « Pilotage de switch » (runtime=docker).

Tourne DANS le conteneur, écoute sur :8080. L'orchestrateur Bobi.Tools proxifie
/api/tools/switch_ports/<path> → /<path>. L'outil est **autonome** : son inventaire de
switchs (+ identifiants) est persisté dans un volume Docker (`/data/switches.json`), jamais
renvoyé au navigateur (les mots de passe sont masqués en lecture).

Transports (couche driver) :
  - "nxapi" : Cisco NX-OS NX-API (HTTPS JSON-RPC vers /ins). Sans licence, mais le switch
              doit avoir `feature nxapi` activé.
  - "sim"   : switch simulé, pour tester l'outil sans matériel.

Fonctions : lister les ports (état link/admin, VLAN, description), activer/désactiver,
changer le VLAN d'accès, PTP (horloge + par port), régler l'horloge (locale/NTP/PTP), PoE (conditionnel — absent sur Nexus).

API HTTP (vue du conteneur ; l'app préfixe /api/tools/switch_ports) :
  GET    /health
  GET    /switches                      -> [{id, name, transport, host, …}]  (sans mot de passe)
  POST   /switches                      -> ajoute {name, transport, host, port?, username, password, …}
  PUT    /switches/<id>                 -> met à jour (mot de passe optionnel)
  DELETE /switches/<id>
  POST   /switches/<id>/test            -> connectivité ({ok, info})
  GET    /switches/<id>/ports           -> {ports:[…], poe_supported, ptp_supported}
  POST   /switches/<id>/ports/admin     -> {port, enabled}
  POST   /switches/<id>/ports/vlan      -> {port, vlan}
  GET    /switches/<id>/ptp             -> {supported, clock, ports}
  POST   /switches/<id>/ptp/port        -> {port, enabled}
  GET    /switches/<id>/clock           -> {supported, time, timezone, ntp_servers, ntp_source, peers}
  POST   /switches/<id>/clock/preview   -> {commands}                 (aperçu sec, sans exécution)
  POST   /switches/<id>/clock/apply     -> {ok, commands, output}     (mode local|ntp|ptp)
  GET    /switches/<id>/poe             -> {supported, ports}
"""
import base64
import json
import os
import re
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

try:
    import requests
    from requests.auth import HTTPBasicAuth, HTTPDigestAuth
    import urllib3
    urllib3.disable_warnings()
except ImportError:                       # NX-API indisponible sans requests
    requests = None

try:
    from netmiko import ConnectHandler   # SSH (bootstrap NX-API + fonctions hors API)
except ImportError:
    ConnectHandler = None

from common import *

class SimDriver:
    """Switch simulé : état persisté dans le dict du switch (clé `_state`). Imite un Nexus
    48×25G + 6×100G (uplinks) → PTP supporté, PoE non supporté → exerce le faceplate et
    l'affichage conditionnel du PoE."""

    MODEL = "Nexus 93180YC-EX (simulé)"
    OS = "NX-OS 10.2(5)"
    VENDOR = "sim"
    CAPS = ["ports", "admin", "vlan", "desc", "ptp", "clock", "config_cli", "fdb", "counters", "transceiver", "config_backup"]

    def capabilities(self):
        return list(self.CAPS)

    def __init__(self, sw):
        self.sw = sw
        st = sw.get("_state")
        if not st:
            ports = []
            ptp_def = {"ptp_sync": -3, "ptp_announce": 0, "ptp_delayreq": -3}
            for i in range(1, 49):                 # 48 ports d'accès 25G
                up = i % 4 != 0
                ports.append({"name": f"Ethernet1/{i}", "enabled": True,
                              "link": "up" if up else "down",
                              "vlan": [1, 10, 20, 30][i % 4], "desc": "",
                              "speed": "25G", "uplink": False, "ptp": (i % 2 == 0), **ptp_def})
            for j in range(1, 7):                  # 6 uplinks 100G QSFP
                i = 48 + j
                ports.append({"name": f"Ethernet1/{i}", "enabled": True,
                              "link": "up" if j <= 2 else "down",
                              "vlan": 1, "desc": f"uplink-{j}", "speed": "100G",
                              "uplink": True, "ptp": False, **ptp_def})
            st = {"ports": ports, "ptp_mode": "boundary", "ptp_offset_ns": 42}
            sw["_state"] = st
        self.st = st

    def test(self):
        return {"ok": True, "info": f"{self.MODEL} — {self.OS}"}

    def list_ports(self, fresh=False):
        entry = _match_model(self.MODEL)
        low, high = _group_labels(entry)
        return {"ports": [dict(p) for p in self.st["ports"]],
                "poe_supported": False, "ptp_supported": True,
                "vendor": self.VENDOR, "capabilities": self.capabilities(),
                "model": self.MODEL, "os_version": self.OS,
                "model_key": (entry or {}).get("key"),
                "has_image": bool((entry or {}).get("image")),
                "low_label": low, "high_label": high,
                "port_blocks": (entry or {}).get("port_blocks") or [],
                "port_types": (entry or {}).get("port_types") or []}

    def _port(self, name):
        p = next((x for x in self.st["ports"] if x["name"] == name), None)
        if not p:
            raise DriverError(f"port inconnu : {name}")
        return p

    def set_admin(self, name, enabled):
        p = self._port(name)
        p["enabled"] = bool(enabled)
        p["link"] = "up" if (p["enabled"] and self.st["ports"].index(p) % 3) else "down"
        return p

    def set_vlan(self, name, vlan):
        p = self._port(name)
        p["vlan"] = int(vlan)
        return p

    def set_desc(self, name, desc):
        p = self._port(name)
        p["desc"] = (desc or "").strip()
        return p

    def get_ptp(self):
        ports = [{"name": p["name"], "enabled": bool(p.get("ptp")),
                  "role": ("Master" if p.get("ptp") and p["link"] == "up" else
                           ("Disabled" if not p.get("ptp") else "Passive")),
                  "profile": "smpte-2059-2" if p.get("ptp") else "",
                  "sync": p.get("ptp_sync", -3) if p.get("ptp") else None,
                  "announce": p.get("ptp_announce", 0) if p.get("ptp") else None,
                  "delayreq": p.get("ptp_delayreq", -3) if p.get("ptp") else None}
                 for p in self.st["ports"]]
        return {"supported": True,
                "clock": {"state": "Locked", "type": "Boundary clock", "domain": 127,
                          "priority1": 10, "priority2": 10, "offset_ns": self.st["ptp_offset_ns"],
                          "mpd_ns": 7000, "steps_removed": 1, "encap": "l3", "slave_only": "disabled",
                          "src_ip": "10.0.0.254", "num_ports": len(ports),
                          "local_time": "(simulé)"},
                "grandmaster": {"gm_id": "02:00:5e:10:00:01", "parent_ip": "10.0.0.1",
                                "gm_class": 6, "gm_accuracy": 33, "gm_priority1": 1, "gm_priority2": 1},
                "profiles": ["smpte-2059-2", "default", "aes67", "8275-1"],
                "ports": ports}

    def set_port_ptp(self, name, enabled):
        p = self._port(name)
        p["ptp"] = bool(enabled)
        return {"name": name, "enabled": p["ptp"]}

    def set_port_ptp_cfg(self, name, cfg):
        p = self._port(name)
        if cfg.get("enabled") is not None:
            p["ptp"] = bool(cfg["enabled"])
        for key in ("ptp_sync", "ptp_announce", "ptp_delayreq"):
            short = key.split("_")[1]
            if cfg.get(short) not in (None, ""):
                try:
                    p[key] = int(cfg[short])
                except (TypeError, ValueError):
                    pass
        return {"name": name, "ptp": p.get("ptp")}

    # ── Horloge système (simulée) ──
    def get_clock(self):
        st = self.st
        return {"supported": True,
                "time": st.get("clock_time") or "Mon Jul  7 14:30:00 CET 2026 (simulé)",
                "timezone": st.get("clock_tz", ""),
                "ntp_servers": list(st.get("ntp_servers", [])),
                "ntp_source": st.get("ntp_source", ""),
                "peers": list(st.get("ntp_peers", [])),
                "ptp_supported": True}

    def preview_clock(self, mode, params):
        return {"commands": build_clock_commands(mode, params)}

    def set_clock(self, mode, params):
        """Reflète l'effet dans l'état simulé pour que get_clock montre le résultat, et renvoie
        la même sortie annotée que run_cli (mais non exécutée)."""
        cmds = build_clock_commands(mode, params)
        st = self.st
        tz = (params or {}).get("timezone") or {}
        if tz.get("name"):
            st["clock_tz"] = f"{tz.get('name')} {tz.get('offset_h') or 0} {tz.get('offset_m') or 0}"
        if mode == "ntp":
            server = ((params or {}).get("server") or "").strip()
            vrf = ((params or {}).get("vrf") or "").strip()
            if server and server not in st.setdefault("ntp_servers", []):
                st["ntp_servers"].append(server)
            st["ntp_source"] = ((params or {}).get("source_interface") or "").strip()
            st["ntp_peers"] = [{"remote": server, "local": "0.0.0.0", "stratum": 2,
                                "poll": 64, "reach": 377, "delay": "0.5", "vrf": vrf,
                                "synced": True}] if server else []
        elif mode == "local":
            st["clock_time"] = ((params or {}).get("datetime") or "").replace("T", " ") + " (réglé, simulé)"
        return {"ok": True, "commands": cmds,
                "output": "\n".join("# " + c + "\n(simulé : non exécuté)" for c in cmds)}

    def get_port_config(self, name):
        """Synthétise un bloc de config façon `show running-config interface`."""
        p = self._port(name)
        sp = {"1G": "1000", "10G": "10000", "25G": "25000", "40G": "40000",
              "100G": "100000"}.get(p.get("speed"), "auto")
        lines = [f"interface {name}"]
        if p.get("desc"):
            lines.append(f"  description {p['desc']}")
        lines.append(f"  switchport access vlan {p.get('vlan', 1)}")
        lines.append(f"  speed {sp}")
        if p.get("ptp"):
            lines.append("  ptp")
            lines.append(f"  ptp sync interval {p.get('ptp_sync', -3)}")
            lines.append(f"  ptp announce interval {p.get('ptp_announce', 0)}")
            lines.append(f"  ptp delay-request minimum interval {p.get('ptp_delayreq', -3)}")
        lines.append("  no shutdown" if p.get("enabled") else "  shutdown")
        return "\n".join(lines)

    def get_poe(self):
        return {"supported": False, "ports": []}

    def apply_template(self, tpl, include_l3):
        site = _site_of(self.sw)                 # valide le n° de site
        return {"ok": True, "simulated": True, "applied": len(_resolve_vlans(tpl, site))}

    def discover_neighbors(self):
        return []   # le simulateur n'a pas de voisinage LLDP

    def mac_table(self):
        """FDB simulée : quelques @MAC sur les premiers ports actifs."""
        ports = [p for p in self.st["ports"] if p.get("enabled") and p.get("link") == "up"]
        macs = ["aa:bb:cc:00:01:11", "aa:bb:cc:00:02:22", "de:ad:be:ef:00:33"]
        out = []
        for i, p in enumerate(ports[:3]):
            out.append({"mac": macs[i], "port": p["name"], "vlan": p.get("vlan"), "dynamic": True})
        return out

    def port_rates(self, names):
        import random
        return {n: {"rx_bps": random.randint(0, 9_000_000_000),
                    "tx_bps": random.randint(0, 9_000_000_000)} for n in names}

    def get_port_stats(self, name):
        p = self._port(name)
        seed = sum(ord(c) for c in name) % 5
        rx, tx = (seed + 1) * 1_000_000_000, (seed + 1) * 800_000_000
        up = bool(p.get("enabled")) and p.get("link") == "up"
        return {"rate": {"rx_bps": rx if up else 0, "tx_bps": tx if up else 0,
                         "rx_summary": f"{rx/1e9:.2f} Gbps", "tx_summary": f"{tx/1e9:.2f} Gbps",
                         "rx_pps": "120.5 Kpps", "tx_pps": "96.3 Kpps",
                         "speed": (p.get("speed") or "25G"), "duplex": "full",
                         "state": "up" if up else "down"},
                "stats": {"in": {"pkts": (seed + 1) * 1_000_000, "bytes": (seed + 1) * 800_000_000,
                                 "ucast": 1000, "mcast": (seed + 1) * 990_000, "bcast": 120},
                          "out": {"pkts": (seed + 1) * 800_000, "bytes": (seed + 1) * 640_000_000,
                                  "ucast": 800, "mcast": (seed + 1) * 790_000, "bcast": 90},
                          "errors": {"in_err": 0, "out_err": 0, "crc": seed, "giants": 0, "runts": 0,
                                     "overrun": 0, "underrun": 0, "in_disc": 0, "out_disc": 0, "deferred": 0},
                          "load": {"rx_pct": 12 * (seed + 1), "tx_pct": 9 * (seed + 1)},
                          "reset_cntr": 1, "cleared_since": "never"},
                "transceiver": {"present": True, "type": "25Gbase-SR (simulé)", "vendor": "SIM",
                                "part": "SIM-25G-SR", "serial": "SIM" + name.replace("/", ""), "rev": "A",
                                "dom": [{"key": "temperature", "label": "Température", "value": 38.5,
                                         "unit": "°C", "status": "ok", "warn_hi": 75, "alrm_hi": 80},
                                        {"key": "rx_pwr", "label": "Puissance Rx", "value": -2.1,
                                         "unit": "dBm", "status": "ok", "warn_lo": -9, "alrm_lo": -11}]}}

    def run_cli(self, lines):
        return "\n".join("# " + l + "\n(simulé : non exécuté)" for l in lines if l.strip())

    def clear_counters(self, name):
        return {"ok": True, "name": name}

    def list_vlans(self):
        """VLAN simulés : dérivés des VLAN d'accès des ports + quelques VLAN « définis »."""
        vids = {1: "default"}
        for p in self.list_ports().get("ports", []):
            v = p.get("vlan")
            if isinstance(v, int):
                vids.setdefault(v, f"VLAN{v}")
        return [{"vid": k, "name": vids[k]} for k in sorted(vids)]

    def config_fetch(self):
        return b"SIMULATED-SWITCH-CONFIG\n"

    def config_restore(self, blob):
        return {"ok": True, "rebooting": True, "simulated": True}

    def read_l2_config(self):
        vl = [v for v in self.list_vlans() if v["vid"] > 1]
        return {"vendor": "mikrotik_ros", "identity": "sim-switch",
                "bridges": [{"name": "bridge1", "vlan_filtering": True, "protocol_mode": "rstp"}],
                "vlans": [{"name": f"vlan{v['vid']}", "vlan_id": v["vid"], "interface": "bridge1"} for v in vl],
                "bridge_ports": [], "bridge_vlans": [], "ip_addresses": [], "eth": []}


