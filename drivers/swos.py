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

def _parse_swos(text):
    """Parse le format SwOS (.b) : objet/tableau « JS » avec nombres hex (0x..), clés non
    quotées et chaînes en hex-ASCII entre apostrophes → structure Python. Les chaînes restent
    en hex BRUT (décodées par champ selon leur nature : texte ou MAC)."""
    t = (text or "").strip()
    t = re.sub(r'0x[0-9a-fA-F]+', lambda m: str(int(m.group(0), 16)), t)
    t = re.sub(r'([\{\[,]\s*)([A-Za-z_]\w*)\s*:', r'\1"\2":', t)
    t = t.replace("'", '"')
    return json.loads(t)


def _swos_txt(h):
    """Chaîne hex-ASCII SwOS → texte (UTF-8). '' si vide."""
    try:
        return bytes.fromhex(h or "").decode("utf-8", "replace")
    except (ValueError, TypeError):
        return h or ""


def _swos_mac(h):
    h = (h or "").lower()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2)) if len(h) == 12 else h


# ─── Masques de ports SwOS : scalaire OU tableau de mots de 32 bits ──────────
# Au-delà de 32 ports, SwOS ne rend plus « en:0x0fffffff » mais « en:[0x0fffffff,0xffffffff] » :
# un tableau de mots de 32 bits, MOT DE POIDS FORT EN TÊTE. Mesuré sur un CRS354-48G-4S+2Q+RM
# (60 ports) : le premier mot porte exactement 28 bits significatifs — les 28 ports 33-60 — et
# le second les 32 premiers. Aucune autre lecture ne rend ce compte juste, et le `lnk` du même
# relevé confirme (les quatre premiers ports, nommés donc câblés, ressortent « up »).
#
# Le coût de l'avoir ignoré n'était pas théorique : `int()` sur une liste lève, donc list_ports
# TOMBAIT (connexion fermée sans réponse — l'« erreur de proxy » vue à l'écran) ; `_bit`, lui,
# avalait l'erreur et rendait False, donc TOUS les ports d'un 48 ports paraissaient éteints et
# sans lien. Et côté écriture, les regex « champ:0x… » ne trouvaient plus rien.
_MASK_RAW = r'(?:0x[0-9a-fA-F]+|\[\s*0x[0-9a-fA-F]+(?:\s*,\s*0x[0-9a-fA-F]+)*\s*\])'


def _mask_int(value):
    """Masque PARSÉ (scalaire ou liste de mots) → entier unique."""
    if isinstance(value, (list, tuple)):
        out = 0
        for w in value:                      # poids fort en tête
            try:
                out = (out << 32) | (int(w) & 0xFFFFFFFF)
            except (TypeError, ValueError):
                out <<= 32
        return out
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _mask_parse_raw(txt):
    """Texte d'un masque (« 0x… » ou « [0x…,0x…] ») → (entier, nombre de mots)."""
    mots = re.findall(r'0x([0-9a-fA-F]+)', txt or "")
    val = 0
    for w in mots:
        val = (val << 32) | int(w, 16)
    return val, len(mots)


def _mask_fmt_raw(val, nmots, largeur=8):
    """Rend un masque dans la MÊME forme que celle lue. Réécrire un scalaire là où le switch
    attend deux mots ne se rattrape pas : on préserve donc le nombre de mots à l'identique."""
    if nmots <= 1:
        return "0x%0*x" % (largeur, val)
    return "[" + ",".join("0x%08x" % ((val >> (32 * (nmots - 1 - k))) & 0xFFFFFFFF)
                          for k in range(nmots)) + "]"


def _bit(mask, i):
    return bool(_mask_int(mask) & (1 << i))


# SwOS n'expose pas de débit instantané : on le calcule par delta des octets cumulés
# entre deux lectures de /stats.b (l'UI sonde ~1 s le port ouvert, 10 s la liste). Le bps
# est dérivé de l'intervalle réel écoulé (timestamps), donc indépendant de la cadence.
_SWOS_RATE = {}                  # (host, idx) -> (epoch, rx_bytes, tx_bytes)
_SWOS_RATE_LOCK = threading.Lock()


def _swos_rate(host, idx, rxb, txb):
    """Met à jour l'échantillon et renvoie (rx_bps, tx_bps). 0 au 1er passage, sur reset
    de compteur (delta négatif) ou si l'échantillon précédent est trop ancien (>30 s)."""
    now = time.time()
    key = (host, idx)
    with _SWOS_RATE_LOCK:
        prev = _SWOS_RATE.get(key)
        _SWOS_RATE[key] = (now, rxb, txb)
    if not prev:
        return 0, 0
    dt = now - prev[0]
    drx, dtx = rxb - prev[1], txb - prev[2]
    if dt <= 0 or dt > 30 or drx < 0 or dtx < 0:
        return 0, 0
    return int(drx * 8 / dt), int(dtx * 8 / dt)


