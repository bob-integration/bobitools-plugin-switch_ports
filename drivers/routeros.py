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
changer le VLAN d'accès, PTP (horloge + par port), PoE (conditionnel — absent sur Nexus).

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

class RouterosDriver:
    """MikroTik RouterOS v7 via l'API REST (https://<host>/rest). Auth Basic. Le service web
    (www / www-ssl) doit être activé sur le routeur. Mappe le modèle MikroTik (interfaces +
    bridge VLAN) vers la forme de ports commune. PTP non géré (capacité absente)."""

    VENDOR = "mikrotik_ros"
    CAPS = ["ports", "admin", "vlan", "trunk", "desc", "poe", "lldp", "fdb", "counters",
            "transceiver", "config_backup", "snapshot", "l2_apply", "provision", "port_vlans",
            "speed"]

    @staticmethod
    def _speeds_from_advertise(advertise):
        """Modes forçables d'un port, lus tels quels dans son `advertise`.

        La propriété `speed` attend le MÊME vocabulaire que `advertise` — « 1G-baseT-full »,
        et non « 1Gbps ». C'est ce que montre la fiche du port dans WinBox : décocher
        l'auto-négociation y remplace la liste « Advertise » par un unique choix « Speed »
        peuplé des mêmes libellés. On ne traduit donc rien : proposer un vocabulaire inventé
        exposerait à un refus de l'équipement, ou pire à un réglage accepté de travers.

        L'ordre de l'équipement est conservé : il va du plus lent au plus rapide et distingue
        les médias (baseT cuivre, baseX / baseSR-LR / baseCR optique), ce qu'aucun tri sur le
        seul débit ne saurait restituer.

        Chaque entrée porte sa VALEUR (ce qu'on renvoie à l'équipement) et son LIBELLÉ (ce
        qu'on montre) : les deux diffèrent d'un constructeur à l'autre, et c'est au pilote de
        le savoir, pas à l'interface."""
        return [{"value": m.strip(), "label": m.strip().replace("-", " ")}
                for m in str(advertise or "").split(",") if m.strip()]

    def capabilities(self):
        return list(self.CAPS)

    def __init__(self, sw):
        if requests is None:
            raise DriverError("module 'requests' absent dans l'image")
        self.sw = sw
        scheme = sw.get("scheme") or "https"
        host = sw["host"]
        port = sw.get("port") or (443 if scheme == "https" else 80)
        self.base = f"{scheme}://{host}:{port}/rest"
        self.auth = HTTPBasicAuth(sw.get("username", ""), sw.get("password", ""))
        self.verify = bool(sw.get("verify_tls", False))

    def _req(self, method, path, **kw):
        url = self.base + path
        try:
            r = requests.request(method, url, auth=self.auth, verify=self.verify, timeout=15, **kw)
        except requests.RequestException as e:
            raise DriverError(f"RouterOS REST injoignable : {e}. Active l'API REST "
                              "(/ip service → www ou www-ssl) et vérifie l'hôte/identifiants.")
        if r.status_code == 401:
            raise DriverError("Authentification refusée — vérifiez l'identifiant / le mot de passe.")
        if r.status_code == 404:
            raise DriverError("Endpoint REST absent — RouterOS v7 requis (l'API REST n'existe pas en v6).")
        if r.status_code >= 400:
            raise DriverError(f"RouterOS REST a répondu HTTP {r.status_code}.")
        try:
            return r.json() if r.content else {}
        except ValueError:
            return {}

    def _get(self, path):
        return self._req("GET", path)

    # ── Modèle / identité ──
    def _resource(self):
        try:
            return self._get("/system/resource") or {}
        except DriverError:
            return {}

    def test(self):
        # La lecture du modèle est faite ICI, sans filet : « ok » doit vouloir dire « l'API a
        # répondu ». En passant par _resource() (tolérant), une API injoignable retombait sur
        # le libellé « RouterOS » et le bouton Tester annonçait un succès — indiscernable d'une
        # vraie réponse, et le diagnostic partait sur une fausse piste. L'identité, elle, reste
        # optionnelle : c'est un agrément d'affichage, pas une preuve de liaison.
        res = self._get("/system/resource") or {}
        ident = ""
        try:
            ident = (self._get("/system/identity") or {}).get("name", "")
        except DriverError:
            pass
        info = (res.get("board-name") or "RouterOS")
        if res.get("version"):
            info += " · RouterOS " + res["version"]
        if ident:
            info += " (" + ident + ")"
        return {"ok": True, "info": info}

    def set_mgmt_address(self, address, prefix, gateway=None):
        """Change l'adresse d'administration, et la passerelle par défaut avec elle.

        ORDRE : la ROUTE d'abord, l'ADRESSE ensuite. La session meurt à l'instant où l'adresse
        change ; si la passerelle n'était pas déjà posée, l'équipement ressortirait joignable
        depuis son seul sous-réseau, et il faudrait la console pour le rattraper.

        On REFUSE de deviner l'interface : on ne touche qu'à l'entrée qui porte l'adresse
        actuelle. Se tromper d'entrée, c'est déplacer l'administration sur un port qui n'est
        peut-être pas câblé."""
        courante = (self.sw.get("host") or "").strip()
        entrees = self._get("/ip/address") or []
        cible = next((e for e in entrees
                      if str(e.get("address") or "").split("/")[0] == courante), None)
        if not cible:
            raise DriverError("aucune entrée /ip/address ne porte %s — refus de choisir "
                              "une autre interface à sa place." % courante)
        if gateway:
            routes = [e for e in (self._get("/ip/route") or [])
                      if e.get("dst-address") == "0.0.0.0/0" and str(e.get("dynamic")) != "true"]
            if routes:
                self._req("PATCH", "/ip/route/%s" % routes[0][".id"], json={"gateway": gateway})
            else:
                self._req("PUT", "/ip/route",
                          json={"dst-address": "0.0.0.0/0", "gateway": gateway})
        try:
            self._req("PATCH", "/ip/address/%s" % cible[".id"],
                      json={"address": "%s/%d" % (address, int(prefix))})
        except DriverError:
            # ATTENDU : la réponse ne peut pas revenir, la session tombe avec l'adresse. Le
            # verdict se rend à la NOUVELLE adresse, pas ici — c'est l'appelant qui vérifie.
            pass
        return {"address": address, "prefix": int(prefix), "gateway": gateway,
                "interface": cible.get("interface")}

    def _vlan_map(self):
        """{interface: (pvid, trunk?)} depuis les bridge ports.

        Un port est TRUNK s'il refuse l'untagged (`admit-only-vlan-tagged`) ou s'il est membre
        tagué d'au moins un VLAN : les deux formes existent en production, la seconde dès qu'un
        VLAN natif oblige à accepter aussi des trames nues."""
        out = {}
        try:
            tagged = set()
            for e in self._get("/interface/bridge/vlan") or []:
                for x in str(e.get("tagged") or "").split(","):
                    if x:
                        tagged.add(x)
            for bp in self._get("/interface/bridge/port") or []:
                ifn = bp.get("interface")
                if not ifn:
                    continue
                try:
                    pvid = int(bp.get("pvid") or 1)
                except (TypeError, ValueError):
                    pvid = 1
                is_trunk = (bp.get("frame-types") == "admit-only-vlan-tagged") or (ifn in tagged)
                out[ifn] = (pvid, is_trunk)
        except DriverError:
            pass
        return out

    def list_vlans(self):
        """Base VLAN réelle : interfaces VLAN + table VLAN du bridge → [{vid, name}]."""
        out = {}                              # vid -> name
        for v in self._get("/interface/vlan") or []:
            try:
                vid = int(v.get("vlan-id"))
            except (TypeError, ValueError):
                continue
            out[vid] = v.get("name") or f"vlan{vid}"
        try:                                   # VLAN déclarés dans le bridge (vlan-ids, plages possibles)
            for bv in self._get("/interface/bridge/vlan") or []:
                # Le nom d'un VLAN de bridge vit dans son commentaire (RouterOS n'a pas de
                # champ nom) — c'est là que `vlan_upsert` l'écrit.
                label = (bv.get("comment") or "").strip()
                for vid in self._parse_vids(bv.get("vlan-ids")):
                    out.setdefault(vid, label or f"vlan{vid}")
                    if label:
                        out[vid] = label
        except DriverError:
            pass
        return [{"vid": k, "name": out[k]} for k in sorted(out)]

    def list_ports(self, fresh=False):
        res = self._resource()
        model = res.get("board-name") or "MikroTik"
        os_ver = ("RouterOS " + res["version"]) if res.get("version") else ""
        _ensure_model(model, self.VENDOR)      # auto-catalogue (idempotent) → mappable
        entry = _match_model(model)
        low, high = _group_labels(entry)
        pvid = self._vlan_map()
        eths = self._get("/interface/ethernet") or []
        ports = []
        for e in eths:
            name = e.get("name") or e.get("default-name") or ""
            if not name:
                continue
            disabled = str(e.get("disabled", "false")).lower() == "true"
            running = str(e.get("running", "false")).lower() == "true"
            vinfo = pvid.get(name)
            ports.append({
                "name": name,
                # Le nom d'USINE, pas le nom courant : un script rejoué après réinitialisation
                # s'exécute sur un équipement où les interfaces ont repris leur nom d'origine.
                # Viser le nom courant, c'est écrire un `[find]` qui ne trouvera rien.
                "default_name": e.get("default-name") or name,
                "enabled": not disabled,
                "link": "up" if running else "down",
                "vlan": vinfo[0] if vinfo else None,
                "trunk": bool(vinfo[1]) if vinfo else False,
                "desc": e.get("comment") or "",
                "speed": e.get("speed") or "",
                # Réglage du débit : l'état de l'auto-négociation et les débits que CE port
                # sait forcer. Portés avec la liste des ports pour que la fiche s'affiche
                # sans second aller-retour — la valeur vient de la même lecture.
                "auto_neg": str(e.get("auto-negotiation", "true")).lower() != "false",
                "speed_options": self._speeds_from_advertise(e.get("advertise")),
                "uplink": False,
                "kind": _iface_kind(name),
            })
        return {"ports": ports, "model": model, "os_version": os_ver,
                "vendor": self.VENDOR, "capabilities": self.capabilities(),
                "model_key": (entry or {}).get("key"),
                "has_image": bool((entry or {}).get("image")),
                "low_label": low, "high_label": high,
                "port_blocks": (entry or {}).get("port_blocks") or [],
                "port_types": (entry or {}).get("port_types") or [],
                "poe_supported": self._poe_supported(),
                "vlan_filtering": self._vlan_filtering(),
                "ptp_supported": False}

    def _find_eth_id(self, name):
        for e in self._get("/interface/ethernet") or []:
            if (e.get("name") or e.get("default-name")) == name:
                return e.get(".id")
        raise DriverError(f"port inconnu : {name}")

    def set_admin(self, name, enabled):
        eid = self._find_eth_id(name)
        self._req("PATCH", f"/interface/ethernet/{eid}", json={"disabled": "no" if enabled else "yes"})
        return {"name": name, "enabled": bool(enabled)}

    def set_speed(self, name, auto=True, speed=None):
        """Force le débit d'un port, ou lui rend l'auto-négociation.

        Revenir en auto ne demande qu'un champ : `advertise` n'est jamais touché, donc la
        liste des modes du port reste intacte et le retour est complet. Restreindre
        `advertise` aurait détruit cette liste, et « auto » n'aurait plus rien su rétablir."""
        eid = self._find_eth_id(name)
        if auto:
            self._req("PATCH", f"/interface/ethernet/{eid}", json={"auto-negotiation": "yes"})
            return {"name": name, "auto_neg": True, "speed": None}
        # On valide contre ce que CE port annonce, pas contre une liste maison : un mode
        # absent de son `advertise` serait refusé par l'équipement, ou accepté sans effet.
        eth = next((e for e in (self._get("/interface/ethernet") or [])
                    if (e.get("name") or e.get("default-name")) == name), {})
        valides = [o["value"] for o in self._speeds_from_advertise(eth.get("advertise"))]
        if speed not in valides:
            raise DriverError(f"débit non annoncé par {name} : {speed}")
        # L'ordre compte : poser le débit AVANT de couper l'auto-négociation éviterait une
        # fenêtre où le port est forcé à sa valeur précédente. RouterOS applique le PATCH
        # d'un seul tenant, les deux champs partent donc ensemble.
        self._req("PATCH", f"/interface/ethernet/{eid}",
                  json={"auto-negotiation": "no", "speed": speed})
        return {"name": name, "auto_neg": False, "speed": speed}

    def set_desc(self, name, desc):
        eid = self._find_eth_id(name)
        self._req("PATCH", f"/interface/ethernet/{eid}", json={"comment": (desc or "").strip()})
        return {"name": name, "desc": (desc or "").strip()}

    # ── Bridge VLAN filtering : le modèle VLAN de RouterOS ────────────────────────
    #
    # SwOS présente un TABLEAU (une ligne par VLAN, une colonne par port) ; RouterOS présente
    # un bridge dont chaque VLAN est une entrée portant deux listes d'interfaces, `tagged` et
    # `untagged`, doublées d'un `pvid` posé sur le port. Les deux disent la même chose, mais
    # RouterOS demande d'écrire aux DEUX endroits pour un seul geste métier :
    #
    #     port d'accès VLAN 100 │ pvid=100 + frame-types=admit-only-untagged … + membre `untagged`
    #     port trunk 100,200    │ frame-types=admit-only-vlan-tagged + membre `tagged` des deux
    #
    # Écrire le `pvid` seul (ce que faisait la version précédente) ne fait RIEN passer : sans
    # appartenance dans la table, le bridge filtrant jette la trame. D'où ces helpers.

    def _bridge_name(self):
        """Le bridge à piloter : celui qui filtre les VLAN, sinon le premier déclaré."""
        brs = self._get("/interface/bridge") or []
        if not brs:
            raise DriverError("aucun bridge sur ce RouterOS : le VLAN de bridge ne s'applique "
                              "qu'à des ports membres d'un bridge (/interface/bridge).")
        for b in brs:
            if str(b.get("vlan-filtering", "false")).lower() == "true":
                return b.get("name")
        return brs[0].get("name")

    def _vlan_filtering(self):
        """`vlan-filtering` actif ? Sinon toute la config VLAN est écrite mais INERTE."""
        for b in self._get("/interface/bridge") or []:
            if str(b.get("vlan-filtering", "false")).lower() == "true":
                return True
        return False

    def set_vlan_filtering(self, actif=True):
        """Arme (ou désarme) le filtrage VLAN du bridge.

        C'est la DERNIÈRE ligne du script de remplissage, et pour la même raison ici : tant que
        `vlan-filtering=no`, la configuration VLAN est écrite mais inerte, donc rien ne peut se
        couper. On arme une fois que tout est déclaré.

        ⚠ Le danger n'est pas l'activation en soi, c'est de l'activer sur un bridge dont les
        ports ne SONT PAS déclarés : ceux-là voient alors leurs trames jetées. L'appelant doit
        donc s'assurer que le plan est posé d'abord — cf. `_plan_apply`."""
        touches = []
        for b in self._get("/interface/bridge") or []:
            bid = b.get(".id")
            if not bid:
                continue
            self._req("PATCH", "/interface/bridge/%s" % bid,
                      json={"vlan-filtering": "yes" if actif else "no"})
            touches.append(b.get("name") or bid)
        if not touches:
            raise DriverError("aucun bridge sur cet équipement : rien à armer.")
        return {"ok": True, "bridges": touches, "vlan_filtering": bool(actif)}

    def _mgmt_ifaces(self):
        """Interfaces portant une @IP : les basculer en VLAN couperait l'accès au routeur.

        C'est l'anti-lockout de ce pilote. Il ne peut pas être celui de SwOS (« le 3ᵉ octet de
        l'IP est le VLAN de management ») : sur un routeur, le chemin d'administration est une
        INTERFACE, pas un numéro de VLAN déduit d'un plan d'adressage."""
        out = set()
        for a in self._get("/ip/address") or []:
            if a.get("interface"):
                out.add(a["interface"])
        return out

    @staticmethod
    def _parse_vids(spec):
        """« 100,200-202 » → {100, 200, 201, 202}."""
        out = set()
        for part in str(spec or "").split(","):
            part = part.strip()
            if "-" in part:
                a, _, b = part.partition("-")
                try:
                    a, b = int(a), int(b)
                except ValueError:
                    continue
                if a <= b and b - a < 4096:
                    out.update(range(a, b + 1))
            elif part.isdigit():
                out.add(int(part))
        return out

    @staticmethod
    def _fmt_vids(vids):
        """{100, 200, 201, 202} → « 100,200-202 » (forme compacte attendue par RouterOS)."""
        vids = sorted(vids)
        parts, i = [], 0
        while i < len(vids):
            j = i
            while j + 1 < len(vids) and vids[j + 1] == vids[j] + 1:
                j += 1
            parts.append(str(vids[i]) if i == j else f"{vids[i]}-{vids[j]}")
            i = j + 1
        return ",".join(parts)

    def mgmt_vlan(self):
        """Le VLAN par lequel NOUS parlons à cet équipement, ou None si l'accès est non étiqueté."""
        iface = (self.mgmt_context() or {}).get("interface")
        if not iface:
            return None
        for v in self._get("/interface/vlan") or []:
            if v.get("name") == iface:
                try:
                    return int(v.get("vlan-id"))
                except (TypeError, ValueError):
                    return None
        return None

    def _vlan_entry(self, vid, create=True):
        """L'entrée de bridge VLAN DÉDIÉE à `vid`, quitte à éclater une entrée multi-VLAN.

        Une entrée « 100-200 » couvre 101 VLAN : y ajouter un port pour le seul VLAN 150
        l'ajouterait aux 101. On scinde donc l'entrée (100-149 / 150 / 151-200) en recopiant
        ses listes et son commentaire — même sémantique, forme différente."""
        br = self._bridge_name()
        for e in self._get("/interface/bridge/vlan") or []:
            if str(e.get("dynamic", "false")).lower() == "true":
                continue
            vids = self._parse_vids(e.get("vlan-ids"))
            if vid not in vids:
                continue
            if vids == {vid}:
                return e
            # SCISSION — et c'est ici qu'on peut se couper le fil. Isoler un VLAN d'une plage
            # exige de RÉTRÉCIR l'entrée existante AVANT d'en créer une pour lui : RouterOS
            # interdit que deux entrées se chevauchent, donc il n'y a pas d'ordre inverse
            # possible. Entre les deux écritures, le VLAN n'appartient à personne.
            #
            # Si c'est le VLAN par lequel on parle, cet instant est fatal : la session meurt sur
            # la première écriture, la seconde ne part jamais, et l'équipement reste injoignable
            # par le réseau. Mesuré à mes dépens sur un pélicase — récupéré à la console.
            if vid == self.mgmt_vlan():
                raise DriverError(
                    f"refus : le VLAN {vid} est celui par lequel l'outil joint cet équipement, et "
                    "l'isoler d'une plage impose de retirer la plage avant de créer son entrée. "
                    "Entre les deux, le VLAN n'existe plus et la session meurt — l'équipement "
                    "devient injoignable par le réseau. Ce geste se fait à l'approvisionnement, "
                    "où la table est posée d'un coup avant que le filtrage soit armé, jamais à "
                    "chaud (anti-lockout).")
            rest = vids - {vid}
            self._req("PATCH", f"/interface/bridge/vlan/{e['.id']}",
                      json={"vlan-ids": self._fmt_vids(rest)})
            return self._req("PUT", "/interface/bridge/vlan", json={
                "bridge": e.get("bridge") or br, "vlan-ids": str(vid),
                "tagged": e.get("tagged") or "", "untagged": e.get("untagged") or "",
                "comment": e.get("comment") or ""})
        if not create:
            return None
        return self._req("PUT", "/interface/bridge/vlan",
                         json={"bridge": br, "vlan-ids": str(vid)})

    def _set_member(self, vid, iface, role):
        """Place `iface` en `tagged` / `untagged` / hors du VLAN `vid` (role=None)."""
        e = self._vlan_entry(vid)
        lists = {}
        for key in ("tagged", "untagged"):
            members = [x for x in str(e.get(key) or "").split(",") if x and x != iface]
            if role == key:
                members.append(iface)
            lists[key] = ",".join(sorted(set(members)))
        self._req("PATCH", f"/interface/bridge/vlan/{e['.id']}", json=lists)

    def _purge_member(self, iface, keep):
        """Retire `iface` de tous les VLAN hors `keep` — sans quoi un port changé de VLAN
        resterait membre de l'ancien et continuerait d'y recevoir le trafic."""
        keep = set(keep)
        for e in self._get("/interface/bridge/vlan") or []:
            if str(e.get("dynamic", "false")).lower() == "true":
                continue
            members = {x for k in ("tagged", "untagged")
                       for x in str(e.get(k) or "").split(",") if x}
            if iface not in members:
                continue
            vids = self._parse_vids(e.get("vlan-ids"))
            if vids <= keep:
                continue
            if not (vids & keep):
                # Aucun VLAN de l'entrée n'est à garder : on retire le port de l'entrée telle
                # quelle. Passer par _set_member éclaterait une plage en autant d'entrées que
                # de VLAN — 11 entrées pour un « 500-510 » — sans rien changer au résultat.
                self._req("PATCH", f"/interface/bridge/vlan/{e['.id']}", json={
                    k: ",".join(sorted({x for x in str(e.get(k) or "").split(",")
                                        if x and x != iface}))
                    for k in ("tagged", "untagged")})
                continue
            for vid in vids - keep:                  # entrée à cheval : isolation VLAN par VLAN
                self._set_member(vid, iface, None)

    def _bridge_port(self, name):
        for bp in self._get("/interface/bridge/port") or []:
            if bp.get("interface") == name:
                return bp
        raise DriverError(f"{name} n'est pas membre d'un bridge : ajoutez-le à "
                          "/interface/bridge/port avant de lui affecter un VLAN.")

    def _guard_mgmt(self, name, vid=None):
        """Refuse d'écrire sur un port qui est notre fil. Deux fils, et le second a été appris.

        Le premier est l'interface qui PORTE l'adresse. Évidente — et parfois trompeuse : sur un
        pélicase, l'adresse était déclarée sur un `ether2` dont le lien était mort, et l'accès
        passait en réalité par l'uplink. Ce garde-fou protégeait donc un port inutile pendant que
        le vrai chemin restait exposé.

        Le second est le port d'administration DÉCLARÉ dans le plan de la famille : une position
        qu'un humain a désignée comme voie d'entrée hors trunk. On ne le déduit plus, on le lit.
        Et on autorise seulement de l'y REMETTRE — un plan doit pouvoir réparer une dérive — jamais
        de l'emmener ailleurs."""
        if name in self._mgmt_ifaces():
            raise DriverError(f"refus : {name} porte une adresse IP du routeur — la basculer "
                              "en VLAN couperait l'accès (anti-lockout).")
        admins = self.sw.get("_admin_ports") or {}
        if name in admins:
            try:
                remise = vid is not None and int(vid) == int(admins[name])
            except (TypeError, ValueError):
                remise = False
            if not remise:
                raise DriverError(f"refus : {name} est le port d'administration déclaré (VLAN "
                                  f"{admins[name]}) — l'en sortir couperait la voie d'accès hors "
                                  "trunk (anti-lockout).")

    def set_vlan(self, name, vlan):
        """VLAN d'accès : pvid + appartenance `untagged` + n'accepter que de l'untagged."""
        self._guard_mgmt(name, vlan)
        vid = int(vlan)
        if not (1 <= vid <= 4094):
            raise DriverError("VLAN hors plage (1-4094)")
        bp = self._bridge_port(name)
        self._req("PATCH", f"/interface/bridge/port/{bp['.id']}",
                  json={"pvid": str(vid), "frame-types": "admit-only-untagged-and-priority-tagged"})
        self._set_member(vid, name, "untagged")
        self._purge_member(name, {vid})
        res = {"name": name, "vlan": vid}
        if not self._vlan_filtering():
            res["warning"] = ("vlan-filtering est désactivé sur le bridge : la configuration "
                              "est enregistrée mais reste sans effet tant qu'il n'est pas activé.")
        return res

    def set_trunk(self, name, vlan_ids, mode="strict", native=None):
        """Port trunk : membre `tagged` des VLAN choisis, `pvid`/untagged pour le natif.

        `mode` suit la convention SwOS : strict = n'accepter QUE du tagué ; enabled/optional
        laissent aussi passer l'untagged (nécessaire dès qu'un VLAN natif est demandé)."""
        self._guard_mgmt(name)
        allowed = sorted({int(v) for v in (vlan_ids or []) if str(v).strip() != ""})
        for v in allowed:
            if not (1 <= v <= 4094):
                raise DriverError(f"VLAN hors plage : {v}")
        if not allowed:
            raise DriverError("aucun VLAN : un trunk sans VLAN autorisé isolerait le port.")
        bp = self._bridge_port(name)
        nat = int(native) if native else None
        if nat and nat not in allowed:
            allowed.append(nat)
            allowed.sort()
        for vid in allowed:
            self._set_member(vid, name, "untagged" if vid == nat else "tagged")
        self._purge_member(name, set(allowed))
        # Un VLAN natif implique d'accepter des trames sans étiquette : « strict » l'interdirait.
        ft = "admit-all" if (nat or mode in ("optional", "enabled")) else "admit-only-vlan-tagged"
        patch = {"frame-types": ft}
        if nat:
            patch["pvid"] = str(nat)
        self._req("PATCH", f"/interface/bridge/port/{bp['.id']}", json=patch)
        res = {"name": name, "trunk": allowed, "mode": mode}
        if nat:
            res["native"] = nat
        if not self._vlan_filtering():
            res["warning"] = ("vlan-filtering est désactivé sur le bridge : la configuration "
                              "est enregistrée mais reste sans effet tant qu'il n'est pas activé.")
        return res

    def set_trunk_all(self, name, exclude=None, mode=None):
        """Trunk « tout ouvert » : le port est tagué sur TOUS les VLAN, moins les exclus.

        Première version fausse, et l'erreur est instructive : elle posait UNE entrée couvrant
        `1-4094` moins les exclusions. RouterOS l'a refusée — « failure: vlan already added » —
        parce que les ports d'accès avaient déjà leurs entrées (VLAN 11, VLAN 666) et qu'il
        INTERDIT le chevauchement de deux entrées sur un même bridge.

        La leçon : « une seule entrée » n'est possible que si aucun port n'est membre untagged de
        quoi que ce soit — c'est-à-dire exactement la configuration cassée qu'on cherche à
        réparer. On procède donc par complément : on ajoute le port aux entrées qui existent
        déjà, et on n'en crée qu'UNE pour les VLAN que personne ne couvre encore. Sur un
        pélicase, ça fait trois entrées, pas soixante-dix."""
        self._guard_mgmt(name)
        br = self._bridge_name()
        exclus = {int(v) for v in (exclude or [])}
        cibles = set(range(1, 4095)) - exclus
        # Un VLAN exclu pris dans une plage doit d'abord être isolé, sinon l'ajout du port à la
        # plage le taguerait aussi sur ce qu'on voulait précisément lui interdire.
        for v in sorted(exclus):
            self._vlan_entry(v, create=False)
        entrees = [e for e in (self._get("/interface/bridge/vlan") or [])
                   if str(e.get("dynamic", "false")).lower() != "true"
                   and (e.get("bridge") or br) == br]
        couvert = set()
        for e in entrees:
            vids = self._parse_vids(e.get("vlan-ids"))
            couvert |= vids
            if not (vids & cibles):
                continue
            tag = set(_csv(e.get("tagged")))
            if name not in tag:
                self._req("PATCH", f"/interface/bridge/vlan/{e['.id']}",
                          json={"tagged": ",".join(sorted(tag | {name}))})
        reste = cibles - couvert
        if reste:
            self._req("PUT", "/interface/bridge/vlan",
                      json={"bridge": br, "vlan-ids": self._fmt_vids(reste),
                            "tagged": ",".join(sorted({br, name}))})
        self._purge_member(name, cibles)       # retire le port des VLAN exclus, s'il y était
        if mode:
            bp = self._bridge_port(name)
            ft = "admit-all" if mode in ("optional", "enabled") else "admit-only-vlan-tagged"
            self._req("PATCH", f"/interface/bridge/port/{bp['.id']}", json={"frame-types": ft})
        res = {"name": name, "trunk": "tout", "exclude": sorted(exclus)}
        if not self._vlan_filtering():
            res["warning"] = ("vlan-filtering est désactivé sur le bridge : la configuration est "
                              "enregistrée mais reste sans effet tant qu'il n'est pas activé.")
        return res

    def vlan_upsert(self, vid, name):
        """Crée le VLAN dans la table du bridge, ou le renomme. Les membres sont préservés.

        RouterOS ne donne pas de nom à un VLAN de bridge : on l'écrit dans le `comment`, seul
        champ libre de l'entrée — et c'est aussi ce que relit `list_vlans`."""
        vid = int(vid)
        if not (1 <= vid <= 4094):
            raise DriverError(f"VLAN hors plage : {vid}")
        existing = self._vlan_entry(vid, create=False)
        e = existing or self._vlan_entry(vid)
        if (name or "") != (e.get("comment") or ""):
            self._req("PATCH", f"/interface/bridge/vlan/{e['.id']}", json={"comment": name or ""})
        return {"vid": vid, "name": name, "created": existing is None}

    def vlan_remove(self, vid):
        """Retire le VLAN de la table du bridge. REFUSE un VLAN qui porte une @IP (anti-lockout)."""
        vid = int(vid)
        for v in self._get("/interface/vlan") or []:
            try:
                if int(v.get("vlan-id")) != vid:
                    continue
            except (TypeError, ValueError):
                continue
            if v.get("name") in self._mgmt_ifaces():
                raise DriverError(f"refus : VLAN {vid} porte une adresse IP du routeur "
                                  f"({v.get('name')}) — suppression bloquée (anti-lockout).")
        e = self._vlan_entry(vid, create=False)
        if not e:
            return {"vid": vid, "removed": False}
        self._req("DELETE", f"/interface/bridge/vlan/{e['.id']}")
        return {"vid": vid, "removed": True}

    # ── Rappel de profil : application d'une action L2, élément par élément ───────
    # Chaque action du diff est UNE requête REST adressée au `.id` de l'élément. C'est ce qui
    # sépare ce chemin d'un rejeu en CLI : mesuré sur RouterOS 7.24, un `set [find …]` dont le
    # find ne matche rien sort en SUCCÈS SILENCIEUX — l'outil annoncerait « appliqué » sans
    # avoir rien fait. En REST l'élément absent est un 404 : une action en échec, donc une
    # ligne rouge à l'écran.

    _L2_PATH = {"bridges": "/interface/bridge", "vlans": "/interface/vlan",
                "bridge_ports": "/interface/bridge/port",
                "bridge_vlans": "/interface/bridge/vlan",
                "ip_addresses": "/ip/address", "eth": "/interface/ethernet"}

    @staticmethod
    def _l2_payload(kind, el):
        """Élément de profil (forme normalisée) → corps REST (champs RouterOS, avec tirets)."""
        if kind == "bridges":
            return {"name": el.get("name"),
                    "vlan-filtering": "yes" if el.get("vlan_filtering") else "no",
                    "protocol-mode": el.get("protocol_mode") or "rstp"}
        if kind == "vlans":
            return {"name": el.get("name"), "vlan-id": str(el.get("vlan_id")),
                    "interface": el.get("interface")}
        if kind == "bridge_ports":
            d = {"bridge": el.get("bridge"), "interface": el.get("interface")}
            if el.get("pvid") not in (None, ""):
                d["pvid"] = str(el["pvid"])
            if el.get("frame_types"):
                d["frame-types"] = el["frame_types"]
            return d
        if kind == "bridge_vlans":
            return {"bridge": el.get("bridge"), "vlan-ids": str(el.get("vlan_ids")),
                    "tagged": ",".join(el.get("tagged") or []),
                    "untagged": ",".join(el.get("untagged") or [])}
        if kind == "ip_addresses":
            return {"address": el.get("address"), "interface": el.get("interface")}
        if kind == "eth":
            d = {"comment": el.get("comment") or "",
                 "disabled": "yes" if el.get("disabled") else "no"}
            if el.get("rename"):
                d["name"] = el["rename"]
            return d
        raise DriverError(f"type d'élément L2 inconnu : {kind}")

    def _l2_find(self, kind, el):
        """L'entrée ACTIVE correspondant à `el`, cherchée par son IDENTITÉ MÉTIER.

        Jamais par `.id` : celui que porte le profil vient d'un autre équipement (ou d'un autre
        moment) et ne désigne rien ici. Les entrées `dynamic` sont ignorées — RouterOS les
        recalcule, les rejouer ferait un doublon."""
        def statique(r):
            return str(r.get("dynamic", "false")).lower() != "true"
        rows = self._get(self._L2_PATH[kind]) or []
        if kind in ("bridges", "vlans"):
            return next((r for r in rows if statique(r) and r.get("name") == el.get("name")), None)
        if kind == "eth":
            return next((r for r in rows
                         if (r.get("default-name") or r.get("name")) == el.get("name")), None)
        if kind == "bridge_ports":
            return next((r for r in rows if statique(r) and r.get("bridge") == el.get("bridge")
                         and r.get("interface") == el.get("interface")), None)
        if kind == "bridge_vlans":
            return next((r for r in rows if statique(r) and r.get("bridge") == el.get("bridge")
                         and str(r.get("vlan-ids")) == str(el.get("vlan_ids"))), None)
        if kind == "ip_addresses":
            return next((r for r in rows if statique(r)
                         and r.get("address") == el.get("address")), None)
        return None

    def _l2_guard(self, kind, op, el):
        """Anti-lockout du rappel : refuse ce qui couperait le chemin d'administration.

        Le repère est l'adresse PAR LAQUELLE l'outil parle au switch (`sw.host`), pas la liste
        des interfaces portant une IP : un profil a le droit d'ajouter une adresse, il n'a pas
        le droit de toucher celle qui nous porte."""
        mgmt = self._mgmt_ifaces()
        host = str(self.sw.get("host") or "")
        nom = el.get("name") or el.get("interface") or el.get("address") or "?"
        if kind == "ip_addresses" and op in ("set", "remove"):
            if str(el.get("address") or "").split("/")[0] == host:
                raise DriverError(f"refus : {el.get('address')} est l'adresse par laquelle "
                                  "l'outil joint ce switch (anti-lockout).")
        if kind == "eth" and el.get("disabled") and el.get("name") in mgmt:
            raise DriverError(f"refus : {nom} porte une adresse IP du routeur — la désactiver "
                              "couperait l'accès (anti-lockout).")
        if kind == "vlans" and op == "remove" and el.get("name") in mgmt:
            raise DriverError(f"refus : l'interface {nom} porte une adresse IP du routeur — "
                              "suppression bloquée (anti-lockout).")
        if kind == "bridge_ports" and op == "remove" and el.get("interface") in mgmt:
            raise DriverError(f"refus : {nom} porte une adresse IP du routeur — le sortir du "
                              "bridge est bloqué (anti-lockout).")
        if kind == "bridges" and op == "remove":
            if el.get("name") in mgmt:
                raise DriverError(f"refus : le bridge {nom} porte une adresse IP du routeur "
                                  "(anti-lockout).")
            for bp in self._get("/interface/bridge/port") or []:
                if bp.get("bridge") == el.get("name") and bp.get("interface") in mgmt:
                    raise DriverError(f"refus : le bridge {nom} porte {bp.get('interface')}, qui "
                                      "a une adresse IP du routeur (anti-lockout).")

    def set_identity(self, name):
        """Nom de l'équipement. `/system/identity` est un SINGLETON : mesuré, un PATCH y répond
        400 « missing or invalid resource identifier » — la forme correcte est POST …/set."""
        self._req("POST", "/system/identity/set", json={"name": name or ""})
        return {"identity": name}

    def apply_l2(self, kind, op, el):
        """Exécute UNE action du diff de profil (op = add | set | remove). Lève DriverError."""
        if kind not in self._L2_PATH:
            raise DriverError(f"type d'élément L2 inconnu : {kind}")
        if kind == "eth" and op in ("add", "remove"):
            raise DriverError("une interface physique ne se crée ni ne se supprime.")
        self._l2_guard(kind, op, el)
        path = self._L2_PATH[kind]
        actuel = self._l2_find(kind, el)
        if op == "remove":
            if not actuel:
                return {"ok": True, "absent": True}
            self._req("DELETE", f"{path}/{actuel['.id']}")
            return {"ok": True, "removed": True}
        corps = self._l2_payload(kind, el)
        if actuel:
            self._req("PATCH", f"{path}/{actuel['.id']}", json=corps)
            return {"ok": True, "updated": True}
        if op == "set":
            # « à modifier » suppose l'élément présent. S'il ne l'est plus, l'état a changé
            # depuis le calcul du diff : on le dit, au lieu de le recréer en douce.
            raise DriverError("élément absent de l'équipement : l'état a changé depuis le "
                              "calcul de la comparaison. Relance-la.")
        cree = self._req("PUT", path, json=corps)
        return {"ok": True, "created": True, "id": (cree or {}).get(".id")}

    # ── Point de restauration L2 (parité avec le rollback SwOS) ───────────────────

    def snapshot(self):
        """Capture l'état L2 restaurable : table VLAN du bridge, ports du bridge, ports physiques.

        Lecture seule et non-disruptif. On ne capture QUE les entrées statiques : une entrée
        `dynamic` est recalculée par RouterOS, la rejouer créerait un doublon."""
        vlans = [{k: e.get(k) for k in ("bridge", "vlan-ids", "tagged", "untagged", "comment")}
                 for e in (self._get("/interface/bridge/vlan") or [])
                 if str(e.get("dynamic", "false")).lower() != "true"]
        bports = [{k: p.get(k) for k in ("bridge", "interface", "pvid", "frame-types")}
                  for p in (self._get("/interface/bridge/port") or [])
                  if str(p.get("dynamic", "false")).lower() != "true"]
        eths = [{"name": e.get("name") or e.get("default-name"),
                 "disabled": e.get("disabled"), "comment": e.get("comment") or ""}
                for e in (self._get("/interface/ethernet") or [])]
        return {"bridge_vlans": vlans, "bridge_ports": bports, "ethernet": eths}

    def snapshot_restore(self, data):
        """Réinjecte l'état capturé. La table VLAN est REMISE À PLAT puis rejouée : c'est le
        seul moyen de restaurer une SUPPRESSION (un VLAN ajouté depuis la capture doit
        disparaître ; un simple PATCH entrée par entrée le laisserait en place)."""
        data = data or {}
        n = 0
        by_name = {}
        for e in self._get("/interface/ethernet") or []:
            by_name[e.get("name") or e.get("default-name")] = e.get(".id")
        for e in data.get("ethernet") or []:
            eid = by_name.get(e.get("name"))
            if not eid:
                continue
            self._req("PATCH", f"/interface/ethernet/{eid}",
                      json={"disabled": e.get("disabled") or "false", "comment": e.get("comment") or ""})
            n += 1
        if data.get("bridge_vlans") is not None:
            for e in self._get("/interface/bridge/vlan") or []:
                if str(e.get("dynamic", "false")).lower() != "true":
                    self._req("DELETE", f"/interface/bridge/vlan/{e['.id']}")
            for v in data["bridge_vlans"]:
                self._req("PUT", "/interface/bridge/vlan",
                          json={k: (v.get(k) or "") for k in ("bridge", "vlan-ids", "tagged",
                                                              "untagged", "comment")})
                n += 1
        cur = {p.get("interface"): p.get(".id") for p in (self._get("/interface/bridge/port") or [])}
        for p in data.get("bridge_ports") or []:
            pid = cur.get(p.get("interface"))
            if not pid:
                continue
            self._req("PATCH", f"/interface/bridge/port/{pid}",
                      json={"pvid": str(p.get("pvid") or 1),
                            "frame-types": p.get("frame-types") or "admit-all"})
            n += 1
        return {"restored": n}

    def _file_row(self, name):
        """L'entrée `/file` portant ce nom, ou None."""
        rows = self._get(f"/file?name={name}") or []
        if isinstance(rows, list):
            return rows[0] if rows else None
        return rows if isinstance(rows, dict) else None

    def _file_fetch_ftp(self, name):
        """Rapatrie un fichier de l'équipement par FTP.

        Seul moyen de lire un fichier que REST ne rend pas : `/file` ne remplit `contents` que
        pour les petits fichiers. Le service `ftp` doit être actif sur l'équipement."""
        import io as _io
        from ftplib import FTP, all_errors
        buf = _io.BytesIO()
        try:
            f = FTP()
            f.connect(self.sw["host"], int(self.sw.get("ftp_port") or 21), timeout=20)
            f.login(self.sw.get("username", ""), self.sw.get("password", ""))
            f.retrbinary("RETR " + name, buf.write)
            f.quit()
        except all_errors as e:
            raise DriverError(f"{name} dépasse ce que l'API REST sait relire, et FTP est "
                              f"indisponible ({e}). Active /ip service ftp sur l'équipement.")
        return buf.getvalue()

    def config_fetch(self):
        """Export texte de la configuration (`/export`), récupéré depuis le fichier produit.

        Deux pièges, mesurés tous les deux sur un CRS328 en RouterOS 7.24 :

        - `/export` REND LA MAIN AVANT que le `.rsc` soit écrit. D'où l'attente — mais sur
          l'APPARITION du fichier et sa taille, pas sur son contenu.
        - `/file` ne renvoie `contents` que pour les petits fichiers. Un export réel (6 216
          octets ici) arrive avec un `contents` VIDE. La version précédente attendait ce
          contenu : elle patientait dix secondes pour rien, puis annonçait « export vide ou
          absent » alors que l'export avait parfaitement réussi — un diagnostic qui envoyait
          chercher la panne à l'opposé de l'endroit où elle était. Au-delà du seuil, on
          rapatrie par FTP.

        Sauvegarde LISIBLE, en complément du backup binaire natif (config_save). Et le seul
        filet qui vaille avant un `reset-configuration` : mesuré, le reset EFFACE les fichiers
        de l'équipement, sauvegarde native comprise — ce qui sort de la boîte survit, pas le
        reste."""
        import time as _t
        ref = "bt-export"
        nom = ref + ".rsc"
        self._req("POST", "/export", json={"file": ref})
        row = None
        for _ in range(15):
            row = self._file_row(nom)
            try:
                if row and int(row.get("size") or 0) > 0:
                    break
            except (TypeError, ValueError):
                pass
            _t.sleep(1)
        if not row:
            raise DriverError("export lancé mais le fichier .rsc n'est jamais apparu (15 s).")
        texte = row.get("contents")
        data = texte.encode("utf-8") if texte else self._file_fetch_ftp(nom)
        if row.get(".id"):
            try:
                self._req("DELETE", "/file/" + row[".id"])     # ménage : pas de trace de travail
            except DriverError:
                pass
        return data

    def get_port_config(self, name):
        """Vue best-effort : l'objet ethernet RouterOS (REST ne fournit pas d'export texte)."""
        for e in self._get("/interface/ethernet") or []:
            if (e.get("name") or e.get("default-name")) == name:
                return "\n".join(f"{k}: {v}" for k, v in e.items() if not k.startswith("."))
        raise DriverError(f"port inconnu : {name}")

    def _poe_supported(self):
        try:
            return bool(self._get("/interface/ethernet/poe"))
        except DriverError:
            return False

    def get_poe(self):
        try:
            rows = self._get("/interface/ethernet/poe") or []
        except DriverError:
            return {"supported": False, "ports": []}
        if not rows:
            return {"supported": False, "ports": []}
        ports = [{"name": r.get("name"), "state": r.get("poe-out"),
                  "watts": r.get("poe-out-power")} for r in rows]
        return {"supported": True, "ports": ports}

    def apply_template(self, tpl, include_l3):
        """Applique les VLAN/IP structurés via REST (PUT = ajout). Le CLI brut ROS n'est
        pas applicable en REST (ignoré). Renvoie un résumé avec les erreurs par item."""
        site = _site_of(self.sw)
        vlans = _resolve_vlans(tpl, site)
        errors = []
        for v in vlans:
            # Deux plans à peupler, et ils ne servent pas à la même chose : la table du bridge
            # (L2, ce que SwOS appelle « la table VLAN ») rend le VLAN commutable ; l'interface
            # /interface/vlan (L3) ne sert qu'à lui donner une @IP. Ne créer que la seconde,
            # comme avant, laissait un VLAN routé mais jamais commuté.
            try:
                self.vlan_upsert(v["id"], v["name"])
            except DriverError as e:
                errors.append(f"vlan {v['id']} (bridge) : {e}")
            # IDEMPOTENCE. `PUT` CRÉE : sur un équipement qui a déjà l'interface, RouterOS
            # répond 400 et l'outil comptait un échec — alors que l'état voulu est atteint.
            # Un gabarit appliqué deux fois doit être sans effet la seconde fois, sinon on ne
            # peut jamais le rejouer pour vérifier une conformité. Constaté en production :
            # 62 « erreurs » sur un switch déjà peuplé, et un rapport en échec malgré un
            # résultat correct.
            try:
                ex = next((x for x in (self._get("/interface/vlan") or [])
                           if str(x.get("vlan-id")) == str(v["id"])), None)
                if ex:
                    if ex.get("comment") != v["name"] and ex.get(".id"):
                        self._req("PATCH", "/interface/vlan/%s" % ex[".id"],
                                  json={"comment": v["name"]})
                else:
                    self._req("PUT", "/interface/vlan", json={"name": f"vlan{v['id']}",
                              "vlan-id": str(v["id"]), "interface": self._bridge_name(),
                              "comment": v["name"]})
            except DriverError as e:
                errors.append(f"vlan{v['id']} : {e}")
        if include_l3:
            adresses = {a.get("address"): a for a in (self._get("/ip/address") or [])}
            for v in vlans:
                # Même règle : une adresse déjà posée n'est pas une erreur. On ne la REMPLACE
                # pas non plus — une @IP différente sur ce VLAN est une décision d'exploitation,
                # pas un détail que le gabarit doit écraser en silence.
                # VID > 255 : pas d'adresse possible sur le plan de l'installation — le VLAN
                # est créé et commutable, il n'a simplement pas de passerelle ici.
                if not v.get("cidr") or v["cidr"] in adresses:
                    continue
                try:
                    self._req("PUT", "/ip/address",
                              json={"address": v["cidr"], "interface": f"vlan{v['id']}"})
                except DriverError as e:
                    errors.append(f"ip vlan{v['id']} : {e}")
        return {"ok": not errors, "applied": len(vlans), "errors": errors}

    def discover_neighbors(self):
        try:
            rows = self._get("/ip/neighbor") or []
        except DriverError:
            return []
        out = []
        for r in rows:
            out.append({"local_port": r.get("interface") or "",
                        "name": r.get("identity") or "",
                        "ip": r.get("address") or "",
                        "mac": r.get("mac-address") or "",
                        "remote_port": r.get("interface-name") or ""})
        return out

    def mac_table(self):
        """Table d'@MAC apprises (FDB) du bridge → [{mac, port, vlan, dynamic}]."""
        try:
            rows = self._get("/interface/bridge/host") or []
        except DriverError:
            return []
        out = []
        for r in rows:
            mac = (r.get("mac-address") or "").lower()
            if not mac:
                continue
            out.append({"mac": mac, "port": r.get("on-interface") or "",
                        "vlan": r.get("vid"), "dynamic": (r.get("dynamic") == "true")})
        return out

    def port_rates(self, names):
        out = {}
        for n in names:
            try:
                data = self._req("POST", "/interface/monitor-traffic",
                                 json={"interface": n, "once": "yes",
                                       ".proplist": "rx-bits-per-second,tx-bits-per-second"})
                row = data[0] if isinstance(data, list) and data else (data or {})
                out[n] = {"rx_bps": int(row.get("rx-bits-per-second") or 0),
                          "tx_bps": int(row.get("tx-bits-per-second") or 0)}
            except (DriverError, ValueError, TypeError, IndexError, AttributeError):
                out[n] = {"rx_bps": 0, "tx_bps": 0}
        return out

    def _sfp_monitor(self, name):
        """Snapshot `/interface/ethernet/monitor once=yes` (débit négocié + SFP/DOM). {} si échec."""
        try:
            data = self._req("POST", "/interface/ethernet/monitor",
                             json={"numbers": name, "once": "yes"})
        except DriverError:
            return {}
        return data[0] if isinstance(data, list) and data else (data or {})

    def get_port_stats(self, name):
        """Débit + compteurs paquets/octets/erreurs depuis /interface/ethernet, + vitesse négociée
        et transceiver/DOM depuis le monitor SFP — mêmes clés que Cisco."""
        r = self.port_rates([name]).get(name, {})
        e = next((x for x in (self._get("/interface/ethernet") or [])
                  if (x.get("name") or x.get("default-name")) == name), None)
        mon = self._sfp_monitor(name)
        fd = str(mon.get("full-duplex", "")).lower()
        rate = {"rx_bps": r.get("rx_bps", 0), "tx_bps": r.get("tx_bps", 0),
                "speed": mon.get("rate") or (e or {}).get("speed") or "",
                "duplex": "full" if fd == "true" else ("half" if fd == "false" else ""),
                "state": "up" if str((e or {}).get("running", "")).lower() == "true" else "down"}
        if not e:
            return {"rate": rate, "stats": {}, "transceiver": self._parse_transceiver(mon)}

        def i(k):
            try:
                return int(e.get(k))
            except (TypeError, ValueError):
                return 0
        # `rx-packet` / `tx-packet` sont les compteurs TOUJOURS présents ; la ventilation
        # uni/multi/broadcast et les compteurs `driver-*` n'existent que sur les modèles à
        # commutateur matériel. Les omettre côté réception (ce que faisait cette ligne, alors
        # que l'émission lisait bien `tx-packet`) affichait « 0 paquet reçu » sur tout
        # RouterOS sans switch-chip — un routeur qui reçoit pourtant du trafic.
        tx_pkts = i("tx-packet") or i("driver-tx-packet")
        rx_pkts = (i("rx-packet") or i("driver-rx-packet")
                   or i("rx-unicast") + i("rx-multicast") + i("rx-broadcast"))
        stats = {
            "in": {"pkts": rx_pkts,
                   "bytes": i("rx-bytes"), "ucast": i("rx-unicast"),
                   "mcast": i("rx-multicast"), "bcast": i("rx-broadcast")},
            "out": {"pkts": tx_pkts, "bytes": i("tx-bytes"),
                    "ucast": max(0, tx_pkts - i("tx-multicast") - i("tx-broadcast")),
                    "mcast": i("tx-multicast"), "bcast": i("tx-broadcast")},
            "errors": {"crc": i("rx-fcs-error"), "in_err": i("rx-error-events"),
                       "overrun": i("rx-overflow"), "runts": i("rx-too-short"),
                       "giants": i("rx-too-long"), "out_disc": i("tx-drop-packet"),
                       "out_err": i("tx-collision") + i("tx-late-collision"),
                       "underrun": 0, "in_disc": i("rx-drop"), "deferred": 0},
            "load": {}, "reset_cntr": 0, "cleared_since": ""}
        return {"rate": rate, "stats": stats, "transceiver": self._parse_transceiver(mon)}

    @staticmethod
    def _parse_transceiver(m):
        """Transceiver SFP/DOM depuis un snapshot monitor (vendor/réf/série + DOM optique). Le
        `type` est concis : la capacité SFP la plus élevée (ex. 10G-baseSR-LR), pas toute la liste."""
        if str(m.get("sfp-module-present", "")).lower() != "true":
            return {"present": False}

        def num(k):
            try:
                return float(m.get(k))
            except (TypeError, ValueError):
                return None
        dom = []
        for key, label, unit, mk in [("temperature", "Température", "°C", "sfp-temperature"),
                                      ("voltage", "Tension", "V", "sfp-supply-voltage"),
                                      ("current", "Courant", "mA", "sfp-tx-bias-current"),
                                      ("tx_pwr", "Puissance Tx", "dBm", "sfp-tx-power"),
                                      ("rx_pwr", "Puissance Rx", "dBm", "sfp-rx-power")]:
            v = num(mk)
            if v is not None:
                dom.append({"key": key, "label": label, "value": v, "unit": unit, "status": "ok"})
        sup = [s.strip() for s in (m.get("sfp-supported") or "").split(",") if s.strip()]
        conn = (m.get("sfp-connector-type") or "").strip()
        typ = (sup[-1] if sup else "") or m.get("sfp-type") or ""
        if typ and conn and conn.upper() not in typ.upper():
            typ += f" ({conn})"
        x = {"present": True, "type": typ,
             "vendor": m.get("sfp-vendor-name") or "", "part": m.get("sfp-vendor-part-number") or "",
             "serial": m.get("sfp-vendor-serial") or "", "rev": (m.get("sfp-vendor-revision") or "").strip()}
        if dom:
            x["dom"] = dom
        return x

    def run_cli(self, lines):
        raise DriverError("CLI brut non disponible sur MikroTik (API REST, pas de session CLI).")

    def clear_counters(self, name):
        """Remet à zéro les compteurs de l'interface (RouterOS reset-counters via REST)."""
        eid = self._find_eth_id(name)
        self._req("POST", "/interface/ethernet/reset-counters", json={".id": eid})
        return {"ok": True, "name": name}

    # ── Snapshots de config : backups natifs RouterOS (sur l'équipement), pilotés en REST ──
    @staticmethod
    def _bk_name(label):
        n = re.sub(r"[^A-Za-z0-9_.-]+", "_", (label or "config").strip()).strip("_")[:40]
        return n or "config"

    def config_save(self, name):
        """Crée un backup natif sur le switch (nom imposé par l'appelant, unique). Renvoie la réf."""
        name = self._bk_name(name)
        self._req("POST", "/system/backup/save", json={"name": name, "dont-encrypt": "yes"})
        return {"ref": name + ".backup", "device_local": True}

    def config_list(self):
        """Backups présents sur le switch (type=backup) → [{ref, size, created}]."""
        out = []
        for f in self._get("/file") or []:
            if f.get("type") == "backup":
                out.append({"ref": f.get("name"), "size": f.get("size"),
                            "created": f.get("creation-time") or ""})
        return out

    def config_restore(self, ref):
        """Recharge un backup natif → l'équipement REDÉMARRE.

        `password` est OBLIGATOIRE côté RouterOS, y compris pour une sauvegarde non chiffrée
        (`dont-encrypt=yes` à l'écriture) : sans le champ, l'API répond « missing =password= »
        en HTTP 400 — ce que l'outil ne pouvait que rapporter comme une erreur opaque."""
        name = (ref or "").rsplit(".backup", 1)[0]
        self._req("POST", "/system/backup/load", json={"name": name, "password": ""})
        return {"ok": True, "rebooting": True}

    def config_delete(self, ref):
        for f in self._get("/file") or []:
            if f.get("name") == ref and f.get(".id"):
                self._req("DELETE", "/file/" + f[".id"])
                return {"ok": True}
        return {"ok": True, "absent": True}

    def vlan_filtering(self):
        """Le bridge filtre-t-il les VLAN ? Tant qu'il ne filtre pas, appartenances et pvid sont
        écrits mais SANS EFFET — et un plan de ports appliqué là est inerte."""
        return self._vlan_filtering()

    def port_vlans(self):
        """{interface: {"pvid": n, "tagged": [vid…], "untagged": [vid…]}}.

        Ce que `list_ports` ne dit pas : il ne rend qu'un booléen « trunk », assez pour peindre
        une façade, pas pour savoir si un trunk porte les BONS VLAN. Un plan de ports, lui, doit
        comparer des listes — sinon « déjà trunk » passerait pour conforme quel que soit son
        contenu."""
        pvid = {}
        for bp in self._get("/interface/bridge/port") or []:
            if str(bp.get("dynamic", "false")).lower() == "true":
                continue
            try:
                pvid[bp.get("interface")] = int(bp.get("pvid") or 1)
            except (TypeError, ValueError):
                pvid[bp.get("interface")] = None
        out = {nom: {"pvid": v, "tagged": [], "untagged": []} for nom, v in pvid.items()}
        for e in self._get("/interface/bridge/vlan") or []:
            if str(e.get("dynamic", "false")).lower() == "true":
                continue
            vids = sorted(self._parse_vids(e.get("vlan-ids")))
            for cle in ("tagged", "untagged"):
                for iface in _csv(e.get(cle)):
                    if iface not in out:
                        out[iface] = {"pvid": pvid.get(iface), "tagged": [], "untagged": []}
                    out[iface][cle] = sorted(set(out[iface][cle]) | set(vids))
        return out

    def provision(self, script, nom="bt-provision.rsc"):
        """Dépose le script puis RÉINITIALISE l'équipement en le rejouant au redémarrage.

        `keep-users=yes` garde les comptes — sans quoi l'outil perdrait ses identifiants en même
        temps que la configuration. `no-defaults=yes` évite la configuration d'usine, qui
        replacerait l'équipement sur 192.168.88.1, c'est-à-dire hors de vue.

        C'est la seule manière propre de rejouer une configuration entière : un import PAR-DESSUS
        une config existante échoue au premier doublon et laisse un état bâtard, alors qu'ici on
        part d'un équipement vide. En contrepartie ce n'est PAS atomique — mesuré, un import
        s'arrête à la ligne fautive sans revenir en arrière. D'où le préambule d'accès en tête du
        script : si le corps échoue, l'équipement répond encore et sait dire pourquoi.

        L'équipement redémarre : mesuré sur un CRS328 en 7.24, il revient en 76 à 81 secondes."""
        self._req("PUT", "/file", json={"name": nom, "contents": script})
        if not self._file_row(nom):
            raise DriverError(f"le script {nom} n'a pas pu être déposé sur l'équipement.")
        try:
            self._req("POST", "/system/reset-configuration",
                      json={"keep-users": "yes", "no-defaults": "yes", "run-after-reset": nom})
        except DriverError as e:
            # La session tombe avec le redémarrage : attendu, ce n'est pas un échec. Un REFUS de
            # l'API, lui, doit remonter — on ne les confond pas.
            if "injoignable" not in str(e):
                raise
        return {"ok": True, "rebooting": True, "script": nom,
                "size": len(script.encode("utf-8"))}

    def read_l2_config(self):
        """Config L2 normalisée (lecture REST) : identité, eth, bridge(+port,+vlan), vlan, ip."""
        def b(v):
            return str(v).lower() == "true"
        out = {"vendor": self.VENDOR}
        try:
            out["identity"] = (self._get("/system/identity") or {}).get("name", "")
        except DriverError:
            out["identity"] = ""
        out["eth"] = []
        for e in self._get("/interface/ethernet") or []:
            defaut = e.get("default-name") or e.get("name")
            nom = e.get("name") or defaut
            # Le RENOMMAGE compte autant que le commentaire ou l'extinction. Mesuré à ses dépens :
            # sans lui, un profil pouvait citer `ether24-Trunk` dans ses bridge ports sans jamais
            # créer ce nom — sur un équipement remis à zéro, l'import s'arrêtait sur cette ligne
            # et tout ce qui suivait était perdu. Un profil qui nomme doit nommer lui-même.
            if e.get("comment") or b(e.get("disabled")) or nom != defaut:
                out["eth"].append({"name": defaut, "rename": nom if nom != defaut else "",
                                   "comment": e.get("comment") or "", "disabled": b(e.get("disabled"))})
        out["bridges"] = [{"name": x.get("name"), "vlan_filtering": b(x.get("vlan-filtering")),
                           "protocol_mode": x.get("protocol-mode") or "rstp"}
                          for x in self._get("/interface/bridge") or [] if not b(x.get("dynamic"))]
        out["bridge_ports"] = [{"bridge": x.get("bridge"), "interface": x.get("interface"),
                                "pvid": x.get("pvid"), "frame_types": x.get("frame-types") or ""}
                               for x in self._get("/interface/bridge/port") or [] if not b(x.get("dynamic"))]
        out["bridge_vlans"] = [{"bridge": x.get("bridge"), "vlan_ids": x.get("vlan-ids"),
                                "tagged": _csv(x.get("tagged")), "untagged": _csv(x.get("untagged"))}
                               for x in self._get("/interface/bridge/vlan") or [] if not b(x.get("dynamic"))]
        out["vlans"] = [{"name": x.get("name"), "vlan_id": int(x.get("vlan-id") or 0), "interface": x.get("interface")}
                        for x in self._get("/interface/vlan") or [] if not b(x.get("dynamic"))]
        out["ip_addresses"] = [{"address": x.get("address"), "interface": x.get("interface")}
                               for x in self._get("/ip/address") or [] if not b(x.get("dynamic"))]
        out["mgmt"] = self.mgmt_context()
        return out

    def mgmt_context(self):
        """Le chemin d'administration : l'adresse par laquelle NOUS joignons ce switch, son
        interface, et la passerelle par défaut.

        DESCRIPTIF, jamais comparé : cette clé ne fait pas partie de `_L2_KINDS`, donc elle ne
        produit aucune action de diff — il n'y a rien à « rapprocher » ici. Elle sert à ouvrir un
        script d'approvisionnement par ce qui rend l'équipement joignable. La passerelle en fait
        partie autant que l'adresse : quand l'administrateur n'est pas dans le même sous-réseau,
        la réponse du switch part par la route par défaut, et une adresse sans route ne se
        distingue pas d'une adresse absente."""
        host = str(self.sw.get("host") or "")
        adr = next((a for a in (self._get("/ip/address") or [])
                    if str(a.get("address") or "").split("/")[0] == host), None)
        passerelle = ""
        try:
            for r in self._get("/ip/route") or []:
                if r.get("dst-address") == "0.0.0.0/0" and r.get("gateway"):
                    passerelle = str(r["gateway"]).split(",")[0]
                    break
        except DriverError:
            pass
        return {"address": (adr or {}).get("address") or "",
                "interface": (adr or {}).get("interface") or "", "gateway": passerelle}


