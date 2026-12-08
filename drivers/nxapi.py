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

class NxapiDriver:
    """Cisco NX-OS via NX-API (JSON-RPC sur /ins). Le switch doit avoir `feature nxapi`.
    Aucune licence requise. Les `show` renvoient du JSON structuré (tables ROW_/TABLE_)."""

    VENDOR = "cisco_nxos"
    CAPS = ["ports", "admin", "vlan", "desc", "ptp", "clock", "poe", "config_cli", "lldp", "fdb", "counters",
            "transceiver", "save_startup", "speed"]

    @staticmethod
    def _speed_label(mbps):
        """« 1000 » → « 1 Gb/s ». NX-OS parle en Mbit/s ; l'exploitant, rarement."""
        try:
            v = int(mbps)
        except (TypeError, ValueError):
            return str(mbps)
        return f"{v // 1000} Gb/s" if v >= 1000 and v % 1000 == 0 else f"{v} Mb/s"

    def capabilities(self):
        return list(self.CAPS)

    def __init__(self, sw):
        if requests is None:
            raise DriverError("module 'requests' absent dans l'image")
        self.sw = sw
        scheme = sw.get("scheme") or "https"
        host = sw["host"]
        port = sw.get("port") or (443 if scheme == "https" else 80)
        self.url = f"{scheme}://{host}:{port}/ins"
        self.auth = HTTPBasicAuth(sw.get("username", ""), sw.get("password", ""))
        self.verify = bool(sw.get("verify_tls", False))

    def _send_rpc(self, commands, method, timeout=15):
        """Envoie une liste de commandes en une session NX-API ; renvoie la liste des objets
        `result`. `method` = 'cli' (sortie structurée JSON) ou 'cli_ascii' (texte brut, CLI).

        `timeout` s'écarte des 15 s par défaut pour les commandes qui ÉCRIVENT longtemps. Une
        lecture qui expire ne coûte qu'une relecture ; une écriture qui expire laisse un doute
        sur ce qui a réellement eu lieu sur l'équipement — le pire des deux états."""
        payload = [{"jsonrpc": "2.0", "method": method,
                    "params": {"cmd": c, "version": 1}, "id": i + 1}
                   for i, c in enumerate(commands)]
        try:
            r = requests.post(self.url, json=payload, auth=self.auth, verify=self.verify,
                              headers={"Content-Type": "application/json-rpc"}, timeout=timeout)
        except requests.RequestException as e:
            # Connexion refusée / timeout : le plus souvent la NX-API n'est pas activée.
            raise DriverError(f"NX-API injoignable : {e}", hint=NXAPI_HINT, commands=NXAPI_COMMANDS)
        if r.status_code == 401:
            raise DriverError("Authentification refusée — vérifiez l'identifiant / le mot de passe.")
        try:
            out = r.json()
        except ValueError:
            out = None
        # NX-API renvoie HTTP 500 quand une COMMANDE est rejetée (la CLI a échoué) — ce n'est
        # PAS un souci d'API. On extrait le vrai message (`% Invalid number…`) plutôt qu'un
        # générique « HTTP 500 » + conseil hors-sujet « activez feature nxapi ».
        if r.status_code >= 400:
            msg = self._nxapi_error_msg(out)
            if msg:
                raise DriverError(msg)
            raise DriverError(f"NX-API a répondu HTTP {r.status_code}.", hint=NXAPI_HINT, commands=NXAPI_COMMANDS)
        msg = self._nxapi_error_msg(out)
        if msg:
            raise DriverError(msg)
        return out if isinstance(out, list) else [out]

    @staticmethod
    def _nxapi_error_msg(out):
        """Message d'erreur réel d'une réponse NX-API (error.data.msg ou error.message), en
        sautant les « Command not ran due to previous failures ». Vide si aucune erreur."""
        items = out if isinstance(out, list) else ([out] if out else [])
        msgs = []
        for res in items:
            if not isinstance(res, dict):
                continue
            err = res.get("error")
            if not err:
                continue
            if isinstance(err, dict):
                data = err.get("data")
                m = (data.get("msg") if isinstance(data, dict) else None) or err.get("message") or ""
            else:
                m = str(err)
            m = m.strip().strip("%").strip()
            if m and "previous failures" not in m.lower():
                msgs.append(m)
        return " · ".join(msgs)

    def _rpc(self, commands):
        """Commandes en mode structuré (cli) → liste des `body` JSON (un par commande)."""
        return [(res.get("result") or {}).get("body") for res in self._send_rpc(commands, "cli")]

    def _rpc_ascii(self, command):
        """Une commande en mode texte (cli_ascii) → sortie brute, comme à l'écran CLI."""
        res = self._send_rpc([command], "cli_ascii")[0]
        return (res.get("result") or {}).get("msg", "") or ""

    @staticmethod
    def _rows(table, row_key):
        """Normalise une table NX-OS (TABLE_x.ROW_x → liste, même si une seule ligne)."""
        if not table:
            return []
        rows = table.get(row_key)
        if rows is None:
            return []
        return rows if isinstance(rows, list) else [rows]

    def list_vlans(self):
        """Base VLAN réelle du switch (show vlan brief) → [{vid, name}].
        Le nom de table varie selon NX-OS (TABLE_vlanbriefxbrief / TABLE_vlanbriefid)."""
        body = self._rpc(["show vlan brief"])[0] or {}
        tkey = next((k for k in body if str(k).startswith("TABLE_vlanbrief")), None)
        table = body.get(tkey) if tkey else None
        rkey = tkey.replace("TABLE_", "ROW_", 1) if tkey else ""
        out = []
        for r in self._rows(table, rkey):
            vid = r.get("vlanshowbr-vlanid") or r.get("vlanshowbr-vlanid-utf")
            try:
                vid = int(vid)
            except (TypeError, ValueError):
                continue
            out.append({"vid": vid, "name": (r.get("vlanshowbr-vlanname") or "").strip()})
        return out

    @staticmethod
    def _is_uplink(speed, iftype):
        """Heuristique : un port ≥ 40G (ou QSFP) est traité comme uplink (rendu distinct).
        ⚠ basée sur le débit/type OPÉRATIONNEL de `show interface status` : un port 100G
        down ou sans transceiver peut afficher 'auto'/'--' et passer inaperçu. La détection
        exacte (indépendante du lien) passera par un catalogue par modèle."""
        s = (str(speed or "") + " " + str(iftype or "")).lower()
        if any(x in s for x in ("40g", "100g", "200g", "400g", "qsfp")):
            return True
        m = re.search(r"(\d{4,})", s)            # débit numérique en Mbps (ex. 100000)
        return bool(m and int(m.group(1)) >= 40000)

    def _model(self):
        """Modèle + version lus en direct (show version). Vide si indéterminable."""
        try:
            v = self._rpc(["show version"])[0] or {}
        except DriverError:
            return "", ""
        model = v.get("chassis_id") or ""
        os_ver = v.get("nxos_ver_str") or v.get("rr_sys_ver") or ""
        return model, ("NX-OS " + os_ver if os_ver else "")

    def test(self):
        # `show version` SANS filet (cf. _model, qui l'avale pour ses appelants tolérants) :
        # un « ok » doit signifier que la NX-API a répondu. Sinon un switch injoignable
        # renvoyait ok=True avec le libellé de repli « NX-OS » — un test qui ne peut pas
        # échouer ne teste rien.
        v = self._rpc(["show version"])[0] or {}
        model = v.get("chassis_id") or ""
        os_ver = v.get("nxos_ver_str") or v.get("rr_sys_ver") or ""
        os_ver = ("NX-OS " + os_ver) if os_ver else ""
        return {"ok": True, "info": (model + (" · " + os_ver if os_ver else "")) or "NX-OS"}

    @staticmethod
    def _port_num(name):
        """Numéro de port sur le module (2e nombre de Ethernet<slot>/<port>[/<sub>])."""
        segs = re.findall(r"\d+", name or "")
        return int(segs[1]) if len(segs) >= 2 else (int(segs[0]) if segs else 0)

    def _static(self, fresh=False):
        """Données STATIQUES du switch (modèle, OS, capacités PTP/PoE, dérivés du catalogue
        faceplate). Sondées UNE fois (show version + show ptp brief + show inline power) puis
        mises en cache module `_STATIC[sid]` : elles ne changent pas en session. Cela permet à
        list_ports() de ne plus faire qu'UN appel NX-API (show interface status). `fresh` force
        la re-sonde ; TTL de sécurité sinon."""
        sid = self.sw.get("id") or self.url
        now = time.time()
        with _STATIC_LOCK:
            ent = _STATIC.get(sid)
            if ent and not fresh and (now - ent["ts"] < _STATIC_TTL):
                return ent["data"]
        model, os_ver = self._model()
        _ensure_model(model, self.VENDOR)      # auto-catalogue (idempotent) → mappable
        fp = faceplate_for(model)              # catalogue : disposition fiable par modèle
        entry = fp[2] if fp else _match_model(model)
        low, high = _group_labels(entry)
        data = {"model": model, "os_version": os_ver, "vendor": self.VENDOR,
                "capabilities": self.capabilities(),
                "model_key": (entry or {}).get("key"),
                "has_image": bool((entry or {}).get("image")),
                "low_label": low, "high_label": high,
                "port_blocks": (entry or {}).get("port_blocks") or [],
                "port_types": (entry or {}).get("port_types") or [],
                "poe_supported": self._poe_supported(),
                "ptp_supported": self._ptp_supported(),
                "_fp": fp}                     # interne : sert au calcul uplink (non renvoyé)
        with _STATIC_LOCK:
            _STATIC[sid] = {"data": data, "ts": now}
        return data

    def list_ports(self, fresh=False):
        # Statique caché + UN SEUL appel dynamique (show interface status) → rapide.
        static = self._static(fresh=fresh)
        fp = static.get("_fp")
        body = self._rpc(["show interface status"])[0] or {}
        rows = self._rows(body.get("TABLE_interface"), "ROW_interface")
        # Capacités matérielles (immuables) et débits forcés (configuration) : deux lectures
        # groupées, pas une par port. Toutes deux dégradent en silence — sans elles, la fiche
        # perd le réglage du débit mais garde tout le reste.
        caps = self._speed_caps()
        forces = self._forced_speeds()
        ports = []
        for rrow in rows:
            iface = rrow.get("interface", "")
            if not iface.lower().startswith("eth"):
                continue
            state = (rrow.get("state") or "").lower()
            speed, iftype = rrow.get("speed") or "", rrow.get("type") or ""
            idx = self._port_num(iface)
            # Catalogue prioritaire (fiable même sans transceiver) ; sinon heuristique débit/type.
            uplink = (fp[0] < idx <= fp[1]) if fp else self._is_uplink(speed, iftype)
            ports.append({
                "name": iface,
                "enabled": state != "disabled",         # disabled = shutdown ; le reste = admin up
                "link": "up" if state == "connected" else "down",
                "vlan": rrow.get("vlan"),
                "desc": rrow.get("name") or "",
                "speed": speed,
                "auto_neg": iface not in forces,
                "speed_options": caps.get(iface) or [],
                "uplink": uplink,
            })
        out = {k: v for k, v in static.items() if not k.startswith("_")}
        out["ports"] = ports
        return out

    def _speed_caps(self):
        """{interface: [{value, label}]} — les débits que CHAQUE port sait tenir.

        Une seule commande pour les 54 ports (mesuré : 0,3 s, 50 ko) plutôt qu'une par port :
        la capacité est une propriété du matériel, pas de la configuration, et un port 1G ne
        deviendra pas 25G entre deux lectures. Un échec ici ne doit PAS faire tomber la liste
        des ports — on rend un dictionnaire vide et le réglage du débit disparaît de la fiche,
        ce qui est préférable à une page qui ne s'affiche plus."""
        try:
            txt = self._rpc_ascii("show interface capabilities") or ""
        except Exception:
            return {}
        caps, courant = {}, None
        for ligne in txt.splitlines():
            nu = ligne.strip()
            if nu and not ligne.startswith(" ") and ":" not in nu:
                courant = nu
            elif courant and nu.startswith("Speed:"):
                vals = [v.strip() for v in nu.split(":", 1)[1].split(",") if v.strip().isdigit()]
                caps[courant] = [{"value": v, "label": self._speed_label(v)} for v in vals]
        return caps

    def _forced_speeds(self):
        """{interface: débit} pour les ports dont la config FORCE un débit.

        L'état négocié ne dit rien du réglage : `show interface status` affiche « 1000 » sur un
        port en auto dont le lien est monté à 1 Gb/s, et « auto » sur un port forcé dont le
        lien est tombé. Seule la configuration fait foi — et n'y figure que ce qui s'écarte du
        défaut, donc l'absence de ligne `speed` VAUT auto."""
        try:
            txt = self._rpc_ascii("show running-config interface") or ""
        except Exception:
            return {}
        forces, courant = {}, None
        for ligne in txt.splitlines():
            nu = ligne.strip()
            if nu.startswith("interface "):
                courant = nu.split(None, 1)[1].strip()
            elif courant and nu.startswith("speed ") and nu.split()[1] != "auto":
                forces[courant] = nu.split()[1]
        return forces

    def set_speed(self, name, auto=True, speed=None):
        """Force le débit d'un port, ou lui rend l'auto-négociation."""
        if auto:
            self._rpc(["configure terminal", f"interface {name}", "speed auto"])
            return {"name": name, "auto_neg": True, "speed": None}
        valides = [o["value"] for o in (self._speed_caps().get(name) or [])]
        if str(speed) not in valides:
            raise DriverError(f"débit non pris en charge par {name} : {speed}")
        self._rpc(["configure terminal", f"interface {name}", f"speed {int(speed)}"])
        return {"name": name, "auto_neg": False, "speed": str(speed)}

    def set_admin(self, name, enabled):
        cmd = "no shutdown" if enabled else "shutdown"
        self._rpc(["configure terminal", f"interface {name}", cmd])
        return {"name": name, "enabled": bool(enabled)}

    def set_vlan(self, name, vlan):
        self._rpc(["configure terminal", f"interface {name}",
                   f"switchport access vlan {int(vlan)}"])
        return {"name": name, "vlan": int(vlan)}

    def set_mgmt_address(self, address, prefix, gateway=None):
        """Change l'adresse d'administration, et la route par défaut de sa VRF.

        On REFUSE de deviner l'interface : `show ip interface brief vrf all` doit montrer
        l'adresse actuelle, et c'est cette interface-là qu'on modifie. Poser d'office sur
        `mgmt0` serait faux dès qu'un Nexus est administré en bande par une SVI — et le
        constater demanderait la console.

        La ROUTE est posée avant l'adresse : la session meurt au changement d'adresse. Elle va
        dans la VRF `management` si l'administration passe par mgmt0, dans la VRF par défaut
        sinon — c'est la répartition standard NX-OS."""
        courante = (self.sw.get("host") or "").strip()
        sortie = self._rpc_ascii("show ip interface brief vrf all") or ""
        iface = None
        for ligne in sortie.splitlines():
            champs = ligne.split()
            if len(champs) >= 2 and champs[1] == courante:
                iface = champs[0]
                break
        if not iface:
            raise DriverError("aucune interface ne porte %s (show ip interface brief vrf all) "
                              "— refus de choisir mgmt0 à sa place." % courante)
        vrf = "management" if iface.lower().startswith("mgmt") else None
        cmds = ["configure terminal"]
        if gateway:
            if vrf:
                cmds += ["vrf context %s" % vrf, "ip route 0.0.0.0/0 %s" % gateway, "exit"]
            else:
                cmds += ["ip route 0.0.0.0/0 %s" % gateway]
        cmds += ["interface %s" % iface, "ip address %s/%d" % (address, int(prefix))]
        try:
            self._rpc(cmds)
        except DriverError:
            # ATTENDU : la réponse ne revient pas, la session tombe avec l'adresse.
            pass
        return {"address": address, "prefix": int(prefix), "gateway": gateway,
                "interface": iface, "vrf": vrf}

    def set_desc(self, name, desc):
        cmd = f"description {desc}" if (desc or "").strip() else "no description"
        self._rpc(["configure terminal", f"interface {name}", cmd])
        return {"name": name, "desc": (desc or "").strip()}

    def get_port_config(self, name):
        """Config courante de l'interface, telle qu'affichée en CLI (texte brut)."""
        return self._rpc_ascii(f"show running-config interface {name}")

    # ── Statistiques port : débit live + transceiver (SFP/DOM) ──
    # Seuils DOM par métrique : (clé valeur, préfixe des seuils, unité, libellé).
    _DOM_SPECS = [("temperature", "temp", "°C", "Température"),
                  ("voltage", "volt", "V", "Tension"),
                  ("current", "current", "mA", "Courant"),
                  ("tx_pwr", "tx_pwr", "dBm", "Puissance Tx"),
                  ("rx_pwr", "rx_pwr", "dBm", "Puissance Rx")]

    @classmethod
    def _parse_dom(cls, row):
        """Mesures DOM optiques (température/tension/courant/puissances) avec statut
        ok/warn/alarm d'après les seuils du transceiver. Vide pour DAC/AOC/cuivre."""
        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        out = []
        for vkey, pfx, unit, label in cls._DOM_SPECS:
            val = num(row.get(vkey))
            if val is None:
                continue
            wh, wl = num(row.get(pfx + "_warn_hi")), num(row.get(pfx + "_warn_lo"))
            ah, al = num(row.get(pfx + "_alrm_hi")), num(row.get(pfx + "_alrm_lo"))
            status = "ok"
            if (ah is not None and val >= ah) or (al is not None and val <= al):
                status = "alarm"
            elif (wh is not None and val >= wh) or (wl is not None and val <= wl):
                status = "warn"
            out.append({"key": vkey, "label": label, "value": val, "unit": unit,
                        "warn_hi": wh, "warn_lo": wl, "alrm_hi": ah, "alrm_lo": al,
                        "status": status})
        return out

    def get_port_stats(self, name):
        """Trois blocs : `rate` (débit live), `stats` (compteurs paquets/octets/erreurs/charge),
        `transceiver` (SFP + DOM). Tout en NX-API (show interface [transceiver details])."""
        def i(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return 0
        rate, stats = {}, {}
        try:
            b = self._rpc([f"show interface {name}"])[0] or {}
            rows = self._rows(b.get("TABLE_interface"), "ROW_interface")
            r = rows[0] if rows else {}
            rate = {"rx_bps": i(r.get("eth_inrate1_bits")), "tx_bps": i(r.get("eth_outrate1_bits")),
                    "rx_summary": r.get("eth_inrate1_summary_bits") or "",
                    "tx_summary": r.get("eth_outrate1_summary_bits") or "",
                    "rx_pps": r.get("eth_inrate1_summary_pkts") or "",
                    "tx_pps": r.get("eth_outrate1_summary_pkts") or "",
                    "speed": r.get("eth_speed") or "", "duplex": r.get("eth_duplex") or "",
                    "state": r.get("state") or ""}
            stats = {
                "in": {"pkts": i(r.get("eth_inpkts")), "bytes": i(r.get("eth_inbytes")),
                       "ucast": i(r.get("eth_inucast")), "mcast": i(r.get("eth_inmcast")),
                       "bcast": i(r.get("eth_inbcast"))},
                "out": {"pkts": i(r.get("eth_outpkts")), "bytes": i(r.get("eth_outbytes")),
                        "ucast": i(r.get("eth_outucast")), "mcast": i(r.get("eth_outmcast")),
                        "bcast": i(r.get("eth_outbcast"))},
                "errors": {"in_err": i(r.get("eth_inerr")), "out_err": i(r.get("eth_outerr")),
                           "crc": i(r.get("eth_crc")), "giants": i(r.get("eth_giants")),
                           "runts": i(r.get("eth_runts")), "overrun": i(r.get("eth_overrun")),
                           "underrun": i(r.get("eth_underrun")),
                           "in_disc": i(r.get("eth_indiscard")), "out_disc": i(r.get("eth_outdiscard")),
                           "deferred": i(r.get("eth_deferred"))},
                "load": {"rx_pct": round(i(r.get("eth_rxload")) / 255 * 100),
                         "tx_pct": round(i(r.get("eth_txload")) / 255 * 100)},
                "reset_cntr": i(r.get("eth_reset_cntr")),
                "cleared_since": r.get("eth_clear_counters") or ""}   # "never" ou durée depuis clear
        except (DriverError, TypeError, ValueError):
            pass
        xcvr = {"present": False}
        try:
            b = self._rpc([f"show interface {name} transceiver details"])[0] or {}
            rows = self._rows(b.get("TABLE_interface"), "ROW_interface")
            row = rows[0] if rows else {}
            if (row.get("sfp") or "").lower() == "present":
                xcvr = {"present": True, "type": row.get("type") or "",
                        "vendor": row.get("name") or "", "part": row.get("partnum") or "",
                        "serial": row.get("serialnum") or "", "rev": (row.get("rev") or "").strip(),
                        "nom_bitrate_mbps": row.get("nom_bitrate")}
                # DOM optique : sous TABLE_lane/ROW_lane (1 lane = SFP, plusieurs = QSFP).
                # Les DAC/AOC/cuivre n'ont pas de TABLE_lane → pas de DOM (normal).
                lanes = self._rows(row.get("TABLE_lane"), "ROW_lane")
                dom = []
                if len(lanes) == 1:
                    dom = self._parse_dom(lanes[0])
                elif len(lanes) > 1:                       # QSFP optique : temp/tension communes + puissances par lane
                    dom = [m for m in self._parse_dom(lanes[0]) if m["key"] in ("temperature", "voltage")]
                    for idx, ln in enumerate(lanes, 1):
                        for m in self._parse_dom(ln):
                            if m["key"] in ("tx_pwr", "rx_pwr"):
                                dom.append({**m, "label": f'{m["label"]} (lane {idx})'})
                elif not lanes:                            # repli : certains modèles exposent le DOM à la racine
                    dom = self._parse_dom(row)
                if dom:
                    xcvr["dom"] = dom
            elif row.get("sfp"):
                xcvr = {"present": False, "state": row.get("sfp")}
        except DriverError:
            pass
        return {"rate": rate, "stats": stats, "transceiver": xcvr}

    def run_cli(self, lines, timeout=15):
        """Exécute des commandes brutes (cli_ascii) en une session ; renvoie la sortie texte
        annotée (`# <cmd>` puis sortie). Toute erreur NX-API remonte en DriverError."""
        if not lines:
            return ""
        results = self._send_rpc(lines, "cli_ascii", timeout=timeout)
        out = []
        for i, res in enumerate(results):
            msg = ((res.get("result") or {}).get("msg") or "").rstrip()
            out.append("# " + lines[i] + ("\n" + msg if msg else ""))
        return "\n".join(out)

    # ── Enregistrement de la configuration (running → startup) ──

    def fetch_startup_config(self):
        """La startup-config TELLE QU'ELLE EST AVANT d'écrire par-dessus.

        C'est l'exemplaire que `copy running-config startup-config` va justement détruire :
        sur NX-OS l'écriture est irréversible et ne laisse aucun exemplaire de l'ancienne
        startup. Le relire d'abord est la seule façon de pouvoir revenir en arrière.

        Un switch dont la startup n'a jamais été écrite répond une sortie vide ou un « not
        present » : ce n'est pas une erreur, il n'y a simplement rien à protéger. Une erreur
        NX-API, en revanche, remonte en DriverError — l'appelant DOIT alors renoncer à
        l'écriture plutôt que d'écraser un état qu'il n'a pas su lire."""
        return self._rpc_ascii("show startup-config")

    def save_running_config(self):
        """`copy running-config startup-config` — rend persistante la config courante.

        Les 15 s par défaut du pilote ne conviennent pas ici : sur un châssis chargé la copie
        dépasse couramment la dizaine de secondes. Or un timeout ne prouve RIEN — la copie a
        pu aboutir côté équipement pendant qu'on renonçait à l'écoute. On rendrait alors un
        échec sur une écriture réussie, et l'exploitant relancerait un geste déjà fait, ou
        croirait sa config perdue. On attend donc largement : mieux vaut une réponse lente
        qu'un verdict faux."""
        return self.run_cli(["copy running-config startup-config"], timeout=180)

    def clear_counters(self, name):
        """Remet à zéro les compteurs (paquets/octets/erreurs) de l'interface — `clear counters
        interface <name>`. N'affecte pas le trafic. Audité côté app (POST)."""
        self._rpc_ascii(f"clear counters interface {name}")
        return {"ok": True, "name": name}

    # ── PTP (feature ptp) ──
    def _ptp_supported(self):
        try:
            self._rpc(["show ptp brief"])
            return True
        except DriverError:
            return False

    _PTP_TYPE = {"bc": "Boundary clock", "gm": "Grandmaster", "oc": "Ordinary clock",
                 "tc": "Transparent clock", "e2etc": "E2E transparent", "p2ptc": "P2P transparent"}

    def _ptp_port_cfg(self):
        """Config PTP par interface, parsée depuis `show running-config ptp` (un seul appel) :
        {if: {enabled, profile, sync, announce, delayreq}}. Le profil (ex. smpte-2059-2) est le
        mot juste avant la valeur dans `ptp <type> interval [profil] <val>`."""
        try:
            txt = self._rpc_ascii("show running-config ptp")
        except DriverError:
            return {}
        out, cur = {}, None
        for line in txt.splitlines():
            m = re.match(r"^interface (\S+)", line)
            if m:
                cur = _norm_if(m.group(1))
                out[cur] = {"enabled": False, "profile": "", "sync": None,
                            "announce": None, "delayreq": None}
                continue
            if cur is None:
                continue
            s = line.strip()
            toks = s.split()
            if s == "ptp":
                out[cur]["enabled"] = True
            elif s.startswith("ptp sync interval") and len(toks) >= 4:
                out[cur]["sync"] = toks[-1]
                if toks[-2] != "interval":
                    out[cur]["profile"] = toks[-2]
            elif s.startswith("ptp announce interval") and len(toks) >= 4:
                out[cur]["announce"] = toks[-1]
                if toks[-2] != "interval":
                    out[cur]["profile"] = toks[-2]
            elif s.startswith("ptp delay-request minimum interval") and len(toks) >= 5:
                out[cur]["delayreq"] = toks[-1]
                if toks[-2] != "interval":
                    out[cur]["profile"] = toks[-2]
        return out

    def get_ptp(self):
        try:
            clock = self._rpc(["show ptp clock"])[0] or {}
            brief = self._rpc(["show ptp brief"])[0] or {}
        except DriverError as e:
            return {"supported": False, "error": str(e), "clock": {}, "ports": []}
        try:
            par = self._rpc(["show ptp parent"])[0] or {}
        except DriverError:
            par = {}
        cfg = self._ptp_port_cfg()
        ports = []
        for r in self._rows(brief.get("TABLE_ptp"), "ROW_ptp"):
            name = _norm_if(r.get("ptp-ifindex") or r.get("ptp-interface") or r.get("interface"))
            role = (r.get("state") or "").strip()
            pc = cfg.get(name, {})
            ports.append({"name": name, "role": role.capitalize() or "—",
                          "enabled": role.lower() not in ("disabled", "down", ""),
                          "profile": pc.get("profile") or "", "sync": pc.get("sync"),
                          "announce": pc.get("announce"), "delayreq": pc.get("delayreq")})
        return {"supported": True,
                "clock": {"state": clock.get("clock-state") or "—",
                          "type": self._PTP_TYPE.get((clock.get("device-type") or "").lower(),
                                                     clock.get("device-type") or "—"),
                          "domain": clock.get("domain-id"),
                          "priority1": clock.get("priority1"), "priority2": clock.get("priority2"),
                          "offset_ns": clock.get("offset-from-master"),
                          "mpd_ns": clock.get("mean-path-delay-to-master"),
                          "steps_removed": clock.get("steps-removed"),
                          "encap": clock.get("encap"), "slave_only": clock.get("slave-only"),
                          "src_ip": clock.get("src-ip"), "num_ports": clock.get("num-ports"),
                          "local_time": clock.get("local-clock-time")},
                "grandmaster": {"gm_id": par.get("gm-id"), "parent_ip": par.get("parent-ip"),
                                "gm_class": par.get("gm-class"), "gm_accuracy": par.get("gm-accuracy"),
                                "gm_priority1": par.get("gm-priority1"),
                                "gm_priority2": par.get("gm-priority2")},
                "profiles": ["smpte-2059-2", "default", "aes67", "8275-1"],
                "ports": ports}

    def set_port_ptp(self, name, enabled):
        cmd = "ptp" if enabled else "no ptp"
        self._rpc(["configure terminal", f"interface {name}", cmd])
        return {"name": name, "enabled": bool(enabled)}

    def set_port_ptp_cfg(self, name, cfg):
        """Applique les réglages PTP d'un port (activation + profil + intervalles). Le profil
        (ex. smpte-2059-2) doit accompagner chaque intervalle pour rester conforme au profil
        média 2110 — `ptp sync interval smpte-2059-2 -3`."""
        def iv(key):
            v = cfg.get(key)
            if v in (None, ""):
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                raise DriverError(f"Intervalle PTP « {key} » invalide : « {v} » (un entier est attendu).")
        cmds = ["configure terminal", f"interface {name}"]
        if cfg.get("enabled") is False:
            cmds.append("no ptp")
        else:
            if cfg.get("enabled") is True:
                cmds.append("ptp")
            prof = (cfg.get("profile") or "").strip()
            pfx = (prof + " ") if prof and prof.lower() != "default" else ""
            if iv("sync") is not None:
                cmds.append(f"ptp sync interval {pfx}{iv('sync')}")
            if iv("announce") is not None:
                cmds.append(f"ptp announce interval {pfx}{iv('announce')}")
            if iv("delayreq") is not None:
                cmds.append(f"ptp delay-request minimum interval {pfx}{iv('delayreq')}")
        self._rpc(cmds)
        return {"name": name, "ok": True}

    # ── Horloge système (clock manuel / NTP) ──
    def get_clock(self):
        """État de l'horloge : heure courante, fuseau, config + statut NTP. Best-effort — si
        la fonction NTP n'est pas activée, les blocs restent vides (pas d'erreur)."""
        out = {"supported": True, "time": "", "timezone": "", "ntp_servers": [],
               "ntp_source": "", "peers": [], "ptp_supported": False}
        try:
            out["time"] = self._rpc_ascii("show clock").strip()
        except DriverError:
            pass
        # Serveurs NTP + source-interface + fuseau, lus depuis le running-config.
        try:
            for ln in self._rpc_ascii("show running-config").splitlines():
                s = ln.strip()
                if s.startswith("ntp server "):
                    out["ntp_servers"].append(s[len("ntp server "):].strip())
                elif s.startswith("ntp source-interface "):
                    out["ntp_source"] = s[len("ntp source-interface "):].strip()
                elif s.startswith("clock timezone "):
                    out["timezone"] = s[len("clock timezone "):].strip()
        except DriverError:
            pass
        # Statut de synchro : `show ntp peer-status` — '*' devant le pair = sélectionné/synchro.
        try:
            body = self._rpc(["show ntp peer-status"])[0] or {}
            for r in self._rows(body.get("TABLE_peersstatus"), "ROW_peersstatus"):
                sync = (str(r.get("syncmode") or r.get("serv_state") or "")).strip()
                out["peers"].append({
                    "remote": (str(r.get("remote") or "")).strip(),
                    "local": (str(r.get("local") or "")).strip(),
                    "stratum": r.get("st"), "poll": r.get("poll"), "reach": r.get("reach"),
                    "delay": r.get("delay"), "vrf": (str(r.get("vrf") or "")).strip(),
                    "synced": sync in ("*", "sync")})
        except DriverError:
            pass
        out["ptp_supported"] = self._ptp_supported()
        return out

    def preview_clock(self, mode, params):
        """Aperçu SEC : renvoie les commandes qui seraient poussées, sans rien exécuter."""
        return {"commands": build_clock_commands(mode, params)}

    def set_clock(self, mode, params):
        """Pousse la séquence d'horloge et renvoie la sortie annotée (`# <cmd>` + réponse),
        via run_cli — exactement le canal de l'onglet CLI (config + EXEC dans une session)."""
        cmds = build_clock_commands(mode, params)
        if not cmds:
            return {"ok": True, "commands": [], "output": ""}
        return {"ok": True, "commands": cmds, "output": self.run_cli(cmds)}

    # ── PoE (généralement absent sur Nexus → conditionnel) ──
    def _poe_supported(self):
        try:
            self._rpc(["show inline power"])
            return True
        except DriverError:
            return False

    def get_poe(self):
        if not self._poe_supported():
            return {"supported": False, "ports": []}
        body = self._rpc(["show inline power"])[0] or {}
        rows = self._rows(body.get("TABLE_intf"), "ROW_intf")
        ports = [{"name": r.get("interface"), "state": r.get("oper_state"),
                  "watts": r.get("watts")} for r in rows]
        return {"supported": True, "ports": ports}

    def apply_template(self, tpl, include_l3):
        site = _site_of(self.sw)
        vlans = _resolve_vlans(tpl, site)
        cmds = ["configure terminal"]
        if include_l3 and vlans:
            cmds.append("feature interface-vlan")
        for v in vlans:
            cmds += [f"vlan {v['id']}", f"name {v['name']}"]
        if include_l3:
            for v in vlans:
                cmds += [f"interface Vlan{v['id']}", f"ip address {v['cidr']}", "no shutdown"]
        raw = (tpl.get("raw_cli") or {}).get("cisco_nxos") or ""
        if raw.strip():
            cmds += _subst(raw, site).splitlines()
        self._rpc(cmds)
        return {"ok": True, "applied": len(vlans)}

    def discover_neighbors(self):
        # LLDP d'abord (si `feature lldp` activé) ; sinon CDP, souvent actif par défaut.
        out = self._lldp_neighbors()
        return out if out else self._cdp_neighbors()

    def _lldp_neighbors(self):
        try:
            body = self._rpc(["show lldp neighbors detail"])[0] or {}
        except DriverError:
            return []
        rows = self._rows(body.get("TABLE_nbor_detail"), "ROW_nbor_detail")
        return [{"local_port": r.get("l_port_id") or r.get("local_port_id") or "",
                 "name": r.get("sys_name") or "",
                 "ip": r.get("mgmt_addr") or "",
                 "mac": r.get("chassis_id") or "",
                 "remote_port": r.get("port_id") or r.get("port_desc") or ""} for r in rows]

    def _cdp_neighbors(self):
        try:
            body = self._rpc(["show cdp neighbors detail"])[0] or {}
        except DriverError:
            return []
        rows = self._rows(body.get("TABLE_cdp_neighbor_detail_info"), "ROW_cdp_neighbor_detail_info")
        out = []
        for r in rows:
            dev = re.sub(r"\(.*\)$", "", r.get("device_id") or "").strip()   # « Nom(SERIAL) » → « Nom »
            out.append({"local_port": r.get("intf_id") or "", "name": dev,
                        "ip": r.get("v4mgmtaddr") or r.get("v4addr") or "",
                        "mac": "", "remote_port": r.get("port_id") or ""})
        return out

    def mac_table(self):
        """Table d'@MAC apprises (FDB) → [{mac, port, vlan, dynamic}] (show mac address-table)."""
        try:
            body = self._rpc(["show mac address-table"])[0] or {}
        except DriverError:
            return []
        out = []
        for r in self._rows(body.get("TABLE_mac_address"), "ROW_mac_address"):
            mac = self._mac_colon(r.get("disp_mac_addr") or "")
            if not mac:
                continue
            port = (r.get("disp_port") or "").strip()
            if port.startswith("Eth") and not port.startswith("Ethernet"):
                port = "Ethernet" + port[3:]          # « Eth1/48 » (FDB) → « Ethernet1/48 » (ports/LLDP)
            out.append({"mac": mac, "port": port, "vlan": r.get("disp_vlan"), "dynamic": True})
        return out

    @staticmethod
    def _mac_colon(s):
        h = "".join(ch for ch in (s or "") if ch in "0123456789abcdefABCDEF").lower()
        return ":".join(h[i:i + 2] for i in range(0, 12, 2)) if len(h) == 12 else (s or "").lower()

    def port_rates(self, names):
        if not names:
            return {}
        try:
            body = self._rpc(["show interface"])[0] or {}
        except DriverError:
            return {}
        rows = self._rows(body.get("TABLE_interface"), "ROW_interface")
        want, out = set(names), {}
        for r in rows:
            n = r.get("interface")
            if n in want:
                try:
                    out[n] = {"rx_bps": int(r.get("eth_inrate1_bits") or 0),
                              "tx_bps": int(r.get("eth_outrate1_bits") or 0)}
                except (TypeError, ValueError):
                    out[n] = {"rx_bps": 0, "tx_bps": 0}
        return out