class SwosDriver:
    """MikroTik **SwOS** (CRS en mode switch). Pas d'API REST : on lit les endpoints HTTP `.b`
    (sys/link/fwd/stats/sfp), auth HTTP **Digest**, valeurs hex-encodées. Mappé vers la forme
    commune. LECTURE SEULE (v1) : pas d'écriture admin/VLAN/desc ni PTP/CLI."""

    VENDOR = "mikrotik_swos"
    # Écriture : activation (admin), description, VLAN d'accès (dvid). CLI/PTP restent en lecture seule.
    CAPS = ["ports", "admin", "desc", "vlan", "trunk", "fdb", "counters", "transceiver", "config_backup", "snapshot",
            "l2_apply", "port_vlans", "speed"]

    # Plafond par type de port. SwOS ne publie AUCUNE liste de capacités — contrairement à
    # `advertise` chez RouterOS ou `show interface capabilities` chez Cisco. On borne donc par
    # le type, seul indice disponible : sur les modèles rencontrés (CRS326/354, CSS326,
    # CRS317) le cuivre plafonne à 1 Gb/s et les cages SFP+ à 10. Proposer un mode qu'un port
    # ne sait pas tenir donnerait un lien mort sans message.
    SPEED_MAX = {"copper": 2, "sfp": 3}

    def capabilities(self):
        return list(self.CAPS)

    def __init__(self, sw):
        if requests is None:
            raise DriverError("module 'requests' absent dans l'image")
        self.sw = sw
        scheme = sw.get("scheme") or "http"
        host = sw["host"]
        port = sw.get("port")
        self.base = f"{scheme}://{host}" + (f":{int(port)}" if port else "")
        self.auth = HTTPDigestAuth(sw.get("username", ""), sw.get("password", ""))
        self.verify = bool(sw.get("verify_tls", False))

    def _b(self, path):
        url = self.base + path
        try:
            r = requests.get(url, auth=self.auth, verify=self.verify, timeout=15)
        except requests.RequestException as e:
            raise DriverError(f"SwOS injoignable : {e}. Vérifiez l'hôte, le port HTTP et les "
                              "identifiants (SwOS = HTTP Digest).")
        if r.status_code == 401:
            raise DriverError("Authentification refusée — vérifiez l'identifiant / le mot de passe.")
        if r.status_code >= 400:
            raise DriverError(f"SwOS a répondu HTTP {r.status_code}.")
        if r.text.lstrip().startswith("<"):
            raise DriverError(f"Endpoint SwOS {path} non disponible sur ce modèle.")
        try:
            return _parse_swos(r.text)
        except (ValueError, json.JSONDecodeError):
            raise DriverError(f"Réponse SwOS illisible sur {path}.")

    # ── Écriture (Phase 1 : activation + description) ───────────────────────────
    # SwOS n'a pas d'API granulaire : on relit le blob `.b` BRUT, on modifie le SEUL
    # champ visé par édition de texte (préserve l'ordre/padding au caractère près), puis
    # on re-POST le blob entier. Contrat validé en réel : POST /link.b → 200, appliqué
    # immédiatement, sans reboot. (cf. set_admin/set_desc.)
    def _b_raw(self, path):
        try:
            r = requests.get(self.base + path, auth=self.auth, verify=self.verify, timeout=15)
        except requests.RequestException as e:
            raise DriverError(f"SwOS injoignable : {e}.")
        if r.status_code >= 400:
            raise DriverError(f"SwOS a répondu HTTP {r.status_code} sur {path}.")
        if r.text.lstrip().startswith("<"):
            raise DriverError(f"Endpoint SwOS {path} non disponible sur ce modèle.")
        return r.text

    def _post_b(self, path, body):
        try:
            r = requests.post(self.base + path, data=body.encode("utf-8"),
                              auth=self.auth, verify=self.verify, timeout=20)
        except requests.RequestException as e:
            raise DriverError(f"SwOS injoignable : {e}.")
        if r.status_code == 401:
            raise DriverError("Authentification refusée.")
        if r.status_code >= 400:
            raise DriverError(f"SwOS a refusé l'écriture (HTTP {r.status_code}) sur {path}.")
        return True

    def set_admin(self, name, enabled):
        idx = self._port_index(name)
        if idx < 0:
            raise DriverError(f"port inconnu : {name}")
        raw = self._b_raw("/link.b")
        # Le masque peut être scalaire OU tableau de mots (cf. _MASK_RAW) : sur un 48 ports,
        # l'ancienne regex « en:0x… » ne trouvait rien et l'activation échouait sèchement.
        m = re.search(r'([,{])en:(' + _MASK_RAW + ')', raw)
        if not m:
            raise DriverError("champ 'en' introuvable dans link.b")
        cur, nmots = _mask_parse_raw(m.group(2))
        new = (cur | (1 << idx)) if enabled else (cur & ~(1 << idx))
        largeur = len(m.group(2)) - 2 if nmots <= 1 else 8
        rep = m.group(1) + "en:" + _mask_fmt_raw(new, nmots, largeur)
        self._post_b("/link.b", raw[:m.start()] + rep + raw[m.end():])
        return {"name": name, "enabled": bool(enabled)}

    def set_speed(self, name, auto=True, speed=None):
        """Force le débit d'un port, ou lui rend l'auto-négociation.

        Deux champs de `/link.b` gouvernent le réglage : le masque `an` décide qui négocie, et
        le tableau `spdc` porte le débit imposé à ceux qui ne négocient pas. `spdc` vaut 0 sur
        tout le parc observé alors que 0 code aussi le 10 Mb/s : la valeur n'est donc lue que
        lorsque le bit `an` est retombé, et poser l'un sans l'autre ne réglerait rien. Les deux
        partent dans le même POST, le blob étant réécrit d'un seul tenant."""
        idx = self._port_index(name)
        if idx < 0:
            raise DriverError(f"port inconnu : {name}")
        raw = self._b_raw("/link.b")
        m = re.search(r'([,{])an:(' + _MASK_RAW + ')', raw)
        if not m:
            raise DriverError("champ 'an' introuvable dans link.b")
        cur, nmots = _mask_parse_raw(m.group(2))
        new = (cur | (1 << idx)) if auto else (cur & ~(1 << idx))
        largeur = len(m.group(2)) - 2 if nmots <= 1 else 8
        raw = raw[:m.start()] + m.group(1) + "an:" + _mask_fmt_raw(new, nmots, largeur) + raw[m.end():]
        if not auto:
            try:
                code = int(speed)
            except (TypeError, ValueError):
                raise DriverError(f"débit inconnu : {speed}")
            if not 0 <= code < len(self._SPD):
                raise DriverError(f"débit inconnu : {speed}")
            raw = self._set_arr_elem(raw, "spdc", idx, code)
        self._post_b("/link.b", raw)
        return {"name": name, "auto_neg": bool(auto),
                "speed": None if auto else self._speed(int(speed))}

    def set_desc(self, name, desc):
        idx = self._port_index(name)
        if idx < 0:
            raise DriverError(f"port inconnu : {name}")
        raw = self._b_raw("/link.b")
        m = re.search(r'nm:\[(.*?)\]', raw, re.S)
        if not m:
            raise DriverError("champ 'nm' introuvable dans link.b")
        items = m.group(1).split(",")
        if idx >= len(items):
            raise DriverError("index de port hors plage")
        d = (desc or "")[:32]
        items[idx] = "'" + d.encode("utf-8").hex() + "'"
        self._post_b("/link.b", raw[:m.start()] + "nm:[" + ",".join(items) + "]" + raw[m.end():])
        return {"name": name, "desc": d}

    @staticmethod
    def _set_arr_elem(raw, key, idx, intval):
        """Remplace l'élément `idx` du tableau hex `key:[...]` dans le blob brut, en PRÉSERVANT
        la largeur hex existante du champ (dvid=4 chiffres, vlan/vlni=2). Renvoie le brut modifié."""
        m = re.search(key + r':\[(.*?)\]', raw, re.S)
        if not m:
            raise DriverError(f"champ '{key}' introuvable dans fwd.b")
        items = m.group(1).split(",")
        if idx >= len(items):
            raise DriverError("index de port hors plage")
        mm = re.match(r'\s*0x([0-9a-fA-F]+)', items[idx])
        width = len(mm.group(1)) if mm else 2
        items[idx] = "0x%0*x" % (width, intval)
        return raw[:m.start()] + key + ":[" + ",".join(items) + "]" + raw[m.end():]

    def set_vlan(self, name, vlan):
        # VLAN d'accès SwOS « propre » : dvid (PVID untagged) = VLAN, mode strict (3) et
        # VLAN-Receive only-untagged (2), tout dans /fwd.b. Validé en réel : dvid déplace bien le
        # port de VLAN sans toucher vlan.b (l'appartenance n'y sert qu'aux ports trunk/tagués).
        idx = self._port_index(name)
        if idx < 0:
            raise DriverError(f"port inconnu : {name}")
        vid = int(vlan)
        if not (1 <= vid <= 4094):
            raise DriverError("VLAN hors plage (1-4094)")
        raw = self._b_raw("/fwd.b")
        raw = self._set_arr_elem(raw, "dvid", idx, vid)
        raw = self._set_arr_elem(raw, "vlan", idx, 3)    # mode strict
        raw = self._set_arr_elem(raw, "vlni", idx, 2)    # receive only untagged
        self._post_b("/fwd.b", raw)
        return {"name": name, "vlan": vid}

    @staticmethod
    def _vlanb_set_member(raw, idx, allowed_vids):
        """Dans le tableau /vlan.b, met le port `idx` MEMBRE (bit `mbr`) de chaque VLAN dont le
        vid ∈ allowed_vids, et le RETIRE des autres. Édition chirurgicale (seuls les `mbr` changent)."""
        bit = 1 << idx
        def fix(m):
            e = m.group(0)
            vid = int(re.search(r'vid:0x([0-9a-fA-F]+)', e).group(1), 16)
            # `mbr` scalaire ou tableau de mots : sur un 48 ports l'ancienne regex ne trouvait
            # rien et `mm.group` levait — set_trunk fermait la connexion sans réponse.
            mm = re.search(r'mbr:(' + _MASK_RAW + ')', e)
            if not mm:
                return e                      # entrée sans `mbr` : on n'y touche pas
            cur, nmots = _mask_parse_raw(mm.group(1))
            new = (cur | bit) if vid in allowed_vids else (cur & ~bit)
            largeur = len(mm.group(1)) - 2 if nmots <= 1 else 8
            return (e[:mm.start()] + "mbr:" + _mask_fmt_raw(new, nmots, largeur)
                    + e[mm.end():])
        return re.sub(r'\{[^{}]*\}', fix, raw)

    def set_mgmt_address(self, address, prefix=None, gateway=None):
        """Change l'adresse d'administration. SwOS n'a NI passerelle NI masque.

        Vérifié sur SwOS 2.18, les 56 champs du bloc système passés en revue : la seule
        grandeur d'adressage est `ip`, et elle est stockée en PETIT-BOUTIEN — « 192.0.2.11 »
        s'y écrit `0x0B63010A`. `cip` porte l'adresse COURANTE et se met à jour toute seule ;
        on n'y touche pas.

        Les paramètres `prefix` et `gateway` sont acceptés pour garder une signature commune
        aux trois transports, et ignorés ici. Les ignorer EN SILENCE serait fautif : c'est
        l'appelant qui doit le dire à l'opérateur, et il le fait."""
        val = _ip_swos(address)
        if val is None:
            raise DriverError("adresse invalide : %r" % address)
        raw = self._b_raw("/sys.b")
        # Le délimiteur en tête n'est pas décoratif : sans lui, « ip: » attraperait aussi le
        # « cip: » voisin, qui porte l'adresse courante.
        m = re.search(r'([,{])ip:(0x[0-9a-fA-F]+)', raw)
        if not m:
            raise DriverError("champ 'ip' introuvable dans sys.b")
        largeur = len(m.group(2)) - 2
        rep = m.group(1) + ("ip:0x%0*x" % (largeur, val))
        try:
            self._post_b("/sys.b", raw[:m.start()] + rep + raw[m.end():])
        except DriverError:
            # ATTENDU : la session tombe avec l'adresse. Le verdict se rend à la NOUVELLE.
            pass
        return {"address": address, "prefix": None, "gateway": None, "interface": None}

    def _mgmt_vlan(self):
        """VLAN d'administration du switch, DÉCLARÉ sur sa fiche (`mgmt_vlan`). None si absent.

        Il était auparavant DÉDUIT du 3ᵉ octet de l'adresse, avec une valeur de repli. Deux
        raisons de ne plus le faire. D'abord la justesse : la déduction ne vaut que pour un plan
        d'adressage précis et devient fausse ailleurs, en silence, sur le réglage même qui
        protège l'accès. Ensuite la discrétion : un dépôt de code public n'a pas à publier quel
        VLAN porte l'administration d'un parc — c'est, pour qui entre sur le réseau, la moitié
        du chemin vers les switchs.

        Non renseigné, les gestes qui s'appuient dessus REFUSENT au lieu de supposer
        (cf. `_exige_mgmt_vlan`) : un anti-verrouillage qui protège le mauvais VLAN est pire
        qu'un refus, parce qu'il rassure."""
        v = self.sw.get("mgmt_vlan")
        try:
            v = int(v)
        except (TypeError, ValueError):
            return None
        return v if 1 <= v <= 4094 else None

    def _exige_mgmt_vlan(self, geste):
        """Le VLAN d'administration, ou un refus explicite nommant ce qui manque."""
        v = self._mgmt_vlan()
        if v is None:
            raise DriverError(
                "VLAN d'administration non renseigné sur ce switch : %s est refusé. "
                "Renseignez-le (Modifier le switch → VLAN d'administration) — sans lui, "
                "l'anti-verrouillage ne peut pas garantir que l'accès reste joignable." % geste)
        return v

    def set_trunk(self, name, vlan_ids, mode="strict", native=None):
        # Trunk SwOS = port MEMBRE (tagué) des VLAN choisis dans /vlan.b (mbr) + mode + receive
        # only-tagged dans /fwd.b. Le VLAN de MANAGEMENT est TOUJOURS inclus et non retirable
        # (anti-lockout). Recette validée en réel : strict + only-tagged ; le mgmt reste joignable
        # et les VLAN membres sont portés tagués jusqu'au réseau.
        idx = self._port_index(name)
        if idx < 0:
            raise DriverError(f"port inconnu : {name}")
        MODE = {"optional": 1, "enabled": 2, "strict": 3}.get(mode, 3)
        allowed = {int(v) for v in vlan_ids if str(v).strip() != ""}
        allowed.add(self._exige_mgmt_vlan("poser un trunk"))   # garde-fou : mgmt toujours membre
        for v in allowed:
            if not (1 <= v <= 4094):
                raise DriverError(f"VLAN hors plage : {v}")
        # 1) appartenance taguée (vlan.b)
        self._post_b("/vlan.b", self._vlanb_set_member(self._b_raw("/vlan.b"), idx, allowed))
        # 2) mode + receive (+ natif optionnel) (fwd.b)
        raw = self._b_raw("/fwd.b")
        raw = self._set_arr_elem(raw, "vlan", idx, MODE)    # mode (strict par défaut)
        raw = self._set_arr_elem(raw, "vlni", idx, 1)       # receive only-tagged
        if native:
            raw = self._set_arr_elem(raw, "dvid", idx, int(native))
        self._post_b("/fwd.b", raw)
        return {"name": name, "trunk": sorted(allowed), "mode": mode}

    # ── CRUD VLAN + dvid (pour l'application d'un profil de config) ──
    @staticmethod
    def _vlan_entries(raw):
        """Liste des entrées `{...}` du tableau /vlan.b (préserve le texte de chacune)."""
        return re.findall(r'\{[^{}]*\}', raw)

    def vlan_upsert(self, vid, name):
        """Crée le VLAN `vid` s'il n'existe pas (aucun membre), sinon le RENOMME.
        Les membres (`mbr`) d'un VLAN existant sont préservés. Édition chirurgicale du brut."""
        vid = int(vid)
        if not (1 <= vid <= 4094):
            raise DriverError(f"VLAN hors plage : {vid}")
        nmhex = (name or "").encode("utf-8").hex()
        entries = self._vlan_entries(self._b_raw("/vlan.b"))
        for i, e in enumerate(entries):
            m = re.search(r'vid:0x([0-9a-fA-F]+)', e)
            if m and int(m.group(1), 16) == vid:                       # existe → renommer
                entries[i] = re.sub(r"nm:'[0-9a-fA-F]*'", "nm:'" + nmhex + "'", e)
                self._post_b("/vlan.b", "[" + ",".join(entries) + "]")
                return {"vid": vid, "name": name, "created": False}
        # absent → créer (gabarit = 1ʳᵉ entrée existante, mbr remis à zéro)
        tmpl = entries[0] if entries else \
            "{nm:'',mbr:0x00000000,vid:0x0001,piso:0x01,lrn:0x01,mrr:0x00,igmp:0x00}"
        ne = re.sub(r"nm:'[0-9a-fA-F]*'", "nm:'" + nmhex + "'", tmpl)
        # Remise à zéro des membres, dans la FORME du gabarit. La regex ne reconnaissait que
        # le masque scalaire : sur un grand switch elle ne remplaçait rien et le VLAN neuf
        # héritait EN SILENCE des ports du premier VLAN de la table.
        def _mbr_zero(m):
            _, nmots = _mask_parse_raw(m.group(1))
            largeur = len(m.group(1)) - 2 if nmots <= 1 else 8
            return "mbr:" + _mask_fmt_raw(0, nmots, largeur)
        ne = re.sub(r'mbr:(' + _MASK_RAW + ')', _mbr_zero, ne)
        ne = re.sub(r'vid:0x[0-9a-fA-F]+', 'vid:0x%04x' % vid, ne)
        entries.append(ne)
        self._post_b("/vlan.b", "[" + ",".join(entries) + "]")
        return {"vid": vid, "name": name, "created": True}

    def vlan_remove(self, vid):
        """Supprime le VLAN `vid` de /vlan.b. REFUSE le VLAN de management (anti-lockout)."""
        vid = int(vid)
        if vid == self._exige_mgmt_vlan("retirer un VLAN"):
            raise DriverError(f"refus : VLAN {vid} = administration (anti-verrouillage)")
        entries = self._vlan_entries(self._b_raw("/vlan.b"))
        kept = [e for e in entries
                if not (re.search(r'vid:0x([0-9a-fA-F]+)', e)
                        and int(re.search(r'vid:0x([0-9a-fA-F]+)', e).group(1), 16) == vid)]
        if len(kept) == len(entries):
            return {"vid": vid, "removed": False}
        self._post_b("/vlan.b", "[" + ",".join(kept) + "]")
        return {"vid": vid, "removed": True}

    def apply_template(self, tpl, include_l3):
        """Applique un gabarit sur SwOS = CRÉATION des VLAN dans la table /vlan.b (vid + nom),
        via `vlan_upsert` (idempotent : crée s'il manque, renomme sinon — les membres sont
        préservés). SwOS est un switch **L2 pur** : pas de SVI ni d'@IP de VLAN, donc la partie
        L3 du gabarit (passerelle/préfixe) n'est PAS applicable et est ignorée (signalée).
        L'affectation des ports reste séparée (set_vlan/set_trunk), comme pour les autres drivers."""
        site = _site_of(self.sw)                  # valide le n° de site
        vlans = _resolve_vlans(tpl, site)
        errors = []
        for v in vlans:
            try:
                self.vlan_upsert(v["id"], v["name"])
            except DriverError as e:
                errors.append(f"vlan {v['id']} : {e}")
        res = {"ok": not errors, "applied": len(vlans) - len(errors), "errors": errors}
        if include_l3 and vlans:
            res["l3_skipped"] = "SwOS est L2 pur : aucune @IP/SVI de VLAN appliquée."
        return res

    # ── Point de restauration L2 : capture/réinjection des blobs .b (rollback SANS reboot) ──
    SNAP_BLOBS = ["/link.b", "/fwd.b", "/vlan.b"]

    def snapshot(self):
        """Capture l'état L2 restaurable = blobs .b BRUTS (link/fwd/vlan). Lecture seule, non-disruptif."""
        return {b: self._b_raw(b) for b in self.SNAP_BLOBS}

    def snapshot_restore(self, data):
        """Réinjecte les blobs .b capturés (re-POST) → restaure l'état L2 SANS redémarrage, sur le
        chemin d'écriture déjà éprouvé. N'écrit que les blobs présents dans le point de restauration."""
        n = 0
        for b in self.SNAP_BLOBS:
            raw = (data or {}).get(b)
            if raw is None:
                continue
            self._post_b(b, raw)
            n += 1
        return {"restored": n}

    # ── Snapshots de config : backup binaire SwOS (.swb), stocké dans l'outil ──
    def config_fetch(self):
        """Télécharge le backup binaire SwOS (GET /backup.swb). Renvoie les octets bruts."""
        try:
            r = requests.get(self.base + "/backup.swb", auth=self.auth, verify=self.verify, timeout=25)
        except requests.RequestException as e:
            raise DriverError(f"SwOS injoignable : {e}.")
        if r.status_code == 401:
            raise DriverError("Authentification refusée.")
        if r.status_code >= 400:
            raise DriverError(f"SwOS a répondu HTTP {r.status_code} sur /backup.swb.")
        return r.content

    # Backup SwOS = sections « nom.b:VALEUR » concaténées (vlan.b, link.b, fwd.b, sys.b, pwd.b…).
    # On REJOUE un sous-ensemble SÛR par re-POST (comme le rollback) : appliqué immédiatement, SANS
    # reboot. Exclus : pwd.b (identifiants), sys.b (IP/mgmt → anti-lockout), host.b (dynamique), etc.
    REPLAY_SECTIONS = ["vlan.b", "link.b", "fwd.b"]   # ordre : VLAN d'abord, puis ports/forwarding.

    @staticmethod
    def _parse_backup_sections(blob):
        """Découpe un backup SwOS en {nom.b: corps brut}. Les sections sont séparées par
        « ,nom.b: » au niveau supérieur (les valeurs sont des [..]/{..})."""
        t = blob.decode("latin-1") if isinstance(blob, (bytes, bytearray)) else blob
        marks = [(m.start(), m.group(1)) for m in re.finditer(r'([a-z!]+\.b):', t)]
        out = {}
        for i, (pos, name) in enumerate(marks):
            start = pos + len(name) + 1                       # après « nom.b: »
            end = marks[i + 1][0] if i + 1 < len(marks) else len(t)
            out[name] = t[start:end].rstrip().rstrip(",")     # retire la virgule de séparation
        return out

    def config_restore(self, blob):
        """Rappelle un backup SwOS en REJOUANT les sections .b sûres (POST), comme un rollback :
        appliqué IMMÉDIATEMENT, SANS redémarrage. (L'ancien ré-upload /backup.swb ne fonctionnait pas.)"""
        sections = self._parse_backup_sections(blob)
        done = []
        for name in self.REPLAY_SECTIONS:
            body = sections.get(name)
            if not body:
                continue
            self._post_b("/" + name, body)
            done.append(name)
        if not done:
            raise DriverError("backup illisible : aucune section .b connue (vlan/link/fwd).")
        return {"ok": True, "rebooting": False, "restored": done}

    def port_vlans(self):
        """{interface: {"pvid": n, "tagged": [vid…], "untagged": [vid…]}} — contrat commun au
        plan de ports, traduit depuis un modèle SwOS très différent de celui de RouterOS.

        RouterOS déclare l'appartenance PAR VLAN, avec deux listes séparées (tagged / untagged).
        SwOS n'a qu'un bit : le port est membre du VLAN, ou il ne l'est pas. Ce qui décide du
        marquage n'est pas le VLAN mais le PORT — `vlni=1` dans /fwd.b signifie « ne reçoit que
        du tagué », donc trunk ; sinon le port est en accès, non tagué sur son `dvid`.

        La traduction est donc : membre + vlni=1 → tagué ; membre + vlni=0 → non tagué sur le
        seul dvid. Elle perd une nuance que SwOS ne sait pas exprimer — un port ne peut pas être
        untagged sur un VLAN et tagué sur d'autres — mais c'est une limite de l'équipement, pas
        de la traduction."""
        link = self._b("/link.b")
        try:
            fwd = self._b("/fwd.b")
        except DriverError:
            fwd = {}
        # Les ports se nomment « PortN », comme dans `list_ports` — le libellé saisi par
        # l'exploitant vit dans `desc`, pas dans le nom. S'aligner sur le mauvais champ produit
        # deux jeux de clés qui ne se recoupent pas : le plan capturé et le diff lisent alors le
        # même équipement et se contredisent.
        n = len(link.get("spd") or []) or len(link.get("nm") or [])
        noms = [f"Port{i + 1}" for i in range(n)]
        dvid = fwd.get("dvid") or []
        vlni = fwd.get("vlni") or []
        membres = {}
        try:
            for e in self._b("/vlan.b") or []:
                if not (isinstance(e, dict) and isinstance(e.get("vid"), int)):
                    continue
                mbr = _mask_int(e.get("mbr") or 0)
                for i in range(mbr.bit_length()):
                    if mbr >> i & 1:
                        membres.setdefault(i, []).append(e["vid"])
        except DriverError:
            pass
        out = {}
        for i, nom in enumerate(noms):
            vids = sorted(membres.get(i) or [])
            pvid = int(dvid[i]) if i < len(dvid) and dvid[i] is not None else None
            # Même critère que `list_ports`, et pour la même raison : `vlni` ne vaut 1 que sur
            # les ports configurés PAR CET OUTIL. Un trunk posé à la main reste en `vlni=0` tout
            # en portant des dizaines de VLAN tagués — le reconnaître à sa seule APPARTENANCE
            # au-delà de son pvid est le seul critère fiable.
            porte_tague = any(v != pvid for v in vids)
            if (i < len(vlni) and int(vlni[i]) == 1) or porte_tague:
                out[nom] = {"pvid": pvid, "tagged": vids, "untagged": []}
            else:
                # Sur SwOS le `pvid` EST l'appartenance d'accès : l'équipement n'a pas de liste
                # « untagged » distincte, contrairement à RouterOS où le pvid seul ne fait rien
                # passer. Exiger ici un bit d'appartenance déclarerait non conforme tout port
                # d'accès du parc — un contresens né de la traduction, pas de l'équipement.
                out[nom] = {"pvid": pvid, "tagged": [], "untagged": [pvid] if pvid else []}
        return out

    def set_trunk_all(self, name, exclude=None, mode=None):
        """Trunk « tout ouvert » côté SwOS : membre de tous les VLAN DÉCLARÉS, moins les exclus.

        « Tout » n'a pas le même sens ici que sur RouterOS : la table SwOS ne connaît que les VLAN
        qu'on y a créés, il n'existe pas de plage 1-4094. Un trunk ouvert est donc membre de tout
        ce que le switch connaît — ce qui est la seule lecture possible, et la bonne."""
        exclus = {int(v) for v in (exclude or [])}
        vids = []
        for e in self._b("/vlan.b") or []:
            if isinstance(e, dict) and isinstance(e.get("vid"), int) and e["vid"] not in exclus:
                vids.append(e["vid"])
        if not vids:
            raise DriverError("aucun VLAN déclaré sur cet équipement : un trunk n'aurait rien "
                              "à transporter. Applique d'abord le gabarit VLAN.")
        return self.set_trunk(name, sorted(vids), mode or "strict", None)

    def read_l2_config(self):
        """Config SwOS (pas de CLI) : ports (nom/enabled/vlan) + table VLAN."""
        link = self._b("/link.b")
        try:
            fwd = self._b("/fwd.b")
        except DriverError:
            fwd = {}
        names = link.get("nm") or []
        en = link.get("en", 0)
        dvid = fwd.get("dvid") or []
        n = len(names) or len(link.get("spd") or [])
        ports = [{"port": f"Port{i + 1}",
                  "name": _swos_txt(names[i]) if i < len(names) else "",
                  "enabled": _bit(en, i),
                  "vlan": dvid[i] if i < len(dvid) else None} for i in range(n)]
        vlans = []
        try:
            for e in self._b("/vlan.b"):
                if isinstance(e, dict) and isinstance(e.get("vid"), int):
                    vlans.append({"vid": e["vid"], "name": _swos_txt(e.get("nm")) if e.get("nm") else ""})
        except DriverError:
            pass
        return {"vendor": self.VENDOR, "ports": ports, "vlans": vlans}

    def test(self):
        s = self._b("/sys.b")
        model = _swos_txt(s.get("brd"))
        ver = _swos_txt(s.get("ver"))
        ident = _swos_txt(s.get("id"))
        info = model or "SwOS"
        if ver:
            info += " · SwOS " + ver
        if ident:
            info += " (" + ident + ")"
        return {"ok": True, "info": info}

    # Table des libellés de vitesse SwOS : `spd` de /link.b est un INDEX dans ce
    # tableau (lu verbatim dans le JS de l'UI SwOS). Hors-borne (typ. 7) = pas de lien.
    _SPD = "10M 100M 1G 10G 5G 2.5G 40G".split(" ")

    @classmethod
    def _speed_options(cls, kind):
        """Débits proposables pour un port, du plus lent au plafond de son type.

        On s'arrête aux codes VÉRIFIÉS sur le parc : 0x00→10M, 0x01→100M, 0x02→1G, 0x03→10G,
        relevés en corrélant `spd` et le débit constaté sur 105 ports de sept switchs. La table
        `_SPD` en déclare d'autres (5G, 2,5G, 40G) que rien n'est venu confirmer ici ; les
        proposer serait parier sur un encodage qu'on n'a pas mesuré, pour un réglage dont
        l'erreur se paie par un lien mort."""
        plafond = cls.SPEED_MAX.get(kind, 2)
        return [{"value": str(c), "label": cls._SPD[c]} for c in range(plafond + 1)]

    @classmethod
    def _speed(cls, code):
        return cls._SPD[code] if isinstance(code, int) and 0 <= code < len(cls._SPD) else ""

    def list_ports(self, fresh=False):
        s = self._b("/sys.b")
        link = self._b("/link.b")
        try:
            fwd = self._b("/fwd.b")
        except DriverError:
            fwd = {}
        spd = link.get("spd") or []
        names = link.get("nm") or []
        dvid = fwd.get("dvid") or []
        vlni = fwd.get("vlni") or []          # receive mode : 1 = only-tagged
        # Appartenance TAGUÉE (bit `mbr` de /vlan.b), par port. Le `vlni` seul ne suffit pas à
        # reconnaître un trunk : il ne vaut 1 que sur les ports configurés PAR CET OUTIL
        # (set_trunk). Un trunk posé à la main — ou par un SwOS d'origine — reste en `vlni=0`
        # (« accepte tout ») tout en portant des dizaines de VLAN tagués. Les prendre pour des
        # ports d'accès n'est pas cosmétique : la matrice Ember+ épingle et VERROUILLE les
        # ports trunk pour qu'un contrôleur ne puisse pas les commuter. Non détecté, un uplink
        # devient commutable depuis le VSM — et le switch se coupe du réseau.
        tagged_of = {}
        try:
            for e in self._b("/vlan.b"):
                if not isinstance(e, dict) or not isinstance(e.get("vid"), int):
                    continue
                mbr = _mask_int(e.get("mbr") or 0)
                for i in range(mbr.bit_length()):     # borné par le masque lui-même : pas de
                    if mbr >> i & 1:                  # plafond à 32 ports (cf. _mask_int)
                        tagged_of.setdefault(i, set()).add(e["vid"])
        except DriverError:
            tagged_of = {}                    # table illisible → on retombe sur le seul vlni
        en, lnk = link.get("en", 0), link.get("lnk", 0)
        an = link.get("an", 0)
        # SwOS : le champ `sfp` de /link.b est le NOMBRE de ports SFP (pas un bitmask) ;
        # ce sont toujours les DERNIERS ports (ex. CRS326-24G-2S+ → sfp=2 = Port25/26).
        n_sfp = int(link.get("sfp", 0) or 0)
        n = len(spd) or len(names)
        ports = []
        for idx in range(n):
            up = _bit(lnk, idx)
            acc = dvid[idx] if idx < len(dvid) else None
            # Membre d'au moins un VLAN AUTRE que son VLAN d'accès ⇒ il porte du tagué.
            carries_tagged = bool(tagged_of.get(idx, set()) - ({acc} if acc else set()))
            ports.append({
                "name": f"Port{idx + 1}",
                "enabled": _bit(en, idx),
                "link": "up" if up else "down",
                "vlan": dvid[idx] if idx < len(dvid) else None,
                "desc": _swos_txt(names[idx]) if idx < len(names) else "",
                # `spd` = vitesse négociée (index), valide seulement lien up
                "speed": self._speed(spd[idx]) if (up and idx < len(spd)) else "",
                "uplink": False,
                "kind": "sfp" if idx >= n - n_sfp else "copper",
                # `an` dit qui négocie ; `spdc` ne compte que pour les autres.
                "auto_neg": _bit(an, idx),
                "speed_options": self._speed_options("sfp" if idx >= n - n_sfp else "copper"),
                "trunk": (idx < len(vlni) and int(vlni[idx]) == 1) or carries_tagged,
            })
        model = _swos_txt(s.get("brd")) or "SwOS"
        _ensure_model(model, self.VENDOR)      # auto-catalogue (idempotent) → mappable
        entry = _match_model(model)
        low, high = _group_labels(entry)
        return {"ports": ports, "model": model,
                "os_version": ("SwOS " + _swos_txt(s.get("ver"))) if s.get("ver") else "SwOS",
                "vendor": self.VENDOR, "capabilities": self.capabilities(),
                "model_key": (entry or {}).get("key"), "has_image": bool((entry or {}).get("image")),
                "low_label": low, "high_label": high,
                "port_blocks": (entry or {}).get("port_blocks") or [],
                "port_types": (entry or {}).get("port_types") or [],
                "poe_supported": False, "ptp_supported": False}

    def _port_index(self, name):
        m = re.search(r"(\d+)", name or "")
        return int(m.group(1)) - 1 if m else -1

    def port_rates(self, names):
        # Débit par delta des octets cumulés (/stats.b lu une fois pour toute la liste).
        host = self.sw.get("host", "")
        try:
            st = self._b("/stats.b")
        except DriverError:
            return {n: {"rx_bps": 0, "tx_bps": 0} for n in names}

        def a(key, idx):
            arr = st.get(key) or []
            return int(arr[idx]) if 0 <= idx < len(arr) else 0
        out = {}
        for n in names:
            idx = self._port_index(n)
            if idx < 0:
                out[n] = {"rx_bps": 0, "tx_bps": 0}
                continue
            rxb = a("rb", idx) + (a("rbh", idx) << 32)
            txb = a("tb", idx) + (a("tbh", idx) << 32)
            rx_bps, tx_bps = _swos_rate(host, idx, rxb, txb)
            out[n] = {"rx_bps": rx_bps, "tx_bps": tx_bps}
        return out

    def get_port_stats(self, name):
        idx = self._port_index(name)
        link = self._b("/link.b")
        st = self._b("/stats.b")

        def a(key):
            arr = st.get(key) or []
            return int(arr[idx]) if 0 <= idx < len(arr) else 0
        rx_bytes = a("rb") + (a("rbh") << 32)
        tx_bytes = a("tb") + (a("tbh") << 32)
        up = _bit(link.get("lnk", 0), idx)
        spd = link.get("spd") or []
        rx_bps, tx_bps = _swos_rate(self.sw.get("host", ""), idx, rx_bytes, tx_bytes)
        rate = {"rx_bps": rx_bps, "tx_bps": tx_bps,
                "speed": self._speed(spd[idx]) if (up and idx < len(spd)) else "",
                "duplex": "full" if _bit(link.get("dpx", 0), idx) else "",
                "state": "up" if up else "down"}
        stats = {
            "in": {"pkts": a("rtp"), "bytes": rx_bytes,
                   "ucast": a("rup") + (a("ruph") << 32), "mcast": a("rmp"), "bcast": a("rbp")},
            "out": {"pkts": a("ttp"), "bytes": tx_bytes,
                    "ucast": a("tup") + (a("tuph") << 32), "mcast": a("tmp"), "bcast": a("tbp")},
            "errors": {"crc": a("rfcs"), "runts": a("rr"), "overrun": a("rov"),
                       "in_err": a("rae"), "out_err": a("tec") + a("tcl") + a("tlc"),
                       "giants": a("rte"), "underrun": 0, "in_disc": 0, "out_disc": 0, "deferred": a("tdf")},
            "load": {}, "reset_cntr": 0, "cleared_since": ""}
        return {"rate": rate, "stats": stats, "transceiver": self._transceiver(idx, link)}

    def _transceiver(self, idx, link):
        """SFP/DOM via /sfp.b. Les ports SFP sont les K DERNIERS ports (K = taille des tableaux
        sfp.b), et les tableaux y sont dans cet ordre."""
        try:
            sfp = self._b("/sfp.b")
        except DriverError:
            return {"present": False}
        k = len(sfp.get("vnd") or [])
        n = len(link.get("spd") or [])
        if k == 0 or idx < n - k:
            return {"present": False}
        si = idx - (n - k)

        def g(key, default=""):
            arr = sfp.get(key) or []
            return arr[si] if si < len(arr) else default
        vnd = _swos_txt(g("vnd"))
        if not vnd and not _swos_txt(g("pnr")):
            return {"present": False}      # pas de module

        def dom(key, raw, unit, label, scale=1.0):
            v = g(raw, 0)
            try:
                v = float(v)
            except (TypeError, ValueError):
                return None
            if v in (0, 0xffffff80, -128):      # valeurs « absentes »
                return None
            return {"key": key, "label": label, "value": round(v * scale, 2), "unit": unit, "status": "ok"}
        doms = [d for d in [
            dom("temperature", "tmp", "°C", "Température"),
            dom("voltage", "vcc", "V", "Tension", 0.01),
            dom("tx_pwr", "tpw", "dBm", "Puissance Tx", 0.01),
            dom("rx_pwr", "rpw", "dBm", "Puissance Rx", 0.01),
        ] if d]
        x = {"present": True, "type": _swos_txt(g("typ")), "vendor": vnd,
             "part": _swos_txt(g("pnr")), "serial": _swos_txt(g("ser")),
             "rev": _swos_txt(g("rev"))}
        if doms:
            x["dom"] = doms
        return x

    def get_port_config(self, name):
        idx = self._port_index(name)
        link = self._b("/link.b")
        nm = (link.get("nm") or [])
        lines = [f"port: Port{idx + 1}",
                 f"name: {_swos_txt(nm[idx]) if idx < len(nm) else ''}",
                 f"enabled: {_bit(link.get('en', 0), idx)}",
                 f"link: {'up' if _bit(link.get('lnk', 0), idx) else 'down'}",
                 f"duplex: {'full' if _bit(link.get('dpx', 0), idx) else 'half/—'}"]
        return "\n".join(lines)

    def get_ptp(self):
        return {"supported": False, "clock": {}, "ports": []}

    def get_poe(self):
        return {"supported": False, "ports": []}

    def list_vlans(self):
        """Base VLAN réelle depuis /vlan.b (vid + nom + ports membres 1-based) →
        [{vid, name, members}]. `members` sert à pré-cocher les VLAN d'un port en trunk."""
        out = []
        try:
            for e in self._b("/vlan.b"):
                if isinstance(e, dict) and isinstance(e.get("vid"), int):
                    mbr = _mask_int(e.get("mbr") or 0)
                    out.append({"vid": e["vid"],
                                "name": _swos_txt(e.get("nm")) if e.get("nm") else "",
                                # Bornes prises sur le masque : `range(32)` amputait les
                                # appartenances des ports 33+ d'un grand switch.
                                "members": [i + 1 for i in range(mbr.bit_length())
                                            if mbr & (1 << i)]})
        except DriverError:
            pass
        return out

    def discover_neighbors(self):
        return []     # SwOS n'expose pas de LLDP exploitable simplement (table d'@MAC seulement)

    def mac_table(self):
        """Table d'@MAC apprises (FDB) SwOS via /host.b → [{mac, port, vlan}]. Best-effort : n'émet
        une entrée que si une @MAC 12-hex valide est reconnue (sinon ignorée) → jamais de bruit.
        Format d'élément à confirmer sur une table peuplée (celle du switch d'essai était vide)."""
        try:
            rows = self._b("/host.b")
        except DriverError:
            return []
        out = []
        for r in (rows or []):
            if not isinstance(r, dict):
                continue
            mac = ""
            for k in ("adr", "mac", "hw", "addr"):
                v = r.get(k)
                if isinstance(v, str):
                    h = v.lower().replace("0x", "")
                    if len(h) == 12 and all(c in "0123456789abcdef" for c in h):
                        mac = _swos_mac(h)
                        break
            if not mac:
                continue
            pidx = next((r[k] for k in ("prt", "port", "p") if isinstance(r.get(k), int)), None)
            out.append({"mac": mac, "port": ("Port%d" % (pidx + 1)) if isinstance(pidx, int) else "",
                        "vlan": r.get("vid") if isinstance(r.get("vid"), int) else None, "dynamic": True})
        return out

    def _ro(self, *a, **k):
        raise DriverError("Action non disponible sur SwOS (lecture seule dans cet outil).")
    run_cli = clear_counters = _ro                  # CLI/compteurs : encore lecture seule
    set_port_ptp = set_port_ptp_cfg = _ro


