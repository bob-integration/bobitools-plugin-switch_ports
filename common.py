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

# === Socle partagé entre drivers (extrait verbatim de server.py) ===

DATA_DIR = os.environ.get("DATA_DIR", "/data")
STORE = os.path.join(DATA_DIR, "switches.json")
MODELS_FILE = os.path.join(DATA_DIR, "models.json")
MODELS_DIR = os.path.join(DATA_DIR, "models")
TEMPLATES_FILE = os.path.join(DATA_DIR, "templates.json")
LINKS_FILE = os.path.join(DATA_DIR, "links.json")
NETBOX_FILE = os.path.join(DATA_DIR, "netbox.json")
CONFIGS_FILE = os.path.join(DATA_DIR, "configs.json")   # métadonnées des snapshots de config
CONFIGS_DIR = os.path.join(DATA_DIR, "configs")         # blobs SwOS (.swb)
PROFILES_FILE = os.path.join(DATA_DIR, "config_profiles.json")   # profils L2 portables (commandes)
RESTOREPOINTS_FILE = os.path.join(DATA_DIR, "restore_points.json")   # points de restauration (blobs .b, rollback sans reboot)
EVENTS_FILE = os.path.join(DATA_DIR, "events.json")   # journal d'événements de supervision (transitions, seuils)
MONITORS_FILE = os.path.join(DATA_DIR, "monitors.json")   # moniteurs opt-in (port/métrique/seuil) — supervision niveau 2
ALERTS_FILE = os.path.join(DATA_DIR, "alerts.json")   # config des alertes e-mail (opt-in) — supervision → service Mail
# Binaires de la version terrain, déposés par un opérateur depuis l'UI. Ils vivent dans le
# VOLUME (comme l'inventaire) et non dans l'image : ils survivent donc aux redéploiements, et
# ne gonflent pas une image qu'on reconstruit à chaque version.
TERRAIN_DIR = os.path.join(DATA_DIR, "terrain")
TERRAIN_INDEX = os.path.join(DATA_DIR, "terrain.json")   # métadonnées des binaires déposés
PORTPLANS_FILE = os.path.join(DATA_DIR, "port_plans.json")   # plans de ports par USAGE (rôle par position)
_lock = threading.Lock()

# Catalogue par défaut (semé au 1er accès). `key` = sous-chaîne cherchée dans le modèle
# remonté par le switch. Deux groupes de ports par CLASSE DE DÉBIT (pas « uplink ») :
#   bas  = ports 1 .. access_max          (libellé low_label, ex. 10/25G)
#   haut = ports access_max+1 .. uplink_max (libellé high_label, ex. 100G)
DEFAULT_LOW_LABEL = "10/25G"
DEFAULT_HIGH_LABEL = "100G"
_DEFAULT_MODELS = [
    {"key": "93240YC-FX2", "label": "Nexus 93240YC-FX2", "vendor": "cisco_nxos", "access_max": 48, "uplink_max": 60,
     "low_label": "10/25G", "high_label": "100G", "image": None,
     "port_blocks": [
         {"first": 1, "last": 48, "rows": 2, "cols": 24, "order": "col", "x": 0.035, "y": 0.32, "w": 0.60, "h": 0.40},
         {"first": 49, "last": 60, "rows": 2, "cols": 6, "order": "col", "x": 0.655, "y": 0.32, "w": 0.205, "h": 0.40}]},
    {"key": "93180YC",     "label": "Nexus 93180YC (EX/FX)", "vendor": "cisco_nxos", "access_max": 48, "uplink_max": 54,
     "low_label": "10/25G", "high_label": "100G", "image": None,
     "port_blocks": [
         {"first": 1, "last": 48, "rows": 2, "cols": 24, "order": "col", "x": 0.04, "y": 0.36, "w": 0.585, "h": 0.36},
         {"first": 49, "last": 54, "rows": 2, "cols": 3, "order": "col", "x": 0.66, "y": 0.36, "w": 0.115, "h": 0.36}]},
    {"key": "93108TC",     "label": "Nexus 93108TC", "vendor": "cisco_nxos", "access_max": 48, "uplink_max": 54,
     "low_label": "1/10G", "high_label": "100G", "image": None, "port_blocks": []},
    {"key": "9336C",       "label": "Nexus 9336C-FX2", "vendor": "cisco_nxos", "access_max": 0, "uplink_max": 36,
     "low_label": "", "high_label": "100G", "image": None,
     "port_blocks": [
         {"first": 1, "last": 36, "rows": 2, "cols": 18, "order": "col", "x": 0.03, "y": 0.30, "w": 0.80, "h": 0.46}]},
]
def _group_labels(entry):
    """(low_label, high_label) d'un modèle ; défaut si absent (mais "" explicite respecté)."""
    e = entry or {}
    low = e.get("low_label")
    low = DEFAULT_LOW_LABEL if low is None else low
    return low, (e.get("high_label") or DEFAULT_HIGH_LABEL)


# ─── Gabarits de configuration (VLAN/passerelles + CLI brut) ─────────────────
# Le plan d'adressage est une DONNÉE DE L'INSTALLATION, pas du code : le gabarit porte son
# préfixe (`net_prefix`, 1ᵉʳ octet), le switch son n° de site (2ᵉ octet), le VID fournit le
# 3ᵉ et `gw_host` le 4ᵉ. Rien n'est supposé ici — un dépôt de code n'a pas à décrire le
# découpage réseau de celui qui l'installe, ni à révéler quel VLAN porte l'administration.
def _resolve_vlans(tpl, site):
    """Déplie la liste de VLAN du gabarit pour un site donné (adresses résolues).

    Deux cas rendent un VLAN NON adressable, et tous deux le laissent CRÉÉ sans passerelle
    (`gw`/`cidr` à None) plutôt que de fabriquer une adresse que l'équipement refusera :

      • `net_prefix` absent du gabarit — l'installation n'a pas déclaré son plan d'adressage,
        donc il n'y a aucune adresse à déduire. On ne devine pas : une valeur par défaut
        câblée ici vaudrait pour un parc et serait fausse partout ailleurs.
      • VID supérieur à 255 — le 3ᵉ octet déborderait. Cas réel, pas une curiosité : un VLAN
        au-delà de 255 dans un gabarit produisait une erreur à chaque application, et le
        rapport annonçait un échec pour un gabarit par ailleurs correctement posé.

    Le VLAN reste CRÉÉ (il est commutable, c'est ce qu'on lui demande) ; il n'a simplement pas
    d'adresse de passerelle sur ce plan d'adressage."""
    gw = int(tpl.get("gw_host") or 254)
    mask = int(tpl.get("mask") or 24)
    prefixe = tpl.get("net_prefix")
    try:
        prefixe = int(prefixe)
        if not 0 <= prefixe <= 255:
            prefixe = None
    except (TypeError, ValueError):
        prefixe = None
    out = []
    for v in (tpl.get("vlans") or []):
        try:
            vid = int(v["id"])
        except (KeyError, ValueError, TypeError):
            continue
        adressable = prefixe is not None and 1 <= vid <= 255
        out.append({"id": vid, "name": (v.get("name") or f"VLAN{vid}").strip(),
                    "gw": f"{prefixe}.{site}.{vid}.{gw}" if adressable else None,
                    "cidr": f"{prefixe}.{site}.{vid}.{gw}/{mask}" if adressable else None})
    return out


def _masque_de(prefixe):
    """24 → « 255.255.255.0 ». IOS veut le masque pointé là où NX-OS accepte le /24."""
    p = int(prefixe)
    if not 0 <= p <= 32:
        raise DriverError("préfixe hors bornes (0 à 32)")
    v = (0xFFFFFFFF << (32 - p)) & 0xFFFFFFFF
    return ".".join(str((v >> d) & 255) for d in (24, 16, 8, 0))


def _subst(text, site):
    return (text or "").replace("{{site}}", str(site))


def _save_models(models):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = MODELS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(models, f, ensure_ascii=False, indent=2)
    os.replace(tmp, MODELS_FILE)


def _migrate_models(models):
    """Complète les entrées existantes avec les blocs de mapping par défaut (clé connue)
    si elles n'en ont pas encore. Retourne True si quelque chose a changé."""
    defaults = {m["key"]: m for m in _DEFAULT_MODELS}
    changed = False
    for e in models:
        if "port_blocks" not in e:
            d = defaults.get(e.get("key"))
            e["port_blocks"] = [dict(b) for b in d["port_blocks"]] if (d and d.get("port_blocks")) else []
            changed = True
        if "vendor" not in e:                  # rétro-remplissage de la marque
            d = defaults.get(e.get("key"))
            e["vendor"] = (d or {}).get("vendor", "")
            changed = True
    return changed


def _load_models():
    try:
        with open(MODELS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            if isinstance(d, list):
                if _migrate_models(d):
                    _save_models(d)
                return d
    except (FileNotFoundError, ValueError):
        pass
    _save_models(_DEFAULT_MODELS)          # semis au premier accès
    return [dict(m) for m in _DEFAULT_MODELS]


def _match_model(model_str, models=None):
    """Entrée de catalogue dont la `key` apparaît dans le modèle remonté par le switch."""
    if models is None:
        models = _load_models()
    m = (model_str or "").upper()
    for e in models:
        key = (e.get("key") or "").upper()
        if key and key in m:
            return e
    return None


def faceplate_for(model_str):
    """(access_max, uplink_max, entry) pour un modèle, via le catalogue ; None si inconnu."""
    e = _match_model(model_str)
    if e and e.get("uplink_max"):
        return int(e.get("access_max") or 0), int(e["uplink_max"]), e
    return None


def _ensure_model(model_str, vendor=None, port_count=0):
    """Auto-enregistre un modèle inconnu dans le catalogue (clé = modèle remonté par le switch),
    pour qu'il apparaisse dans le gestionnaire de modèles et soit mappable (ports + photo).
    Entrée « brouillon » : disposition vide, pas d'image, et `uplink_max=0` → le faceplate
    reste sur l'heuristique tant que l'utilisateur n'a pas mappé (aucune régression).
    Idempotent : renvoie l'entrée existante si déjà présente/reconnue. Renvoie l'entrée."""
    model_str = (model_str or "").strip()
    if not model_str:
        return None
    with _lock:
        models = _load_models()
        e = _match_model(model_str, models)
        if e:
            return e
        entry = {
            "key": model_str, "label": model_str,
            "access_max": int(port_count or 0), "uplink_max": 0,
            "low_label": DEFAULT_LOW_LABEL, "high_label": DEFAULT_HIGH_LABEL,
            "image": None, "port_blocks": [],
            "auto": True, "vendor": vendor or "",
        }
        models.append(entry)
        _save_models(models)
    _static_invalidate_all()
    return entry


# ─── Drivers ────────────────────────────────────────────────

# Commandes d'activation de la NX-API (sans licence) — proposées à l'utilisateur quand la
# connexion échoue (cas le plus fréquent : `feature nxapi` jamais activé sur le switch).
NXAPI_COMMANDS = ["configure terminal", "feature nxapi", "nxapi https port 443", "end"]
NXAPI_HINT = ("La NX-API ne répond pas. Si elle n'est pas encore activée, tapez ceci "
              "sur le switch (aucune licence requise), puis réessayez :")


class DriverError(Exception):
    """Erreur de pilote. Peut porter un `hint` + une liste de `commands` à afficher dans
    l'UI (ex. activer la NX-API)."""
    def __init__(self, message, hint=None, commands=None):
        super().__init__(message)
        self.hint = hint
        self.commands = commands or []


def _norm_if(n):
    """Nom d'interface canonique (forme longue). NX-OS mélange 'Eth1/1' et 'Ethernet1/1'
    selon la commande ; on normalise pour pouvoir croiser brief / running-config / ports."""
    n = (n or "").strip()
    m = re.match(r"(?i)^(eth(?:ernet)?|po(?:rt-channel)?|mgmt|lo(?:opback)?|vlan)\s*([\d/.]+)$", n)
    if not m:
        return n
    base = {"eth": "Ethernet", "ethernet": "Ethernet", "po": "port-channel",
            "port-channel": "port-channel", "mgmt": "mgmt", "lo": "loopback",
            "loopback": "loopback", "vlan": "Vlan"}[m.group(1).lower()]
    return base + m.group(2)

# ─── Adresse de management : validation et conversions ──────────────────────
# Changer l'adresse d'administration d'un équipement qu'on administre PAR cette adresse coupe
# la session au moment même de l'écriture. Tout le soin est donc en amont : ce qui n'a pas été
# validé avant ne pourra plus l'être après, et il ne restera que la console.
def _ip_valide(a):
    """Adresse IPv4 pointée → quadruplet d'octets, ou None."""
    parts = str(a or "").strip().split(".")
    if len(parts) != 4:
        return None
    out = []
    for x in parts:
        if not x.isdigit() or not (0 <= int(x) <= 255) or (len(x) > 1 and x[0] == "0"):
            return None
        out.append(int(x))
    return out


def _ip_int(a):
    """Adresse → entier 32 bits (gros-boutien, l'ordre naturel de lecture)."""
    o = _ip_valide(a)
    return None if o is None else (o[0] << 24) | (o[1] << 16) | (o[2] << 8) | o[3]


def _meme_reseau(a, b, prefixe):
    """Vrai si les deux adresses partagent le même réseau pour ce préfixe. Sert au garde-fou
    principal : une passerelle hors du sous-réseau de la nouvelle adresse rend l'équipement
    injoignable dès qu'on sort de son propre réseau — et on ne s'en aperçoit qu'après."""
    ia, ib = _ip_int(a), _ip_int(b)
    if ia is None or ib is None or not (0 < int(prefixe) <= 32):
        return False
    masque = (0xFFFFFFFF << (32 - int(prefixe))) & 0xFFFFFFFF
    return (ia & masque) == (ib & masque)


def _ip_swos(a):
    """Adresse → entier SwOS. SwOS stocke l'adresse en PETIT-BOUTIEN : « 192.0.2.11 » s'y écrit
    `0x0B63010A`, soit les octets à l'envers. Mesuré sur un CRS354 en SwOS 2.18."""
    o = _ip_valide(a)
    return None if o is None else (o[3] << 24) | (o[2] << 16) | (o[1] << 8) | o[0]


def _iface_kind(name):
    """Classe physique d'un port d'après son nom (RouterOS) : 'sfp' si optique (sfp/sfpplus/
    qsfp/combo), sinon 'copper'. (SwOS n'utilise pas ça : il a un bitmask sfp.)"""
    n = (name or "").lower()
    return "sfp" if any(x in n for x in ("sfp", "qsfp", "combo")) else "copper"


# ─── Type et numéro d'un port, pour le nommage SW-P-08 ───────────────────────
# Le contrôleur n'affiche que DOUZE caractères par signal et tronque sans prévenir : le libellé
# d'un port se réduit donc à « Type-numéro » (« Eth-48 », « SFP-1 »), le reste du budget allant
# au code du switch. Encore faut-il extraire ces deux valeurs de noms qui n'ont aucune
# convention commune d'un constructeur à l'autre :
#
#   RouterOS   ether1 · sfp+1 - WAN · sfp28-1 · sfp1-Trunk    type dans le nom, plus du texte
#                                                             libre saisi par l'exploitant
#   NX-OS      Ethernet1/1                                    type dans le nom, numéro composé
#   SwOS       Port1 … Port60                                 AUCUN type dans le nom
#
# Deux règles en découlent. Le NUMÉRO est le dernier nombre de l'identifiant, une fois le texte
# libre retiré : « sfp28-1 » désigne le port 1 d'un groupe SFP28, pas le port 28, et
# « sfp+12 - Switch Baie 1 » se terminerait sinon sur le 1 de « Baie 1 ». Le TYPE vient du nom
# quand il y est, sinon de la classe physique — qui distingue le cuivre de l'optique mais PAS
# le SFP+ du QSFP, information que SwOS ne donne pas et que le catalogue de modèles doit alors
# porter à la main.
# ⚠ L'ORDRE COMPTE : les préfixes sont essayés dans cet ordre et le premier gagne, donc le plus
# spécifique doit venir en tête (« sfp28 » avant « sfp », sinon tout tombe dans « SFP »).
# Et les familles optiques doivent rester DISTINGUÉES, pas réduites à un « SFP » commun : sur un
# CCR2004, « sfp+1…12 » et « sfp28-1…2 » repartent chacune à 1 — les confondre produisait deux
# ports nommés « SFP-1 » sur le même switch, donc deux destinations indiscernables au contrôleur.
_TYPE_PREFIXES = (("qsfp", "QSFP"), ("sfp28", "S28"), ("sfpplus", "SFP"), ("sfp", "SFP"),
                  # Noms longs Cisco IOS : la famille 10G+ est une cage optique, et doit se
                  # DISTINGUER du cuivre (« Gi1/0/1 » et « Te1/1/1 » valent tous deux 1).
                  ("hundredgig", "QSFP"), ("fortygigabitethernet", "QSFP"),
                  ("twentyfivegig", "S28"), ("tengigabitethernet", "SFP"),
                  ("twogigabitethernet", "Eth"), ("fivegigabitethernet", "Eth"),
                  ("gigabitethernet", "Eth"), ("fastethernet", "Eth"),
                  ("ethernet", "Eth"), ("ether", "Eth"), ("eth", "Eth"),
                  ("xe", "Eth"), ("te", "Eth"), ("gi", "Eth"))


def _port_type_num(name, kind=None, position=None):
    """(type, numéro) d'un port : « Eth » / « SFP » / « QSFP », et son numéro d'étiquette.

    Le numéro est celui de la FAMILLE, pas la position absolue sur le châssis — parce que c'est
    ainsi que les équipements eux-mêmes numérotent, et donc ce que l'exploitant lit sur la face
    avant. Relevé sur le parc :

        RouterOS   ether1…24, puis sfp-sfpplus1…4     chaque famille repart à 1
                   sfp+1…12,  puis sfp28-1, sfp28-2   idem
        NX-OS      Ethernet1/1 … 1/54                 une seule série
        SwOS       Port1 … Port60                     une seule série, aucun type

    Quand le nom PORTE son numéro, on le lit tel quel : c'est la vérité de l'équipement. Le
    dernier nombre de l'identifiant, une fois le texte libre retiré — « sfp28-1 » est le port 1
    d'un groupe SFP28, pas le port 28, et « sfp+12 - Switch Baie 1 » se terminerait sinon sur
    le 1 de « Baie 1 ». Quand il ne le porte pas (SwOS), l'appelant fournit le rang dans la
    famille via `position` : lui seul connaît le découpage du châssis."""
    ident = (name or "").split(" ")[0]            # coupe le texte libre après une espace
    # La tête inclut les CHIFFRES COLLÉS au préfixe : « sfp28-1 » est un port SFP28, pas un SFP+.
    # Sans eux, `[A-Za-z+]+` s'arrêtait à « sfp » et les deux familles optiques d'un CCR2004 se
    # retrouvaient sous le même nom. Le séparateur (« - » ou « + ») borne la famille ; ce qui
    # suit est le numéro.
    tete = re.match(r"[A-Za-z]+\d*", ident)
    type_ = None
    if tete:
        t = tete.group(0).lower().replace("+", "plus")
        for prefixe, libelle in _TYPE_PREFIXES:
            if t.startswith(prefixe):
                type_ = libelle
                break
    porte_son_type = type_ is not None
    if type_ is None:                              # « PortN » et consorts : le média tranche
        type_ = "SFP" if (kind or "") == "sfp" else "Eth"
    nombres = re.findall(r"\d+", ident)
    if porte_son_type and nombres:
        num = int(nombres[-1])                     # l'équipement numérote déjà par famille
    else:
        num = position if position else (int(nombres[-1]) if nombres else 0)
    return type_, num



def _site_of(sw):
    """N° de site (2ᵉ octet) du switch ; lève DriverError si absent/invalide."""
    s = sw.get("site")
    try:
        si = int(s)
    except (TypeError, ValueError):
        raise DriverError("N° de site non renseigné (Modifier le switch → N° de site).")
    if not (0 <= si <= 255):
        raise DriverError("N° de site invalide (0-255).")
    return si


def _csv(s):
    """« a,b,c » → ['a','b','c'] trié (comparaison stable)."""
    return sorted([x for x in str(s or "").split(",") if x])


# ─── Réglage de l'horloge du switch (local / NTP / PTP) ───────────────────────
# La séquence de commandes produite ici est à la fois AFFICHÉE (aperçu) et EXÉCUTÉE
# (via run_cli, comme l'onglet CLI) : WYSIWYG, l'opérateur voit exactement ce qui part.
_CLOCK_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                 "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _clock_tz_lines(tz, dialecte="nxos"):
    """Lignes de config du fuseau + heure d'été, COMMUNES aux 3 modes (un switch n'a qu'un
    fuseau). tz = {name, offset_h, offset_m, dst, dst_name}. [] si aucun fuseau demandé.
    Le preset d'heure d'été suit la règle UE (dernier dim. de mars 02:00 → dernier dim.
    d'octobre 03:00, +60 min) ; `no clock summer-time` la retire si décochée."""
    name = (tz.get("name") or "").strip()
    if not name:
        return []
    try:
        oh = int(tz.get("offset_h") or 0)
        om = int(tz.get("offset_m") or 0)
    except (TypeError, ValueError):
        raise DriverError("Décalage de fuseau invalide (heures/minutes entières attendues).")
    lines = [f"clock timezone {name} {oh} {om}"]
    if tz.get("dst"):
        dn = (tz.get("dst_name") or (name + "S")).strip()
        if dialecte == "ios":       # IOS : « recurring last », NX-OS : semaine « 5 »
            lines.append(f"clock summer-time {dn} recurring last Sun Mar 2:00 last Sun Oct 3:00 60")
        else:
            lines.append(f"clock summer-time {dn} 5 Sun Mar 02:00 5 Sun Oct 03:00 60")
    else:
        lines.append("no clock summer-time")
    return lines


def build_clock_commands(mode, params, dialecte="nxos"):
    """Séquence EXACTE de commandes NX-OS pour régler l'horloge, selon le mode :
      - local : fuseau (config) puis `clock set …` (EXEC, hors config) ;
      - ntp   : fuseau + `ntp server … use-vrf …` (+ source-interface / prefer) ;
      - ptp   : PTP ne règle PAS l'horloge système (il discipline l'horloge PTP du fabric
                média) ; seul le fuseau système est pertinent ici.
    Lève DriverError si un paramètre requis manque/est invalide."""
    params = params or {}
    tz_lines = _clock_tz_lines(params.get("timezone") or {}, dialecte)
    if mode == "local":
        dt = (params.get("datetime") or "").strip()
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?$", dt)
        if not m:
            raise DriverError("Date/heure locale invalide (format attendu AAAA-MM-JJ HH:MM[:SS]).")
        y, mo, d = m.group(1), int(m.group(2)), m.group(3)
        hh, mm, ss = m.group(4), m.group(5), (m.group(6) or "00")
        if not (1 <= mo <= 12):
            raise DriverError("Mois invalide (01-12).")
        cmds = []
        if tz_lines:
            cmds += ["configure terminal", *tz_lines, "end"]
        cmds.append(f"clock set {hh}:{mm}:{ss} {d} {_CLOCK_MONTHS[mo - 1]} {y}")   # EXEC
        return cmds
    if mode == "ntp":
        server = (params.get("server") or "").strip()
        if not server:
            raise DriverError("Serveur NTP requis (IP ou nom d'hôte).")
        cfg = list(tz_lines)
        vrf = (params.get("vrf") or "").strip()
        if dialecte == "ios":       # IOS : la VRF PRÉCÈDE l'adresse (`ntp server vrf X a.b.c.d`)
            line = f"ntp server vrf {vrf} {server}" if vrf else f"ntp server {server}"
        else:
            line = f"ntp server {server}"
            if vrf:
                line += f" use-vrf {vrf}"
        if params.get("prefer"):
            line += " prefer"
        cfg.append(line)
        src = (params.get("source_interface") or "").strip()
        if src:
            cfg.append(f"ntp source {src}" if dialecte == "ios" else f"ntp source-interface {src}")
        return ["configure terminal", *cfg, "end"]
    if mode == "ptp":
        if tz_lines:
            return ["configure terminal", *tz_lines, "end"]
        return []
    raise DriverError(f"Mode d'horloge inconnu : « {mode} ».")


# ─── Cache du STATIQUE par switch (modèle, capacités) — partagé drivers + Handler ───
# _ensure_model l'invalide (ajout au catalogue) et NxapiDriver l'utilise → doit vivre ici.
_STATIC = {}               # sid -> {"data": {...}, "ts": epoch}
_STATIC_LOCK = threading.Lock()
_STATIC_TTL = 300          # re-sonde au plus toutes les 5 min (sécurité)


def _static_invalidate(sid):
    with _STATIC_LOCK:
        _STATIC.pop(sid, None)


def _static_invalidate_all():
    with _STATIC_LOCK:
        _STATIC.clear()


__all__ = ['DATA_DIR', 'STORE', 'MODELS_FILE', 'MODELS_DIR', 'TEMPLATES_FILE', 'LINKS_FILE', 'NETBOX_FILE', 'CONFIGS_FILE', 'CONFIGS_DIR', 'PROFILES_FILE', 'RESTOREPOINTS_FILE', 'EVENTS_FILE', 'MONITORS_FILE', 'ALERTS_FILE', 'TERRAIN_DIR', 'TERRAIN_INDEX', 'PORTPLANS_FILE', '_lock', 'DEFAULT_LOW_LABEL', 'DEFAULT_HIGH_LABEL', '_DEFAULT_MODELS', '_group_labels', '_resolve_vlans', '_masque_de', '_subst', '_save_models', '_migrate_models', '_load_models', '_match_model', 'faceplate_for', '_ensure_model', 'DriverError', '_norm_if', '_iface_kind', '_port_type_num', '_ip_valide', '_ip_int', '_meme_reseau', '_ip_swos', '_site_of', '_csv', 'build_clock_commands', '_clock_tz_lines', '_STATIC', '_STATIC_LOCK', '_STATIC_TTL', '_static_invalidate', '_static_invalidate_all']
