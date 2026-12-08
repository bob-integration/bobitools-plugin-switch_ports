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
  POST   /switches/<id>/ports/speed     -> {port, auto, speed}  (capacité "speed")
  POST   /switches/<id>/ports/vlan      -> {port, vlan}
  GET    /switches/<id>/ptp             -> {supported, clock, ports}
  POST   /switches/<id>/ptp/port        -> {port, enabled}
  GET    /switches/<id>/clock           -> {supported, time, timezone, ntp_servers, ntp_source, peers}
  POST   /switches/<id>/clock/preview   -> {commands}                       (aperçu sec, sans exécution)
  POST   /switches/<id>/clock/apply     -> {ok, commands, output}           (mode ∈ local|ntp|ptp)
  GET    /switches/<id>/poe             -> {supported, ports}
"""
import base64
import errno
import hashlib
import json
import os
import re
import socket
import subprocess
import threading
import time
import unicodedata
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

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

# Version de l'outil, lue dans le manifeste : elle accompagne un binaire terrain déposé, pour
# qu'on voie qu'un exécutable d'il y a trois versions ne porte plus les correctifs récents.
# Absente du conteneur (le manifeste n'y est pas copié) → « ? », ce qui est honnête.
def _plugin_version():
    for base in (os.path.dirname(os.path.abspath(__file__)), "/app"):
        try:
            with open(os.path.join(base, "plugin.json"), encoding="utf-8") as f:
                return json.load(f).get("version") or "?"
        except (OSError, ValueError):
            continue
    return os.environ.get("PLUGIN_VERSION", "?")


PLUGIN_VERSION = _plugin_version()
from drivers import _driver, transport_inconnu, SimDriver, NxapiDriver, RouterosDriver, SwosDriver, CatalystDriver
from drivers.catalyst import _ssh_drop
from drivers.snmp import SnmpDriver, snmp_joignable, snmp_oublier
import recette




def _save_templates(tpls):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = TEMPLATES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(tpls, f, ensure_ascii=False, indent=2)
    os.replace(tmp, TEMPLATES_FILE)


def _load_templates():
    try:
        with open(TEMPLATES_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except (FileNotFoundError, ValueError):
        return []


def _render_cisco(tpl, site, include_l3):
    vlans = _resolve_vlans(tpl, site)
    lines = []
    if include_l3 and vlans:
        lines.append("feature interface-vlan")
    for v in vlans:
        lines.append(f"vlan {v['id']}")
        lines.append(f"  name {v['name']}")
    if include_l3:
        for v in vlans:
            lines.append(f"interface Vlan{v['id']}")
            lines.append(f"  ip address {v['cidr']}")
            lines.append("  no shutdown")
    raw = (tpl.get("raw_cli") or {}).get("cisco_nxos") or ""
    if raw.strip():
        lines.append("! --- CLI personnalisé ---")
        lines += _subst(raw, site).splitlines()
    return "\n".join(lines)


def _render_ios(tpl, site, include_l3):
    """Aperçu IOS. Deux écarts avec NX-OS : `ip routing` au lieu de `feature interface-vlan`
    (c'est lui qui fait ROUTER les SVI — écrit en clair pour que l'exploitant le voie partir),
    et le masque pointé, qu'IOS exige là où NX-OS accepte le /24."""
    vlans = _resolve_vlans(tpl, site)
    masque = _masque_de(int(tpl.get("mask") or 24))
    lines = []
    if include_l3 and vlans:
        lines.append("ip routing")
    for v in vlans:
        lines.append(f"vlan {v['id']}")
        lines.append(f" name {v['name']}")
    if include_l3:
        for v in vlans:
            if not v.get("cidr"):
                continue
            lines.append(f"interface Vlan{v['id']}")
            lines.append(f" ip address {v['gw']} {masque}")
            lines.append(" no shutdown")
    raw = (tpl.get("raw_cli") or {}).get("cisco_ios") or ""
    if raw.strip():
        lines.append("! --- CLI personnalisé ---")
        lines += _subst(raw, site).splitlines()
    return "\n".join(lines)


def _render_ros(tpl, site, include_l3, bridge="bridge"):
    vlans = _resolve_vlans(tpl, site)
    lines = []
    for v in vlans:
        lines.append(f'/interface vlan add name=vlan{v["id"]} vlan-id={v["id"]} '
                     f'interface={bridge} comment="{v["name"]}"')
    if include_l3:
        for v in vlans:
            # Pas d'adresse pour un VID > 255 : le plan de l'installation n'en produit pas
            # (cf. `_resolve_vlans`). Écrire « ⟨octet⟩.⟨site⟩.666.254 » ferait échouer la ligne.
            if v.get("cidr"):
                lines.append(f'/ip address add address={v["cidr"]} interface=vlan{v["id"]}')
    raw = (tpl.get("raw_cli") or {}).get("mikrotik_ros") or ""
    if raw.strip():
        lines.append("# --- CLI personnalisé (non appliqué via REST) ---")
        lines += _subst(raw, site).splitlines()
    return "\n".join(lines)


def _render_swos(tpl, site, include_l3):
    vlans = _resolve_vlans(tpl, site)
    lines = ["# SwOS — table VLAN (switch L2 pur : pas de SVI/@IP de VLAN)"]
    for v in vlans:
        lines.append(f'vlan add vid={v["id"]} name="{v["name"]}"')
    if include_l3 and vlans:
        lines.append("# L3 ignoré : SwOS ne porte pas d'@IP de VLAN "
                     "(passerelle gérée par un routeur en amont).")
    return "\n".join(lines)


def render_template(sw, tpl, include_l3):
    """Aperçu (texte CLI) du gabarit résolu pour un switch — lecture seule, pas de connexion."""
    site = _site_of(sw)
    t = (sw.get("transport") or "sim").lower()
    if t == "ros_rest":
        return _render_ros(tpl, site, include_l3)
    if t == "swos":
        return _render_swos(tpl, site, include_l3)
    if t == "ios_ssh":
        return _render_ios(tpl, site, include_l3)
    if t == "netgear_ssh":
        # Pas d'aperçu NX-OS par défaut : il laisserait croire que ces lignes partiraient.
        return "! Gabarits non pris en charge par le pilote Netgear (pour l'instant)."
    return _render_cisco(tpl, site, include_l3)   # cisco_nxos + sim


# ─── Plans de ports : le rôle d'un port par POSITION, pour un USAGE ──────────
# Le quatrième objet de la configuration, et le plus subtil. Un gabarit VLAN dit ce que
# l'infrastructure appelle « VLAN 10 » — partout, quel que soit le modèle. Un plan de ports dit
# où sont les rôles : « dans un pélicase Tx, le trunk est en 24 ». Il s'attache à un USAGE, pas
# à un modèle : deux pélicases Tx et Rx sont le même matériel et portent deux plans différents.
#
# Il désigne les ports par POSITION, jamais par nom. C'est ce qui le rend transportable là où un
# profil ne l'est pas : `ether24-Trunk` n'existe que sur l'équipement qui l'a reçu, la 24ᵉ
# position existe partout. La convention est celle qui porte déjà la numérotation SW-P-08 et les
# plages du catalogue de modèles — on ne l'invente pas, on la réutilise.

def _save_plans(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PORTPLANS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PORTPLANS_FILE)


def _load_plans():
    try:
        with open(PORTPLANS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except (FileNotFoundError, ValueError):
        return []


def _plan_roles(plan):
    """Déplie les plages du plan en {position: rôle}. La DERNIÈRE plage qui couvre une position
    l'emporte — on écrit « 1–28 en accès 10 », puis « 24 en trunk », et non l'inverse."""
    out = {}
    for plage in (plan or {}).get("roles") or []:
        try:
            a, b = int(plage.get("first")), int(plage.get("last"))
        except (TypeError, ValueError):
            continue
        if a > b or a < 1 or b > 999:
            continue
        for n in range(a, b + 1):
            out[n] = plage
    return out


# Rôles d'une position, tels que l'exploitation les distingue. Ce n'est pas « quel VLAN »,
# c'est À QUOI LE PORT EST CÂBLÉ — et les trois ne se lisent pas de la même façon quand ils
# dérivent : un port de patch qui a changé de VLAN, c'est le contrôleur qui a fait son travail ;
# un port câblé à une machine qui a changé, c'est quelque chose qui a bougé sans raison.
# Aucun n'est verrouillé : sur le terrain, ne pas pouvoir déplacer un VLAN coûte plus cher
# qu'un déplacement par erreur.
_PLAN_ROLES = {
    "trunk":   "l'uplink du pélicase",
    "machine": "câblé à un équipement fixe",
    "patch":   "vers le patch, usage libre",
    # Le port par lequel on rejoint l'équipement SANS passer par le trunk. Il n'ajoute pas de
    # surface d'attaque — qui a l'accès physique au coffre peut déjà se brancher sur l'uplink ou
    # presser le bouton de remise à zéro — mais il économise un déplacement le jour où l'amont
    # ne porte pas le bon VLAN. Mesuré : un pélicase est resté injoignable jusqu'à un rebrassage.
    "admin":   "administration hors trunk",
}


def _vids_plages(vids):
    """Forme compacte de RouterOS : « 1-98,100-665,667-4094 »."""
    vids = sorted(set(vids or []))
    parts, i = [], 0
    while i < len(vids):
        j = i
        while j + 1 < len(vids) and vids[j + 1] == vids[j] + 1:
            j += 1
        parts.append(str(vids[i]) if i == j else f"{vids[i]}-{vids[j]}")
        i = j + 1
    return ",".join(parts)


def _base_positions(noms, opts):
    """Positions résolues d'une base : uplink, port d'administration, ports d'accès, VLAN.

    Isolé du générateur parce que l'aperçu doit pouvoir répondre « par où restera-t-on joignable »
    sans reconstruire le script — et surtout sans que les deux réponses puissent diverger."""
    n = len(noms)
    trunk_pos = int(opts.get("trunk") or n)
    admin_pos = opts.get("admin")
    admin_pos = int(admin_pos) if admin_pos not in (None, "", 0) else None
    parking = int(opts.get("parking") or 666)
    vmgmt = int(opts.get("mgmt_vlan") or 99)
    if not (1 <= trunk_pos <= n):
        raise ValueError(f"position de trunk hors bornes (1 à {n})")
    if admin_pos is not None and not (1 <= admin_pos <= n):
        raise ValueError(f"position d'administration hors bornes (1 à {n})")
    if admin_pos == trunk_pos:
        raise ValueError("le port d'administration ne peut pas être le trunk.")
    if parking == vmgmt:
        raise ValueError("le VLAN de parking et le VLAN d'administration doivent différer.")
    trunk = noms[trunk_pos - 1]
    admin = noms[admin_pos - 1] if admin_pos else None
    acces = [x for i, x in enumerate(noms, 1) if i != trunk_pos and i != admin_pos]
    return trunk, trunk_pos, admin, admin_pos, acces, parking, vmgmt


def _base_acces(ports, opts, mgmt):
    """Par où l'équipement sera joignable APRÈS le remplissage — la question qui coûte cher.

    Mesuré le 2026-08-21 : une base rejouée sur un équipement posé sur un banc a été déclarée en
    échec (« ne remonte pas ») alors que le script s'était appliqué correctement. Les ports d'accès
    tombent dans le parking, dont le bridge n'est PAS membre : ni l'adresse ni même le Winbox par
    MAC n'y répondent. Seuls l'uplink (tagué) et le port d'administration (non tagué) donnent
    encore accès, et ce dernier seulement à une machine du même sous-réseau que l'adresse posée.

    C'est déductible du script, donc l'outil n'a aucune excuse pour laisser le découvrir après."""
    noms = [p.get("default_name") or p.get("name") for p in ports]
    trunk, tpos, admin, apos, acces, parking, vmgmt = _base_positions(noms, opts)
    return {"trunk": trunk, "trunk_pos": tpos, "admin": admin, "admin_pos": apos,
            "isoles": acces, "parking": parking, "mgmt_vlan": vmgmt,
            "native": bool(opts.get("mgmt_native")),
            "address": (mgmt or {}).get("address") or ""}


def _base_script(ports, opts, mgmt, identite):
    """Script de base d'un équipement, GÉNÉRÉ depuis sa disposition réelle.

    Il ne connaît aucun VLAN métier : le bridge, l'uplink qui transporte tout, les accès au
    parking, un port d'administration, une adresse, un nom. Ce qui change d'un modèle à l'autre —
    le nombre de ports, la position du trunk — est LU ou paramétré, jamais écrit en dur : c'est ce
    qui permet au même générateur de servir un hEX à 6 ports comme un CRS328 à 28.

    AUCUN RENOMMAGE : le port reçoit un COMMENTAIRE, l'équivalent d'une `description` Cisco. Un nom
    d'interface est référencé par tout le reste du script, donc un renommage doit précéder chacun
    de ses usages — c'est précisément ce qui avait tué un import en ligne 34. Un commentaire, lui,
    ne porte rien : on peut le poser n'importe quand, et il ne peut casser personne.

    L'ORDRE protège : tant que `vlan-filtering=no`, rien n'est appliqué, donc rien ne peut se
    couper. La dernière ligne arme le bridge."""
    noms = [p.get("default_name") or p.get("name") for p in ports]
    n = len(noms)
    trunk, trunk_pos, admin, admin_pos, acces, parking, vmgmt = _base_positions(noms, opts)
    # VLAN d'administration NATIF sur l'uplink : il y circule NON TAGUÉ, les VLAN métier restant
    # tagués. C'est ce qui permet à une pélicase encore vierge — qui ne parle que non tagué — d'être
    # jointe dès le branchement, sur n'importe quel port. En contrepartie l'autre bout doit poser
    # le même VLAN par défaut : les deux côtés basculent ENSEMBLE ou la liaison tombe.
    natif = bool(opts.get("mgmt_native"))
    # Les VLAN qui portent des membres untagged sortent de la plage générale : RouterOS interdit
    # que deux entrées se chevauchent.
    hors = {parking} | ({vmgmt} if (admin or natif) else set())
    generale = _vids_plages(set(range(1, 4095)) - hors)
    nom_mgmt = "%03d_VLAN_Mgmt" % vmgmt
    L = ["# ═══════════════════════════════════════════════════════════════════════════════",
         "# Base d'équipement — générée depuis la disposition réelle (%d ports)" % n,
         "#",
         "# Aucun VLAN métier ici : le squelette commun, rien d'autre. Les VLAN s'affectent",
         "# APRÈS, à l'écran ou depuis le contrôleur, et ce résultat se capture en plan de ports.",
         "#",
         "# ORDRE : on construit tout avant d'armer. La dernière ligne allume le filtrage.",
         "# ═══════════════════════════════════════════════════════════════════════════════",
         "",
         "# ── 1. Décrire les ports (commentaire, pas renommage : un nom se référence) ──",
         f'/interface ethernet set [ find default-name={trunk} ] comment="Trunk"']
    if admin:
        L.append(f'/interface ethernet set [ find default-name={admin} ] comment="Admin"')
    L += ["",
          "# ── 2. Le bridge, filtrage ÉTEINT pendant la construction ──",
          "/interface bridge add name=bridge vlan-filtering=no protocol-mode=rstp",
          "",
          "# ── 3. Les ports : accès au parking, admin sur le VLAN d'administration, uplink ──"]
    ft = "admit-only-untagged-and-priority-tagged"
    for x in acces:
        L.append(f"/interface bridge port add bridge=bridge interface={x} pvid={parking} frame-types={ft}")
    if admin:
        L.append(f"/interface bridge port add bridge=bridge interface={admin} pvid={vmgmt} frame-types={ft}")
    # Pas de frame-types sur l'uplink : il doit admettre le tagué (métier) ET le non tagué
    # (administration native, ou équipement pas encore configuré).
    L.append(f"/interface bridge port add bridge=bridge interface={trunk}"
             + (f" pvid={vmgmt}" if natif else ""))
    L += ["",
          "# ── 4. Table VLAN. Le parking n'a AUCUN membre tagué : rien n'en sort. ──",
          f'/interface bridge vlan add bridge=bridge vlan-ids={parking} untagged={",".join(acces)} comment="%03d_VLAN_Parking"' % parking]
    if admin or natif:
        non_tagues = ([admin] if admin else []) + ([trunk] if natif else [])
        tagues = ["bridge"] + ([] if natif else [trunk])
        L.append(f'/interface bridge vlan add bridge=bridge vlan-ids={vmgmt} '
                 f'tagged={",".join(tagues)} untagged={",".join(non_tagues)} '
                 f'comment="{nom_mgmt}"')
    L.append(f"/interface bridge vlan add bridge=bridge vlan-ids={generale} tagged=bridge,{trunk}")
    L += ["",
          "# ── 5. L'administration : %s sur l'uplink%s. UNE seule adresse. ──"
          % ("NON TAGUÉE (VLAN natif)" if natif else "taguée",
             ", non taguée sur le port Admin" if admin else ""),
          f"/interface vlan add name={nom_mgmt} vlan-id={vmgmt} interface=bridge",
          f'/ip address add address={mgmt["address"]} interface={nom_mgmt}']
    if mgmt.get("gateway"):
        L.append(f'/ip route add dst-address=0.0.0.0/0 gateway={mgmt["gateway"]}')
    L += ["/ip service set [ find name=www ] disabled=no",
          f'/system identity set name="{identite or ""}"',
          "",
          "# ── 6. DERNIÈRE LIGNE : on arme. ──",
          "/interface bridge set [ find name=bridge ] vlan-filtering=yes"]
    return "\n".join(L) + "\n"


def _vids_court(vids):
    """« 1,2,3,…,4094 » est illisible et casse l'affichage. On rend la forme compacte de RouterOS
    (plages), tronquée : un trunk « tout ouvert » se reconnaît d'un coup d'œil à « 1-4094 »."""
    vids = sorted(vids or [])
    if not vids:
        return "—"
    parts, i = [], 0
    while i < len(vids):
        j = i
        while j + 1 < len(vids) and vids[j + 1] == vids[j] + 1:
            j += 1
        parts.append(str(vids[i]) if i == j else f"{vids[i]}-{vids[j]}")
        i = j + 1
    txt = ",".join(parts)
    return txt if len(txt) <= 60 else txt[:57] + "… (%d VLAN)" % len(vids)


def _plan_attendu(role):
    """(pvid attendu, VLAN tagués attendus) pour un rôle. Le VLAN natif d'un trunk est UNTAGGED :
    c'est la convention de `set_trunk`, et la seule qui laisse passer une trame sans étiquette."""
    if (role or {}).get("role") == "trunk":
        if role.get("all"):
            # Un uplink de flight case transporte tout ce que la régie envoie. Le déclarer
            # « tout sauf X » garde la plage compacte — donc une seule entrée de table VLAN —
            # là où une liste explicite en ferait éclater une par VLAN.
            exclus = {int(v) for v in (role.get("except") or [])}
            return None, sorted(set(range(1, 4095)) - exclus)
        vids = sorted({int(v) for v in (role.get("vlans") or [])})
        natif = role.get("native")
        natif = int(natif) if natif not in (None, "") else None
        if natif and natif not in vids:
            vids.append(natif); vids.sort()
        return natif, [v for v in vids if v != natif]
    return int(role.get("vlan") or 1), []


def _plan_depuis_etat(ports, pvlans):
    """Déduit un plan de ports de l'état RÉEL du switch.

    Le rôle de câblage — `machine` ou `patch` — n'est PAS déductible : rien sur le fil ne dit
    qu'un port va vers un équipement fixe plutôt que vers le patch. Tout revient donc en `patch`,
    à charge pour l'opérateur de marquer les ports machine ensuite. Le deviner produirait une
    fausse certitude, et c'est justement sur cette distinction qu'on lira plus tard si une dérive
    est normale (le contrôleur a commuté) ou anormale (une machine a changé de VLAN).

    Les positions consécutives de même rôle sont regroupées en plages : « 1-5 en accès 666 » se
    lit, « 1, 2, 3, 4, 5 » se subit."""
    brut = []
    for p in ports:
        cur = (pvlans or {}).get(p.get("name")) or {}
        tag = sorted(cur.get("tagged") or [])
        unt = sorted(cur.get("untagged") or [])
        if tag:
            manquants = sorted(set(range(1, 4095)) - set(tag))
            if len(tag) >= 4000:          # trunk ouvert : on décrit ce qu'il EXCLUT
                brut.append({"role": "trunk", "all": True, "except": manquants, "mode": None})
            else:
                natif = cur.get("pvid") if cur.get("pvid") in unt else None
                brut.append({"role": "trunk", "vlans": tag, "native": natif,
                             "mode": "strict"})
        else:
            vid = cur.get("pvid") or (unt[0] if unt else 1)
            brut.append({"role": "patch", "vlan": int(vid)})
    roles, i = [], 0
    while i < len(brut):
        j = i
        while j + 1 < len(brut) and brut[j + 1] == brut[i]:
            j += 1
        roles.append(dict(brut[i], first=i + 1, last=j + 1))
        i = j + 1
    return roles


def _plan_vids(plan):
    """VLAN qu'un plan EXIGE : ceux qu'il affecte à un port ou porte sur un trunk.

    Un plan de ports dit « le port 3 est dans le VLAN 666 » ; il ne dit pas ce qu'EST le VLAN
    666, ni comment il s'appelle — c'est le rôle d'un gabarit. Les deux objets sont donc
    complémentaires, et il faut le gabarit AVANT le plan. Sans cette liste, l'outil ne pouvait
    pas signaler qu'un VLAN manquait : il posait des ports dans des VLAN inexistants, et sur un
    bridge filtrant ces ports ne commutent rien.

    Un trunk « tout » n'est pas compté : il ne réclame pas la création de 4094 VLAN, il porte
    ceux qui existent."""
    vids = set()
    for role in (plan or {}).get("roles") or []:
        if role.get("role") == "trunk":
            if role.get("all"):
                continue
            vids |= {int(v) for v in (role.get("vlans") or []) if str(v).strip()}
            if role.get("native") not in (None, ""):
                vids.add(int(role["native"]))
        elif role.get("vlan") not in (None, ""):
            vids.add(int(role["vlan"]))
    return sorted(v for v in vids if 1 <= v <= 4094)


def _plan_diff(ports, pvlans, plan, filtre=True, vlans_switch=None):
    """Compare le plan à l'état réel. Actions au contrat commun (op/k/key/label/command/detail).

    Les positions que l'équipement n'a pas ne produisent pas d'action : elles sont RAPPORTÉES.
    C'est la validation par le matériel — un plan qui demande une position 24 sur un switch qui
    n'en a que 12 doit le dire, pas échouer port par port au moment d'écrire. On avertit sans
    bloquer : le reste du plan, lui, est applicable.

    Même traitement pour les VLAN MANQUANTS quand `vlans_switch` est fourni : un plan pose des
    ports dans des VLAN, il ne les crée pas. Les signaler évite le pire des échecs — celui qui
    n'en a pas l'air : les ports sont bien écrits, le rapport annonce un succès, et rien ne
    commute parce que le VLAN n'existe pas."""
    roles = _plan_roles(plan)
    actions, manques = [], []
    exiges = _plan_vids(plan)
    absents = ([v for v in exiges if v not in set(vlans_switch)]
               if vlans_switch is not None else [])
    for pos in sorted(roles):
        role = roles[pos]
        if pos > len(ports):
            manques.append(pos)
            continue
        p = ports[pos - 1]
        nom = p.get("name")
        cur = (pvlans or {}).get(nom) or {}
        natif, tagues = _plan_attendu(role)
        cur_tag = sorted(cur.get("tagged") or [])
        cur_unt = sorted(cur.get("untagged") or [])
        cur_pvid = cur.get("pvid")
        if role.get("role") == "trunk":
            conforme = (cur_tag == tagues) and (natif is None or cur_pvid == natif)
            voulu = ("trunk tout" + (" sauf " + ",".join(str(v) for v in sorted(role.get("except") or []))
                                     if role.get("except") else "")) if role.get("all") \
                    else "trunk " + _vids_court(tagues) + (f" (natif {natif})" if natif else "")
        else:
            # Le pvid SEUL ne fait rien passer : sur un bridge filtrant, un port doit être MEMBRE
            # untagged du VLAN pour que sa trame en ressorte. C'est le piège que `set_vlan` évite
            # déjà à l'écriture ; le diff doit le voir à la LECTURE, sinon il déclare conforme un
            # port qui ne passe rien — mesuré sur un Péli configuré à la main, où cinq ports
            # portaient le bon pvid sans être membres de quoi que ce soit.
            # Sur un bridge qui ne filtre pas, l'appartenance n'a pas de sens : on ne l'exige pas.
            conforme = (cur_pvid == natif) and not cur_tag and (not filtre or natif in cur_unt)
            voulu = f"accès VLAN {natif}"
        if conforme:
            continue
        actuel = ("trunk " + _vids_court(cur_tag)) if cur_tag else (
            f"accès VLAN {cur_pvid}" + ("" if (not filtre or cur_pvid in cur_unt)
                                        else " (pvid seul — non membre, ne passe rien)"))
        actions.append({"op": "set", "k": "port_role", "kind": "port",
                        "key": f"port-role-{pos}", "risk": "",
                        # Pré-cochée comme les autres — on VEUT la remettre. Le marquage sert à
                        # la lecture : ce port n'aurait pas dû bouger, et ça se dit à l'écran.
                        "notable": {"machine": "câblé à une machine",
                                    "admin": "port d'administration"}.get(role.get("role"), ""),
                        "position": pos, "port": nom,
                        "role": role.get("role") or "access",
                        "vlan": natif if role.get("role") != "trunk" else None,
                        "all": bool(role.get("all")) if role.get("role") == "trunk" else False,
                        "except": [int(v) for v in (role.get("except") or [])] if role.get("all") else [],
                        "vlans": (tagues + ([natif] if natif else [])) if (role.get("role") == "trunk" and not role.get("all")) else None,
                        "native": natif if role.get("role") == "trunk" else None,
                        "mode": role.get("mode") or "strict",
                        "label": f"{pos} · {nom}",
                        "command": voulu, "detail": f"{actuel} → {voulu}"})
    summary = {op: sum(1 for a in actions if a["op"] == op) for op in ("add", "set", "remove")}
    return actions, summary, {"positions": manques, "vlans": absents, "vlans_exiges": exiges}


# ─── NetBox (IPAM source de vérité) : réglages + import lecture seule ─────────
# NetBox fait foi pour les VLAN. On NE FAIT QUE LIRE (GET) : config + test + import
# qui pré-remplit les gabarits. Aucune écriture vers NetBox.

def _save_netbox(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = NETBOX_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, NETBOX_FILE)


def _load_netbox():
    try:
        with open(NETBOX_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


# ─── Snapshots de configuration par switch (régie mobile) ───────────────────

def _save_configs(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CONFIGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIGS_FILE)


def _load_configs():
    try:
        with open(CONFIGS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except (FileNotFoundError, ValueError):
        return []


# ─── Profils de config L2 portables (capture + diff vers commandes) ─────────

def _save_profiles(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PROFILES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PROFILES_FILE)


def _load_profiles():
    try:
        with open(PROFILES_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except (FileNotFoundError, ValueError):
        return []


def _save_rps(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = RESTOREPOINTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, RESTOREPOINTS_FILE)


def _load_rps():
    try:
        with open(RESTOREPOINTS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except (FileNotFoundError, ValueError):
        return []


_RP_KEEP = 12   # points de restauration conservés par switch (les plus anciens sont élagués)


def _rp_store(sid, reason, auto, data):
    """Crée un point de restauration {meta + data(blobs)}, élague à _RP_KEEP par switch.
    Renvoie le meta (sans le blob)."""
    rec = {"id": uuid.uuid4().hex[:8], "switch_id": sid,
           "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "reason": reason or "", "auto": bool(auto), "data": data}
    with _lock:
        items = _load_rps()
        items.append(rec)
        mine = [x for x in items if x.get("switch_id") == sid]
        if len(mine) > _RP_KEEP:
            drop = {x["id"] for x in sorted(mine, key=lambda x: x.get("created_at", ""))[:len(mine) - _RP_KEEP]}
            items = [x for x in items if x.get("id") not in drop]
        _save_rps(items)
    return {k: v for k, v in rec.items() if k != "data"}


def _save_events(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = EVENTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, EVENTS_FILE)


def _load_events():
    try:
        with open(EVENTS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except (FileNotFoundError, ValueError):
        return []


_EVENTS_KEEP = 500   # journal d'événements (les plus anciens élagués)


def _log_event(switch_id, switch_name, kind, severity, detail="", port=None):
    """Ajoute un événement de supervision (transition, seuil…) au journal. severity : info/warn/error."""
    rec = {"id": uuid.uuid4().hex[:8], "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "switch_id": switch_id, "switch": switch_name or switch_id, "kind": kind,
           "severity": severity, "port": port, "detail": detail}
    with _lock:
        items = _load_events()
        items.append(rec)
        if len(items) > _EVENTS_KEEP:
            items = items[-_EVENTS_KEEP:]
        _save_events(items)
    # Alerte e-mail (opt-in) déléguée au service Mail de Bobi.Tools, en tâche de fond
    # pour ne JAMAIS bloquer le polling de supervision sur l'I/O réseau.
    if kind in _NOTIFY_KINDS:
        threading.Thread(target=_send_alert_mail, args=(rec,), daemon=True).start()
    return rec


# ── Alertes e-mail (opt-in) : pont vers le service Mail global ───────────────
# Le plugin tourne en conteneur Docker : il NE PARTAGE PAS le process Python de l'app,
# donc il ne peut pas appeler ctx.send_mail(). Il joint l'app hôte en HTTP sur
# `/api/mail/send`, authentifié par le token partagé du service Mail (réglage `mail_token`,
# injecté ici en variable d'env MAIL_TOKEN via docker.env_settings). L'hôte est atteignable
# via `host.docker.internal` (alias ajouté au lancement du conteneur par le cœur).
MAIL_TOKEN = os.environ.get("MAIL_TOKEN") or ""
APP_URL = (os.environ.get("BT_APP_URL") or "http://host.docker.internal:5000").rstrip("/")

# Événements (kinds) qui déclenchent une alerte : pannes ET retours à la normale.
_NOTIFY_KINDS = {"switch_down", "switch_up", "monitor_breach", "monitor_clear"}

_KIND_LABEL = {"switch_down": "Switch injoignable", "switch_up": "Switch joignable",
               "monitor_breach": "Seuil franchi", "monitor_clear": "Rentré dans les seuils"}


def _load_alerts():
    """Config des alertes e-mail (opt-in). Défaut : désactivé, destinataires = défaut du service."""
    try:
        with open(ALERTS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            if isinstance(d, dict):
                return {"mail_enabled": bool(d.get("mail_enabled")),
                        "mail_to": str(d.get("mail_to") or "")}
    except (FileNotFoundError, ValueError):
        pass
    return {"mail_enabled": False, "mail_to": ""}


def _save_alerts(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = ALERTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ALERTS_FILE)


def _mail_send(subject, body, to=""):
    """POST best-effort vers le service Mail. Retourne (ok, message). Ne lève pas."""
    if requests is None:
        return False, "module requests indisponible"
    if not MAIL_TOKEN:
        return False, "token du service Mail absent (réglage mail_token + redéploiement du conteneur)"
    payload = {"subject": subject, "body": body}
    if (to or "").strip():
        payload["to"] = to.strip()
    try:
        r = requests.post(f"{APP_URL}/api/mail/send", json=payload,
                          headers={"X-BT-Mail-Token": MAIL_TOKEN}, timeout=8)
    except Exception as e:
        return False, f"injoignable ({APP_URL}) : {e}"
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code == 200 and data.get("queued"):
        return True, "mis en file"
    return False, data.get("error") or f"HTTP {r.status_code}"


def _send_alert_mail(rec):
    """Envoie l'alerte e-mail d'un événement de supervision si l'opt-in est actif. Best-effort."""
    cfg = _load_alerts()
    if not cfg.get("mail_enabled"):
        return
    where = rec.get("switch") or rec.get("switch_id") or "?"
    if rec.get("port"):
        where += f" / {rec['port']}"
    label = _KIND_LABEL.get(rec.get("kind"), rec.get("kind") or "événement")
    subject = f"[Switch] {label} — {where}"
    body = (f"{label}\n\n"
            f"Switch    : {where}\n"
            f"Sévérité  : {rec.get('severity')}\n"
            f"Quand     : {(rec.get('ts') or '').replace('T', ' ')}\n"
            f"Détail    : {rec.get('detail') or '—'}\n")
    ok, msg = _mail_send(subject, body, cfg.get("mail_to") or "")
    if not ok:
        print(f"ALERTE MAIL non envoyée ({rec.get('kind')}): {msg}", flush=True)


# ── Supervision niveau 2 : moniteurs opt-in (métrique/seuil par port) ──
# op : "rate>" = taux/min au-dessus du seuil ; ">" = valeur > seuil ; "<" = valeur < seuil.
MONITOR_METRICS = {
    "errors":     {"label": "Erreurs",         "op": "rate>", "default": 10.0,          "unit": "/min", "cap": "counters"},
    "dom_rx":     {"label": "DOM Rx",           "op": "<",     "default": -18.0,         "unit": "dBm",  "cap": "transceiver"},
    "dom_tx":     {"label": "DOM Tx",           "op": "<",     "default": -18.0,         "unit": "dBm",  "cap": "transceiver"},
    "temp":       {"label": "Température SFP",   "op": ">",     "default": 70.0,          "unit": "°C",   "cap": "transceiver"},
    "throughput": {"label": "Débit",            "op": ">",     "default": 900_000_000.0, "unit": "bps",  "cap": "counters"},
}


def _save_monitors(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = MONITORS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, MONITORS_FILE)


def _load_monitors():
    try:
        with open(MONITORS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except (FileNotFoundError, ValueError):
        return []


def _metric_raw(st, metric):
    """Lecture numérique brute d'une métrique depuis un résultat get_port_stats (None si absente)."""
    if not isinstance(st, dict):
        return None
    try:
        if metric == "errors":
            errs = (st.get("stats") or {}).get("errors") or {}
            return float(sum(v for v in errs.values() if isinstance(v, (int, float))))
        if metric == "throughput":
            r = st.get("rate") or {}
            return float(max(r.get("rx_bps") or 0, r.get("tx_bps") or 0))
        domkey = {"dom_rx": "rx_pwr", "dom_tx": "tx_pwr", "temp": "temperature"}.get(metric)
        if domkey:
            for d in (st.get("transceiver") or {}).get("dom") or []:
                if d.get("key") == domkey and isinstance(d.get("value"), (int, float)):
                    return float(d["value"])
        return None
    except Exception:
        return None


def _breach(op, value, threshold):
    try:
        t = float(threshold)
    except (TypeError, ValueError):
        return False
    return value < t if op == "<" else value > t        # ">" et "rate>" : dépassement


def _fmt_metric(metric, value):
    if metric == "throughput":
        return ("%.2f G" % (value / 1e9)) if value >= 1e9 else ("%d M" % (value / 1e6))
    if metric == "errors":
        return "%.1f/min" % value
    return "%g %s" % (round(value, 2), MONITOR_METRICS.get(metric, {}).get("unit", ""))


_mon_state = {}                 # {monitor_id: {value, display, ts, breach, prev_raw, prev_ts, hist}}
_mon_lock = threading.Lock()


def _poll_monitors():
    """Échantillonne les moniteurs activés (I/O hors verrou), évalue les seuils, journalise au
    CHANGEMENT d'état seulement. Un get_port_stats par (switch, port) couvre toutes ses métriques."""
    all_mons = _load_monitors()
    live = {m["id"] for m in all_mons}
    with _mon_lock:
        for mid in list(_mon_state):
            if mid not in live:
                _mon_state.pop(mid, None)
    mons = [m for m in all_mons if m.get("enabled")]
    if not mons:
        return
    sws = {s["id"]: s for s in _load()}
    by_sw = {}
    for m in mons:
        by_sw.setdefault(m["switch_id"], []).append(m)
    now = time.time()
    for sid, ms in by_sw.items():
        sw = sws.get(sid)
        if not sw:
            continue
        try:
            drv = _driver(sw)
        except Exception:
            continue
        stats = {}
        for p in {m["port"] for m in ms}:
            try:
                stats[p] = drv.get_port_stats(p)
            except Exception:
                stats[p] = None
        for m in ms:
            raw = _metric_raw(stats.get(m["port"]), m["metric"])
            if raw is None:
                # La mesure n'est pas revenue (port disparu, switch muet, lecture en échec).
                # Sauter en silence laissait le dernier échantillon RÉUSSI affiché comme
                # courant, et sa pastille au vert : l'écran affirmait « OK » sur une valeur
                # parfois vieille de plusieurs heures. On enregistre donc l'échec et on
                # efface le verdict — ne plus savoir n'est pas être conforme.
                with _mon_lock:
                    stt = dict(_mon_state.get(m["id"]) or {})
                    stt["ts_fail"] = now
                    stt["breach"] = None
                    _mon_state[m["id"]] = stt
                continue
            op = m.get("op") or MONITOR_METRICS.get(m["metric"], {}).get("op", ">")
            with _mon_lock:
                stt = dict(_mon_state.get(m["id"]) or {})
            if op == "rate>":
                pr, pt = stt.get("prev_raw"), stt.get("prev_ts")
                stt["prev_raw"], stt["prev_ts"] = raw, now
                if pr is None or not pt or now <= pt:
                    with _mon_lock:
                        _mon_state[m["id"]] = stt           # 1er échantillon : mémorise, pas d'éval
                    continue
                value = max(0.0, raw - pr) / (now - pt) * 60.0
            else:
                value = raw
            breach = _breach(op, value, m.get("threshold"))
            disp = _fmt_metric(m["metric"], value)
            prev_breach = stt.get("breach", False)
            stt.update({"value": value, "display": disp, "ts": now, "breach": breach,
                        "hist": (stt.get("hist") or [])[-29:] + [round(value, 3)]})
            with _mon_lock:
                _mon_state[m["id"]] = stt
            if breach != prev_breach:
                lbl = MONITOR_METRICS.get(m["metric"], {}).get("label", m["metric"])
                if breach:
                    _log_event(sid, sw.get("name"), "monitor_breach", "error",
                               f"{lbl} {disp} (seuil {op} {m.get('threshold')})", port=m["port"])
                else:
                    _log_event(sid, sw.get("name"), "monitor_clear", "info",
                               f"{lbl} rentré dans les seuils ({disp})", port=m["port"])


# Cadence du sondage de supervision. Nommée parce qu'elle sert AUSSI à juger de la fraîcheur
# d'une mesure côté UI (cf. `stale` dans _monitors_list) : deux valeurs à faire vivre
# ensemble, séparées par 1800 lignes, finissent toujours par diverger.
MONITOR_INTERVAL_S = 60


def _mon_loop():
    while True:
        try:
            _poll_monitors()
        except Exception:
            pass
        time.sleep(MONITOR_INTERVAL_S)


def _q(v):
    """Quote une valeur de commande RouterOS si elle contient un espace / est vide."""
    s = "" if v is None else str(v)
    return '"' + s + '"' if (s == "" or " " in s) else s


# Spécification des éléments L2 RouterOS : clé d'identité + génération add/set/remove.
def _ros_cmd(kind, op, el):
    """Commande RouterOS pour un élément L2 (op = add | set | remove). None si rien à émettre."""
    if kind == "identity":
        return f"/system identity set name={_q(el)}" if op != "remove" else None
    if kind == "eth":
        find = f'[find default-name={_q(el["name"])}]'
        if op == "remove":
            return None                      # on ne supprime pas une interface physique
        parts = []
        if el.get("rename"):
            parts.append(f'name={_q(el["rename"])}')
        parts.append(f'comment={_q(el.get("comment") or "")}')
        parts.append("disabled=" + ("yes" if el.get("disabled") else "no"))
        return f"/interface ethernet set {find} " + " ".join(parts)
    if kind == "bridges":
        find = f'[find name={_q(el["name"])}]'
        if op == "remove":
            return f"/interface bridge remove {find}"
        vf = "yes" if el.get("vlan_filtering") else "no"
        body = f'name={_q(el["name"])} vlan-filtering={vf} protocol-mode={el.get("protocol_mode", "rstp")}'
        return (f"/interface bridge add {body}" if op == "add"
                else f"/interface bridge set {find} vlan-filtering={vf} protocol-mode={el.get('protocol_mode', 'rstp')}")
    if kind == "bridge_ports":
        find = f'[find bridge={_q(el["bridge"])} interface={_q(el["interface"])}]'
        if op == "remove":
            return f"/interface bridge port remove {find}"
        opt = ""
        if el.get("pvid") not in (None, ""):
            opt += f' pvid={el["pvid"]}'
        if el.get("frame_types"):
            opt += f' frame-types={el["frame_types"]}'
        return (f'/interface bridge port add bridge={_q(el["bridge"])} interface={_q(el["interface"])}{opt}'
                if op == "add" else f"/interface bridge port set {find}{opt}")
    if kind == "bridge_vlans":
        find = f'[find bridge={_q(el["bridge"])} vlan-ids={el["vlan_ids"]}]'
        if op == "remove":
            return f"/interface bridge vlan remove {find}"
        tag = (",".join(el.get("tagged") or [])) or ""
        unt = (",".join(el.get("untagged") or [])) or ""
        opt = (f" tagged={tag}" if tag else "") + (f" untagged={unt}" if unt else "")
        return (f'/interface bridge vlan add bridge={_q(el["bridge"])} vlan-ids={el["vlan_ids"]}{opt}'
                if op == "add" else f"/interface bridge vlan set {find}{opt}")
    if kind == "vlans":
        find = f'[find name={_q(el["name"])}]'
        if op == "remove":
            return f"/interface vlan remove {find}"
        body = f'name={_q(el["name"])} vlan-id={el["vlan_id"]} interface={_q(el["interface"])}'
        return f"/interface vlan add {body}" if op == "add" else f"/interface vlan set {find} vlan-id={el['vlan_id']} interface={_q(el['interface'])}"
    if kind == "ip_addresses":
        find = f'[find address={el["address"]}]'
        if op == "remove":
            return f"/ip address remove {find}"
        body = f'address={el["address"]} interface={_q(el["interface"])}'
        return f"/ip address add {body}" if op == "add" else f"/ip address set {find} interface={_q(el['interface'])}"
    return None


# (kind, libellé, fonction-clé d'identité) — ordre = ordre d'application logique.
# `eth` vient EN TÊTE, et ce n'est pas un détail : c'est là qu'une interface reçoit son nom, et
# tout le reste la désigne par ce nom. Mesuré sur un CRS328 remis à zéro — avec `eth` en dernier,
# le script citait `ether24-Trunk` en ligne 34 alors que le renommage n'arrivait qu'en ligne 41 :
# l'import s'arrêtait là, et les sept dernières lignes n'ont jamais été appliquées.
_L2_KINDS = [
    ("eth", "interface", lambda e: e.get("name")),
    ("bridges", "bridge", lambda e: e.get("name")),
    ("vlans", "interface vlan", lambda e: e.get("name")),
    ("bridge_ports", "bridge port", lambda e: (e.get("bridge"), e.get("interface"))),
    ("bridge_vlans", "bridge vlan", lambda e: (e.get("bridge"), str(e.get("vlan_ids")))),
    ("ip_addresses", "adresse IP", lambda e: e.get("address")),
]


def _l2_label(kind, el):
    if kind == "bridge_ports":
        return f'{el.get("interface")} @ {el.get("bridge")}'
    if kind == "bridge_vlans":
        return f'vlan {el.get("vlan_ids")} @ {el.get("bridge")}'
    if kind == "vlans":
        return f'{el.get("name")} (vid {el.get("vlan_id")})'
    return str(el.get("name") or el.get("address") or "")


def _ros_preambule(mgmt):
    """Les lignes qui rendent l'équipement JOIGNABLE, placées en tête du script.

    Mesuré sur un CRS328 en RouterOS 7.24 : dans l'export que le switch produit lui-même,
    l'adresse de management arrive en ligne 122 sur 141. Or un import s'arrête à la première
    ligne fautive et ne revient pas en arrière — une erreur au-dessus de la 122 laisse un
    équipement muet, donc un déplacement. L'ordre n'est pas une élégance, c'est le filet.

    L'adresse seule ne suffit pas : si l'administrateur n'est pas dans le même sous-réseau, la
    réponse du switch part par la passerelle par défaut. Une adresse sans route ne se distingue
    pas, vue d'ici, d'une adresse absente. Les deux lignes vont ensemble, et le service web
    avec elles."""
    if not (mgmt or {}).get("address"):
        return []
    lignes = ["# ── L'accès d'abord : sans ces lignes, une erreur plus bas coûte un déplacement ──",
              f'/ip address add address={mgmt["address"]} interface={_q(mgmt.get("interface") or "")}']
    if mgmt.get("gateway"):
        lignes.append(f'/ip route add dst-address=0.0.0.0/0 gateway={mgmt["gateway"]}')
    lignes.append("/ip service set [ find name=www ] disabled=no")
    lignes.append("# ── suite : la configuration ──")
    return lignes


def _rsc_deplier(texte):
    """Déplie les lignes d'un export RouterOS : il replie les longues avec un « \\ » final.

    Sans ça, toute analyse ligne à ligne se trompe de frontière — et on retirerait la moitié
    d'une commande en croyant en retirer une entière."""
    sorties, courante = [], ""
    for brute in (texte or "").splitlines():
        courante = (courante + " " + brute.strip()) if courante else brute
        if courante.rstrip().endswith("\\"):
            courante = courante.rstrip()[:-1].rstrip()
            continue
        sorties.append(courante)
        courante = ""
    if courante:
        sorties.append(courante)
    return sorties


_RSC_VERBES = {"add", "set", "remove", "enable", "disable", "unset", "move", "comment", "print"}


def _rsc_decoupe(ligne, menu):
    """(menu, commande) d'une ligne dépliée.

    RouterOS écrit ses scripts sous DEUX formes, et un même fichier mélange les deux :
    « /ip address » sur une ligne puis « add … » sur la suivante, ou « /ip address add … » d'un
    seul tenant. L'ancienne lecture ne connaissait que la première — elle laissait donc passer
    sans les voir toutes les commandes écrites à la main, qui adoptent presque toujours la
    seconde. Le verbe (`add`, `set`, `remove`…) marque la frontière entre le menu et la
    commande."""
    nue = (ligne or "").strip()
    if not nue or nue.startswith("#"):
        return menu, ""
    if not nue.startswith("/"):
        return menu, nue
    mots = nue.split()
    i = next((k for k, m in enumerate(mots) if m in _RSC_VERBES), len(mots))
    return " ".join(mots[:i]), " ".join(mots[i:])


def _rsc_interfaces_creees(lignes):
    """Les interfaces que le script fabrique lui-même : VLAN, bridge, bonding, et renommages."""
    noms, menu = set(), ""
    for l in lignes:
        menu, cmd = _rsc_decoupe(l, menu)
        if not cmd:
            continue
        m = re.search(r'(?<![-\w])name=("[^"]*"|\S+)', cmd)
        if not m:
            continue
        nom = m.group(1).strip('"')
        if cmd.startswith("add ") and menu in ("/interface vlan", "/interface bridge",
                                               "/interface bonding", "/interface vrrp"):
            noms.add(nom)
        elif cmd.startswith("set ") and menu == "/interface ethernet":
            noms.add(nom)          # renommage : le nouveau nom n'existe qu'à partir de là
    return noms


def _rsc_ligne_adresse(lignes):
    """(index, commande, interface) de la commande qui pose une adresse IP, ou (None, "", "")."""
    menu = ""
    for i, l in enumerate(lignes):
        menu, cmd = _rsc_decoupe(l, menu)
        if menu == "/ip address" and cmd.startswith("add ") and "address=" in cmd:
            m = re.search(r'(?<![-\w])interface=("[^"]*"|\S+)', cmd)
            return i, cmd, (m.group(1).strip('"') if m else "")
    return None, "", ""


def _rsc_autoporteur(lignes):
    """Le script pose-t-il son accès sur une interface QU'IL CRÉE lui-même ?

    C'est la seule question qui décide, et elle porte sur une contrainte physique, pas sur un
    style d'écriture. Si l'adresse d'administration vit sur un `099_VLAN_Mgmt` que le script
    fabrique quelques lignes plus haut, on ne PEUT pas la hisser en tête : l'interface n'existerait
    pas encore et l'import mourrait à la deuxième ligne, laissant l'équipement vide et muet.

    Un export brut de RouterOS, lui, pose son adresse sur une interface physique. Là, hisser est
    possible — et nécessaire, puisque l'export natif la place en ligne 122 sur 141."""
    idx, _cmd, iface = _rsc_ligne_adresse(lignes)
    if idx is None or not iface:
        return False, ""
    return (iface in _rsc_interfaces_creees(lignes)), iface


def _rsc_reecrire_acces(lignes, mgmt, identite=None):
    """Réécrit adresse, passerelle et identité d'un script autoporteur, SANS toucher à son ordre.

    C'est ce qui rend une référence réutilisable : le script d'un pélicase conforme sert à remplir
    les treize autres, chacun avec sa propre adresse et son propre nom, sans recopier un fichier à
    la main — donc sans le risque d'oublier une ligne et de poser deux switchs à la même adresse."""
    menu, sorties, subs = "", [], []
    for l in lignes:
        menu, cmd = _rsc_decoupe(l, menu)
        neuve = l
        if menu == "/ip address" and cmd.startswith("add ") and "address=" in cmd:
            neuve = re.sub(r'(?<![-\w])address=\S+', "address=" + mgmt["address"], l, count=1)
        elif (menu == "/ip route" and cmd.startswith("add ")
              and "dst-address=0.0.0.0/0" in cmd and mgmt.get("gateway")):
            neuve = re.sub(r'(?<![-\w])gateway=\S+', "gateway=" + mgmt["gateway"], l, count=1)
        elif menu == "/system identity" and cmd.startswith("set ") and identite:
            neuve = re.sub(r'(?<![-\w])name=.*$', 'name="%s"' % identite, l, count=1)
        if neuve != l:
            subs.append(f"{l.strip()}   →   {neuve.strip()}")
        sorties.append(neuve)
    return sorties, subs


def _rsc_sans_acces(lignes, adresse):
    """Retire du corps les lignes que le préambule pose déjà : l'adresse et la route par défaut.

    Les laisser ferait échouer l'import sur un doublon (« already have such address ») — et un
    import s'arrête à la première erreur, donc tout ce qui suit serait perdu."""
    menu, gardees, retirees = "", [], []
    for l in lignes:
        menu, cmd = _rsc_decoupe(l, menu)
        if menu == "/ip address" and cmd.startswith("add ") and f"address={adresse}" in cmd:
            retirees.append(cmd)
            continue
        if menu == "/ip route" and cmd.startswith("add ") and "dst-address=0.0.0.0/0" in cmd:
            retirees.append(cmd)
            continue
        gardees.append(l)
    return "\n".join(gardees), retirees


def _rsc_provision(corps, mgmt, identite=None):
    """Script d'approvisionnement. Deux familles de scripts, deux traitements opposés.

    - **Autoporteur** — il crée l'interface qui portera son adresse : on ne préfixe rien et on ne
      retire rien. Son ordre EST sa sûreté (construire d'abord, armer le filtrage en dernière
      ligne), et le préambule le casserait. On y réécrit seulement adresse, passerelle et identité.
    - **Export brut** — préambule d'accès en tête, retrait des lignes qu'il double. Forme éprouvée
      sur matériel : quatre réinitialisations d'un CRS328 en 7.24, dont une où le corps échouait en
      cours de route — l'équipement est resté joignable parce que l'accès avait été posé avant.
    """
    lignes = _rsc_deplier(corps)
    auto, _iface = _rsc_autoporteur(lignes)
    if auto:
        sorties, subs = _rsc_reecrire_acces(lignes, mgmt, identite)
        return "\n".join(sorties) + "\n", [], subs, True
    corps2, retirees = _rsc_sans_acces(lignes, (mgmt or {}).get("address") or "")
    tete = _ros_preambule(mgmt)
    if not tete:
        raise ValueError("aucune adresse d'administration : un script sans accès fabrique un "
                         "équipement muet.")
    return "\n".join(tete) + "\n" + corps2.lstrip("\n") + "\n", retirees, [], False


def _ros_full_script(struct):
    """Script de création complet d'un profil (toutes les commandes 'add'), ACCÈS EN TÊTE."""
    mgmt = struct.get("mgmt") or {}
    lines = list(_ros_preambule(mgmt))
    if struct.get("identity"):
        lines.append(_ros_cmd("identity", "set", struct["identity"]))
    for kind, _lbl, _k in _L2_KINDS:
        for el in struct.get(kind, []):
            # L'adresse de management est déjà posée par le préambule. La réémettre ici ferait
            # échouer l'import sur un doublon — et l'import s'arrête à la première erreur, donc
            # tout ce qui suit ne serait jamais appliqué.
            if kind == "ip_addresses" and el.get("address") == mgmt.get("address"):
                continue
            c = _ros_cmd(kind, "add", el)
            if c:
                lines.append(c)
    return "\n".join(l for l in lines if l)


# Ce qu'un profil ne doit JAMAIS emporter sans avoir été relu. Une capture est le clone d'un
# équipement, pas un gabarit : elle contient l'adresse par laquelle on joint CE switch et le nom
# qu'il porte. Rejouée telle quelle ailleurs, elle met deux équipements à la même adresse — c'est
# la mauvaise surprise classique du « je copie la config d'un MikroTik dans un autre ». On ne
# masque pas ces actions et on ne les interdit pas : on refuse de les PRÉ-COCHER, et une
# application qui ne dit pas explicitement les vouloir les saute.
def _l2_risque(kind, op):
    if kind == "identity":
        return "identité de l'équipement"
    if kind == "ip_addresses":
        return "adressage propre à l'équipement"
    if op == "remove":
        return "destructif"
    return ""


def _akey(kind, op, ident):
    """Clé d'action stable : c'est elle que coche l'utilisateur et que rejoue l'exécuteur."""
    return f"{kind}:{op}:{ident}"


def _l2_diff_ros(active, desired):
    """Diff RouterOS actif↔souhaité → actions {op, k, kind, key, el, risk, label, command, detail}.

    Lecture seule. `k` est le type MACHINE (celui que comprend le pilote), `kind` son libellé
    d'affichage, et `el` l'élément normalisé — c'est lui que le pilote applique, pas la chaîne
    `command`, qui n'est là que pour être lue à l'écran."""
    actions = []
    if desired.get("identity") and desired.get("identity") != active.get("identity"):
        actions.append({"op": "set", "k": "identity", "kind": "identité",
                        "key": _akey("identity", "set", desired["identity"]),
                        "el": desired["identity"], "risk": _l2_risque("identity", "set"),
                        "label": desired["identity"],
                        "command": _ros_cmd("identity", "set", desired["identity"]),
                        "detail": f'{active.get("identity") or "—"} → {desired["identity"]}'})
    for kind, lbl, keyf in _L2_KINDS:
        amap = {keyf(e): e for e in active.get(kind, [])}
        dmap = {keyf(e): e for e in desired.get(kind, [])}
        for k, de in dmap.items():
            ident = "/".join(str(x) for x in k) if isinstance(k, tuple) else str(k)
            if k not in amap:
                actions.append({"op": "add", "k": kind, "kind": lbl, "el": de,
                                "key": _akey(kind, "add", ident), "risk": _l2_risque(kind, "add"),
                                "label": _l2_label(kind, de),
                                "command": _ros_cmd(kind, "add", de), "detail": ""})
            elif de != amap[k]:
                diffs = [f"{f}: {amap[k].get(f)!r}→{de.get(f)!r}" for f in de if de.get(f) != amap[k].get(f)]
                actions.append({"op": "set", "k": kind, "kind": lbl, "el": de,
                                "key": _akey(kind, "set", ident), "risk": _l2_risque(kind, "set"),
                                "label": _l2_label(kind, de),
                                "command": _ros_cmd(kind, "set", de), "detail": " ; ".join(diffs)})
        for k, ae in amap.items():
            if k not in dmap and kind != "eth":     # 'remove' destructif (pas pour interfaces physiques)
                cmd = _ros_cmd(kind, "remove", ae)
                if cmd:
                    ident = "/".join(str(x) for x in k) if isinstance(k, tuple) else str(k)
                    actions.append({"op": "remove", "k": kind, "kind": lbl, "el": ae,
                                    "key": _akey(kind, "remove", ident),
                                    "risk": _l2_risque(kind, "remove"),
                                    "label": _l2_label(kind, ae),
                                    "command": cmd, "detail": "présent sur l'équipement, absent du profil"})
    summary = {op: sum(1 for a in actions if a["op"] == op) for op in ("add", "set", "remove")}
    return actions, summary


def _l2_diff_vlans(active_vlans, desired_vlans):
    """Diff de la seule TABLE VLAN, sur la forme commune [{vid, name}].

    Sortie exploitable telle quelle par `_apply_l2_actions` (vlan_upsert / vlan_remove), donc
    valable pour tout pilote qui expose ces primitives — SwOS comme RouterOS. Le diff RouterOS
    complet (`_l2_diff_ros`) compare, lui, la configuration ENTIÈRE de l'équipement : l'employer
    face à une simple liste de VLAN ferait passer tout le reste (bridges, ports, adresses IP)
    pour « absent du désiré », donc à supprimer."""
    actions = []
    av = {v["vid"]: v for v in active_vlans or []}
    dv = {v["vid"]: v for v in desired_vlans or []}
    for vid, de in dv.items():
        if vid not in av:
            actions.append({"op": "add", "k": "vlan", "kind": "VLAN", "key": f"vlan-add-{vid}",
                            "vid": vid, "name": de.get("name"), "risk": "",
                            "label": f'{vid} · {de.get("name")}',
                            "command": f'créer VLAN {vid} « {de.get("name")} »', "detail": ""})
        elif de.get("name") != av[vid].get("name"):
            actions.append({"op": "set", "k": "vlan", "kind": "VLAN", "key": f"vlan-set-{vid}",
                            "vid": vid, "name": de.get("name"), "risk": "",
                            "label": str(vid), "command": f'renommer VLAN {vid}',
                            "detail": f'{av[vid].get("name")} → {de.get("name")}'})
    for vid, ae in av.items():
        if vid not in dv:
            actions.append({"op": "remove", "k": "vlan", "kind": "VLAN", "key": f"vlan-remove-{vid}",
                            "vid": vid, "risk": _l2_risque("vlan", "remove"),
                            "label": f'{vid} · {ae.get("name")}',
                            "command": f"retirer VLAN {vid}", "detail": "présent, absent du profil"})
    return actions


def _l2_diff_swos(active, desired):
    """Diff SwOS (pas de CLI) : compare VLAN (par vid) et ports (par n°). Descriptif."""
    actions = _l2_diff_vlans(active.get("vlans", []), desired.get("vlans", []))
    ap = {p["port"]: p for p in active.get("ports", [])}
    for p in desired.get("ports", []):
        a = ap.get(p["port"])
        if a and (a.get("name") != p.get("name") or a.get("vlan") != p.get("vlan")):
            actions.append({"op": "set", "k": "port", "kind": "port", "key": f'port-{p["port"]}',
                            "port": p["port"], "risk": "",
                            "name": p.get("name"), "vlan": p.get("vlan"), "label": p["port"],
                            "command": f'(SwOS) régler {p["port"]}',
                            "detail": f'nom {a.get("name")!r}→{p.get("name")!r}, vlan {a.get("vlan")}→{p.get("vlan")}'})
    summary = {op: sum(1 for x in actions if x["op"] == op) for op in ("add", "set", "remove")}
    return actions, summary


def _l2_diff(active, desired):
    if (desired.get("vendor") or active.get("vendor")) == "mikrotik_swos":
        return _l2_diff_swos(active, desired)
    return _l2_diff_ros(active, desired)


def _l2_script(struct):
    """Représentation « commandes » d'un profil (RouterOS : CLI ; SwOS : dump structuré lisible)."""
    if struct.get("vendor") == "mikrotik_swos":
        lines = ["# SwOS — pas de CLI : config clé (rejeu futur = re-POST .b)"]
        for v in struct.get("vlans", []):
            lines.append(f'VLAN {v.get("vid")} : {v.get("name")}')
        for p in struct.get("ports", []):
            lines.append(f'{p.get("port")} : nom={p.get("name")!r} vlan={p.get("vlan")} {"on" if p.get("enabled") else "off"}')
        return "\n".join(lines)
    return _ros_full_script(struct)


def _clean_token(t):
    """Nettoie un token collé : NetBox (« copy token ») colle parfois l'en-tête complet
    (`Authorization: Token <clé>`), ou un préfixe `Token`/`Bearer`, voire des espaces/retours.
    On ne garde que la clé."""
    t = (t or "").strip()
    t = re.sub(r"(?i)^\s*authorization\s*:\s*", "", t)
    t = re.sub(r"(?i)^\s*(?:bearer|token)\s+", "", t)
    return t.strip()


def _netbox_public(cfg):
    """Vue sûre (sans le token) pour le navigateur — calquée sur `_public` des switchs."""
    return {"url": cfg.get("url") or "", "verify_tls": bool(cfg.get("verify_tls")),
            "has_token": bool(cfg.get("token"))}


def _netbox_get(path, params=None):
    """GET sur l'API NetBox (auth header `Token`). Lecture seule. Lève DriverError."""
    if requests is None:
        raise DriverError("module 'requests' absent dans l'image")
    cfg = _load_netbox()
    base = (cfg.get("url") or "").rstrip("/")
    token = _clean_token(cfg.get("token"))   # défensif (tokens déjà stockés)
    if not base:
        raise DriverError("NetBox non configuré (URL manquante).")
    if not base.lower().startswith(("http://", "https://")):
        raise DriverError("URL NetBox invalide : elle doit commencer par http:// ou https://.")
    if not token:
        raise DriverError("NetBox non configuré (token manquant).")
    url = base + path
    try:
        r = requests.get(url, headers={"Authorization": f"Token {token}",
                                       "Accept": "application/json"},
                         params=params, verify=bool(cfg.get("verify_tls")), timeout=20)
    except requests.RequestException as e:
        raise DriverError(f"NetBox injoignable : {e}. Vérifiez l'URL, le token et le réseau.")
    if r.status_code in (401, 403):
        raise DriverError("NetBox : authentification refusée — vérifiez le token (lecture seule).")
    if r.status_code >= 400:
        raise DriverError(f"NetBox a répondu HTTP {r.status_code} sur {path}.")
    try:
        return r.json()
    except ValueError:
        raise DriverError(f"Réponse NetBox illisible sur {path}.")


def _netbox_paginate(path, params=None):
    """Suit la pagination NetBox (`results` + `next`) et renvoie la liste complète."""
    params = dict(params or {})
    params.setdefault("limit", 200)
    out, guard = [], 0
    data = _netbox_get(path, params)
    while True:
        out += data.get("results") or []
        nxt = data.get("next")
        guard += 1
        if not nxt or guard > 100:
            break
        # `next` est une URL absolue ; on rejoue via le même client en repassant l'offset.
        off = parse_qs(urlparse(nxt).query).get("offset", [None])[0]
        if off is None:
            break
        params["offset"] = off
        data = _netbox_get(path, params)
    return out


_NETBOX_SWITCH_ROLES = ("switch-reseau", "switch-reseau-poe", "routeur")


def _site_numbers(vlans, prefixes):
    """site_id -> n° BOBI (2ᵉ octet majoritaire des préfixes du site, via le join préfixe→VLAN→site)."""
    vlan_site = {}                       # vlan.id -> site.id
    for v in vlans:
        s = v.get("site") or {}
        if s.get("id") is not None:
            vlan_site[v.get("id")] = s["id"]
    tally = {}                           # site_id -> {octet: count}
    for p in prefixes:
        pv = p.get("vlan") or {}
        site_id = vlan_site.get(pv.get("id"))
        if site_id is None:
            continue
        m = re.match(r"^\d+\.(\d{1,3})\.", (p.get("prefix") or "").strip())
        if not m:
            continue
        oct2 = int(m.group(1))
        tally.setdefault(site_id, {})[oct2] = tally.setdefault(site_id, {}).get(oct2, 0) + 1
    return {sid: max(c, key=c.get) for sid, c in tally.items() if c}


def _netbox_sites():
    """Sites NetBox enrichis du n° BOBI déduit. [{id, slug, name, number}]."""
    sites = _netbox_paginate("/api/dcim/sites/")
    vlans = _netbox_paginate("/api/ipam/vlans/")
    prefixes = _netbox_paginate("/api/ipam/prefixes/")
    nums = _site_numbers(vlans, prefixes)
    return [{"id": s["id"], "slug": s.get("slug"), "name": s.get("name"),
             "number": nums.get(s["id"])} for s in sites]


def _netbox_site_devices(site_id):
    """Devices de rôle réseau (switch/routeur) d'un site → [{id, name, ip}]."""
    params = [("site_id", site_id)] + [("role", r) for r in _NETBOX_SWITCH_ROLES] + [("limit", 0)]
    devs = (_netbox_get("/api/dcim/devices/", params) or {}).get("results") or []
    out = []
    for d in devs:
        ip = (d.get("primary_ip") or {}).get("address") or ""
        out.append({"id": d["id"], "name": d.get("name"), "ip": ip.split("/")[0] if ip else ""})
    return out


def _netbox_request(method, path, payload=None):
    """POST/PATCH sur l'API NetBox (écriture). Renvoie l'objet JSON ; lève DriverError."""
    if requests is None:
        raise DriverError("module 'requests' absent dans l'image")
    cfg = _load_netbox()
    base = (cfg.get("url") or "").rstrip("/")
    token = _clean_token(cfg.get("token"))
    if not base or not token:
        raise DriverError("NetBox non configuré (URL/token).")
    try:
        r = requests.request(method, base + path,
                             headers={"Authorization": f"Token {token}", "Accept": "application/json"},
                             json=payload, verify=bool(cfg.get("verify_tls")), timeout=20)
    except requests.RequestException as e:
        raise DriverError(f"NetBox injoignable : {e}.")
    if r.status_code in (401, 403):
        raise DriverError("NetBox : écriture refusée (HTTP %d) — le token a-t-il les droits "
                          "d'écriture ? (et IP autorisée / non expiré)" % r.status_code)
    if r.status_code >= 400:
        try:
            detail = json.dumps(r.json(), ensure_ascii=False)[:300]
        except ValueError:
            detail = r.text[:200]
        raise DriverError(f"NetBox a refusé {method} {path} (HTTP {r.status_code}) : {detail}")
    try:
        return r.json() if r.content else {}
    except ValueError:
        return {}


def _slugify(s):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return s[:100] or "grp"


def _netbox_roles():
    """{nom de rôle: id} depuis /api/ipam/roles/."""
    return {r.get("name"): r.get("id") for r in _netbox_paginate("/api/ipam/roles/")}


def _netbox_find_vlan(vid, site_id):
    res = (_netbox_get("/api/ipam/vlans/", {"vid": vid, "site_id": site_id}) or {}).get("results") or []
    return res[0] if res else None


def _netbox_find_prefix(prefix):
    res = (_netbox_get("/api/ipam/prefixes/", {"prefix": prefix}) or {}).get("results") or []
    return res[0] if res else None


def _netbox_find_group(name):
    res = (_netbox_get("/api/ipam/vlan-groups/", {"name": name}) or {}).get("results") or []
    return res[0] if res else None


def _plan_meta(tpl, site_name):
    """Décline une variante en base d'adressage, rôle NetBox et nom de groupe.

    La BASE (1ᵉʳ octet) est lue sur le gabarit (`net_prefix`) : le plan d'adressage est une
    donnée de l'installation, pas du code. Absente, `base` vaut None et AUCUN préfixe n'est
    proposé à NetBox — on ne devine pas le réseau de celui qui installe l'outil.

    `plan` ne choisit plus qu'un vocabulaire NetBox (le nom du rôle et celui du groupe) ; il ne
    décide plus d'aucune adresse."""
    bureau = (tpl.get("plan") or "metier") == "bureautique"
    base = tpl.get("net_prefix")
    try:
        base = int(base)
        base = str(base) if 0 <= base <= 255 else None
    except (TypeError, ValueError):
        base = None
    return {"base": base,
            "role": "Bureautique" if bureau else "Technique",
            "group": "VLANs " + (site_name or "") + (" Bureautique" if bureau else "")}


def _netbox_push_variant(tpl, dry_run=True, approve=None):
    """Crée/aligne dans NetBox les VLAN + préfixes + groupe d'une variante. Idempotent, jamais de
    suppression. `dry_run` = aucune écriture (que des GET). `approve` = clés des écarts à PATCHer."""
    approve = set(approve or [])
    slug = (tpl.get("netbox_site") or "").strip()
    if not slug:
        raise DriverError("Variante sans site NetBox.")
    site_res = (_netbox_get("/api/dcim/sites/", {"slug": slug}) or {}).get("results") or []
    if not site_res:
        raise DriverError(f"Site NetBox « {slug} » introuvable.")
    site = site_res[0]
    site_id, site_name = site["id"], site.get("name") or slug
    try:
        number = int(tpl.get("site"))
    except (TypeError, ValueError):
        raise DriverError("N° de site (2ᵉ octet) manquant sur la variante.")
    mask = int(tpl.get("mask") or 24)
    meta = _plan_meta(tpl, site_name)
    role_id = _netbox_roles().get(meta["role"])
    actions = []

    def add(key, kind, label, action, detail=""):
        actions.append({"key": key, "kind": kind, "label": label, "action": action, "detail": detail})

    # ── Groupe de VLAN (find-or-create) ──
    grp = _netbox_find_group(meta["group"])
    grp_id = grp.get("id") if grp else None
    if grp:
        add("group:" + meta["group"], "group", meta["group"], "ok")
    else:
        add("group:" + meta["group"], "group", meta["group"], "create")
        if not dry_run:
            grp_id = (_netbox_request("POST", "/api/ipam/vlan-groups/",
                                      {"name": meta["group"], "slug": _slugify(meta["group"])}) or {}).get("id")

    # ── VLAN + préfixes ──
    for v in (tpl.get("vlans") or []):
        try:
            vid = int(v["id"])
        except (KeyError, ValueError, TypeError):
            continue
        name = (v.get("name") or f"VLAN{vid}").strip()
        vkey = f"vlan:{vid}"
        ex = _netbox_find_vlan(vid, site_id)
        vlan_id = ex.get("id") if ex else None
        if not ex:
            add(vkey, "vlan", f"VLAN {vid} · {name}", "create")
            if not dry_run:
                payload = {"vid": vid, "name": name, "site": site_id, "status": "active"}
                if role_id:
                    payload["role"] = role_id
                if grp_id:
                    payload["group"] = grp_id
                vlan_id = (_netbox_request("POST", "/api/ipam/vlans/", payload) or {}).get("id")
        else:
            diffs = []
            if ex.get("name") != name:
                diffs.append(f"nom: {ex.get('name')} → {name}")
            if role_id and (ex.get("role") or {}).get("name") != meta["role"]:
                diffs.append(f"rôle: {(ex.get('role') or {}).get('name') or '—'} → {meta['role']}")
            if grp_id and (ex.get("group") or {}).get("name") != meta["group"]:
                diffs.append(f"groupe: {(ex.get('group') or {}).get('name') or '—'} → {meta['group']}")
            if diffs:
                add(vkey, "vlan", f"VLAN {vid} · {name}", "diff", " ; ".join(diffs))
                if not dry_run and vkey in approve:
                    patch = {"name": name}
                    if role_id:
                        patch["role"] = role_id
                    if grp_id:
                        patch["group"] = grp_id
                    _netbox_request("PATCH", f"/api/ipam/vlans/{vlan_id}/", patch)
            else:
                add(vkey, "vlan", f"VLAN {vid} · {name}", "ok")

        if not meta["base"]:
            # Pas de 1ᵉʳ octet sur le gabarit : les VLAN et le groupe sont alignés, les préfixes
            # ne le sont pas. Un préfixe inventé irait s'inscrire dans NetBox, qui est la source
            # de vérité — le dire, plutôt que de choisir un réseau à la place de l'installateur.
            add(f"prefix:vlan{vid}", "prefix", f"VLAN {vid} · préfixe non proposé", "omis",
                "1ᵉʳ octet du plan non renseigné sur le gabarit : aucun préfixe n'est créé.")
            continue
        prefix = f"{meta['base']}.{number}.{vid}.0/{mask}"
        pkey = f"prefix:{prefix}"
        pex = _netbox_find_prefix(prefix)
        if not pex:
            add(pkey, "prefix", prefix, "create")
            if not dry_run:
                payload = {"prefix": prefix, "status": "active"}
                if role_id:
                    payload["role"] = role_id
                if vlan_id:
                    payload["vlan"] = vlan_id
                _netbox_request("POST", "/api/ipam/prefixes/", payload)
        else:
            diffs = []
            if role_id and (pex.get("role") or {}).get("name") != meta["role"]:
                diffs.append(f"rôle: {(pex.get('role') or {}).get('name') or '—'} → {meta['role']}")
            if vlan_id and (pex.get("vlan") or {}).get("vid") != vid:
                diffs.append(f"vlan lié: {(pex.get('vlan') or {}).get('vid') or '—'} → {vid}")
            if diffs:
                add(pkey, "prefix", prefix, "diff", " ; ".join(diffs))
                if not dry_run and pkey in approve:
                    patch = {}
                    if role_id:
                        patch["role"] = role_id
                    if vlan_id:
                        patch["vlan"] = vlan_id
                    if patch:
                        _netbox_request("PATCH", f"/api/ipam/prefixes/{pex['id']}/", patch)
            else:
                add(pkey, "prefix", prefix, "ok")

    summary = {k: sum(1 for a in actions if a["action"] == k)
               for k in ("create", "ok", "diff", "omis")}
    return {"dry_run": dry_run, "site": {"slug": slug, "name": site_name, "number": number},
            "plan": tpl.get("plan") or "metier", "actions": actions, "summary": summary}


def _tpl_rapproche(existants, propose, pris):
    """Gabarit existant correspondant à celui que NetBox propose, ou None.

    Le n° de site NE SUFFIT PLUS : deux plans peuvent le partager (un gabarit par base). On
    rapproche donc sur (site, 1ᵉʳ octet), puis — pour ne pas dupliquer les gabarits d'avant
    l'arrivée de `net_prefix`, qui n'en portent pas — sur un gabarit du même site dont la base
    n'est pas renseignée. `pris` retient les gabarits déjà appariés dans la même passe, pour
    qu'un seul existant n'absorbe pas deux propositions."""
    memes = [t for t in existants
             if t.get("site") == propose.get("site") and id(t) not in pris]
    for t in memes:
        if t.get("net_prefix") == propose.get("net_prefix"):
            pris.add(id(t)); return t
    for t in memes:
        if t.get("net_prefix") is None:
            pris.add(id(t)); return t
    return None


def _netbox_to_templates(vlans, prefixes):
    """Construit des gabarits (un par plan et par site) depuis les VLAN + préfixes NetBox.

    Forme lue : `<base>.<site>.<vid>.0/<masque>` — le 1ᵉʳ octet est la base du plan, le 2ᵉ le
    n° de site, le 3ᵉ le VID (confirmé par le VLAN lié quand il y en a un). AUCUNE base n'est
    présumée : celle du préfixe est reprise telle quelle dans `net_prefix`, et deux bases sur
    un même n° de site donnent deux gabarits distincts. On ne retient que les sous-réseaux
    d'ACCÈS : masque ≥ /24 et 3ᵉ octet non nul (supernets et conteneurs ignorés).
    Renvoie (templates, stats) pour l'aperçu."""
    vlan_name = {}
    for v in vlans:
        try:
            vlan_name[int(v.get("vid"))] = (v.get("name") or "").strip()
        except (TypeError, ValueError):
            continue
    sites = {}            # site_n -> {"masks": {mask: count}, "vlans": {vid: name}}
    skipped_supernet = skipped_other = 0
    linked = unlinked = 0
    anomalies = []        # VLAN lié dont le VID ≠ 3ᵉ octet (à vérifier côté NetBox)
    for p in prefixes:
        m = re.match(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})/(\d{1,2})$",
                     (p.get("prefix") or "").strip())
        if not m:
            skipped_other += 1               # format inattendu (IPv6, préfixe nommé, etc.)
            continue
        base = m.group(1)
        site_n, third, mask = int(m.group(2)), int(m.group(3)), int(m.group(5))
        if mask < 24 or third == 0:          # supernet / conteneur / base → ignoré
            skipped_supernet += 1
            continue
        pv = p.get("vlan")
        if isinstance(pv, dict) and pv.get("vid") is not None:
            try:
                vid = int(pv["vid"])
            except (TypeError, ValueError):
                vid = third
            if vid != third:
                anomalies.append({"prefix": p.get("prefix"), "vid": vid, "third": third})
            nm = (pv.get("name") or "").strip() or vlan_name.get(vid) or f"VLAN{vid}"
            linked += 1
        else:                                # préfixe non lié → VID = 3ᵉ octet (convention BOBI)
            vid = third
            nm = vlan_name.get(vid) or f"VLAN{vid}"
            unlinked += 1
        ent = sites.setdefault((base, site_n), {"masks": {}, "vlans": {}})
        ent["vlans"][vid] = nm
        ent["masks"][mask] = ent["masks"].get(mask, 0) + 1
    tpls = []
    # Un n° de site peut porter deux plans : le nom du gabarit ne les confond pas.
    compte = {}
    for _, n in sites:
        compte[n] = compte.get(n, 0) + 1
    multi = {n for n, c in compte.items() if c > 1}
    for base, site_n in sorted(sites, key=lambda k: (k[1], int(k[0]))):
        ent = sites[(base, site_n)]
        mask = max(ent["masks"], key=ent["masks"].get) if ent["masks"] else 24
        vlist = [{"id": vid, "name": ent["vlans"][vid]} for vid in sorted(ent["vlans"])]
        nom = f"Site {site_n}" + (f" · {base}.x" if site_n in multi else "")
        tpls.append({"name": nom, "site": site_n, "net_prefix": int(base), "gw_host": 254,
                     "mask": mask, "vlans": vlist,
                     "raw_cli": {"cisco_nxos": "", "mikrotik_ros": ""}})
    stats = {"skipped_supernet": skipped_supernet, "skipped_other": skipped_other,
             "linked": linked, "unlinked": unlinked, "anomalies": anomalies}
    return tpls, stats


# ─── Topologie : liens manuels + découverte LLDP/voisins + débit ─────────────

def _save_links(links):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = LINKS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(links, f, ensure_ascii=False, indent=2)
    os.replace(tmp, LINKS_FILE)


def _load_links():
    try:
        with open(LINKS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except (FileNotFoundError, ValueError):
        return []


def _match_neighbor(nb, switches):
    """Apparie un voisin découvert à un switch de l'inventaire (par nom/identité ou IP de
    gestion). Renvoie l'id du switch, ou None."""
    name = (nb.get("name") or "").strip().lower()
    ip = (nb.get("ip") or "").strip()
    for s in switches:
        if name and name == (s.get("name") or "").strip().lower():
            return s["id"]
        if ip and ip == (s.get("host") or "").strip():
            return s["id"]
    return None


_topo = {"discovered": [], "rates": {}, "ts": ""}
_topo_lock = threading.Lock()

TOPOLOGY_FILE = os.path.join(DATA_DIR, "topology.json")


def _merge_link_edges(manual, discovered):
    """Liens inter-switch dédupliqués (manuels + auto-découverts), SANS débit.
    Forme : {id?, a, a_port, b, b_port, source}. Partagé par _topology() (UI) et la
    persistance topology.json (lue en RO par d'autres outils, ex. monitoring_2110)."""
    def key(a, ap, b, bp):
        return tuple(sorted([(a, str(ap or "")), (b, str(bp or ""))]))
    edges, seen = [], {}
    for l in manual:
        k = key(l["a"], l.get("a_port"), l["b"], l.get("b_port"))
        ed = {"id": l.get("id"), "a": l["a"], "a_port": l.get("a_port") or "",
              "b": l["b"], "b_port": l.get("b_port") or "", "source": "manuel"}
        seen[k] = ed
        edges.append(ed)
    for e in discovered:
        k = key(e["a"], e["a_port"], e["b"], e["b_port"])
        if k in seen:
            if seen[k]["source"] == "manuel":      # lien manuel confirmé par la découverte
                seen[k]["source"] = "manuel+auto"
            continue                                # sinon doublon réciproque → on ignore
        ed = {"a": e["a"], "a_port": e.get("a_port") or "", "b": e["b"],
              "b_port": e.get("b_port") or "", "source": e.get("source") or "auto"}
        seen[k] = ed
        edges.append(ed)
    return edges


def _write_topology_file(discovered):
    """Écrit la topologie (liens) dans le volume /data, pour partage RO inter-outils.
    Best-effort : ne lève jamais (la topologie reste servie par l'endpoint /topology)."""
    try:
        edges = _merge_link_edges(_load_links(), discovered)
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = TOPOLOGY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"edges": edges, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")},
                      f, ensure_ascii=False, indent=2)
        os.replace(tmp, TOPOLOGY_FILE)
    except Exception as e:
        print(f"TOPO: écriture topology.json KO ({e})", flush=True)


def _poll_topology():
    switches = _load()
    by_id = {s["id"]: s for s in switches}
    discovered = []
    for s in switches:
        try:
            drv = _driver(s)
            nbs = drv.discover_neighbors() if hasattr(drv, "discover_neighbors") else []
        except Exception:
            nbs = []
        for nb in nbs:
            rid = _match_neighbor(nb, switches)
            if rid and rid != s["id"]:
                discovered.append({"a": s["id"], "a_port": nb.get("local_port") or "",
                                   "b": rid, "b_port": nb.get("remote_port") or "", "source": "auto"})
    # ports à échantillonner = extrémités de liens (manuels + découverts)
    portmap = {}
    for e in discovered:
        portmap.setdefault(e["a"], set()).add(e["a_port"])
    for l in _load_links():
        portmap.setdefault(l["a"], set()).add(l.get("a_port") or "")
        portmap.setdefault(l["b"], set()).add(l.get("b_port") or "")
    rates = {}
    for sid, ports in portmap.items():
        sw = by_id.get(sid)
        if not sw:
            continue
        try:
            drv = _driver(sw)
            rates[sid] = drv.port_rates([p for p in ports if p]) if hasattr(drv, "port_rates") else {}
        except Exception:
            rates[sid] = {}
    with _topo_lock:
        _topo["discovered"] = discovered
        _topo["rates"] = rates
        _topo["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _write_topology_file(discovered)       # partage RO inter-outils (cf. monitoring_2110)


def _topo_loop():
    while True:
        try:
            _poll_topology()
        except Exception:
            pass
        time.sleep(60)


# ─── Inventaire persistant ──────────────────────────────────

def _load():
    try:
        with open(STORE, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (FileNotFoundError, ValueError):
        return []


def _save(switches):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = STORE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(switches, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STORE)


# ─── Dernière lecture réussie des ports, par switch (affichage immédiat) ─────
# Un fichier par switch : la lecture d'une pile pèse des centaines de ports, et réécrire un
# fichier commun à chaque rafraîchissement de chaque switch serait du gaspillage. Sur disque,
# pour survivre au redémarrage du conteneur et au rechargement de la page — les deux moments où
# l'exploitant attendait le plus longtemps devant un écran vide.
PORTS_CACHE_DIR = os.path.join(DATA_DIR, "ports_cache")
_ports_cache_mem = {}
_ports_cache_lock = threading.Lock()
_PORTS_CACHE_ECART = 30.0      # s — au plus une écriture disque par switch toutes les 30 s


def _ports_cache_ecrire(sid, res):
    """Mémoire toujours à jour ; disque au plus toutes les 30 s par switch."""
    if not sid or not isinstance(res, dict):
        return
    maintenant = time.time()
    # En UTC EXPLICITE (« Z ») : le conteneur tourne en UTC, le navigateur dans le fuseau de
    # l'exploitant — une heure sans fuseau s'affichait décalée de deux heures en été.
    snap = dict(res, cached_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(maintenant)))
    with _ports_cache_lock:
        dernier_disque = (_ports_cache_mem.get(sid) or (0.0, None))[0]
        ecrire = maintenant - dernier_disque >= _PORTS_CACHE_ECART
        _ports_cache_mem[sid] = (maintenant if ecrire else dernier_disque, snap)
    if not ecrire:
        return
    try:
        os.makedirs(PORTS_CACHE_DIR, exist_ok=True)
        chemin = os.path.join(PORTS_CACHE_DIR, re.sub(r"[^\w-]", "_", sid) + ".json")
        tmp = chemin + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, chemin)
    except OSError:
        pass                    # le cache est un confort : son échec ne doit rien empêcher


def _ports_cache_lire(sid):
    with _ports_cache_lock:
        ent = _ports_cache_mem.get(sid)
    if ent:
        return ent[1]
    try:
        with open(os.path.join(PORTS_CACHE_DIR, re.sub(r"[^\w-]", "_", sid) + ".json"),
                  encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _public(sw):
    """Vue sûre d'un switch (sans le mot de passe) pour le navigateur."""
    return {k: v for k, v in sw.items() if k not in ("password", "secret", "_state")} | {
        "has_password": bool(sw.get("password")), "has_secret": bool(sw.get("secret"))}


def _find(switches, sid):
    return next((s for s in switches if s.get("id") == sid), None)


# ─── Découverte MNDP : trouver un MikroTik dont on ignore l'adresse ─────────
# C'est le protocole d'annonce de MikroTik, celui dont Winbox se sert pour lister les
# équipements du segment. Il répond à la question du terrain : « le switch est branché, mais
# je ne sais pas quelle adresse il a ».
#
# UDP/5678 en DIFFUSION. On sollicite avec quatre octets nuls, les voisins répondent aussitôt ;
# ils émettent aussi spontanément toutes les 30 s environ. Format relevé sur le parc — en-tête
# de 4 octets, puis des TLV « type(2) longueur(2) valeur » :
#
#     0001 MAC (6 octets)     0005 identité      0007 version
#     0008 constructeur       000a temps d'activité   000c modèle
#
# ⚠ Ce que ça NE FAIT PAS : se connecter sans IP. Winbox sait le faire par un protocole
# propriétaire en trames Ethernet brutes ; mais ni l'API REST de RouterOS ni les points « .b »
# de SwOS n'existent sur ce canal — ils sont en HTTP, donc en IP. Découvrir l'adresse est donc
# tout ce qui est utile, et c'est suffisant : un MikroTik neuf répond en 192.168.88.1.
#
# ⚠ La diffusion ne traverse PAS le NAT de Docker : depuis le conteneur, on n'entend que
# soi-même — vérifié. La découverte n'a donc de sens que sur la VERSION TERRAIN, où le
# processus est sur le segment. En central, la route répond en le disant plutôt que de rendre
# une liste vide qu'on prendrait pour « aucun équipement ».
MNDP_PORT = 5678
MNDP_TLV = {1: "mac", 5: "identity", 7: "version", 8: "vendor", 12: "model"}


def _mndp_decode(data):
    """Trame MNDP → dict. Rend {} si elle n'est pas exploitable."""
    if len(data) < 8:
        return {}
    out, i = {}, 4                      # les 4 premiers octets sont un en-tête, pas un TLV
    while i + 4 <= len(data):
        typ = int.from_bytes(data[i:i + 2], "big")
        lng = int.from_bytes(data[i + 2:i + 4], "big")
        i += 4
        if lng > len(data) - i:
            break
        val, i = data[i:i + lng], i + lng
        cle = MNDP_TLV.get(typ)
        if not cle:
            continue
        if cle == "mac":
            out[cle] = ":".join("%02x" % b for b in val) if len(val) == 6 else val.hex()
        else:
            out[cle] = val.decode("utf-8", "replace").strip("\x00").strip()
    return out


def _mndp_possible():
    """(possible ?, motif). Dit AVANT d'écouter si la découverte a une chance d'aboutir.

    Écouter cinq secondes pour rendre une liste vide n'apprend rien à personne : l'utilisateur
    conclut à une panne, ou à un switch débranché, alors que le processus n'était simplement pas
    sur le bon réseau. On refuse donc explicitement, en disant quoi faire à la place.

    Le marqueur retenu est le CONTENEUR (`/.dockerenv`), et non l'absence de réponse : un
    conteneur Docker en réseau ponté est derrière un NAT que la diffusion ne traverse pas —
    vérifié, on n'y entend que sa propre sollicitation. C'est une propriété de l'hébergement,
    connue d'avance, pas un aléa du réseau qu'il faudrait éprouver à chaque fois."""
    if os.path.exists("/.dockerenv"):
        return False, ("La découverte écoute une diffusion réseau, qui ne traverse pas le "
                       "conteneur où tourne cet outil. Elle ne trouverait rien, quel que soit "
                       "le matériel branché. Utilisez la VERSION TERRAIN, qui tourne directement "
                       "sur le portable — c'est justement la situation pour laquelle elle existe.")
    return True, None


def _qui_tient_le_port(port):
    """Nom du ou des processus qui occupent le port UDP. Au mieux, et sans jamais lever.

    Un « [Errno 48] Address already in use » n'indique rien à fermer. Sur le terrain le coupable
    est presque toujours Winbox, qui écoute MNDP en permanence : le nommer transforme un code
    d'erreur en geste. Best-effort assumé — `lsof` peut être absent, ou ne pas voir les processus
    d'un autre utilisateur ; on se tait alors plutôt que d'accuser au hasard."""
    try:
        out = subprocess.run(["lsof", "-nP", "-iUDP:%d" % int(port)],
                             capture_output=True, text=True, timeout=3).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    moi, noms = str(os.getpid()), []
    for ligne in out.splitlines()[1:]:
        col = ligne.split()
        # On ne s'accuse pas nous-mêmes : le lanceur terrain est un processus comme un autre.
        if len(col) >= 2 and col[1] != moi and col[0] not in noms:
            noms.append(col[0])
    return ", ".join(noms)


def _mndp_scan(duree=5.0):
    """[{ip, mac, identity, model, version}] des MikroTik du segment, triés par adresse.

    Ne lève jamais : sur une machine qui refuse la diffusion, on rend une liste vide et le
    motif — un écran de découverte qui plante est pire qu'un écran qui explique."""
    vus, motif = {}, None
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # macOS/BSD : SO_REUSEADDR ne PARTAGE pas un port UDP, il n'autorise que la reprise d'une
        # adresse en TIME_WAIT. C'est SO_REUSEPORT qui admet deux écouteurs — d'où le « Address
        # already in use » remonté du terrain là où Linux ne bronche pas. Il ne sauve que si
        # l'autre écouteur l'a posé aussi, ce qui ne se commande pas : d'où le message ci-dessous.
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(1.0)
        s.bind(("", MNDP_PORT))
        try:
            s.sendto(b"\x00\x00\x00\x00", ("255.255.255.255", MNDP_PORT))
        except OSError:
            pass                        # certains réseaux refusent la diffusion : on écoute quand même
        fin = time.time() + max(1.0, min(float(duree), 15.0))
        while time.time() < fin:
            try:
                data, src = s.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            info = _mndp_decode(data)
            if not info.get("mac"):
                continue                # notre propre sollicitation, ou une trame illisible
            info["ip"] = src[0]
            vus[src[0]] = info
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            qui = _qui_tient_le_port(MNDP_PORT)
            motif = ("le port %d est déjà pris%s, et l'outil ne peut pas se rabattre ailleurs : "
                     "les MikroTik diffusent DEPUIS et VERS ce port précis, et ne répondent nulle "
                     "part ailleurs — vérifié sur le parc. Fermez l'application qui l'occupe, puis "
                     "réécoutez : c'est le plus souvent Winbox, qui écoute MNDP pour peupler sa "
                     "liste « Neighbors »." % (MNDP_PORT, " par %s" % qui if qui else ""))
        else:
            motif = str(e)
    finally:
        s.close()
    return sorted(vus.values(), key=lambda d: [int(x) for x in d["ip"].split(".")]), motif


# ─── Nommage SW-P-08 : code du switch et libellé de port ────────────────────
# Le protocole ne transporte que DOUZE caractères par signal (CHAR_LENGTHS = 4, 8, 12 : le fil
# porte un index de longueur, il n'existe pas de 16). Et le contrôleur tronque en silence :
# mesuré sur le VSM de production le 2026-08-17, 1992 de ses 2000 sources arrivaient sous une
# seule et même chaîne, leurs noms ne différant qu'au treizième caractère.
#
# D'où la forme « CODE Type-numéro », discriminant en tête : le code du switch d'abord, court et
# UNIQUE, puis le type de port et son numéro d'étiquette. Aucun caractère n'est dépensé en
# préfixe commun — c'est exactement l'erreur qui rend le nommage IPG actuel illisible.
SWP08_LABEL_MAX = 12           # plafond dur du protocole
SWP08_CODE_MAX = 5             # laisse 6 caractères au port, plus l'espace
_TYPE_COURT = {"QSFP": "Q", "S28": "S28", "SFP": "S", "Eth": "E"}


def _swp08_auto_code(name, pris=()):
    """Code court PROPOSÉ pour un switch, distinct de ceux déjà `pris`.

    Initiales des mots, puis TOUS les chiffres du nom dans l'ordre — pas seulement le dernier
    groupe. « Switch B13-1 » vaut « SB131 » et non « SB1 », qui perdait la baie et entrait en
    collision avec « Switch B1-… ». Constaté sur une instance de production.

    Ce n'est qu'une proposition : deux noms peuvent toujours y tomber pareil, et l'on suffixe
    alors. Ce qu'on ne fait PLUS, c'est refuser la création sur une valeur que personne n'a
    choisie — l'opérateur se retrouvait bloqué à l'enregistrement par un champ qu'il avait
    laissé vide, sans savoir quoi y mettre."""
    base = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    mots = [m for m in re.split(r"[^A-Za-z0-9]+", base) if m]
    lettres = "".join(m[0] for m in mots if m[0].isalpha()).upper()
    # Les chiffres SONT SOUVENT COLLÉS aux lettres (« B13 ») : ne retenir que les mots
    # purement numériques perdait la baie et faisait tomber « Switch B13-1 » sur « SB1 ».
    chiffres = "".join(re.findall(r"\d", base))
    propose = (lettres + chiffres)[:SWP08_CODE_MAX] or "SW"
    deja = {str(x).upper() for x in pris}
    if propose.upper() not in deja:
        return propose
    # Suffixe numérique, en rognant la tête pour rester dans la largeur : un code tronqué reste
    # utilisable, un code refusé bloque la saisie.
    for n in range(2, 100):
        suff = str(n)
        cand = propose[:SWP08_CODE_MAX - len(suff)] + suff
        if cand.upper() not in deja:
            return cand
    return propose


def _swp08_code(sw, pris=()):
    """Code SW-P-08 du switch : celui SAISI, sinon la proposition automatique.

    `pris` sert à proposer un code libre quand plusieurs switchs sans code saisi tomberaient sur
    la même initiale — la proposition s'écarte, plutôt que de faire échouer un enregistrement."""
    return (sw.get("swp08_code") or "").strip() or _swp08_auto_code(sw.get("name"), pris)


def _model_port_lanes(modele, position):
    """Voies par cage déclarées pour cette position, ou 0.

    Une cage QSFP+ se présente à SwOS comme QUATRE ports consécutifs — le CRS354 en a deux,
    soit les ports 53 à 60. Vos exploitants les nomment « QSFP+1.1 » à « QSFP+2.4 », et c'est
    ce que dit la sérigraphie : la cage, puis la voie. Le catalogue porte donc ce découpage,
    puisque rien sur le fil ne le révèle."""
    for plage in (modele or {}).get("port_types") or []:
        try:
            if int(plage.get("first", 0)) <= position <= int(plage.get("last", 0)):
                return int(plage.get("lanes") or 0)
        except (TypeError, ValueError):
            continue
    return 0


def _model_port_type(modele, position):
    """Type déclaré À LA MAIN pour cette position dans le catalogue de modèles, ou None.

    SwOS ne distingue pas le SFP+ du QSFP — il rend un simple nombre de ports optiques, toujours
    les derniers. Sur un CRS354 les douze « optiques » mélangent 4 SFP+ et 8 voies de QSFP, et
    aucune lecture ne permet de les séparer. Le catalogue porte donc des plages explicites,
    saisies dans l'écran « Modèles »."""
    for plage in (modele or {}).get("port_types") or []:
        try:
            if int(plage.get("first", 0)) <= position <= int(plage.get("last", 0)):
                t = str(plage.get("type") or "").strip()
                if t:
                    return t
        except (TypeError, ValueError):
            continue
    return None


def _swp08_port_label(code, name, kind, position, modele=None, rang=None):
    """Libellé d'un port, garanti dans les douze caractères.

    `rang` est le numéro DANS SA FAMILLE quand l'appelant a su le calculer (cf. `_swp08_rangs`) ;
    il ne sert qu'aux ports dont le nom ne porte pas déjà son numéro — SwOS et son « Port53 ».
    Là où l'équipement numérote lui-même par famille, c'est SON numéro qui prime : le libellé
    doit correspondre à ce qui est écrit sur la face avant, pas à un compte que nous refaisons.

    Si « CODE Type-numéro » déborde — un `QSFP-12` derrière un code de cinq lettres fait treize —
    on abrège le type à sa première lettre plutôt que de laisser le contrôleur couper où il veut.
    Une troncature aveugle mangerait le NUMÉRO, c'est-à-dire le seul discriminant."""
    # `rang` peut être un entier (4) ou une désignation cage.voie (« 2.3 ») : il est repris tel
    # quel dans le libellé. Seule sa forme entière sert de repli au calcul du numéro.
    type_, num = _port_type_num(name, kind, (rang if isinstance(rang, int) else None) or position)
    force = _model_port_type(modele, position)
    if force:
        type_ = force
        if rang:
            num = rang          # le type vient du modèle : son rang de famille aussi
    lab = "%s %s-%s" % (code, type_, num)
    if len(lab) > SWP08_LABEL_MAX:
        lab = "%s %s-%s" % (code, _TYPE_COURT.get(type_, type_[:1]), num)
    return lab[:SWP08_LABEL_MAX]


def _swp08_rangs(ports, modele):
    """[rang dans la famille] pour chaque port, ou None quand l'équipement le dit déjà lui-même.

    Sert aux transports qui ne nomment pas leurs ports (SwOS : « Port1 » à « Port60 », sans le
    moindre type). Le découpage vient du catalogue de modèles quand il est renseigné — c'est le
    seul endroit qui sépare le SFP+ du QSFP — sinon de la classe physique lue sur l'équipement.
    Ainsi un CRS354 rend Eth-1…48, SFP-1…4, QSFP-1…8, comme sa sérigraphie."""
    out, compteurs = [], {}
    for i, p in enumerate(ports, start=1):
        nom = p.get("name") or ""
        # Le nom porte son propre numéro de famille : on ne le recalcule pas.
        if re.match(r"[A-Za-z+]*(?:sfp|qsfp|ether|eth|xe|te|gi)", nom.split(" ")[0], re.I):
            out.append(None)
            continue
        fam = _model_port_type(modele, i) or ("SFP" if (p.get("kind") or "") == "sfp" else "Eth")
        compteurs[fam] = compteurs.get(fam, 0) + 1
        n = compteurs[fam]
        voies = _model_port_lanes(modele, i)
        # Cage éclatée : on rend « cage.voie » plutôt qu'un rang continu, pour que le libellé
        # corresponde à ce qui est écrit sur la face avant (QSFP-1.1 … QSFP-2.4).
        out.append("%d.%d" % ((n - 1) // voies + 1, (n - 1) % voies + 1) if voies > 1 else n)
    return out


# ─── Statut joignable / injoignable (cache + sondage de fond) ────────────────

_status = {}                # {sid: {"reachable": bool, "last_checked": iso}}
_status_lock = threading.Lock()


# ── Schéma et port : une PAIRE, et un défaut par TRANSPORT ──
# SwOS n'a pas de TLS — son interface web est en clair, il n'y a rien à écouter sur 443.
# NX-API et l'API REST de RouterOS sont en HTTPS. Un défaut unique (https) pour tous les
# transports proposait donc une combinaison IMPOSSIBLE dès qu'on choisissait SwOS, et l'échec
# prenait le visage d'une panne réseau (timeout de 3 s) plutôt que d'une erreur de saisie.
# Le Catalyst se pilote en CLI : son « schéma » est SSH, port 22 — et c'est aussi ce port que
# le test de joignabilité doit frapper, pas un 443 qu'un 2960 n'a jamais ouvert.
_SCHEME_BY_TRANSPORT = {"swos": "http", "nxapi": "https", "ros_rest": "https", "sim": "http",
                        "ios_ssh": "ssh", "netgear_ssh": "ssh", "snmp": "snmp"}
_PORT_BY_SCHEME = {"http": 80, "https": 443, "ssh": 22, "snmp": 161}


def _default_scheme(transport):
    return _SCHEME_BY_TRANSPORT.get((transport or "sim").lower(), "https")


def _coerce_port(port, scheme):
    """Port à retenir pour ce schéma, ou None (= dérivé du schéma). Un port qui n'est QUE le
    défaut de l'AUTRE schéma est une valeur RÉSIDUELLE : le champ garde l'ancienne saisie quand
    on bascule http↔https, et l'on se retrouve avec un « http://switch:443 » qui échoue autant
    que ce qu'on essayait de corriger. Un port réellement choisi (8080, 8291…) est conservé."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return None
    if p in _PORT_BY_SCHEME.values() and p != _PORT_BY_SCHEME.get(scheme):
        return None
    return p


def _check_scheme(transport, scheme):
    """(ok, message) — refuse une paire que le matériel ne peut pas honorer. Mieux vaut le dire
    à l'enregistrement qu'attendre un timeout muet à chaque sondage."""
    if (transport or "").lower() == "swos" and (scheme or "").lower() == "https":
        return False, ("SwOS ne fait pas de TLS : son interface web est en HTTP. "
                       "Choisissez le schéma « http » (port 80).")
    t, sc = (transport or "").lower(), (scheme or "").lower()
    par_ssh = t in ("ios_ssh", "netgear_ssh")
    if par_ssh and sc != "ssh":
        return False, ("Ce pilote passe par la CLI en SSH : choisissez le schéma "
                       "« ssh » (port 22).")
    if not par_ssh and sc == "ssh":
        return False, "Le schéma « ssh » est réservé aux pilotes en CLI (Catalyst, Netgear)."
    if (t == "snmp") != (sc == "snmp"):
        return False, ("Le schéma « snmp » (UDP 161) va avec le pilote SNMP générique, et "
                       "seulement avec lui.")
    return True, None


def _switch_addr(sw):
    """(host, port) à tester pour la joignabilité, selon le vendeur."""
    host = (sw.get("host") or "").strip()
    scheme = (sw.get("scheme") or _default_scheme(sw.get("transport"))).lower()
    port = sw.get("port") or _PORT_BY_SCHEME.get(scheme, 443)
    return host, int(port)


_REACH_ESSAIS = 3              # tentatives avant de déclarer injoignable
_REACH_TIMEOUT = 1.0           # par tentative — le budget total reste celui d'avant (3 s)


def _reachable(sw):
    """Test TCP léger (joignable/injoignable). Le simulateur est toujours joignable.

    TROIS tentatives d'une seconde plutôt qu'UNE de trois : même temps d'attente au pire, mais
    trois chances au lieu d'une. Ce n'est pas une précaution théorique — mesuré le 2026-08-18 sur
    un sous-réseau de gestion, le chemin perdait un paquet SYN sur deux. Les équipements
    répondaient en 1 ms quand le paquet passait, et les « latences » de 1025, 2047 et 3063 ms
    observées n'étaient que les retransmissions de TCP. Un sondage à une seule tentative tirait
    donc à pile ou face : des switchs bien vivants disparaissaient de la grille du contrôleur
    d'un cycle à l'autre, puis revenaient. À 50 % de perte, une tentative rate une fois sur deux,
    trois ratent une fois sur huit.

    Ça n'excuse pas le réseau et ça ne le répare pas : ça évite seulement qu'un défaut de chemin
    se traduise par une surface de contrôle qui clignote. Contrepartie assumée : un équipement
    qui mettrait plus d'une seconde à ACCEPTER une connexion serait désormais vu injoignable —
    sur ce parc les réponses saines sont à 1 ms, la marge reste large."""
    if (sw.get("transport") or "sim").lower() == "sim":
        return True
    if (sw.get("transport") or "").lower() == "snmp":
        # SNMP est en UDP : une connexion TCP échouerait sur un agent bien vivant.
        return snmp_joignable(sw)
    host, port = _switch_addr(sw)
    if not host:
        return False
    for _ in range(_REACH_ESSAIS):
        try:
            with socket.create_connection((host, port), timeout=_REACH_TIMEOUT):
                return True
        except OSError:
            continue
    return False


_REACH_DOWN_APRES = 2          # cycles de sondage ratés d'affilée avant de déclarer injoignable
_reach_echecs = {}             # {sid: échecs consécutifs}


def _poll_status():
    switches = _load()
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for sw in switches:
        brut = _reachable(sw)
        # HYSTÉRÉSIS. Les trois tentatives de `_reachable` couvrent trois secondes ; sur un
        # chemin dont la perte est PAR RAFALES, elles tombent parfois toutes dans la même
        # mauvaise fenêtre. Mesuré le 2026-08-18 : même à trois essais, l'état battait encore
        # d'un cycle à l'autre. On exige donc deux cycles ratés d'affilée — trente secondes
        # d'écart, donc deux rafales distinctes — avant de déclarer un switch injoignable.
        #
        # Ce qui se joue n'est pas l'affichage : la grille conserve les derniers ports connus.
        # C'est le JOURNAL, et les alertes e-mail qui en découlent — 45 des 59 événements
        # enregistrés venaient de trois équipements sur un chemin qui perd un paquet sur deux.
        # Une supervision qui crie sans arrêt ne se lit plus, donc ne protège plus.
        sid = sw["id"]
        if brut:
            _reach_echecs[sid] = 0
            ok = True
        else:
            n = _reach_echecs.get(sid, 0) + 1
            _reach_echecs[sid] = n
            precedent = (_status.get(sid) or {}).get("reachable")
            # Jamais sondé : on prend le résultat tel quel, sinon un switch réellement absent
            # resterait « joignable » un cycle de plus au démarrage.
            ok = False if (n >= _REACH_DOWN_APRES or precedent is None) else bool(precedent)
        with _status_lock:
            prev = _status.get(sw["id"])
            _status[sw["id"]] = {"reachable": ok, "last_checked": now}
        # Supervision niveau 1 (auto) : journaliser les transitions de joignabilité.
        if prev is not None and bool(prev.get("reachable")) != ok:
            _log_event(sw["id"], sw.get("name"),
                       "switch_up" if ok else "switch_down",
                       "info" if ok else "error",
                       "redevenu joignable" if ok else "injoignable")
    # purge des switchs supprimés
    ids = {s["id"] for s in switches}
    with _status_lock:
        for sid in list(_status):
            if sid not in ids:
                _status.pop(sid, None)


def _status_loop():
    while True:
        try:
            _poll_status()
        except Exception:
            pass
        time.sleep(30)


# ─── Arbre Ember+ : cache réactif (stale-while-revalidate + fond) ────────────
# Les états de port se lisent en I/O réseau ; pour que l'arbre Ember+ (consommé par VSM)
# reste RÉACTIF, on ne lit JAMAIS les switchs en synchrone sur le chemin de lecture : on
# sert le dernier arbre connu et on rafraîchit en tâche de fond. Si une info n'est pas
# (encore) revenue, ce sera pour le prochain tour — on garde le cache. Garde-fou : un switch
# marqué injoignable (cache _status) n'est pas sollicité (pas d'attente de timeout) et
# conserve ses derniers ports connus au lieu de disparaître de l'arbre.
_EMBER_TTL = 30.0
_ember_lock = threading.Lock()
_ember_cache = {"ts": 0.0, "nodes": None}   # dernier arbre construit (None = jamais)
_ember_ports = {}                            # {sid: [ports]} dernier list_ports réussi
_ember_vlans = {}                            # {sid: [{vid,name}]} dernier list_vlans réussi
_ember_meta = {}                             # {sid: {"model_key": …}} — le modèle sert au
                                             # nommage SW-P-08 (plages SFP+/QSFP saisies à la main)
_ember_refreshing = False

# ─── Retrait de la matrice VLAN Ember+ (2026-08-18) ─────────────────────────
# La matrice « Affectation VLAN » (nœud 9000) et son nœud « Infos » (9001) ont été retirés :
# l'affectation des VLAN se pilote désormais par la GRILLE SW-P-08 (cf. `_swp08_grid`), qui
# porte des NOMS là où Ember+ n'émettait que des numéros — et qui s'ingère en bloc au lieu de
# se câbler crosspoint par crosspoint. Les deux ont coexisté le temps de la validation ; les
# garder aurait entretenu deux portes vers le même geste, pour aucun gain.
#
# La NUMÉROTATION a été reprise à l'identique par la grille SW-P-08 (slot × 100 + position),
# précisément pour qu'un opérateur qui connaissait le port 219 le retrouve au même endroit.
#
# ⚠ Ce qui RESTE dans l'arbre Ember+ : les nœuds par switch (Joignable, Adresse, description et
# activation par port, rappel de configuration). Ce sont des PARAMÈTRES, pas du routage, et
# c'est ce qu'Ember+ fait bien. Le cache `_ember_ports` / `_ember_vlans` / `_ember_meta` sert
# maintenant les deux protocoles, malgré son nom.

# ── Slots VSM : affectation EXPLICITE switch → slot (bloc de 100). Sans slot = exclu d'Ember+ ──
def _switch_slot(sw):
    """Slot VSM explicite du switch (entier ≥ 1) ou None si non assigné."""
    try:
        s = int(sw.get("slot"))
    except (TypeError, ValueError):
        return None
    return s if s >= 1 else None


def _slotted(switches):
    """[(slot, sw)] des switchs portant un slot valide, triés par slot. Les autres sont exclus
    (non pilotables par VSM). Le slot fixe le bloc de targets (slot×100) et l'id du nœud switch.

    Un slot en DOUBLON est écarté et signalé : le conserver reviendrait à laisser l'ordre de
    la liste décider quel switch reçoit un crosspoint. Mieux vaut un switch absent de la
    matrice — cela se voit — qu'un switch qui répond à la place d'un autre."""
    out = [(_switch_slot(sw), sw) for sw in switches]
    vus, garde = set(), []
    for slot, sw in sorted([(s, sw) for s, sw in out if s], key=lambda t: t[0]):
        if slot in vus:
            print("switch_ports: slot VSM %d en doublon — switch %s (%s) écarté de la matrice"
                  % (slot, sw.get("name") or "?", sw.get("id")), flush=True)
            continue
        vus.add(slot)
        garde.append((slot, sw))
    return garde


def _migrate_slots():
    """Seed unique : tout switch sans slot reçoit le prochain slot libre (ordre par id), ce qui
    FIGE la numérotation historique (1,2,3… par tri id) sans rien décaler. Idempotent."""
    with _lock:
        switches = _load()
        used = {_switch_slot(s) for s in switches if _switch_slot(s)}
        changed, nxt = False, 1
        for sw in sorted(switches, key=lambda s: s.get("id") or ""):
            if _switch_slot(sw) is None:
                while nxt in used:
                    nxt += 1
                sw["slot"], changed = nxt, True
                used.add(nxt)
        if changed:
            _save(switches)


def _ember_build_nodes(switches, profiles):
    """Construit les nœuds Ember+ depuis l'inventaire + le cache de ports (_ember_ports),
    SANS aucune I/O réseau. « Joignable » = statut connu, sinon présence de ports en cache.
    Le VLAN d'accès n'est PLUS un param scalaire par port : il est porté par la MATRICE
    grille SW-P-08 (cf. `_swp08_grid`), et non plus par une matrice de cet arbre.

    Un switch est NOMMÉ par son nom d'inventaire, et rien d'autre. Le nom devient l'identifiant
    Ember+ du nœud, donc le contrat auquel un contrôleur broadcast lie son câblage (mesuré sur
    VSM : la liaison se fait par identifiant, pas par numéro de chemin). C'est un choix ASSUMÉ —
    un nom parle, une adresse non — au prix connu qu'un switch renommé perd son câblage : le nom
    doit être le bon AVANT que l'arbre ne serve. L'adresse ne disparaît pas, elle descend en
    paramètre « Adresse » : tant qu'elle occupait la DESCRIPTION du nœud, elle en remplaçait
    l'identifiant à l'affichage du contrôleur (qui ne recopie l'identifiant qu'à description
    vide) et le parc se lisait en IP."""
    nodes = []
    idents = {}                                 # identifiant émis → slot, pour repérer un doublon
    for idx, sw in _slotted(switches):          # seuls les switchs avec un slot VSM
        sid = sw.get("id")
        vendor = (sw.get("transport") or "").lower()
        with _ember_lock:
            ports = list(_ember_ports.get(sid) or [])
        with _status_lock:
            st = _status.get(sid)
        reachable = bool(st.get("reachable")) if st is not None else bool(ports)
        # Deux switchs de même nom = deux nœuds de même identifiant : le contrôleur ne peut plus
        # les distinguer. On signale sans rien renommer d'office — un suffixe automatique
        # changerait l'identifiant, donc casserait le câblage de celui qui était là avant.
        ident = sw.get("name") or sid
        if ident in idents:
            print("switch_ports: nom « %s » en doublon (slots %d et %d) — deux nœuds Ember+ de "
                  "même identifiant, le câblage du contrôleur devient ambigu"
                  % (ident, idents[ident], idx), flush=True)
        else:
            idents[ident] = idx
        swnode = {"id": idx, "label": ident, "desc": "", "nodes": [], "params": []}
        port_nodes = []
        for pidx, p in enumerate(ports, start=1):
            name = p.get("name")
            if not name:
                continue
            params = [
                {"id": 1, "label": "Description", "type": "string",
                 "value": p.get("desc") or "", "writable": True,
                 "ref": {"sid": sid, "port": name, "field": "desc"}},
                {"id": 3, "label": "Activé", "type": "bool",
                 "value": bool(p.get("enabled")), "writable": True,
                 "ref": {"sid": sid, "port": name, "field": "admin"}},
            ]
            port_nodes.append({"id": pidx, "label": name, "params": params})
        swnode["params"].append({"id": 1, "label": "Joignable", "type": "bool",
                                 "value": reachable, "writable": False})
        # Ajout EN FIN (id 2) : un id de chemin déjà émis ne se réutilise ni ne se décale.
        swnode["params"].append({"id": 2, "label": "Adresse", "type": "string",
                                 "value": sw.get("host") or "", "writable": False})
        if port_nodes:
            swnode["nodes"].append({"id": 100, "label": "ports", "nodes": port_nodes})
        # Rappel de config : profils L2 applicables (filtrés par vendeur). Écrire l'index
        # N applique le N-ième profil ; 0 = aucun. La liste des pid voyage dans le ref.
        applicable = [p for p in profiles if (p.get("vendor") or "").lower() == vendor]
        if applicable:
            enum = [{"value": 0, "label": "—"}]
            pids = []
            for i, p in enumerate(applicable, start=1):
                enum.append({"value": i, "label": p.get("name") or p.get("id")})
                pids.append(p.get("id"))
            swnode["nodes"].append({"id": 200, "label": "Rappel config", "params": [
                {"id": 1, "label": "Profil", "type": "enum", "value": 0, "writable": True,
                 "enum": enum, "ref": {"sid": sid, "field": "recall", "pids": pids}}]})
        nodes.append(swnode)
    return nodes


# ─── Grille SW-P-08 : le plan, calculé du côté qui connaît les switchs ──────
# Le service SW-P-08 parle le protocole, le plugin connaît le parc. La frontière passe donc
# ici : on rend des NUMÉROS AFFICHÉS (base 1, ceux que lit l'exploitant) et des libellés déjà
# taillés à douze caractères ; le service fait la conversion en base 0, comble les destinations
# inexistantes et encode. Aucune retraduction des deux côtés — c'est la règle qui a évité les
# décalages sur les grilles IPG.
#
# Numérotation IDENTIQUE à celle de la matrice Ember+ qu'on remplace : slot × 100 + position.
# La bascule ne renumérote donc rien, et un opérateur qui connaît le port 219 le retrouve.
SWP08_SRC_SHUT = 1             # affiché ; extinction du port
SWP08_SRC_TRUNK = 2            # affiché ; pseudo-source, port trunk épinglé et verrouillé
SWP08_SRC_ABSENT = 3           # affiché ; pseudo-source des destinations sans port réel
SWP08_VLAN_OFFSET = 10         # VLAN v → source affichée v + 10 (VLAN 1 = 11)
SWP08_PORTS_PAR_SLOT = 100     # bloc de cent, position 1..99


def _swp08_grid():
    """Plan de la grille VLAN : ports réels, VLAN connus, tally courant.

    Ne rend QUE les ports qui existent — les trous du plan sont l'affaire du service, qui
    connaît le nombre de slots déclarés. Fonction pure côté réseau : elle lit le cache alimenté
    en tâche de fond (cf. _ember_refresh), jamais les switchs."""
    with _lock:
        switches = list(_load())
    modeles = {m.get("key"): m for m in _load_models()}
    ports, vlans = [], {}
    for slot, sw in _slotted(switches):
        sid = sw.get("id")
        code = _swp08_code(sw)
        with _ember_lock:
            liste = list(_ember_ports.get(sid) or [])
            for v in _ember_vlans.get(sid) or []:
                try:
                    vid = int(v.get("vid") or 0)
                except (TypeError, ValueError):
                    continue
                if vid >= 1:
                    vlans.setdefault(vid, v.get("name") or "")
        with _ember_lock:
            modele = modeles.get((_ember_meta.get(sid) or {}).get("model_key"))
        base = slot * SWP08_PORTS_PAR_SLOT
        rangs = _swp08_rangs(liste, modele)
        for pidx, p in enumerate(liste, start=1):
            nom = p.get("name")
            if not nom or pidx >= SWP08_PORTS_PAR_SLOT:
                continue
            trunk = bool(p.get("trunk"))
            if trunk:
                src = SWP08_SRC_TRUNK
            elif not p.get("enabled"):
                src = SWP08_SRC_SHUT
            else:
                v = p.get("vlan")
                v = None if isinstance(v, bool) else v
                src = (v + SWP08_VLAN_OFFSET) if isinstance(v, int) and v >= 1 else None
            ports.append({
                "n": base + pidx,
                "label": _swp08_port_label(code, nom, p.get("kind"), pidx, modele,
                                           rangs[pidx - 1]),
                "src": src,
                "lock": "trunk" if trunk else None,
                "sid": sid, "port": nom,
            })
    return {"version": 1, "ports_par_slot": SWP08_PORTS_PAR_SLOT,
            "src": {"shut": SWP08_SRC_SHUT, "trunk": SWP08_SRC_TRUNK,
                    "absent": SWP08_SRC_ABSENT, "vlan_offset": SWP08_VLAN_OFFSET},
            "ports": ports,
            "vlans": [{"vid": v, "name": vlans[v]} for v in sorted(vlans)]}


def _swp08_resolve(n):
    """Numéro de destination AFFICHÉ → (switch, nom du port, port trunk ?), ou (None, motif).

    Résolution seule : elle ne touche à rien et ne fait aucune I/O. L'application du croisement
    vit dans le handler, qui dispose du pilote et de la persistance."""
    slot, pos = divmod(int(n), SWP08_PORTS_PAR_SLOT)
    if slot < 1 or not (1 <= pos < SWP08_PORTS_PAR_SLOT):
        return None, "destination hors plan"
    with _lock:
        switches = list(_load())
    sw = next((s for sl, s in _slotted(switches) if sl == slot), None)
    if not sw:
        return None, f"aucun switch sur le slot {slot}"
    with _ember_lock:
        liste = list(_ember_ports.get(sw.get("id")) or [])
    if pos > len(liste):
        return None, "port inexistant sur ce switch"
    p = liste[pos - 1]
    return (sw, p.get("name"), bool(p.get("trunk"))), None


def _known_vids(sid):
    """VID connus du switch `sid` (depuis le cache _ember_vlans). Sert à n'autoriser au connect
    que l'assignation des VLAN réellement présents (la grille de sources, elle, est fixe)."""
    with _ember_lock:
        vl = _ember_vlans.get(sid) or []
    out = set()
    for v in vl:
        try:
            out.add(int(v.get("vid") or 0))
        except (TypeError, ValueError):
            pass
    return out


def _ember_refresh():
    """Relit les ports des switchs JOIGNABLES (best-effort, I/O HORS verrou) et reconstruit
    l'arbre. Auto-gardé : un seul rafraîchissement à la fois. Un switch injoignable est sauté
    (pas de timeout) et garde ses derniers ports connus."""
    global _ember_refreshing
    with _ember_lock:
        if _ember_refreshing:
            return
        _ember_refreshing = True
    try:
        with _lock:
            switches = list(_load())
        profiles = _load_profiles()
        for sw in switches:
            sid = sw.get("id")
            with _status_lock:
                st = _status.get(sid)
            reachable = st.get("reachable") if st is not None else _reachable(sw)
            if not reachable:
                continue                       # injoignable → on garde le cache de ce switch
            try:
                drv = _driver(sw)
            except DriverError as e:
                # Un switch mal renseigné (transport inconnu, adresse vide) ne doit pas priver
                # tout le parc de son rafraîchissement : on le saute, en le disant.
                print(f"EMBER refresh {sw.get('name')}: pilote indisponible ({e})", flush=True)
                continue
            try:
                res = drv.list_ports()
                with _ember_lock:
                    _ember_ports[sid] = res.get("ports") or []
                    _ember_meta[sid] = {"model_key": res.get("model_key")}
            except Exception as e:
                print(f"EMBER refresh {sw.get('name')}: list_ports KO ({e})", flush=True)
            try:                                   # VLAN du switch → sources de la matrice
                with _ember_lock:
                    _ember_vlans[sid] = drv.list_vlans() or []
            except Exception as e:
                print(f"EMBER refresh {sw.get('name')}: list_vlans KO ({e})", flush=True)
        nodes = _ember_build_nodes(switches, profiles)
        with _ember_lock:
            _ember_cache.update({"ts": time.monotonic(), "nodes": nodes})
    finally:
        with _ember_lock:
            _ember_refreshing = False


def _ember_nodes():
    """Arbre Ember+ réactif (stale-while-revalidate) : renvoie tout de suite le dernier arbre
    connu et déclenche un rafraîchissement de fond s'il est périmé. Au tout 1er appel (cache
    froid) on construit une fois en synchrone — borné par le garde-fou skip-injoignable."""
    now = time.monotonic()
    with _ember_lock:
        nodes = _ember_cache["nodes"]
        fresh = nodes is not None and (now - _ember_cache["ts"]) < _EMBER_TTL
    if fresh:
        return nodes
    if nodes is None:
        _ember_refresh()                       # froid : synchrone, borné
    else:
        threading.Thread(target=_ember_refresh, daemon=True).start()
    with _ember_lock:
        return _ember_cache["nodes"] or []


def _acl_resolve(q):
    """Attributs d'un port pour les règles de PÉRIMÈTRE de Bobi.Tools (cf. app/droits.py) :
    {"port": {"position": n, "role": "machine"|…}}. Lu dans les CACHES (liste de ports du
    dernier list_ports réussi, plan affecté au switch) — aucune I/O switch : le cœur
    l'appelle avant chaque écriture contrôlée. Position = rang dans list_ports (base 1),
    la même que celle du plan de ports (cf. _plan_bind).
    Port inconnu du cache → pas d'attribut : un sélecteur par position ou par rôle ne le
    couvre alors pas, ce qui REFUSE plutôt que de deviner."""
    sid = (q.get("switch") or "").strip()
    port = (q.get("port") or "").strip()
    out = {}
    if q.get("swp08_target"):
        # SW-P-08 ne désigne qu'un numéro de destination (slot × 100 + position) : on le
        # traduit en switch + port (`_resource`), même résolution que le croisement lui-même.
        try:
            cible, _motif = _swp08_resolve(int(q.get("swp08_target")))
        except (TypeError, ValueError):
            cible = None
        if not cible:
            return {}
        sid, port = cible[0].get("id"), cible[1]
        out["_resource"] = {"switch": sid, "port": port}
    if not sid or not port:
        return out
    with _ember_lock:
        froid = sid not in _ember_ports
    if froid:
        _ember_nodes()                     # cache froid : une construction, bornée
    with _ember_lock:
        noms = [p.get("name") for p in (_ember_ports.get(sid) or [])]
    if port not in noms:
        return out
    pos = noms.index(port) + 1
    attrs = {"position": pos}
    with _lock:
        sw = next((x for x in _load() if x.get("id") == sid), None)
    pid = (sw or {}).get("port_plan")
    plan = next((x for x in _load_plans() if x.get("id") == pid), None) if pid else None
    role = _plan_roles(plan).get(pos) if plan else None
    if role:
        attrs["role"] = role.get("role") or "access"
    out["port"] = attrs
    return out


def _ember_patch_port(sid, name, field, value):
    """Reflète IMMÉDIATEMENT une écriture (desc/vlan/admin) dans le cache de l'arbre Ember+,
    sans I/O réseau : on met à jour le port en cache puis on reconstruit l'arbre (fonction
    pure). Évite que la valeur écrite ne « lague » jusqu'au prochain rafraîchissement de fond."""
    key = {"desc": "desc", "vlan": "vlan", "admin": "enabled"}.get(field)
    if not key:
        return
    with _ember_lock:
        for p in _ember_ports.get(sid) or []:
            if p.get("name") == name:
                p[key] = value
                break
    with _lock:
        switches = list(_load())
    nodes = _ember_build_nodes(switches, _load_profiles())   # pur, hors _ember_lock
    with _ember_lock:
        _ember_cache.update({"ts": time.monotonic(), "nodes": nodes})


def _ember_invalidate():
    """Force la reconstruction de l'arbre Ember+ au prochain accès (après une opération qui
    peut changer plusieurs ports, p. ex. un rappel de profil)."""
    with _ember_lock:
        _ember_cache["ts"] = 0.0


# ─── Catalogue de modèles (disposition + image) ─────────────






def _cli_lines(body):
    """Normalise les commandes reçues (chaîne multiligne ou liste) → liste non vide."""
    c = body.get("commands")
    raw = c if isinstance(c, list) else str(c or "").splitlines()
    return [s for s in (str(x).strip() for x in raw) if s]


# ─── SSH (netmiko) : bootstrap NX-API + base pour fonctions hors API ──────────

def _ssh_connect(sw):
    """Ouvre une session SSH NX-OS (mêmes identifiants que le switch). Lève DriverError
    avec un message actionnable. L'appelant DOIT disconnect()."""
    if ConnectHandler is None:
        raise DriverError("SSH indisponible : netmiko absent de l'image.")
    host = (sw.get("host") or "").strip()
    if not host:
        raise DriverError("host requis pour le SSH.")
    try:
        return ConnectHandler(device_type="cisco_nxos", host=host,
                              username=sw.get("username") or "", password=sw.get("password") or "",
                              port=int(sw.get("ssh_port") or 22), fast_cli=False,
                              conn_timeout=15, timeout=30)
    except Exception as e:
        raise DriverError(f"SSH échoué ({e}). Vérifiez l'hôte, le port 22 et les identifiants.")


def enable_nxapi_via_ssh(sw):
    """Active la NX-API en SSH : `feature nxapi` + HTTPS, puis sauvegarde. Renvoie la
    sortie CLI. Le sim n'a rien à activer (renvoie un message)."""
    if (sw.get("transport") or "").lower() == "sim":
        return "switch simulé : NX-API toujours disponible."
    conn = _ssh_connect(sw)
    try:
        out = conn.send_config_set(["feature nxapi", "nxapi https port 443"])
        try:
            conn.save_config()
        except Exception:
            pass   # sauvegarde best-effort (copy run start)
        return out
    finally:
        try:
            conn.disconnect()
        except Exception:
            pass


# ─── Serveur HTTP ───────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err_payload(self, e):
        """Construit le corps JSON d'une DriverError (avec hint/commands éventuels)."""
        payload = {"error": str(e)}
        if getattr(e, "hint", None):
            payload["hint"] = e.hint
        if getattr(e, "commands", None):
            payload["commands"] = e.commands
        return payload

    def _body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    # ── Routage ──
    def do_GET(self):
        parts = self._parts(self.path)
        try:
            if parts == ["health"]:
                possible, pourquoi = _mndp_possible()
                return self._send(200, {"ok": True, "discover": possible,
                                        "discover_hint": pourquoi})
            if parts == ["ember", "tree"]:
                return self._ember_tree()
            if parts == ["terrain"]:
                return self._terrain_list()
            if parts == ["terrain", "sources"]:
                return self._terrain_sources()
            if len(parts) == 2 and parts[0] == "terrain":
                return self._terrain_get(parts[1])
            if parts == ["swp08", "grid"]:
                return self._send(200, _swp08_grid())
            if parts == ["recette"]:
                return self._send(200, recette.etat(PLUGIN_VERSION))
            if len(parts) == 3 and parts[:2] == ["recette", "captures"]:
                cap = recette.lire_capture(parts[2])
                return self._send(200, cap) if cap else self._send(404, {"error": "capture inconnue"})
            if parts == ["acl", "resolve"]:
                return self._send(200, _acl_resolve({k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}))
            if parts == ["switches"]:
                with _lock:
                    sws = _load()
                # vsm_index = slot VSM explicite (ou None si non assigné = exclu de la matrice).
                # Le VSM voit le switch comme le nœud `slot`, ses ports comme slot*100+pos
                # (cf. _ember_build_nodes).
                return self._send(200, [{**_public(s), "vsm_index": _switch_slot(s)}
                                        for s in sws])
            if parts == ["switches", "export"]:
                # Jamais de secrets en GET : cette méthode n'est pas soumise à `tools.use`
                # côté cœur, et une URL se recopie. `?secrets=1` est délibérément ignoré.
                return self._export(secrets=False)
            if parts == ["status"]:
                with _status_lock:
                    return self._send(200, dict(_status))
            if parts == ["topology"]:
                return self._topology()
            if parts == ["events"]:
                return self._events_list()
            if parts == ["alerts"]:
                return self._alerts_get()
            if parts == ["monitors"]:
                return self._monitors_list()
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "monitors":
                return self._switch_monitors(parts[1])
            if parts == ["links"]:
                return self._send(200, {"links": _load_links()})
            if parts == ["models"]:
                return self._models_list()
            if parts == ["templates"]:
                return self._send(200, {"templates": _load_templates()})
            if parts == ["netbox", "config"]:
                return self._netbox_config_get()
            if parts == ["netbox", "sites"]:
                return self._netbox_sites_list()
            if len(parts) == 4 and parts[0] == "netbox" and parts[1] == "sites" and parts[3] == "devices":
                return self._netbox_site_devices_list(parts[2])
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "drift":
                return self._switch_drift(parts[1])
            if len(parts) == 4 and parts[0] == "switches" and parts[2] == "netbox" and parts[3] == "ports":
                return self._switch_netbox_ports(parts[1])
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "connected":
                return self._switch_connected(parts[1])
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "vlan-filtering":
                return self._vlan_filtering(parts[1])
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "vlans":
                return self._switch_vlans(parts[1])
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "configs":
                return self._configs_list(parts[1])
            if len(parts) == 5 and parts[0] == "switches" and parts[2] == "configs" and parts[4] == "text":
                return self._config_text(parts[1], parts[3])
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "snapshots":
                return self._rp_list(parts[1])
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "mgmt":
                return self._switch_mgmt(parts[1])
            if parts == ["port-plans"]:
                return self._send(200, {"plans": _load_plans()})
            if len(parts) == 2 and parts[0] == "port-plans":
                pl = next((x for x in _load_plans() if x.get("id") == parts[1]), None)
                return self._send(200, pl) if pl else self._send(404, {"error": "plan inconnu"})
            if parts == ["config-profiles"]:
                return self._profiles_list()
            if len(parts) == 2 and parts[0] == "config-profiles":
                return self._profile_get(parts[1])
            if len(parts) == 3 and parts[0] == "models" and parts[2] == "image":
                return self._model_image_get(parts[1])
            if len(parts) == 4 and parts[0] == "switches" and parts[2:] == ["ports", "config"]:
                return self._port_config(parts[1])
            if len(parts) == 4 and parts[0] == "switches" and parts[2:] == ["ports", "stats"]:
                return self._port_stats(parts[1])
            if len(parts) == 3 and parts[0] == "switches":
                return self._switch_get(parts[1], parts[2])
        except DriverError as e:
            return self._send(502, self._err_payload(e))
        self._send(404, {"error": "route inconnue"})

    def do_POST(self):
        parts = self._parts(self.path)
        body = self._body()
        try:
            if parts == ["ember", "set"]:
                return self._ember_set(body)
            if parts == ["swp08", "connect"]:
                return self._swp08_connect(body)
            if len(parts) == 3 and parts[:2] == ["recette", "tests"]:
                return self._send(200, recette.noter(parts[2], body.get("statut"),
                                                     body.get("commentaire"), body.get("testeur"),
                                                     PLUGIN_VERSION))
            if parts == ["switches"]:
                return self._switch_add(body)
            if parts == ["slots"]:
                return self._slots_assign(body)
            if parts == ["discover"]:
                return self._discover(body)
            if parts == ["terrain"]:
                return self._terrain_add(body)
            if parts == ["models", "export"]:
                return self._models_export()
            if parts == ["models", "import"]:
                return self._models_import(body)
            if parts == ["switches", "export"]:
                return self._export(secrets=bool(body.get("secrets")))
            if parts == ["switches", "import"]:
                return self._import(body)
            if parts == ["status", "refresh"]:
                _poll_status()
                with _status_lock:
                    return self._send(200, dict(_status))
            if parts == ["topology", "refresh"]:
                _poll_topology()
                return self._topology()
            if parts == ["links"]:
                return self._links_add(body)
            if parts == ["models"]:
                return self._models_upsert(body)
            if parts == ["templates"]:
                return self._templates_upsert(body)
            if len(parts) == 3 and parts[0] == "templates" and parts[2] == "preview":
                return self._template_preview(parts[1], body)
            if len(parts) == 3 and parts[0] == "templates" and parts[2] == "apply":
                return self._template_apply(parts[1], body)
            if parts == ["netbox", "config"]:
                return self._netbox_config_set(body)
            if parts == ["netbox", "test"]:
                return self._netbox_test()
            if parts == ["netbox", "import"]:
                return self._netbox_import(body)
            if parts == ["netbox", "push"]:
                return self._netbox_push(body)
            if len(parts) == 3 and parts[0] == "models" and parts[2] == "image":
                return self._model_image_set(parts[1], body)
            if len(parts) == 3 and parts[0] == "models" and parts[2] == "blocks":
                return self._model_blocks_set(parts[1], body)
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "configs":
                return self._config_save(parts[1], body)
            if len(parts) == 5 and parts[0] == "switches" and parts[2] == "configs" and parts[4] == "restore":
                return self._config_restore(parts[1], parts[3])
            if len(parts) == 5 and parts[0] == "switches" and parts[2] == "configs" and parts[4] == "default":
                return self._config_set_default(parts[1], parts[3])
            if parts == ["port-plans"]:
                return self._plan_upsert(body)
            if len(parts) == 5 and parts[0] == "switches" and parts[2] == "port-plan" and parts[4] == "assign":
                return self._plan_assign(parts[1], parts[3])
            if len(parts) == 4 and parts[0] == "switches" and parts[2] == "port-plan" and parts[3] == "capture":
                return self._plan_capture(parts[1], body)
            if len(parts) == 5 and parts[0] == "switches" and parts[2] == "port-plan" and parts[4] == "diff":
                return self._plan_diff_route(parts[1], parts[3])
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "commissioning":
                return self._commissioning(parts[1], body)
            if len(parts) == 5 and parts[0] == "switches" and parts[2] == "port-plan" and parts[4] == "apply":
                return self._plan_apply(parts[1], parts[3], body)
            if len(parts) == 4 and parts[0] == "switches" and parts[2] == "configs" and parts[3] == "import":
                return self._config_import(parts[1], body)
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "save-startup":
                return self._save_startup(parts[1])
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "provision":
                return self._provision(parts[1], body)
            if len(parts) == 4 and parts[0] == "switches" and parts[2] == "provision" and parts[3] == "preview":
                return self._provision_preview(parts[1], body)
            if len(parts) == 4 and parts[0] == "switches" and parts[2] == "config-profile" and parts[3] == "capture":
                return self._profile_capture(parts[1], body)
            if len(parts) == 5 and parts[0] == "switches" and parts[2] == "config-profile" and parts[4] == "diff":
                return self._profile_diff(parts[1], parts[3])
            if len(parts) == 5 and parts[0] == "switches" and parts[2] == "config-profile" and parts[4] == "apply":
                return self._profile_apply(parts[1], parts[3], body)
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "snapshots":
                return self._rp_create(parts[1], body)
            if len(parts) == 5 and parts[0] == "switches" and parts[2] == "snapshots" and parts[4] == "restore":
                return self._rp_restore(parts[1], parts[3])
            if len(parts) == 4 and parts[0] == "switches" and parts[2] == "netbox" and parts[3] == "apply":
                return self._netbox_apply(parts[1], body)
            if parts == ["alerts"]:
                return self._alerts_set(body)
            if parts == ["alerts", "test"]:
                return self._alerts_test(body)
            if len(parts) == 3 and parts[0] == "switches" and parts[2] == "monitors":
                return self._monitor_add(parts[1], body)
            if len(parts) == 2 and parts[0] == "monitors":
                return self._monitor_update(parts[1], body)
            if len(parts) >= 3 and parts[0] == "switches":
                return self._switch_post(parts[1], parts[2:], body)
        except DriverError as e:
            return self._send(502, self._err_payload(e))
        self._send(404, {"error": "route inconnue"})

    def do_PUT(self):
        parts = self._parts(self.path)
        if len(parts) == 2 and parts[0] == "switches":
            return self._switch_update(parts[1], self._body())
        self._send(404, {"error": "route inconnue"})

    @staticmethod
    def _parts(chemin):
        """Segments du chemin, DÉCODÉS.

        Le découpage se faisait sur l'URL brute : un identifiant contenant une espace ou un
        accent restait sous sa forme encodée (« hEX%20PoE ») et ne correspondait à aucune clé
        du catalogue. Symptôme observé : un modèle nommé « hEX PoE » qu'on ne pouvait plus
        supprimer — la route répondait « modèle inconnu » alors qu'il était bien là. Le décodage
        est fait ICI, pour les quatre méthodes, plutôt que rattrapé au cas par cas."""
        return [unquote(p) for p in urlparse(chemin).path.split("/") if p]

    def do_DELETE(self):
        parts = self._parts(self.path)
        if len(parts) == 3 and parts[:2] == ["recette", "captures"]:
            try:
                ok = recette.supprimer_capture(parts[2])
            except DriverError as e:
                return self._send(400, self._err_payload(e))
            return self._send(200, {"ok": True}) if ok else \
                self._send(404, {"error": "capture inconnue ou encore en cours"})
        if len(parts) == 4 and parts[0] == "switches" and parts[2] == "configs":
            return self._config_delete(parts[1], parts[3])
        if len(parts) == 4 and parts[0] == "switches" and parts[2] == "snapshots":
            return self._rp_delete(parts[1], parts[3])
        if parts == ["events"]:
            return self._events_clear()
        if len(parts) == 2 and parts[0] == "monitors":
            return self._monitor_delete(parts[1])
        if len(parts) == 2 and parts[0] == "port-plans":
            with _lock:
                items = _load_plans()
                if not any(x.get("id") == parts[1] for x in items):
                    return self._send(404, {"error": "plan inconnu"})
                _save_plans([x for x in items if x.get("id") != parts[1]])
            return self._send(200, {"ok": True})
        if len(parts) == 2 and parts[0] == "config-profiles":
            return self._profile_delete(parts[1])
        if len(parts) == 2 and parts[0] == "switches":
            return self._switch_delete(parts[1])
        if len(parts) == 2 and parts[0] == "terrain":
            return self._terrain_del(parts[1])
        if len(parts) == 2 and parts[0] == "models":
            return self._model_delete(parts[1])
        if len(parts) == 2 and parts[0] == "templates":
            return self._template_delete(parts[1])
        if len(parts) == 2 and parts[0] == "links":
            return self._link_delete(parts[1])
        self._send(404, {"error": "route inconnue"})

    # ── Version terrain : binaires déposés, servis à qui en a besoin ──────────────────────
    # L'exécutable ne peut pas être construit par l'app : PyInstaller ne compile pas pour macOS
    # depuis Linux, et il faut de toute façon la machine cible. Un opérateur le construit donc
    # une fois avec `standalone/build.sh`, le dépose ici, et tout le monde le télécharge — sans
    # dépôt git, sans terminal, sans savoir ce qu'est PyInstaller.
    _TERRAIN_MAX = 200 * 1024 * 1024      # un binaire PyInstaller pèse 40 à 60 Mo
    _TERRAIN_OS = {"macos": "macOS", "linux": "Linux", "windows": "Windows"}

    @staticmethod
    def _terrain_index():
        try:
            with open(TERRAIN_INDEX, encoding="utf-8") as f:
                d = json.load(f)
                return d if isinstance(d, list) else []
        except (FileNotFoundError, ValueError):
            return []

    @staticmethod
    def _terrain_save(items):
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = TERRAIN_INDEX + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
        os.replace(tmp, TERRAIN_INDEX)

    def _discover(self, body):
        """Découverte MNDP. Rend aussi ce que l'outil sait DÉJÀ de chaque équipement trouvé :
        c'est ce qui permet à l'écran de proposer « ajouter » plutôt que de créer un doublon.

        Refuse là où la découverte ne peut PAS aboutir, plutôt que de faire semblant : une liste
        vide se lit comme une panne, et l'utilisateur cherche alors du côté du câble."""
        possible, pourquoi = _mndp_possible()
        if not possible:
            return self._send(409, {"error": pourquoi, "unsupported": True})
        trouves, motif = _mndp_scan(float((body or {}).get("seconds") or 5))
        with _lock:
            connus = {(x.get("host") or "").strip(): x for x in _load()}
        for t in trouves:
            deja = connus.get(t["ip"])
            t["known"] = bool(deja)
            t["known_name"] = deja.get("name") if deja else None
        return self._send(200, {"found": trouves, "error": motif})

    def _terrain_sources(self):
        """Les SOURCES de la version terrain, en zip — et c'est ce qui débloque tout.

        L'app ne peut pas construire le binaire, mais elle peut livrer de quoi le construire :
        sans ça, « déposez un exécutable » supposait d'avoir déjà le dépôt git sous la main, ce
        qui exclut précisément les gens à qui l'écran s'adresse. Le zip contient le lanceur, le
        script de build, le mode d'emploi, le code de l'outil et la feuille de style du socle —
        tout ce que `build.sh` attend, prêt à l'emploi."""
        import io
        import zipfile
        base = os.path.dirname(os.path.abspath(__file__))
        pieces = [("standalone/terrain.py", os.path.join(base, "standalone", "terrain.py")),
                  ("standalone/build.sh", os.path.join(base, "standalone", "build.sh")),
                  ("standalone/README.md", os.path.join(base, "standalone", "README.md")),
                  ("server.py", os.path.join(base, "server.py")),
                  ("common.py", os.path.join(base, "common.py")),
                  ("page.html", os.path.join(base, "page.html")),
                  ("page.js", os.path.join(base, "page.js")),
                  ("page.css", os.path.join(base, "page.css"))]
        for nom in sorted(os.listdir(os.path.join(base, "drivers"))) if os.path.isdir(os.path.join(base, "drivers")) else []:
            if nom.endswith(".py"):
                pieces.append(("drivers/" + nom, os.path.join(base, "drivers", nom)))
        # base.css appartient au SOCLE, pas à l'outil : il n'est donc pas dans l'image. Le zip
        # doit pourtant être autosuffisant — `build.sh` le cherche dans une arborescence que le
        # zip n'a pas. On le récupère par HTTP auprès de l'app qui nous héberge ; à défaut, le
        # zip reste utilisable et `build.sh` le dira clairement.
        css = None
        for chemin in (os.path.join(base, "standalone", "static_css", "base.css"),
                       os.path.join(base, "..", "..", "static", "css", "base.css")):
            if os.path.exists(chemin):
                css = open(chemin, "rb").read()
                break
        if css is None and requests is not None:
            try:
                r = requests.get("http://host.docker.internal:5000/static/css/base.css", timeout=6)
                css = r.content if r.ok else None
            except Exception:
                css = None
        tampon = io.BytesIO()
        manquants = []
        with zipfile.ZipFile(tampon, "w", zipfile.ZIP_DEFLATED) as z:
            for arc, chemin in pieces:
                try:
                    z.write(chemin, "pilotage-switch-terrain/" + arc)
                except OSError:
                    manquants.append(arc)
            if css:
                z.writestr("pilotage-switch-terrain/standalone/static_css/base.css", css)
            else:
                manquants.append("standalone/static_css/base.css (feuille de style du socle)")
            if manquants:
                z.writestr("pilotage-switch-terrain/MANQUANTS.txt",
                           "Fichiers absents de cette archive :\n" + "\n".join(manquants) + "\n")
        brut = tampon.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition",
                         'attachment; filename="pilotage-switch-terrain-%s.zip"' % PLUGIN_VERSION)
        self.send_header("Content-Length", str(len(brut)))
        self.end_headers()
        self.wfile.write(brut)

    def _terrain_list(self):
        """Binaires disponibles. La VERSION DE L'OUTIL est rendue avec, pour qu'on voie d'un
        coup d'œil qu'un binaire déposé il y a trois versions ne porte plus les correctifs
        récents — un exécutable ne se met pas à jour tout seul."""
        return self._send(200, {"builds": self._terrain_index(), "tool_version": PLUGIN_VERSION})

    def _terrain_add(self, body):
        """Dépose un binaire (base64). L'appelant dit pour quel système et quelle version."""
        systeme = str(body.get("os") or "").lower()
        if systeme not in self._TERRAIN_OS:
            return self._send(400, {"error": "système inconnu : %s" % (systeme or "(vide)")})
        try:
            brut = base64.b64decode((body.get("data") or "").split(",")[-1])
        except Exception:
            return self._send(400, {"error": "fichier base64 invalide"})
        if not brut:
            return self._send(400, {"error": "fichier vide"})
        if len(brut) > self._TERRAIN_MAX:
            return self._send(400, {"error": "fichier trop volumineux (max %d Mo)"
                                             % (self._TERRAIN_MAX // (1024 * 1024))})
        version = str(body.get("version") or PLUGIN_VERSION).strip()[:20]
        nom = "pilotage-switch-%s-%s" % (systeme, re.sub(r"[^A-Za-z0-9._-]", "_", version))
        os.makedirs(TERRAIN_DIR, exist_ok=True)
        with open(os.path.join(TERRAIN_DIR, nom), "wb") as f:
            f.write(brut)
        items = [x for x in self._terrain_index() if x.get("os") != systeme]  # un par système
        items.append({"os": systeme, "file": nom, "version": version,
                      "size": len(brut), "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "sha256": hashlib.sha256(brut).hexdigest()})
        self._terrain_save(items)
        return self._send(200, {"ok": True, "file": nom, "size": len(brut)})

    def _terrain_get(self, systeme):
        """Sert le binaire. En pièce jointe : un exécutable qu'un navigateur tenterait
        d'afficher ne rendrait service à personne."""
        rec = next((x for x in self._terrain_index() if x.get("os") == systeme), None)
        if not rec:
            return self._send(404, {"error": "aucun exécutable déposé pour ce système"})
        try:
            with open(os.path.join(TERRAIN_DIR, rec["file"]), "rb") as f:
                brut = f.read()
        except OSError:
            return self._send(404, {"error": "fichier introuvable — il a dû être supprimé"})
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % rec["file"])
        self.send_header("Content-Length", str(len(brut)))
        self.end_headers()
        self.wfile.write(brut)

    def _terrain_del(self, systeme):
        items = self._terrain_index()
        rec = next((x for x in items if x.get("os") == systeme), None)
        if not rec:
            return self._send(404, {"error": "rien à supprimer pour ce système"})
        try:
            os.remove(os.path.join(TERRAIN_DIR, rec["file"]))
        except OSError:
            pass
        self._terrain_save([x for x in items if x.get("os") != systeme])
        return self._send(200, {"ok": True})

    # ── Catalogue de modèles ──
    def _send_raw(self, code, data, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _models_export(self):
        """Catalogue COMPLET, images comprises (base64).

        Le catalogue est de la DONNÉE : il vit dans le volume Docker de l'outil, et ni le paquet
        `.bobitool` ni la mise à jour inter-instances ne l'emportent — ces deux-là transportent
        du CODE. Cet export est donc la seule voie pour porter d'une instance à l'autre un
        mapping de façade patiemment calé sur une photo."""
        with _lock:
            models = _load_models()
        out = []
        for e in models:
            d = {k: v for k, v in e.items() if k != "image"}
            nom = e.get("image")
            if nom:
                try:
                    with open(os.path.join(MODELS_DIR, nom), "rb") as f:
                        d["image_b64"] = base64.b64encode(f.read()).decode()
                    d["image_name"] = nom
                except OSError:
                    pass          # image déclarée mais absente : on exporte le modèle sans elle
            out.append(d)
        avec = sum(1 for d in out if d.get("image_b64"))
        return self._send(200, {"models": out, "count": len(out), "with_images": avec})

    _MODEL_CHAMPS = ("label", "vendor", "access_max", "uplink_max", "low_label", "high_label",
                     "port_blocks", "port_types")

    def _models_import(self, body):
        """Importe une SÉLECTION de modèles. L'appelant a déjà comparé et choisi : on n'écrit
        que ce qu'il envoie.

        `keep_image` dit, par clé, laquelle garder quand les deux côtés en ont une — « local »
        ou « incoming ». Le défaut est « incoming », parce qu'un modèle importé sans son image
        n'a guère d'intérêt ; mais écraser sans demander une image calée à la main serait pire,
        et c'est l'écran qui pose la question."""
        entrants = body.get("models")
        if not isinstance(entrants, list):
            return self._send(400, {"error": "format invalide (clé 'models' attendue)"})
        garder = body.get("keep_image") or {}
        ajoutes, majs, images, ignores = 0, 0, 0, 0
        with _lock:
            models = _load_models()
            index = {x.get("key"): x for x in models}
            for m in entrants:
                cle = str((m or {}).get("key") or "").strip() if isinstance(m, dict) else ""
                if not cle:
                    ignores += 1
                    continue
                e = index.get(cle)
                if e is None:
                    e = {"key": cle, "image": None}
                    models.append(e)
                    index[cle] = e
                    ajoutes += 1
                else:
                    majs += 1
                for k in self._MODEL_CHAMPS:
                    if k in m:
                        e[k] = m[k]
                e["auto"] = False        # importé délibérément : ce n'est plus un brouillon
                b64 = m.get("image_b64")
                if not b64:
                    continue
                if e.get("image") and str(garder.get(cle, "incoming")).lower() == "local":
                    continue             # l'opérateur a choisi de conserver la sienne
                try:
                    brut = base64.b64decode(str(b64).split(",")[-1])
                except Exception:
                    continue
                if not brut or len(brut) > 5 * 1024 * 1024:
                    continue
                bouts = str(m.get("image_name") or "").rsplit(".", 1)
                ext = bouts[1].lower() if len(bouts) == 2 else "png"
                if ext not in self._IMG_EXT.values():
                    ext = "png"
                os.makedirs(MODELS_DIR, exist_ok=True)
                fn = re.sub(r"[^A-Za-z0-9_-]", "_", cle) + "." + ext
                with open(os.path.join(MODELS_DIR, fn), "wb") as f:
                    f.write(brut)
                if e.get("image") and e["image"] != fn:
                    try:
                        os.remove(os.path.join(MODELS_DIR, e["image"]))
                    except OSError:
                        pass
                e["image"] = fn
                images += 1
            _save_models(models)
        _static_invalidate_all()
        return self._send(200, {"ok": True, "added": ajoutes, "updated": majs,
                                "images": images, "skipped": ignores})

    def _models_list(self):
        with _lock:
            models = _load_models()
        out = [{k: v for k, v in e.items() if k != "image"} | {"has_image": bool(e.get("image"))}
               for e in models]
        return self._send(200, {"models": out})

    # ── Topologie ──
    def _topology(self):
        switches = _load()
        with _status_lock:
            st = dict(_status)
        nodes = [{"id": s["id"], "name": s["name"], "vendor": s.get("transport"),
                  "reachable": (st.get(s["id"]) or {}).get("reachable")} for s in switches]
        with _topo_lock:
            discovered = list(_topo.get("discovered") or [])
            rates = dict(_topo.get("rates") or {})
        edges = _merge_link_edges(_load_links(), discovered)
        for ed in edges:
            r = (rates.get(ed["a"]) or {}).get(ed.get("a_port")) or {}
            ed["rx_bps"] = r.get("rx_bps")
            ed["tx_bps"] = r.get("tx_bps")
        return self._send(200, {"nodes": nodes, "edges": edges, "ts": _topo.get("ts", "")})

    def _links_add(self, body):
        a, b = body.get("a"), body.get("b")
        if not a or not b or a == b:
            return self._send(400, {"error": "deux switchs distincts requis"})
        ids = {s["id"] for s in _load()}
        if a not in ids or b not in ids:
            return self._send(400, {"error": "switch inconnu"})
        link = {"id": uuid.uuid4().hex[:8], "a": a, "a_port": (body.get("a_port") or "").strip(),
                "b": b, "b_port": (body.get("b_port") or "").strip()}
        with _lock:
            links = _load_links()
            links.append(link)
            _save_links(links)
        return self._send(200, {"ok": True, "id": link["id"]})

    def _link_delete(self, lid):
        with _lock:
            links = _load_links()
            if not any(l.get("id") == lid for l in links):
                return self._send(404, {"error": "lien inconnu"})
            _save_links([l for l in links if l.get("id") != lid])
        return self._send(200, {"ok": True})

    # ── Gabarits de configuration ──
    def _templates_upsert(self, body):
        name = (body.get("name") or "").strip()
        if not name:
            return self._send(400, {"error": "nom requis"})
        vlans = []
        for v in (body.get("vlans") or []):
            try:
                vlans.append({"id": int(v["id"]), "name": (v.get("name") or "").strip()})
            except (KeyError, ValueError, TypeError):
                continue
        raw = body.get("raw_cli") or {}
        # N° de site optionnel (sert au groupage / pré-sélection des switchs du site).
        site = body.get("site")
        try:
            site = int(site) if site not in (None, "") else None
            if site is not None and not (0 <= site <= 255):
                site = None
        except (TypeError, ValueError):
            site = None
        plan = "bureautique" if (body.get("plan") == "bureautique") else "metier"
        # 1ᵉʳ octet du plan d'adressage : DÉCLARÉ, et facultatif. Vide, les VLAN du gabarit se
        # créent sans passerelle (cf. common.resolve_vlans) et aucun préfixe n'est proposé à
        # NetBox (cf. _plan_meta) — le code ne choisit pas de réseau à la place de l'installateur.
        prefixe = body.get("net_prefix")
        try:
            prefixe = int(prefixe) if prefixe not in (None, "") else None
            if prefixe is not None and not (0 <= prefixe <= 255):
                prefixe = None
        except (TypeError, ValueError):
            prefixe = None
        tpl = {"name": name,
               "site": site,
               "net_prefix": prefixe,
               "plan": plan,                          # vocabulaire NetBox (rôle, groupe)
               "parent": body.get("parent") or None,  # id du gabarit type (présent ⇒ variante)
               "netbox_site": body.get("netbox_site") or "",  # slug du site NetBox (pour l'écriture)
               "gw_host": int(body.get("gw_host") or 254),
               "mask": int(body.get("mask") or 24),
               "vlans": vlans,
               "raw_cli": {"cisco_nxos": raw.get("cisco_nxos") or "",
                           "cisco_ios": raw.get("cisco_ios") or "",
                           "mikrotik_ros": raw.get("mikrotik_ros") or ""}}
        with _lock:
            tpls = _load_templates()
            tid = body.get("id")
            ex = next((t for t in tpls if t.get("id") == tid), None) if tid else None
            if ex:
                ex.update(tpl)
            else:
                tpl["id"] = uuid.uuid4().hex[:8]
                tpls.append(tpl)
                tid = tpl["id"]
            _save_templates(tpls)
        return self._send(200, {"ok": True, "id": tid})

    def _template_delete(self, tid):
        with _lock:
            tpls = _load_templates()
            if not any(t.get("id") == tid for t in tpls):
                return self._send(404, {"error": "gabarit inconnu"})
            _save_templates([t for t in tpls if t.get("id") != tid])
        return self._send(200, {"ok": True})

    def _resolve_template_and_switch(self, tid, sid):
        tpl = next((t for t in _load_templates() if t.get("id") == tid), None)
        if not tpl:
            return None, None, self._send(404, {"error": "gabarit inconnu"})
        sw = _find(_load(), sid)
        if not sw:
            return None, None, self._send(404, {"error": "switch inconnu"})
        return tpl, sw, None

    def _template_preview(self, tid, body):
        with _lock:
            tpl, sw, err = self._resolve_template_and_switch(tid, body.get("switch"))
            if err is not None:
                return
            include_l3 = bool(body.get("include_l3", True))
            try:
                text = render_template(sw, tpl, include_l3)
            except DriverError as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, {"text": text, "vendor": (sw.get("transport") or "sim")})

    def _template_apply(self, tid, body):
        # Snapshot sous verrou bref, puis apply (I/O réseau multi-switch) HORS verrou.
        with _lock:
            tpl = next((t for t in _load_templates() if t.get("id") == tid), None)
            switches = _load()
        if not tpl:
            return self._send(404, {"error": "gabarit inconnu"})
        include_l3 = bool(body.get("include_l3", True))
        results = []
        sid = sw = None          # `switches` vide ⇒ la boucle ne tourne pas ; sans ces valeurs,
        #                          le _persist_state final lèverait un NameError et la requête
        #                          se terminerait SANS RÉPONSE — un appel mal formé doit rendre
        #                          un résultat vide, pas un silence.
        for sid in (body.get("switches") or []):
            sw = _find(switches, sid)
            if not sw:
                results.append({"id": sid, "name": sid, "ok": False, "error": "switch inconnu"})
                continue
            try:
                res = _driver(sw).apply_template(tpl, include_l3)
                entry = {"id": sid, "name": sw.get("name"), **res}
                # Avertissement (non bloquant) si le switch n'est pas du site du gabarit.
                tsite = tpl.get("site")
                try:
                    ssite = int(sw.get("site")) if sw.get("site") not in (None, "") else None
                except (TypeError, ValueError):
                    ssite = None
                if tsite is not None and ssite is not None and tsite != ssite:
                    entry["warning"] = f"switch sur site {ssite}, gabarit prévu pour le site {tsite}"
                results.append(entry)
            except DriverError as e:
                results.append({"id": sid, "name": sw.get("name"), "ok": False, "error": str(e)})
            except Exception as e:
                results.append({"id": sid, "name": sw.get("name"), "ok": False, "error": str(e)})
        if sid and sw:
            self._persist_state(sid, sw)   # le sim peut avoir muté son _state
        return self._send(200, {"results": results})

    # ── Mise en service : les trois étapes à la suite ─────────────────────────────────────
    # Toujours la même séquence — adresse, VLAN, ports — et toujours dans cet ordre, pour des
    # raisons qui ne sont pas de commodité : l'adresse d'abord parce qu'elle coupe la liaison et
    # qu'on ne veut pas l'interrompre au milieu d'une écriture ; le gabarit avant le plan parce
    # qu'un plan POSE les ports dans des VLAN qu'il ne crée pas.
    #
    # L'orchestrateur n'écrit rien lui-même : il APPELLE les trois chemins déjà éprouvés. En
    # dupliquer la logique donnerait deux comportements pour un même geste, et le second
    # divergerait en silence.
    #
    # Il S'ARRÊTE à la première étape échouée. Enchaîner sur un switch qu'on vient de perdre, ou
    # poser des ports dans des VLAN qui n'ont pas été créés, ne produirait que des dégâts plus
    # difficiles à lire — c'est exactement ce que l'étape suivante refuserait de faire seule.
    def _commissioning(self, sid, body):
        etapes, faites = [], []

        def bilan(code):
            return self._send(code, {"steps": etapes, "done": faites})

        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})

        # 1 · ADRESSE (facultative : un switch déjà à la bonne adresse n'a rien à changer)
        adr = body.get("address") or {}
        if adr.get("address"):
            rep = self._capture(lambda: self._switch_mgmt_address(sid, sw, drv, adr))
            etapes.append({"step": "address", "label": "Adresse d'administration",
                           "ok": rep["ok"], "detail": rep["data"]})
            if not rep["ok"]:
                return bilan(409)
            faites.append("address")
            # La suite parle au switch à sa NOUVELLE adresse : on reprend un pilote à jour,
            # sinon les deux étapes suivantes s'adresseraient à une adresse qui ne répond plus.
            switches, sw, drv = self._snapshot(sid)

        # 2 · GABARIT VLAN — il crée les VLAN que l'étape 3 exige
        tid = body.get("template")
        if tid:
            rep = self._capture(lambda: self._template_apply(tid, {"switches": [sid],
                                                                   "include_l3": bool(body.get("include_l3", True))}))
            res = ((rep["data"] or {}).get("results") or [{}])[0]
            ok = rep["ok"] and res.get("ok", True) and not res.get("error")
            # Le pilote rend `errors` (une ligne par VLAN en échec) : sans la remonter, l'écran
            # affichait un échec SANS MOTIF — le pire des rapports, celui qui oblige à rouvrir
            # un autre écran pour comprendre. Le premier motif suffit à orienter.
            if not ok and not res.get("error"):
                errs = res.get("errors") or []
                res = dict(res)
                res["error"] = (errs[0] if errs else None) or res.get("warning") or \
                               "l'équipement a refusé une partie du gabarit"
                if len(errs) > 1:
                    res["error"] += " (et %d autre(s))" % (len(errs) - 1)
            etapes.append({"step": "template", "label": "Gabarit VLAN", "ok": ok, "detail": res or rep["data"]})
            if not ok:
                return bilan(409)
            faites.append("template")

        # 3 · PLAN DE PORTS
        pid = body.get("plan")
        if pid:
            rep = self._capture(lambda: self._plan_apply(sid, pid, {
                "keys": body.get("keys"),
                "arm_vlan_filtering": body.get("arm_vlan_filtering")}))
            etapes.append({"step": "plan", "label": "Plan de ports", "ok": rep["ok"], "detail": rep["data"]})
            if not rep["ok"]:
                return bilan(409)
            faites.append("plan")

        if not etapes:
            return self._send(400, {"error": "rien à faire : ni adresse, ni gabarit, ni plan."})
        return bilan(200)

    def _capture(self, appel):
        """Exécute un handler qui ÉCRIT SA PROPRE RÉPONSE, et en récupère le contenu.

        Les trois étapes sont des handlers HTTP : ils envoient directement au client. Pour les
        enchaîner sans les réécrire, on détourne l'écriture le temps de l'appel — c'est le prix
        à payer pour réutiliser du code éprouvé plutôt que d'en dupliquer la logique."""
        pris = {}

        def _faux_send(code, data):
            pris["code"], pris["data"] = code, data

        vrai = self._send
        self._send = _faux_send
        try:
            appel()
        except DriverError as e:
            pris.setdefault("code", 502)
            pris.setdefault("data", {"error": str(e)})
        except Exception as e:
            pris.setdefault("code", 500)
            pris.setdefault("data", {"error": str(e)})
        finally:
            self._send = vrai
        code = pris.get("code", 500)
        return {"ok": 200 <= code < 300, "code": code, "data": pris.get("data") or {}}

    # ── NetBox (lecture seule) ──
    def _netbox_config_get(self):
        return self._send(200, _netbox_public(_load_netbox()))

    def _netbox_config_set(self, body):
        with _lock:
            cfg = _load_netbox()
            cfg["url"] = (body.get("url") or "").strip()
            cfg["verify_tls"] = bool(body.get("verify_tls"))
            tok = _clean_token(body.get("token"))
            if tok:                               # n'écrase le token que s'il est fourni
                cfg["token"] = tok
            if body.get("clear_token"):
                cfg["token"] = ""
            _save_netbox(cfg)
        return self._send(200, _netbox_public(_load_netbox()))

    def _netbox_test(self):
        st = _netbox_get("/api/status/")
        return self._send(200, {"ok": True,
                                "netbox_version": st.get("netbox-version") or st.get("netbox_version"),
                                "python_version": st.get("python-version")})

    def _netbox_push(self, body):
        tpl = next((t for t in _load_templates() if t.get("id") == body.get("template_id")), None)
        if not tpl:
            return self._send(404, {"error": "gabarit inconnu"})
        res = _netbox_push_variant(tpl, dry_run=bool(body.get("dry_run", True)),
                                   approve=body.get("approve") or [])
        return self._send(200, res)

    def _netbox_import(self, body):
        preview = bool(body.get("preview", True))
        vlans = _netbox_paginate("/api/ipam/vlans/")
        prefixes = _netbox_paginate("/api/ipam/prefixes/")
        proposed, stats = _netbox_to_templates(vlans, prefixes)
        if preview:
            with _lock:
                existants = [t for t in _load_templates() if t.get("site") is not None]
            pris = set()
            for p in proposed:
                ex = _tpl_rapproche(existants, p, pris)
                p["existing"] = ex.get("name") if ex else None
            return self._send(200, {"preview": True, "templates": proposed,
                                    "counts": {"vlans": len(vlans), "prefixes": len(prefixes),
                                               "sites": len(proposed)},
                                    "stats": stats})
        # SÉLECTION : `sites` restreint l'import à ces numéros de site. Absente, tout est repris
        # — c'est le comportement historique, et un import qu'on relance à l'identique ne doit
        # pas se mettre à ne rien faire. NetBox décrit souvent bien plus de sites que ceux qu'on
        # exploite : les reprendre tous encombre le catalogue de gabarits qu'on n'appliquera
        # jamais, et masque ceux qui comptent.
        choix = body.get("sites")
        if choix is not None:
            voulus = set()
            for x in choix:
                try:
                    voulus.add(int(x))
                except (TypeError, ValueError):
                    continue
            proposed = [p for p in proposed if p.get("site") in voulus]
            if not proposed:
                return self._send(400, {"error": "aucun site retenu dans la sélection."})
        # Application : upsert par (n° de site, 1ᵉʳ octet) — cf. _tpl_rapproche.
        created, updated = 0, 0
        with _lock:
            tpls = _load_templates()
            existants = [t for t in tpls if t.get("site") is not None]
            pris = set()
            for p in proposed:
                ex = _tpl_rapproche(existants, p, pris)
                if ex:
                    ex.update(p)              # conserve l'id existant
                    updated += 1
                else:
                    p["id"] = uuid.uuid4().hex[:8]
                    tpls.append(p)
                    existants.append(p)
                    created += 1
            _save_templates(tpls)
        return self._send(200, {"preview": False, "created": created, "updated": updated,
                                "sites": [p.get("site") for p in proposed]})

    # ── NetBox : socle de rapprochement (Phase 0) + drift (Phase 1), lecture seule ──
    def _netbox_sites_list(self):
        return self._send(200, {"sites": _netbox_sites()})

    def _netbox_site_devices_list(self, site_id):
        return self._send(200, {"devices": _netbox_site_devices(site_id)})

    def _switch_vlans(self, sid):
        """Table VLAN du switch (pour l'UI trunk : cases des VLAN à autoriser)."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        try:
            return self._send(200, {"vlans": drv.list_vlans()})
        except Exception as e:
            return self._send(200, {"vlans": [], "error": str(e)})

    def _switch_drift(self, sid):
        switches, sw, drv = self._snapshot(sid)           # verrou bref, I/O hors verrou
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        slug = (sw.get("netbox_site") or "").strip()
        if not slug:
            return self._send(400, {"error": "Switch non rapproché à un site NetBox "
                                             "(Modifier le switch → Site NetBox)."})
        site_res = (_netbox_get("/api/dcim/sites/", {"slug": slug}) or {}).get("results") or []
        if not site_res:
            return self._send(400, {"error": f"Site NetBox « {slug} » introuvable."})
        site_id, site_name = site_res[0]["id"], site_res[0].get("name")
        nb_vlans = _netbox_paginate("/api/ipam/vlans/", {"site_id": site_id})
        prefixes = _netbox_paginate("/api/ipam/prefixes/")
        number = _site_numbers(nb_vlans, prefixes).get(site_id)
        # Plusieurs plans peuvent cohabiter sur un site : le même n° de VLAN existe alors de
        # chaque côté, et seul le 1ᵉʳ octet les distingue. Celui de l'adresse du switch dit
        # lequel le concerne. Rien n'est présumé de ces octets : ils sont lus, pas écrits ici.
        mh = re.match(r"^(\d{1,3})\.", (sw.get("host") or ""))
        sw_base = mh.group(1) if mh else ""
        # vid -> {base, rôle} d'après les préfixes du site (2ᵉ octet == n° de site)
        plan = {}
        if number is not None:
            for p in prefixes:
                m = re.match(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.", (p.get("prefix") or "").strip())
                if not m or int(m.group(2)) != number:
                    continue
                vid, base = int(m.group(3)), m.group(1)
                cur = plan.get(vid)
                # préfère le préfixe dont la base = réseau de gestion du switch
                if cur is None or (base == sw_base and cur.get("base") != sw_base):
                    plan[vid] = {"base": base, "role": (p.get("role") or {}).get("name") or ""}
        # VLAN réels du switch
        actual, list_err = {}, None
        try:
            for v in drv.list_vlans():
                actual[int(v["vid"])] = (v.get("name") or "").strip()
        except DriverError as e:
            list_err = str(e)
        nb = {int(v["vid"]): (v.get("name") or "").strip() for v in nb_vlans}
        rows = []
        for vid in sorted(set(nb) | set(actual)):
            nn, sn = nb.get(vid), actual.get(vid)
            if vid in nb and vid in actual:
                etat = "nom_diverge" if (nn and sn and nn.lower() != sn.lower()) else "ok"
            elif vid in nb:
                etat = "manquant_sur_switch"
            else:
                etat = "absent_de_netbox"
            pl = plan.get(vid, {})
            rows.append({"vid": vid, "name_netbox": nn, "name_switch": sn,
                         "base": pl.get("base", ""), "role": pl.get("role", ""), "etat": etat})
        summary = {k: sum(1 for r in rows if r["etat"] == k)
                   for k in ("ok", "nom_diverge", "manquant_sur_switch", "absent_de_netbox")}
        return self._send(200, {"site": {"slug": slug, "name": site_name, "number": number},
                                "rows": rows, "summary": summary, "list_vlans_error": list_err})

    def _netbox_site_vlans(self, sw):
        """(site_meta, vlans, err) : VLAN NetBox du site rapproché au switch. vlans=[{vid,name}].
        err (str) si non rapproché / site introuvable (sinon None). I/O réseau — hors verrou."""
        slug = (sw.get("netbox_site") or "").strip()
        if not slug:
            return None, None, ("Switch non rapproché à un site NetBox "
                                "(Modifier le switch → Site NetBox).")
        site_res = (_netbox_get("/api/dcim/sites/", {"slug": slug}) or {}).get("results") or []
        if not site_res:
            return None, None, f"Site NetBox « {slug} » introuvable."
        site_id, site_name = site_res[0]["id"], site_res[0].get("name")
        nb_vlans = _netbox_paginate("/api/ipam/vlans/", {"site_id": site_id})
        vlans = [{"vid": int(v["vid"]), "name": (v.get("name") or "").strip()} for v in nb_vlans]
        return {"slug": slug, "name": site_name, "id": site_id}, vlans, None

    def _netbox_apply(self, sid, body):
        """Pousse l'état voulu DEPUIS NetBox sur le switch (boucle NetBox → switch) : le « désiré »
        = VLAN NetBox du site, appliqué via l'exécuteur commun (donc auto-snapshot). Tout pilote
        sachant lire et écrire une table VLAN (SwOS, RouterOS). N'écrit JAMAIS dans NetBox.
        `body.keys` = sélection.

        Le diff porte sur la seule TABLE VLAN (`_l2_diff_vlans`) : NetBox ne décrit pas la
        configuration complète d'un équipement, la comparer au tout reviendrait à proposer de
        supprimer ce dont NetBox n'a simplement rien à dire."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if not (hasattr(drv, "list_vlans") and hasattr(drv, "vlan_upsert")
                and hasattr(drv, "vlan_remove")):
            return self._send(400, {"error": "ce type de switch ne sait pas écrire sa table VLAN."})
        site, vlans, err = self._netbox_site_vlans(sw)
        if err:
            return self._send(400, {"error": err})
        actions = _l2_diff_vlans(drv.list_vlans(), vlans)
        sel = body.get("keys")
        sel = None if sel is None else set(sel)
        return self._apply_l2_actions(sid, drv, actions, sel, f'depuis NetBox ({site.get("slug")})')

    def _netbox_device_for(self, sw):
        """(device, err) : device NetBox {id,name} rapproché au switch. Priorité au lien explicite
        `netbox_device`, sinon AUTO-MATCH par l'IP de gestion (host) via /api/ipam/ip-addresses/.
        I/O réseau — hors verrou."""
        nd = sw.get("netbox_device")
        if nd:
            d = _netbox_get(f"/api/dcim/devices/{nd}/") or {}
            if d.get("id"):
                return {"id": d["id"], "name": d.get("name")}, None
        host = (sw.get("host") or "").strip()
        if not host:
            return None, "Switch sans IP de gestion — impossible de retrouver le device NetBox."
        res = (_netbox_get("/api/ipam/ip-addresses/", {"address": host}) or {}).get("results") or []
        for x in res:
            dev = (x.get("assigned_object") or {}).get("device") or {}
            if dev.get("id"):
                return {"id": dev["id"], "name": dev.get("name")}, None
        return None, (f"Aucun device NetBox porteur de l'IP {host} "
                      "(renseigner l'IP primaire du switch dans NetBox).")

    def _switch_netbox_ports(self, sid):
        """Vue lecture seule « Ports ↔ NetBox » : par port, jointure (par nom d'interface) entre
        l'état réel du switch et NetBox (VLAN + voisin câblé machine/port). N'écrit rien."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        dev, err = self._netbox_device_for(sw)
        if err:
            return self._send(400, {"error": err})
        ifs = _netbox_paginate("/api/dcim/interfaces/", {"device_id": dev["id"]})
        nbmap = {}
        for r in ifs:
            ce = r.get("connected_endpoints") or []
            neigh = None
            if ce:
                c = ce[0]
                neigh = {"device": (c.get("device") or {}).get("name"), "port": c.get("name")}
            mode = r.get("mode")
            mode = mode.get("value") if isinstance(mode, dict) else mode
            nbmap[(r.get("name") or "").strip().lower()] = {
                "neighbor": neigh, "mode": mode,
                "untagged": (r.get("untagged_vlan") or {}).get("vid"),
                "tagged": [v.get("vid") for v in (r.get("tagged_vlans") or [])],
                "desc": (r.get("description") or "").strip()}
        ports, list_err = [], None
        try:
            ports = drv.list_ports().get("ports", [])
        except DriverError as e:
            list_err = str(e)
        seen = set()
        rows = []
        for p in ports:
            k = (p.get("name") or "").strip().lower()
            seen.add(k)
            rows.append({"port": p.get("name"), "link": p.get("link"), "enabled": p.get("enabled"),
                         "speed": p.get("speed"), "vlan_switch": p.get("vlan"), "trunk": p.get("trunk"),
                         "desc_switch": p.get("desc"), "netbox": nbmap.get(k)})
        unmatched = sorted(n for n in nbmap if n not in seen)
        return self._send(200, {"device": dev, "rows": rows, "list_error": list_err,
                                "unmatched_netbox": unmatched})

    def _switch_connected(self, sid):
        """« Qui est branché là » : par port, combine la table d'@MAC apprises (FDB) et le voisin
        LLDP/CDP. Lecture seule. Les @MAC/voisins sur des ports hors liste (bridges, uplinks nommés
        autrement) sont renvoyés dans `extra`."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if not hasattr(drv, "mac_table"):
            return self._send(400, {"error": "table d'@MAC non supportée pour ce vendeur."})
        fdb, fdb_err = [], None
        try:
            fdb = drv.mac_table()
        except DriverError as e:
            fdb_err = str(e)
        nbs = drv.discover_neighbors() if hasattr(drv, "discover_neighbors") else []
        ports, list_err = [], None
        try:
            ports = drv.list_ports().get("ports", [])
        except DriverError as e:
            list_err = str(e)
        macs_by, nb_by = {}, {}
        for m in fdb:
            macs_by.setdefault((m.get("port") or "").strip().lower(), []).append(m)
        for n in nbs:
            nb_by.setdefault((n.get("local_port") or "").strip().lower(), n)
        rows, seen = [], set()
        for p in ports:
            k = (p.get("name") or "").strip().lower()
            seen.add(k)
            rows.append({"port": p.get("name"), "link": p.get("link"), "enabled": p.get("enabled"),
                         "speed": p.get("speed"), "neighbor": nb_by.get(k), "macs": macs_by.get(k, [])})
        extra = [{"port": ms[0].get("port") or k, "macs": ms, "neighbor": nb_by.get(k)}
                 for k, ms in macs_by.items() if k not in seen]
        return self._send(200, {"rows": rows, "extra": extra, "fdb_error": fdb_err,
                                "list_error": list_err, "fdb_count": len(fdb), "neighbor_count": len(nbs)})

    # ── Supervision : journal d'événements (niveau 1 auto + futurs seuils) ──
    def _events_list(self):
        items = sorted(_load_events(), key=lambda x: x.get("ts", ""), reverse=True)
        return self._send(200, {"events": items[:200]})

    def _events_clear(self):
        with _lock:
            _save_events([])
        return self._send(200, {"ok": True})

    # ── Alertes e-mail (opt-in) : config + test ──
    def _alerts_get(self):
        cfg = _load_alerts()
        # `wired` : le token du service Mail est-il bien injecté dans ce conteneur ?
        return self._send(200, {"enabled": cfg["mail_enabled"], "to": cfg["mail_to"],
                                "wired": bool(MAIL_TOKEN)})

    def _alerts_set(self, body):
        cfg = {"mail_enabled": bool(body.get("enabled")),
               "mail_to": str(body.get("to") or "").strip()}
        _save_alerts(cfg)
        return self._send(200, {"enabled": cfg["mail_enabled"], "to": cfg["mail_to"],
                                "wired": bool(MAIL_TOKEN)})

    def _alerts_test(self, body):
        to = str((body or {}).get("to") or _load_alerts().get("mail_to") or "")
        ok, msg = _mail_send("[Switch] Test d'alerte",
                             "Test d'alerte de supervision depuis le plugin Pilotage de switch.",
                             to)
        # Toujours 200 : le résultat (succès/échec) est un diagnostic, pas une erreur d'API.
        return self._send(200, {"ok": ok, "message": msg})

    # ── Moniteurs opt-in (niveau 2) ──
    def _switch_monitors(self, sid):
        """Moniteurs d'un switch + métriques disponibles (selon ses capacités), pour la modale « Surveiller »."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        caps = drv.capabilities()
        avail = [{"metric": k, "label": v["label"], "op": v["op"], "default": v["default"], "unit": v["unit"]}
                 for k, v in MONITOR_METRICS.items() if v["cap"] in caps]
        mine = [m for m in _load_monitors() if m.get("switch_id") == sid]
        return self._send(200, {"monitors": mine, "available_metrics": avail})

    def _monitor_add(self, sid, body):
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        meta = MONITOR_METRICS.get(body.get("metric"))
        if not meta:
            return self._send(400, {"error": "métrique inconnue"})
        if meta["cap"] not in drv.capabilities():
            return self._send(400, {"error": "métrique non supportée par ce switch"})
        port = (body.get("port") or "").strip()
        if not port:
            return self._send(400, {"error": "port requis"})
        try:
            thr = float(body.get("threshold")) if body.get("threshold") not in (None, "") else meta["default"]
        except (TypeError, ValueError):
            thr = meta["default"]
        rec = {"id": uuid.uuid4().hex[:8], "switch_id": sid, "port": port, "metric": body["metric"],
               "op": meta["op"], "threshold": thr, "enabled": True,
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        with _lock:
            items = _load_monitors()
            items.append(rec)
            _save_monitors(items)
        return self._send(200, {"ok": True, **rec})

    def _monitors_list(self):
        mons = _load_monitors()
        names = {s["id"]: s.get("name") for s in _load()}
        out = []
        with _mon_lock:
            for m in mons:
                st = _mon_state.get(m["id"]) or {}
                # `ts` était stocké mais jamais transmis : le client ne pouvait pas savoir
                # qu'il regardait une valeur morte. `stale` la qualifie au-delà de trois
                # intervalles de sondage — au-delà, une valeur n'est plus une mesure, c'est
                # un souvenir.
                ts = st.get("ts")
                stale = bool(ts) and (time.time() - ts) > (MONITOR_INTERVAL_S * 3)
                out.append({**m, "switch_name": names.get(m["switch_id"], m["switch_id"]),
                            "value": st.get("display"), "breach": st.get("breach"),
                            "ts": ts, "stale": stale, "ts_fail": st.get("ts_fail"),
                            "hist": st.get("hist") or [],
                            "unit": MONITOR_METRICS.get(m["metric"], {}).get("unit", ""),
                            "label": MONITOR_METRICS.get(m["metric"], {}).get("label", m["metric"])})
        return self._send(200, {"monitors": out})

    def _monitor_update(self, mid, body):
        with _lock:
            items = _load_monitors()
            m = next((x for x in items if x.get("id") == mid), None)
            if not m:
                return self._send(404, {"error": "moniteur inconnu"})
            if "enabled" in body:
                m["enabled"] = bool(body["enabled"])
            if body.get("threshold") not in (None, ""):
                try:
                    m["threshold"] = float(body["threshold"])
                except (TypeError, ValueError):
                    pass
            _save_monitors(items)
        return self._send(200, {"ok": True})

    def _monitor_delete(self, mid):
        with _lock:
            items = _load_monitors()
            if not any(x.get("id") == mid for x in items):
                return self._send(404, {"error": "moniteur inconnu"})
            _save_monitors([x for x in items if x.get("id") != mid])
        return self._send(200, {"ok": True})

    # ── Snapshots de configuration par switch (sauver / défaut / rappeler) ──
    @staticmethod
    def _config_kind(sw):
        return "ros_native" if (sw.get("transport") or "").lower() == "ros_rest" else "swos_file"

    def _configs_list(self, sid):
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        items = [c for c in _load_configs() if c.get("switch_id") == sid]
        items.sort(key=lambda c: c.get("created_at", ""), reverse=True)
        # Une entrée « backup natif » ne prouve rien : le fichier vit sur l'équipement, et un
        # reset l'y efface sans que l'outil en sache rien. Sans cette confrontation, l'écran
        # affiche une sauvegarde disparue et on ne l'apprend qu'en tentant le rappel — au pire
        # moment. Une seule lecture pour toute la liste.
        presents = None
        if any(c.get("ref") and c.get("kind") == "ros_native" for c in items):
            try:
                presents = {x.get("ref") for x in (drv.config_list() or [])}
            except Exception:
                presents = None
        pub = []
        for c in items:
            vue = {k: c.get(k) for k in ("id", "label", "kind", "created_at", "is_default",
                                         "note", "size", "partial")}
            vue["in_tool"] = bool(c.get("text_ref") or c.get("kind") == "swos_file")
            if c.get("kind") == "ros_native" and c.get("ref"):
                vue["on_device"] = None if presents is None else (c["ref"] in presents)
            pub.append(vue)
        return self._send(200, {"configs": pub, "device_locked": True,
                                "supported": "config_backup" in drv.capabilities()})

    def _config_save(self, sid, body):
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        label = (body.get("label") or "").strip() or "config"
        kind = self._config_kind(sw)
        cid = uuid.uuid4().hex[:8]
        rec = {"id": cid, "switch_id": sid, "label": label, "kind": kind,
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "is_default": False,
               "note": (body.get("note") or "")}
        if kind == "ros_native":
            # DEUX exemplaires, et l'ordre compte. Le backup natif vit SUR l'équipement, or
            # `reset-configuration` efface les fichiers de l'équipement — mesuré : une sauvegarde
            # native de 44 748 octets prise juste avant un reset avait disparu au redémarrage,
            # emportée par le geste même contre lequel elle devait protéger. On prend donc
            # D'ABORD l'export TEXTE, conservé dans l'outil : c'est le seul exemplaire qui
            # survit à une remise à zéro. Le backup natif reste, en complément — il capture ce
            # que l'export ne dit pas (certificats, clés) — mais il n'est plus le seul filet.
            erreurs = []
            try:
                blob = drv.config_fetch()
                os.makedirs(CONFIGS_DIR, exist_ok=True)
                fn = cid + ".rsc"
                with open(os.path.join(CONFIGS_DIR, fn), "wb") as f:
                    f.write(blob)
                rec["text_ref"] = fn
                rec["size"] = len(blob)
            except DriverError as e:
                erreurs.append(f"export texte : {e}")
            try:
                rec["ref"] = drv.config_save("bt" + cid).get("ref")
            except DriverError as e:
                erreurs.append(f"backup natif : {e}")
            if not rec.get("text_ref") and not rec.get("ref"):
                return self._send(400, {"error": " ; ".join(erreurs) or "sauvegarde impossible"})
            if erreurs:
                rec["partial"] = " ; ".join(erreurs)
        else:                                          # SwOS / sim : blob stocké dans l'outil
            blob = drv.config_fetch()
            os.makedirs(CONFIGS_DIR, exist_ok=True)
            fn = cid + ".swb"
            with open(os.path.join(CONFIGS_DIR, fn), "wb") as f:
                f.write(blob)
            rec["ref"] = fn
            rec["size"] = len(blob)
        with _lock:
            items = _load_configs(); items.append(rec); _save_configs(items)
        return self._send(200, {"ok": True, "id": cid, "label": label})

    def _save_startup(self, sid):
        """Rend la config courante persistante — après avoir archivé la startup qu'elle écrase.

        `copy running-config startup-config` est une écriture SANS filet : NX-OS ne conserve
        aucun exemplaire de l'ancienne startup, et il n'existe pas d'annulation. L'ordre des
        deux gestes est donc toute la valeur de ce point d'entrée, et il n'est pas
        négociable :

          1. relire la startup actuelle et la déposer dans le volume de l'outil ;
          2. seulement si cette lecture a réussi, lancer l'écriture.

        Échouer à l'étape 1 fait RENONCER à l'étape 2. Écrire quand même reviendrait à
        détruire un état qu'on n'a pas su sauvegarder — exactement ce contre quoi le bouton
        est censé protéger. Une startup vide (jamais écrite) n'est pas un échec : il n'y a
        rien à protéger, on le note et on continue.

        L'archive est un enregistrement de `configs.json` ordinaire, avec `text_ref` : elle se
        relit donc par le point d'entrée `configs/<id>/text` déjà en place."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if "save_startup" not in drv.capabilities():
            return self._send(400, {"error": "cet équipement ne gère pas l'enregistrement "
                                             "running → startup."})
        # ── 1. l'archive, d'abord ──
        try:
            texte = drv.fetch_startup_config() or ""
        except DriverError as e:
            return self._send(502, {"error": f"startup non lue, écriture annulée : {e}"})
        blob = texte.encode("utf-8")
        cid = uuid.uuid4().hex[:8]
        vide = len(blob.strip()) == 0
        rec = {"id": cid, "switch_id": sid, "label": "startup avant enregistrement",
               "kind": "nxos_text", "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "is_default": False, "size": len(blob),
               "note": "startup vide (jamais écrite)" if vide else
                       "archivée automatiquement avant « copy running-config startup-config »"}
        try:
            os.makedirs(CONFIGS_DIR, exist_ok=True)
            fn = cid + ".cfg"
            with open(os.path.join(CONFIGS_DIR, fn), "wb") as f:
                f.write(blob)
            rec["text_ref"] = fn
        except OSError as e:
            return self._send(500, {"error": f"archive impossible, écriture annulée : {e}"})
        with _lock:
            items = _load_configs(); items.append(rec); _save_configs(items)
        # ── 2. l'écriture, ensuite ──
        try:
            sortie = drv.save_running_config()
        except DriverError as e:
            # L'archive reste : elle décrit toujours la startup en place, puisque rien n'a été
            # écrit. On le dit, sinon l'utilisateur la croit périmée et la supprime.
            return self._send(502, {"error": f"écriture refusée par l'équipement : {e}",
                                    "backup_id": cid, "backup_size": len(blob),
                                    "backup_kept": True})
        return self._send(200, {"ok": True, "backup_id": cid, "backup_size": len(blob),
                                "backup_empty": vide, "output": sortie})

    def _config_import(self, sid, body):
        """Enregistre un script `.rsc` FOURNI comme sauvegarde texte, donc comme source de
        remplissage.

        Nécessaire parce qu'un export n'est pas un bon script d'approvisionnement : RouterOS
        exporte l'état FINAL d'un bridge, `vlan-filtering=yes` compris, sur la ligne qui le crée —
        donc avant que la table VLAN n'existe. Rejoué tel quel, un échec en cours de route laisse
        un bridge qui filtre sans rien connaître, c'est-à-dire un équipement muet. Un script écrit
        à la main garde l'ordre qui protège : construire d'abord, armer en dernière ligne."""
        texte = body.get("text") or ""
        if not texte.strip():
            return self._send(400, {"error": "script vide"})
        label = (body.get("label") or "").strip() or "script importé"
        cid = uuid.uuid4().hex[:8]
        os.makedirs(CONFIGS_DIR, exist_ok=True)
        fn = cid + ".rsc"
        blob = texte.encode("utf-8")
        with open(os.path.join(CONFIGS_DIR, fn), "wb") as f:
            f.write(blob)
        rec = {"id": cid, "switch_id": sid, "label": label, "kind": "ros_native",
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "is_default": False,
               "note": (body.get("note") or ""), "text_ref": fn, "size": len(blob),
               "imported": True}
        with _lock:
            items = _load_configs(); items.append(rec); _save_configs(items)
        return self._send(200, {"ok": True, "id": cid, "label": label, "size": len(blob)})

    def _config_text(self, sid, cid):
        """L'export TEXTE d'une sauvegarde, tel qu'il est conservé dans l'outil.

        Sans ce point d'entrée, l'exemplaire qui survit à une remise à zéro serait un fichier
        que personne ne peut lire : la copie hors équipement n'a de valeur que si on peut la
        sortir de l'outil au moment où l'équipement, lui, ne répond plus."""
        rec = self._config_get(sid, cid)
        if not rec:
            return self._send(404, {"error": "config inconnue"})
        ref = rec.get("text_ref") or (rec.get("ref") if rec.get("kind") == "swos_file" else None)
        if not ref:
            return self._send(404, {"error": "cette sauvegarde n'a pas d'export texte "
                                             "(sauvegarde antérieure, ou binaire SwOS)."})
        try:
            with open(os.path.join(CONFIGS_DIR, ref), "rb") as f:
                blob = f.read()
        except OSError:
            return self._send(404, {"error": "fichier absent du volume de l'outil."})
        return self._send(200, {"label": rec.get("label"), "created_at": rec.get("created_at"),
                                "size": len(blob), "text": blob.decode("utf-8", "replace")})

    def _config_get(self, sid, cid):
        rec = next((c for c in _load_configs() if c.get("id") == cid and c.get("switch_id") == sid), None)
        return rec

    def _config_restore(self, sid, cid):
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        rec = self._config_get(sid, cid)
        if not rec:
            return self._send(404, {"error": "config inconnue"})
        print(f"CONFIG-RESTORE {sw.get('name')} <- {rec.get('label')}", flush=True)
        if rec.get("kind") == "ros_native":
            # Le rappel natif est ATOMIQUE — l'équipement recharge un état complet — donc préféré
            # tant qu'il existe. Mais il vit SUR l'équipement : on vérifie sa présence avant de
            # promettre quoi que ce soit, plutôt que de lancer un rappel qui reviendra en erreur
            # opaque sur un fichier qu'un reset a effacé.
            try:
                present = any(x.get("ref") == rec.get("ref") for x in (drv.config_list() or []))
            except Exception:
                present = None                          # doute : on laisse RouterOS trancher
            if present is False:
                msg = (f'le backup natif « {rec.get("ref") or "?"} » n\'est plus sur l\'équipement '
                       "— une remise à zéro efface ses fichiers.")
                if rec.get("text_ref"):
                    msg += (" L'export texte de cette sauvegarde est conservé dans l'outil : il se "
                            "rejoue par un remplissage (réinitialisation + script), pas par ce bouton.")
                return self._send(409, {"error": msg})
            res = drv.config_restore(rec.get("ref"))   # redémarre — I/O hors verrou
        else:
            try:
                with open(os.path.join(CONFIGS_DIR, rec.get("ref") or ""), "rb") as f:
                    blob = f.read()
            except OSError:
                return self._send(400, {"error": "fichier de config introuvable dans l'outil."})
            # Filet anti-régression : point de restauration AUTO avant de rejouer (rappel sans reboot).
            self._auto_snapshot(sid, drv, f'avant rappel config « {rec.get("label")} »')
            res = drv.config_restore(blob)
            try:
                _static_invalidate(sid)
            except Exception:
                pass
        return self._send(200, {"ok": True, "label": rec.get("label"), **res})

    def _config_set_default(self, sid, cid):
        with _lock:
            items = _load_configs()
            if not any(c.get("id") == cid and c.get("switch_id") == sid for c in items):
                return self._send(404, {"error": "config inconnue"})
            for c in items:
                if c.get("switch_id") == sid:
                    c["is_default"] = (c.get("id") == cid)
            _save_configs(items)
        return self._send(200, {"ok": True})

    def _config_delete(self, sid, cid):
        switches, sw, drv = self._snapshot(sid)
        rec = self._config_get(sid, cid)
        if not rec:
            return self._send(404, {"error": "config inconnue"})
        try:
            if rec.get("kind") == "ros_native" and drv:
                drv.config_delete(rec.get("ref"))      # supprime le backup sur l'équipement
            elif rec.get("ref"):
                try:
                    os.remove(os.path.join(CONFIGS_DIR, rec["ref"]))
                except OSError:
                    pass
        except DriverError:
            pass
        if rec.get("text_ref"):                        # l'exemplaire texte vit dans l'outil
            try:
                os.remove(os.path.join(CONFIGS_DIR, rec["text_ref"]))
            except OSError:
                pass
        with _lock:
            items = [c for c in _load_configs()
                     if not (c.get("id") == cid and c.get("switch_id") == sid)]
            _save_configs(items)
        return self._send(200, {"ok": True})

    # ── Profils de config L2 « par commandes » (capture + diff, lecture seule) ──
    # ── Plans de ports : le rôle d'un port par position, pour un usage ──────────────────

    def _plan_upsert(self, body):
        """Crée ou met à jour un plan. Valide À LA SAISIE : un plan fautif se corrige à l'écran,
        pas au milieu d'une application, un port sur deux déjà commuté."""
        nom = (body.get("name") or "").strip()
        if not nom:
            return self._send(400, {"error": "nom requis"})
        roles = []
        for r in (body.get("roles") or []):
            try:
                a, b = int(r.get("first")), int(r.get("last"))
            except (TypeError, ValueError):
                return self._send(400, {"error": "plage de positions invalide (first / last)"})
            if not (1 <= a <= b <= 999):
                return self._send(400, {"error": f"plage {a}–{b} hors bornes (1 à 999)"})
            genre = r.get("role")
            genre = genre if genre in _PLAN_ROLES else "patch"   # « access » historique → patch
            e = {"first": a, "last": b, "role": genre}
            if genre == "trunk" and r.get("all"):
                try:
                    exclus = sorted({int(v) for v in (r.get("except") or [])})
                except (TypeError, ValueError):
                    return self._send(400, {"error": f"plage {a}–{b} : liste d'exclusions invalide"})
                for v in exclus:
                    if not (1 <= v <= 4094):
                        return self._send(400, {"error": f"VLAN hors plage : {v}"})
                e.update({"all": True, "except": exclus, "mode": r.get("mode") or None})
            elif genre == "trunk":
                try:
                    vids = sorted({int(v) for v in (r.get("vlans") or [])})
                except (TypeError, ValueError):
                    return self._send(400, {"error": f"plage {a}–{b} : liste de VLAN invalide"})
                if not vids:
                    return self._send(400, {"error": f"plage {a}–{b} : un trunk sans VLAN isolerait "
                                                     "le port."})
                natif = r.get("native")
                natif = int(natif) if str(natif or "").strip().isdigit() else None
                for v in vids + ([natif] if natif else []):
                    if not (1 <= v <= 4094):
                        return self._send(400, {"error": f"VLAN hors plage : {v}"})
                e.update({"vlans": vids, "native": natif, "mode": r.get("mode") or "strict"})
            else:
                try:
                    vid = int(r.get("vlan"))
                except (TypeError, ValueError):
                    return self._send(400, {"error": f"plage {a}–{b} : VLAN d'accès attendu"})
                if not (1 <= vid <= 4094):
                    return self._send(400, {"error": f"VLAN hors plage : {vid}"})
                e["vlan"] = vid
            roles.append(e)
        if not roles:
            return self._send(400, {"error": "un plan sans rôle ne décrit rien."})
        pid = (body.get("id") or "").strip() or uuid.uuid4().hex[:8]
        with _lock:
            items = _load_plans()
            e = next((x for x in items if x.get("id") == pid), None)
            if not e:
                e = {"id": pid, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
                items.append(e)
            e.update({"name": nom, "note": (body.get("note") or "").strip(), "roles": roles})
            _save_plans(items)
        return self._send(200, {"ok": True, "id": pid, "name": nom})

    def _plan_capture(self, sid, body):
        """Fige l'état d'un switch en plan de ports — « on a le modèle pour cette famille ».

        Un plan ne s'écrit pas sur le papier : on règle UN équipement, à l'écran ou depuis le
        contrôleur, puis on constate. C'est la seule façon d'obtenir un modèle qui décrit ce qui
        marche plutôt que ce qu'on croyait vouloir."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if not hasattr(drv, "port_vlans"):
            return self._send(400, {"error": "plan de ports non supporté pour ce vendeur : "
                                             "l'outil ne sait pas y lire les VLAN par port."})
        res = drv.list_ports()                       # I/O réseau hors verrou
        ports = res.get("ports") if isinstance(res, dict) else (res or [])
        if not ports:
            return self._send(400, {"error": "aucun port lu sur cet équipement."})
        roles = _plan_depuis_etat(ports, drv.port_vlans())
        nom = (body.get("name") or "").strip() or f'Plan {sw.get("name")}'
        note = (body.get("note") or "").strip() or f'capturé depuis {sw.get("name")}'
        # On repasse par la validation d'écriture : un plan déduit n'a pas plus de droits qu'un
        # plan saisi, et une lecture surprenante doit être refusée ici plutôt qu'à l'application.
        return self._plan_upsert({"name": nom, "note": note, "roles": roles,
                                  "id": (body.get("id") or "").strip()})

    def _plan_assign(self, sid, pid):
        """Rattache un plan à un switch, et RÉSOUT ses ports d'administration en NOMS.

        La résolution est faite ici, une fois, et persistée : l'anti-lockout du pilote est
        consulté à chaque écriture, sur des chemins qui n'ont pas le droit de faire une I/O
        réseau pour aller relire l'ordre des ports. Le nom est stable pour un modèle donné ; il
        est rafraîchi à chaque affectation et à chaque application du plan."""
        err, sw, drv, plan, ports, _pv, _f, _vl = self._plan_contexte(sid, pid)
        if err:
            return err
        admins = self._plan_bind(sid, pid, plan, ports)
        return self._send(200, {"ok": True, "plan": plan.get("name"), "admin_ports": admins})

    @staticmethod
    def _plan_bind(sid, pid, plan, ports):
        """Persiste l'affectation et la résolution position → nom. Ne répond PAS : appelé aussi
        depuis l'application, où la réponse est celle du diff appliqué."""
        admins = {}
        for pos, role in _plan_roles(plan).items():
            if role.get("role") == "admin" and 1 <= pos <= len(ports):
                admins[ports[pos - 1].get("name")] = int(role.get("vlan") or 0)
        with _lock:
            switches = _load()
            cible = next((x for x in switches if x.get("id") == sid), None)
            if cible:
                cible["port_plan"] = pid
                cible["_admin_ports"] = admins
                _save(switches)
        return admins

    def _plan_contexte(self, sid, pid):
        """(erreur|None, sw, drv, plan, ports, vlans par interface, bridge filtrant ?)."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"}), None, None, None, None, None, None, None
        plan = next((x for x in _load_plans() if x.get("id") == pid), None)
        if not plan:
            return self._send(404, {"error": "plan inconnu"}), None, None, None, None, None, None, None
        if not hasattr(drv, "port_vlans"):
            return (self._send(400, {"error": "plan de ports non supporté pour ce vendeur : "
                                              "l'outil ne sait pas y lire les VLAN par port."}),
                    None, None, None, None, None, None, None)
        res = drv.list_ports()                       # I/O réseau hors verrou
        ports = res.get("ports") if isinstance(res, dict) else (res or [])
        filtre = drv.vlan_filtering() if hasattr(drv, "vlan_filtering") else True
        # La table VLAN du switch : c'est elle qui dit si les VLAN du plan existent. Sans cette
        # lecture, l'outil posait des ports dans des VLAN inexistants sans pouvoir l'annoncer.
        try:
            vlans = sorted({int(v.get("vid")) for v in (drv.list_vlans() or [])
                            if str(v.get("vid", "")).isdigit()})
        except DriverError:
            vlans = None                              # illisible : on ne prétend pas savoir
        return None, sw, drv, plan, ports, drv.port_vlans(), filtre, vlans

    def _plan_diff_route(self, sid, pid):
        err, sw, drv, plan, ports, pvlans, filtre, vlans = self._plan_contexte(sid, pid)
        if err:
            return err
        actions, summary, manques = _plan_diff(ports, pvlans, plan, filtre, vlans)
        return self._send(200, {"plan": plan.get("name"), "switch": sw.get("name"),
                                "actions": actions, "summary": summary, "risky": 0,
                                "ports": len(ports),
                                "missing_positions": manques["positions"],
                                "missing_vlans": manques["vlans"],
                                "required_vlans": manques["vlans_exiges"],
                                "vlan_filtering": filtre,
                                "can_apply": "l2_apply" in drv.capabilities()})

    def _plan_apply(self, sid, pid, body):
        """Applique le plan. Mêmes règles que le rappel de profil : sélection par clés, point de
        restauration automatique, garde-fous du pilote."""
        err, sw, drv, plan, ports, pvlans, filtre, vlans = self._plan_contexte(sid, pid)
        if err:
            return err
        if "l2_apply" not in drv.capabilities():
            return self._send(400, {"error": "application non supportée pour ce vendeur."})
        actions, _, manques = _plan_diff(ports, pvlans, plan, filtre, vlans)
        # REFUS si le bridge NE FILTRE PAS les VLAN. Sans `vlan-filtering`, RouterOS écrit bien
        # les pvid et les appartenances, mais n'en tient aucun compte : tous les ports restent en
        # VLAN 1, et le rapport annonce un succès. Constaté en production le 2026-08-21 — un
        # opérateur a appliqué un plan et « tous les ports sont passés en VLAN 1 ».
        #
        # L'avertissement existait, mais UNIQUEMENT dans l'écran de rapprochement : la mise en
        # service, elle, appelle cette route directement. Un garde-fou qui dépend du chemin
        # emprunté n'en est pas un — il vit donc ici, où tous les chemins passent.
        #
        # On refuse plutôt qu'on n'active : basculer un bridge en filtrage sur un équipement en
        # service coupe le trafic qui n'a pas encore été déclaré. C'est une décision
        # d'architecture, pas un réglage que l'outil prend à la place de l'exploitant.
        # Bridge qui NE FILTRE PAS : le plan serait écrit mais inerte, tous les ports restant en
        # VLAN 1 — et le rapport annoncerait un succès. On ARME donc le filtrage, mais APRÈS
        # avoir posé les ports, jamais avant : c'est l'ordre du script de remplissage, et il
        # protège pour la même raison. Tant que le bridge ne filtre pas, rien n'est appliqué,
        # donc rien ne peut se couper ; armer en dernier ne coupe que ce qui n'a pas été déclaré.
        #
        # `arm_vlan_filtering: false` conserve l'ancien refus, pour qui veut décider lui-même du
        # moment — sur un équipement en service, armer reste un geste qui a des conséquences.
        armer = filtre is False and hasattr(drv, "set_vlan_filtering")
        if filtre is False and not armer:
            return self._send(409, {
                "error": "le bridge de ce switch ne filtre pas les VLAN (`vlan-filtering=no`) : "
                         "le plan serait écrit mais SANS EFFET — tous les ports resteraient en "
                         "VLAN 1. Ce type d'équipement ne sait pas l'activer depuis l'outil.",
                "vlan_filtering": False})
        if armer and body.get("arm_vlan_filtering") is False:
            return self._send(409, {
                "error": "le bridge ne filtre pas les VLAN : le plan serait écrit mais SANS "
                         "EFFET. Relancez en autorisant l'armement, ou activez "
                         "`vlan-filtering` vous-même.",
                "vlan_filtering": False})
        # REFUS si des VLAN manquent. Écrire quand même produirait le pire des résultats : des
        # ports posés dans le vide, un rapport annonçant un succès, et rien qui commute. Le
        # gabarit doit passer d'abord — c'est lui qui crée les VLAN.
        if manques["vlans"]:
            return self._send(409, {
                "error": "VLAN absents de ce switch : %s. Un plan de ports POSE les ports dans "
                         "des VLAN, il ne les crée pas — appliquez d'abord un gabarit VLAN qui "
                         "les contient." % ", ".join(str(v) for v in manques["vlans"]),
                "missing_vlans": manques["vlans"]})
        sel = body.get("keys")
        sel = None if sel is None else set(sel)
        # Appliquer un plan vaut affectation, et on lie AVANT d'écrire : l'anti-lockout doit
        # connaître le port d'administration pendant l'application, pas après. Il autorise de
        # l'y remettre — c'est justement ce qu'une remise en conformité peut avoir à faire.
        admins = self._plan_bind(sid, pid, plan, ports)
        drv.sw["_admin_ports"] = admins        # le pilote déjà construit doit le voir aussi
        rep = self._capture(lambda: self._apply_l2_actions(
            sid, drv, actions, sel, f'plan de ports « {plan.get("name")} »'))
        data = rep["data"] if isinstance(rep["data"], dict) else {}
        # DERNIÈRE LIGNE : on arme. Le plan est posé, les ports sont déclarés — le filtrage peut
        # entrer en vigueur sans jeter les trames de ce qu'on vient d'écrire.
        if armer and rep["ok"]:
            try:
                drv.set_vlan_filtering(True)
                data["vlan_filtering_armed"] = True
            except DriverError as e:
                data["vlan_filtering_armed"] = False
                data["vlan_filtering_error"] = str(e)
        return self._send(rep["code"], data)

    # ── Remplissage : repartir d'un équipement vide plutôt que d'écrire par-dessus ──────
    # Le rapprochement (diff → sélection) sert un switch EN SERVICE. Le remplissage sert l'autre
    # cas : un switch neuf, ou qu'on veut ramener d'un coup à un état connu. Il réinitialise puis
    # rejoue un script au redémarrage. C'est violent et parfaitement assumé — c'est justement
    # parce qu'on part de vide qu'aucun reste de l'ancienne configuration ne subsiste.

    def _vlan_filtering(self, sid):
        """Le bridge de ce switch filtre-t-il les VLAN ? Lecture seule.

        Sert à AVERTIR avant d'appliquer un plan : sans filtrage, RouterOS écrit les pvid et les
        appartenances mais n'en tient aucun compte — tous les ports restent en VLAN 1. Le dire
        avant vaut mieux que de refuser après."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if not hasattr(drv, "vlan_filtering"):
            return self._send(200, {"vlan_filtering": None, "supported": False})
        try:
            return self._send(200, {"vlan_filtering": bool(drv.vlan_filtering()), "supported": True})
        except DriverError as e:
            return self._send(200, {"vlan_filtering": None, "supported": True, "error": str(e)})

    def _switch_mgmt(self, sid):
        """Le chemin d'administration LU sur l'équipement — pour pré-remplir le formulaire de
        remplissage. Vide sur un switch neuf : c'est alors à l'opérateur de le dire."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if not hasattr(drv, "mgmt_context"):
            return self._send(200, {"mgmt": {}})
        try:
            return self._send(200, {"mgmt": drv.mgmt_context()})
        except DriverError as e:
            return self._send(200, {"mgmt": {}, "error": str(e)})

    def _provision_source(self, sid, sw, drv, body):
        """(corps, libellé, accès après remplissage) — sauvegarde texte, profil ou base généré.

        Le troisième terme vaut None quand la source est un script opaque : on ne devine pas par où
        un export d'un autre équipement laissera le nôtre joignable, et prétendre le savoir serait
        pire que se taire. Lève ValueError."""
        src = body.get("source") or {}
        genre, ident = src.get("kind"), src.get("id")
        if genre == "config":
            # Une sauvegarde appartient à SON switch pour le rappel — mais pas pour le
            # remplissage : remplir treize pélicases depuis la référence du quatorzième est
            # précisément l'usage. Le garde-fou qui compte porte sur l'ADRESSE, et il est ailleurs.
            rec = self._config_get(sid, ident)
            origine = ""
            if not rec:
                rec = next((c for c in _load_configs() if c.get("id") == ident), None)
                if rec:
                    autre = next((x for x in _load() if x.get("id") == rec.get("switch_id")), None)
                    origine = f' (depuis {autre.get("name")})' if autre else " (autre switch)"
            if not rec:
                raise ValueError("sauvegarde inconnue")
            ref = rec.get("text_ref")
            if not ref:
                raise ValueError("cette sauvegarde n'a pas d'export texte : seul un backup natif "
                                 "existe, et il se rappelle par le bouton « Rappeler ».")
            try:
                with open(os.path.join(CONFIGS_DIR, ref), "rb") as f:
                    return (f.read().decode("utf-8", "replace"),
                            f'sauvegarde « {rec.get("label")} »{origine}', None)
            except OSError:
                raise ValueError("fichier de sauvegarde absent du volume de l'outil.")
        if genre == "profile":
            prof = next((x for x in _load_profiles() if x.get("id") == ident), None)
            if not prof:
                raise ValueError("profil inconnu")
            return _l2_script(prof.get("data") or {}), f'profil « {prof.get("name")} »', None
        if genre == "base":
            # Générée, pas stockée : le script dépend de la disposition de CET équipement, donc
            # le figer dans un fichier reviendrait à le refaire pour chaque modèle.
            try:
                res = drv.list_ports()
            except DriverError as e:
                raise ValueError(f"la base se génère depuis la disposition réelle de "
                                 f"l'équipement, qui ne répond pas ({e}).")
            ports = res.get("ports") if isinstance(res, dict) else (res or [])
            if not ports:
                raise ValueError("aucun port lu sur cet équipement.")
            mgmt = self._provision_mgmt(sw, body)
            script = _base_script(ports, src, mgmt, sw.get("name"))
            pos = f'trunk en {src.get("trunk") or len(ports)}'
            if src.get("admin"):
                pos += f', admin en {src["admin"]}'
            return script, f"base générée ({len(ports)} ports, {pos})", _base_acces(ports, src, mgmt)
        raise ValueError("source attendue : {kind: config|profile|base, …}")

    def _provision_mgmt(self, sw, body):
        """Le chemin d'administration de la CIBLE, jamais hérité de la source.

        Un script vient d'un autre équipement (ou du même, plus tôt) : son adresse est celle de
        CET équipement-là. L'hériter mettrait deux switchs à la même adresse. On l'exige donc
        explicitement, dans le formulaire, plutôt que de la laisser venir du script.

        Une adresse DIFFÉRENTE de celle de l'inventaire n'est PAS une erreur : c'est le cas normal
        du réadressage, et l'outil sait le suivre — l'application réécrit la fiche dès que le
        script est parti. L'outil l'a pourtant longtemps REFUSÉE… mais seulement à l'aperçu, car
        l'écran d'application, lui, joint toujours `retarget`. Il interdisait donc de LIRE le
        script et acceptait de l'EXÉCUTER : le garde-fou bloquait le geste prudent et laissait
        passer l'autre. On rend l'information à la place, elle est plus utile que le refus."""
        m = body.get("mgmt") or {}
        adresse = str(m.get("address") or "").strip()
        if "/" not in adresse:
            raise ValueError("adresse d'administration attendue sous la forme 192.0.2.86/24.")
        ip, _, prefixe = adresse.partition("/")
        if not _ip_valide(ip):
            raise ValueError(f"« {ip} » n'est pas une adresse IPv4 valide.")
        if not (prefixe.isdigit() and 0 <= int(prefixe) <= 32):
            raise ValueError(f"préfixe attendu entre /0 et /32, reçu « /{prefixe} ».")
        pass_ = str(m.get("gateway") or "").strip()
        if pass_ and not _ip_valide(pass_):
            raise ValueError(f"« {pass_} » n'est pas une passerelle valide.")
        if not str(m.get("interface") or "").strip():
            raise ValueError("interface d'administration attendue (ex. ether2).")
        actuelle = str(sw.get("host") or "")
        return {"address": adresse, "interface": str(m["interface"]).strip(), "gateway": pass_,
                "retarget": {"from": actuelle, "to": ip} if ip != actuelle else None}

    def _provision_build(self, sid, sw, drv, body):
        corps, libelle, acces = self._provision_source(sid, sw, drv, body)
        mgmt = self._provision_mgmt(sw, body)
        # L'identité vient de l'INVENTAIRE, pas du script : remplir le Péli #2 depuis la référence
        # du #4 doit produire un équipement qui s'appelle « #2 ». Sans ça, treize switchs
        # porteraient le nom du premier, et l'arbre Ember+ deviendrait illisible.
        script, retirees, subs, auto = _rsc_provision(corps, mgmt, sw.get("name"))
        return script, libelle, mgmt, retirees, subs, auto, acces

    def _provision_preview(self, sid, body):
        """Le script EXACT qui sera rejoué, sans rien toucher. Personne n'efface un équipement
        sans avoir pu lire ce qui le remplacera."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if "provision" not in drv.capabilities():
            return self._send(400, {"error": "remplissage non supporté pour ce vendeur."})
        try:
            script, libelle, mgmt, retirees, subs, auto, acces = self._provision_build(sid, sw, drv, body)
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        return self._send(200, {"script": script, "source": libelle, "mgmt": mgmt,
                                "dropped": retirees, "substituted": subs,
                                "self_carrying": auto, "access": acces,
                                "retarget": mgmt.get("retarget"),
                                "lines": script.count("\n"),
                                "size": len(script.encode("utf-8"))})

    def _provision(self, sid, body):
        """Remplit l'équipement : sauvegarde d'abord, puis réinitialisation + rejeu du script."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if "provision" not in drv.capabilities():
            return self._send(400, {"error": "remplissage non supporté pour ce vendeur."})
        if not body.get("confirm"):
            return self._send(400, {"error": "confirmation requise : le remplissage efface la "
                                             "configuration et redémarre l'équipement."})
        try:
            script, libelle, mgmt, _r, _s, _a, _acc = self._provision_build(sid, sw, drv, body)
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        # Filet AVANT d'effacer, et il doit vivre hors de l'équipement : un reset emporte les
        # fichiers qui y sont posés, backup natif compris. L'export texte, lui, reste dans l'outil.
        filet, filet_err = None, None
        try:
            filet = self._store_text_backup(sid, drv, "avant remplissage — " + libelle)
        except DriverError as e:
            filet_err = str(e)
        res = drv.provision(script)
        # RÉADRESSAGE : le script vient de poser une AUTRE adresse que celle par laquelle on
        # parlait à l'équipement. L'inventaire doit suivre immédiatement, sinon l'outil
        # continuerait de chercher le switch là où il n'est plus — et le laisserait pour mort.
        # On l'écrit après le succès du dépôt, jamais avant : tant que le script n'est pas parti,
        # l'ancienne adresse reste la bonne.
        nouvelle = mgmt["address"].split("/")[0]
        if nouvelle != str(sw.get("host") or ""):
            with _lock:
                switches = _load()
                cible = next((x for x in switches if x.get("id") == sid), None)
                if cible:
                    cible["host"] = nouvelle
                    _save(switches)
            res["retargeted"] = {"from": sw.get("host"), "to": nouvelle}
        return self._send(200, {"ok": True, "source": libelle, "mgmt": mgmt,
                                "backup": filet, "backup_error": filet_err,
                                "expect_down_s": 90, **res})

    def _store_text_backup(self, sid, drv, label, note=""):
        """Enregistre un export texte comme sauvegarde de l'outil. Renvoie l'id, ou lève."""
        blob = drv.config_fetch()
        cid = uuid.uuid4().hex[:8]
        os.makedirs(CONFIGS_DIR, exist_ok=True)
        fn = cid + ".rsc"
        with open(os.path.join(CONFIGS_DIR, fn), "wb") as f:
            f.write(blob)
        rec = {"id": cid, "switch_id": sid, "label": label, "kind": "ros_native",
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "is_default": False,
               "note": note, "text_ref": fn, "size": len(blob), "auto": True}
        with _lock:
            items = _load_configs(); items.append(rec); _save_configs(items)
        return {"id": cid, "label": label, "size": len(blob)}

    def _profile_capture(self, sid, body):
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if not hasattr(drv, "read_l2_config"):
            return self._send(400, {"error": "capture L2 non supportée pour ce vendeur."})
        data = drv.read_l2_config()                  # I/O réseau hors verrou
        pid = uuid.uuid4().hex[:8]
        rec = {"id": pid, "name": (body.get("name") or sw.get("name") or "profil").strip(),
               "vendor": data.get("vendor") or sw.get("transport"),
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "from_switch": sw.get("name"), "data": data, "note": body.get("note") or ""}
        with _lock:
            items = _load_profiles(); items.append(rec); _save_profiles(items)
        return self._send(200, {"ok": True, "id": pid, "name": rec["name"]})

    def _profiles_list(self):
        vendor = (parse_qs(urlparse(self.path).query).get("vendor") or [""])[0]
        items = _load_profiles()
        if vendor:
            items = [p for p in items if p.get("vendor") == vendor]
        items.sort(key=lambda p: p.get("created_at", ""), reverse=True)
        pub = [{k: p.get(k) for k in ("id", "name", "vendor", "created_at", "from_switch", "note")}
               for p in items]
        return self._send(200, {"profiles": pub})

    def _profile_get(self, pid):
        p = next((x for x in _load_profiles() if x.get("id") == pid), None)
        if not p:
            return self._send(404, {"error": "profil inconnu"})
        out = {k: p.get(k) for k in ("id", "name", "vendor", "created_at", "from_switch", "note")}
        out["script"] = _l2_script(p.get("data") or {})
        return self._send(200, out)

    def _profile_diff(self, sid, pid):
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        p = next((x for x in _load_profiles() if x.get("id") == pid), None)
        if not p:
            return self._send(404, {"error": "profil inconnu"})
        if not hasattr(drv, "read_l2_config"):
            return self._send(400, {"error": "diff non supporté pour ce vendeur."})
        active = drv.read_l2_config()                # lecture seule
        actions, summary = _l2_diff(active, p.get("data") or {})
        return self._send(200, {"profile": p.get("name"), "vendor": p.get("vendor"),
                                "switch": sw.get("name"), "actions": actions, "summary": summary,
                                "can_apply": "l2_apply" in drv.capabilities(),
                                "risky": sum(1 for a in actions if a.get("risk"))})

    def _profile_apply(self, sid, pid, body):
        """Applique (rappelle) un profil sur le switch — SwOS et RouterOS.

        `body.keys` = liste des clés d'action à appliquer (absent = toutes SAUF les risquées,
        cf. `_apply_l2_actions`). Chaque action est exécutée par une primitive du pilote, qui
        porte les garde-fous anti-lockout. Le droit d'appliquer est une CAPACITÉ du pilote
        (`l2_apply`), pas une liste de vendeurs tenue à la main."""
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        p = next((x for x in _load_profiles() if x.get("id") == pid), None)
        if not p:
            return self._send(404, {"error": "profil inconnu"})
        if not hasattr(drv, "read_l2_config") or "l2_apply" not in drv.capabilities():
            return self._send(400, {"error": "rappel de profil non supporté pour ce vendeur."})
        active = drv.read_l2_config()
        actions, _ = _l2_diff(active, p.get("data") or {})
        sel = body.get("keys")
        sel = None if sel is None else set(sel)
        return self._apply_l2_actions(sid, drv, actions, sel, f'profil « {p.get("name")} »')

    def _apply_l2_actions(self, sid, drv, actions, sel, reason):
        """Exécuteur commun (profil / NetBox) : point de restauration AUTOMATIQUE avant d'écrire
        (best-effort), puis dispatch des actions sélectionnées vers les primitives du pilote.
        Garde-fous anti-lockout côté pilote. Renvoie le bilan par action.

        `sel` = ensemble de clés cochées ; None = « toutes », mais alors les actions marquées
        `risk` sont SAUTÉES et rapportées comme telles. Sans ça, un rappel déclenché depuis un
        contrôleur broadcast — qui ne coche rien, il envoie un numéro de profil — emporterait
        l'adresse de management du switch d'origine. Une action risquée s'applique parce que
        quelqu'un l'a lue et cochée, jamais par défaut."""
        snap_id = self._auto_snapshot(sid, drv, "avant application — " + (reason or ""))
        results = []
        for a in actions:
            if sel is not None and a.get("key") not in sel:
                continue
            if sel is None and a.get("risk"):
                results.append({"key": a.get("key"), "label": a.get("label"), "ok": True,
                                "skipped": a["risk"]})
                continue
            k = a.get("k")
            try:
                if k == "vlan" and a["op"] in ("add", "set"):
                    drv.vlan_upsert(a["vid"], a.get("name") or "")
                elif k == "vlan" and a["op"] == "remove":
                    drv.vlan_remove(a["vid"])
                elif k == "port" and a["op"] == "set":
                    if a.get("vlan") is not None:
                        drv.set_vlan(a["port"], a["vlan"])     # config d'accès COMPLÈTE : dvid + strict + only-untagged
                    if a.get("name") is not None and hasattr(drv, "set_desc"):
                        drv.set_desc(a["port"], a.get("name") or "")
                elif k == "port_role" and a["op"] == "set":
                    # Rien de neuf côté écriture : un rôle se pose avec les primitives qui
                    # existent déjà, garde-fous anti-lockout compris.
                    if a.get("role") == "trunk" and a.get("all"):
                        drv.set_trunk_all(a["port"], a.get("except") or [], a.get("mode"))
                    elif a.get("role") == "trunk":
                        drv.set_trunk(a["port"], a.get("vlans") or [], a.get("mode") or "strict",
                                      a.get("native"))
                    else:
                        drv.set_vlan(a["port"], a["vlan"])
                elif k == "identity" and hasattr(drv, "set_identity"):
                    drv.set_identity(a.get("el") or "")
                elif k and hasattr(drv, "apply_l2"):
                    drv.apply_l2(k, a["op"], a.get("el") or {})
                else:
                    raise DriverError("action non supportée par ce pilote")
                results.append({"key": a.get("key"), "label": a.get("label"), "ok": True})
            except DriverError as e:
                results.append({"key": a.get("key"), "label": a.get("label"), "ok": False, "error": str(e)})
        try:
            _static_invalidate(sid)
        except Exception:
            pass
        ok = sum(1 for r in results if r["ok"] and not r.get("skipped"))
        skipped = sum(1 for r in results if r.get("skipped"))
        return self._send(200, {"applied": ok, "failed": sum(1 for r in results if not r["ok"]),
                                "skipped": skipped, "total": len(results),
                                "results": results, "snapshot": snap_id})

    # ── Points de restauration (snapshot/rollback L2, sans reboot) ──
    def _auto_snapshot(self, sid, drv, reason):
        """Point de restauration AUTOMATIQUE avant une écriture en masse. Best-effort : ne bloque
        jamais l'opération si la capture échoue (renvoie l'id du point, ou None)."""
        if not hasattr(drv, "snapshot"):
            return None
        try:
            return _rp_store(sid, reason, True, drv.snapshot())["id"]
        except Exception:
            return None

    def _rp_create(self, sid, body):
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if not hasattr(drv, "snapshot"):
            return self._send(400, {"error": "points de restauration non supportés pour ce vendeur."})
        meta = _rp_store(sid, (body.get("reason") or "snapshot manuel").strip(), False, drv.snapshot())
        return self._send(200, {"ok": True, **meta})

    def _rp_list(self, sid):
        items = [{k: v for k, v in x.items() if k != "data"}
                 for x in _load_rps() if x.get("switch_id") == sid]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return self._send(200, {"restore_points": items})

    def _rp_restore(self, sid, rid):
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        rec = next((x for x in _load_rps() if x.get("id") == rid and x.get("switch_id") == sid), None)
        if not rec:
            return self._send(404, {"error": "point de restauration inconnu"})
        if not hasattr(drv, "snapshot_restore"):
            return self._send(400, {"error": "restauration non supportée pour ce vendeur."})
        res = drv.snapshot_restore(rec.get("data") or {})
        try:
            _static_invalidate(sid)
        except Exception:
            pass
        return self._send(200, {"ok": True, **res})

    def _rp_delete(self, sid, rid):
        with _lock:
            items = _load_rps()
            if not any(x.get("id") == rid and x.get("switch_id") == sid for x in items):
                return self._send(404, {"error": "point de restauration inconnu"})
            _save_rps([x for x in items if not (x.get("id") == rid and x.get("switch_id") == sid)])
        return self._send(200, {"ok": True})

    def _profile_delete(self, pid):
        with _lock:
            items = _load_profiles()
            if not any(x.get("id") == pid for x in items):
                return self._send(404, {"error": "profil inconnu"})
            _save_profiles([x for x in items if x.get("id") != pid])
        return self._send(200, {"ok": True})

    def _models_upsert(self, body):
        key = (body.get("key") or "").strip()
        if not key:
            return self._send(400, {"error": "clé (modèle) requise"})
        with _lock:
            models = _load_models()
            e = next((x for x in models if x.get("key") == key), None)
            if not e:
                e = {"key": key, "image": None}
                models.append(e)
            e["label"] = (body.get("label") or key).strip()
            e["access_max"] = int(body.get("access_max") or 0)
            e["uplink_max"] = int(body.get("uplink_max") or 0)
            if "low_label" in body:
                e["low_label"] = (body.get("low_label") or "").strip()
            if "high_label" in body:
                e["high_label"] = (body.get("high_label") or "").strip()
            if "vendor" in body:
                e["vendor"] = (body.get("vendor") or "").strip()
            if "port_types" in body:
                # Plages « premier–dernier → type » pour le nommage SW-P-08. Elles n'existent
                # que parce que SwOS ne sépare pas le SFP+ du QSFP : il rend un nombre de ports
                # optiques, et rien d'autre. Une plage vide laisse la dérivation automatique
                # faire son travail (nom du port, puis classe physique).
                plages = []
                for p in (body.get("port_types") or []):
                    try:
                        prem, der = int(p["first"]), int(p["last"])
                        t = str(p.get("type") or "").strip()[:6]
                    except (KeyError, TypeError, ValueError):
                        continue
                    if t and 1 <= prem <= der:
                        try:
                            voies = int(p.get("lanes") or 0)
                        except (TypeError, ValueError):
                            voies = 0
                        e2 = {"first": prem, "last": der, "type": t}
                        if voies > 1:
                            e2["lanes"] = voies
                        plages.append(e2)
                e["port_types"] = sorted(plages, key=lambda p: p["first"])
            e["auto"] = False                 # configuré manuellement → plus un brouillon
            _save_models(models)
        _static_invalidate_all()              # le catalogue change le faceplate (statique)
        return self._send(200, {"ok": True, "key": key})

    def _model_delete(self, key):
        with _lock:
            models = _load_models()
            e = next((x for x in models if x.get("key") == key), None)
            if not e:
                return self._send(404, {"error": "modèle inconnu"})
            if e.get("image"):
                try:
                    os.remove(os.path.join(MODELS_DIR, e["image"]))
                except OSError:
                    pass
            _save_models([x for x in models if x.get("key") != key])
        _static_invalidate_all()
        return self._send(200, {"ok": True})

    _BLOC_CLASSES = ("copper", "sfp", "sfp28", "qsfp")

    def _model_blocks_set(self, key, body):
        blocks = body.get("blocks")
        if not isinstance(blocks, list):
            return self._send(400, {"error": "blocks (liste) attendu"})
        clean = []
        for b in blocks:
            try:
                clean.append({"first": int(b["first"]), "last": int(b["last"]),
                              "rows": int(b["rows"]), "cols": int(b["cols"]),
                              "order": b["order"] if b.get("order") in ("row", "col", "colrev") else "col",
                              # Les quatre familles, comme le sélecteur de l'interface. La
                              # validation était restée à cuivre/SFP : un bloc QSFP enregistré
                              # perdait sa classe EN SILENCE et ne sélectionnait plus aucun port.
                              "cls": b["cls"] if b.get("cls") in self._BLOC_CLASSES else "",
                              "pat": str(b.get("pat") or "")[:40],
                              "x": float(b["x"]), "y": float(b["y"]),
                              "w": float(b["w"]), "h": float(b["h"])})
            except (KeyError, ValueError, TypeError):
                continue
        with _lock:
            models = _load_models()
            e = next((x for x in models if x.get("key") == key), None)
            if not e:
                return self._send(404, {"error": "modèle inconnu"})
            e["port_blocks"] = clean
            e["auto"] = False                 # mappé → plus un brouillon
            _save_models(models)
        _static_invalidate_all()
        return self._send(200, {"ok": True, "count": len(clean)})

    _IMG_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp",
                "image/svg+xml": "svg", "image/gif": "gif"}

    def _model_image_set(self, key, body):
        ctype = (body.get("content_type") or "image/png").split(";")[0]
        ext = self._IMG_EXT.get(ctype, "png")
        try:
            raw = base64.b64decode((body.get("data") or "").split(",")[-1])  # tolère un préfixe data:
        except Exception:
            return self._send(400, {"error": "image base64 invalide"})
        if not raw or len(raw) > 5 * 1024 * 1024:
            return self._send(400, {"error": "image vide ou trop volumineuse (max 5 Mo)"})
        with _lock:
            models = _load_models()
            e = next((x for x in models if x.get("key") == key), None)
            if not e:
                return self._send(404, {"error": "modèle inconnu — créez-le d'abord"})
            os.makedirs(MODELS_DIR, exist_ok=True)
            fn = re.sub(r"[^A-Za-z0-9_-]", "_", key) + "." + ext
            with open(os.path.join(MODELS_DIR, fn), "wb") as f:
                f.write(raw)
            if e.get("image") and e["image"] != fn:
                try:
                    os.remove(os.path.join(MODELS_DIR, e["image"]))
                except OSError:
                    pass
            e["image"] = fn
            _save_models(models)
        _static_invalidate_all()
        return self._send(200, {"ok": True})

    def _model_image_get(self, key):
        with _lock:
            e = next((x for x in _load_models() if x.get("key") == key), None)
            img = e.get("image") if e else None
        if not img:
            return self._send(404, {"error": "pas d'image"})
        try:
            with open(os.path.join(MODELS_DIR, img), "rb") as f:
                raw = f.read()
        except OSError:
            return self._send(404, {"error": "image introuvable"})
        ctype = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
                 "svg": "image/svg+xml", "gif": "image/gif"}.get(img.rsplit(".", 1)[-1].lower(),
                                                                  "application/octet-stream")
        return self._send_raw(200, raw, ctype)

    # ── Inventaire ──
    @staticmethod
    def _code_owner(switches, code, exclude_id=None):
        """Switch portant déjà ce code SW-P-08, sinon None.

        La comparaison porte sur le code EFFECTIF — celui saisi, ou la proposition automatique
        à défaut. Sans ça, deux fiches laissées vides passeraient le contrôle et se
        retrouveraient sous le même libellé au contrôleur, où l'opérateur n'a que douze
        caractères pour les distinguer. Même raisonnement que pour les slots VSM en doublon :
        mieux vaut refuser à la saisie qu'obtenir deux ports indiscernables en exploitation."""
        c = (code or "").strip().upper()
        if not c:
            return None
        return next((s for s in switches
                     if s.get("id") != exclude_id and _swp08_code(s).upper() == c), None)

    @staticmethod
    def _host_owner(switches, host, exclude_id=None):
        """Renvoie le switch portant déjà cet hôte/IP (insensible à la casse), sinon None.
        Les hôtes vides (switch simulé) ne sont jamais considérés comme des doublons."""
        h = (host or "").strip().lower()
        if not h:
            return None
        return next((s for s in switches
                     if s.get("id") != exclude_id
                     and (s.get("host") or "").strip().lower() == h), None)

    def _switch_add(self, body):
        name = (body.get("name") or "").strip()
        host = (body.get("host") or "").strip()
        transport = (body.get("transport") or "sim").lower()
        if not name:
            return self._send(400, {"error": "nom requis"})
        if transport_inconnu(transport):
            return self._send(400, {"error": transport_inconnu(transport)})
        if transport in ("nxapi", "ros_rest", "ios_ssh", "netgear_ssh", "snmp") and not host:
            return self._send(400, {"error": "host requis pour ce vendeur"})
        # Schéma : défaut PAR TRANSPORT (cf. _default_scheme), et paire schéma/port validée.
        scheme = (body.get("scheme") or _default_scheme(transport)).lower()
        ok, err = _check_scheme(transport, scheme)
        if not ok:
            return self._send(400, {"error": err})
        sw = {"id": uuid.uuid4().hex[:8], "name": name, "transport": transport,
              "swp08_code": (body.get("swp08_code") or "").strip()[:SWP08_CODE_MAX],
              "host": host, "port": _coerce_port(body.get("port"), scheme), "scheme": scheme,
              "username": body.get("username") or "", "password": body.get("password") or "",
              "secret": body.get("secret") or "",
              "verify_tls": bool(body.get("verify_tls")),
              # Métadonnées d'inventaire (non sensibles, renvoyées au navigateur)
              "is_2110": bool(body.get("is_2110")),   # switch porteur de flux ST 2110 (drapeau manuel)
              # VLAN d'administration : DÉCLARÉ, jamais déduit de l'adresse (cf. swos._mgmt_vlan).
              "mgmt_vlan": body.get("mgmt_vlan"),
              # Écriture SNMP réduite (port, description, PoE) : OPT-IN, éteinte par défaut.
              "snmp_write": bool(body.get("snmp_write")),
              "site": body.get("site"),
              "netbox_site": body.get("netbox_site") or "",      # slug du site NetBox (rapprochement)
              "netbox_device": body.get("netbox_device"),        # id device NetBox (optionnel)
              "location": body.get("location") or "", "room": body.get("room") or "",
              "rack": body.get("rack") or "", "unit": body.get("unit") or "",
              "description": body.get("description") or ""}
        with _lock:
            switches = _load()
            # Anti-doublon : refuse un hôte/IP déjà présent dans l'inventaire.
            dup = self._host_owner(switches, host)
            if dup:
                return self._send(409, {"error": f"l'adresse {host} est déjà utilisée par "
                                                 f"« {dup.get('name')} »."})
            # Code SW-P-08 : on ne refuse que ce que l'opérateur a SAISI. Une proposition
            # automatique qui entre en collision s'écarte d'elle-même — bloquer l'enregistrement
            # sur une valeur que personne n'a choisie laissait l'opérateur sans issue depuis
            # l'écran : le champ était vide, et le message parlait d'un code qu'il n'avait pas
            # écrit. Constaté en production.
            pris = {_swp08_code(x) for x in switches}
            if sw.get("swp08_code"):
                clash = self._code_owner(switches, sw["swp08_code"])
                if clash:
                    return self._send(409, {"error": f"le code SW-P-08 « {sw['swp08_code']} » est "
                                                     f"déjà utilisé par « {clash.get('name')} »."})
            else:
                # Fige la proposition dans la fiche : sans ça, elle changerait au gré des
                # arrivées suivantes, et le libellé publié au contrôleur bougerait avec elle.
                sw["swp08_code"] = _swp08_auto_code(sw.get("name"), pris)
            switches.append(sw); _save(switches)
        return self._send(200, _public(sw))

    def _switch_update(self, sid, body):
        with _lock:
            switches = _load()
            sw = _find(switches, sid)
            if not sw:
                return self._send(404, {"error": "switch inconnu"})
            # Anti-doublon : interdit de pointer cet équipement vers un hôte/IP déjà utilisé.
            if "host" in body:
                dup = self._host_owner(switches, body.get("host"), exclude_id=sid)
                if dup:
                    return self._send(409, {"error": f"l'adresse {(body.get('host') or '').strip()} "
                                                     f"est déjà utilisée par « {dup.get('name')} »."})
            # Slot VSM : vide/None = désassigne ; sinon entier ≥ 1 et non pris par un autre switch.
            if "slot" in body:
                raw = body.get("slot")
                if raw in (None, ""):
                    sw.pop("slot", None)
                else:
                    try:
                        ns = int(raw)
                    except (TypeError, ValueError):
                        return self._send(400, {"error": "slot invalide"})
                    if ns < 1:
                        return self._send(400, {"error": "slot invalide (≥ 1)"})
                    owner = next((o for o in switches if o.get("id") != sid and _switch_slot(o) == ns), None)
                    if owner:
                        return self._send(409, {"error": f"slot {ns} déjà utilisé par « {owner.get('name')} »."})
                    sw["slot"] = ns
            # Schéma/port : la mise à jour est PARTIELLE, on raisonne donc sur les valeurs
            # EFFECTIVES (corps si fourni, fiche sinon) avant de valider la paire.
            transport = (body.get("transport") if "transport" in body else sw.get("transport")) or "sim"
            if transport_inconnu(transport):
                return self._send(400, {"error": transport_inconnu(transport)})
            scheme = ((body.get("scheme") if "scheme" in body else sw.get("scheme"))
                      or _default_scheme(transport)).lower()
            ok, err = _check_scheme(transport, scheme)
            if not ok:
                return self._send(400, {"error": err})
            # Code SW-P-08 : même contrôle qu'à la création, sur la valeur effective. Un
            # renommage peut suffire à le faire changer, puisqu'il en dérive à défaut de saisie.
            if "swp08_code" in body or "name" in body:
                futur = dict(sw)
                if "swp08_code" in body:
                    futur["swp08_code"] = (body.get("swp08_code") or "").strip()[:SWP08_CODE_MAX]
                if "name" in body:
                    futur["name"] = body["name"]
                saisi = (futur.get("swp08_code") or "").strip()
                if saisi:
                    clash = self._code_owner(switches, saisi, exclude_id=sid)
                    if clash:
                        return self._send(409, {"error": f"le code SW-P-08 « {saisi} » est déjà "
                                                         f"utilisé par « {clash.get('name')} »."})
                else:
                    # Code vidé : on en propose un libre plutôt que de laisser la fiche sans
                    # code — le libellé publié au contrôleur en dépend.
                    pris = {_swp08_code(x) for x in switches if x.get("id") != sid}
                    body = dict(body)
                    body["swp08_code"] = _swp08_auto_code(futur.get("name"), pris)
            for k in ("name", "transport", "host", "port", "scheme", "username", "verify_tls",
                      "swp08_code", "site", "mgmt_vlan", "netbox_site", "netbox_device",
                      "location", "room", "rack", "unit", "description"):
                if k in body:
                    sw[k] = body[k]
            # Changer le schéma REÉVALUE le port : c'est le port résiduel du schéma précédent
            # qui a fait passer les essais en http pour un échec (cf. _coerce_port).
            if "scheme" in body or "port" in body or "transport" in body:
                sw["scheme"] = scheme
                sw["port"] = _coerce_port(sw.get("port"), scheme)
            if "is_2110" in body:               # drapeau 2110 (coercition booléenne explicite)
                sw["is_2110"] = bool(body.get("is_2110"))
            if "snmp_write" in body:            # écriture SNMP : opt-in explicite
                sw["snmp_write"] = bool(body.get("snmp_write"))
            if body.get("password"):          # mot de passe : ne change que si fourni
                sw["password"] = body["password"]
            if body.get("secret"):            # enable secret (Catalyst) : idem
                sw["secret"] = body["secret"]
            sw.pop("_state", None)            # reset de l'état simulé si reconfig
            _save(switches)
        _static_invalidate(sid)               # hôte/identifiants/modèle peuvent changer
        _ssh_drop(sid)                        # une session SSH ouverte garde les ANCIENS identifiants
        snmp_oublier(sid)                     # la sonde d'écriture SNMP est à refaire
        _ember_invalidate()                   # le slot peut changer la matrice → rebuild
        return self._send(200, _public(sw))

    def _slots_assign(self, body):
        """Vue « Slots VSM » (sémantique slot-centrée) : met le switch `switch_id` dans le slot
        `slot`. Libère l'éventuel occupant précédent du slot ET l'ancien slot du switch (1 slot
        par switch, 1 switch par slot). `switch_id` vide/None → libère le slot. Rebuild matrice."""
        try:
            slot = int(body.get("slot"))
        except (TypeError, ValueError):
            return self._send(400, {"error": "slot invalide"})
        if slot < 1:
            return self._send(400, {"error": "slot invalide (≥ 1)"})
        sid = body.get("switch_id") or None
        with _lock:
            switches = _load()
            if sid is not None and not _find(switches, sid):
                return self._send(404, {"error": "switch inconnu"})
            for s in switches:
                if _switch_slot(s) == slot and s.get("id") != sid:
                    s.pop("slot", None)           # libère l'ancien occupant du slot
                if sid is not None and s.get("id") == sid:
                    s["slot"] = slot              # déplace ce switch sur le slot (quitte l'ancien)
            _save(switches)
        _ember_invalidate()
        return self._send(200, {"ok": True, "slot": slot, "switch_id": sid})

    # ── Export / import de l'inventaire ──
    _IMPORT_KEYS = ("id", "name", "transport", "swp08_code", "host", "port", "scheme", "username",
                    "password", "secret", "snmp_write", "verify_tls", "ssh_port", "site", "mgmt_vlan",
                    "netbox_site", "netbox_device",
                    "slot", "location", "room", "rack", "unit", "description")

    def _export(self, secrets=False):
        """Inventaire complet (sans l'état runtime). Avec `secrets=True`, les mots de passe
        d'administration des switchs sont inclus — sauvegarde complète, fichier sensible.

        Cette variante n'est atteignable QU'EN POST (cf. do_POST), et ce n'est pas une
        coquetterie REST : le cœur n'exige la permission `tools.use` que sur les méthodes
        mutantes. En GET, `?secrets=1` livrait donc les identifiants d'administration de
        tout le fabric à n'importe quel compte ayant simplement accès à l'outil — un lecteur
        y compris — et l'URL restait rejouable depuis un historique de navigateur."""
        with _lock:
            out = []
            for s in _load():
                d = {k: v for k, v in s.items() if k != "_state"}
                if not secrets:
                    d.pop("password", None)
                    d.pop("secret", None)
                out.append(d)
        return self._send(200, {"switches": out, "count": len(out), "secrets": secrets})

    def _import(self, body):
        """Importe une liste de switchs. mode 'replace' = remplace tout l'inventaire ;
        'merge' (défaut) = ajoute (nouveaux ids pour ne jamais écraser l'existant)."""
        incoming = body.get("switches")
        if not isinstance(incoming, list):
            return self._send(400, {"error": "format invalide (clé 'switches' attendue)"})
        mode = (body.get("mode") or "merge").lower()

        def clean(s):
            d = {k: s.get(k) for k in self._IMPORT_KEYS if k in s}
            d["name"] = (d.get("name") or "").strip() or "switch"
            d.setdefault("transport", "nxapi")
            # Un export ANCIEN porte le défaut https d'alors, y compris sur du SwOS : on
            # réaligne à l'import plutôt que de réinjecter une paire impossible. Un import ne
            # se refuse pas pour autant (perdre un inventaire vaut pire qu'un schéma à revoir).
            sc = (d.get("scheme") or _default_scheme(d.get("transport"))).lower()
            ok, _ = _check_scheme(d.get("transport"), sc)
            if not ok:
                sc = _default_scheme(d.get("transport"))
            d["scheme"] = sc
            d["port"] = _coerce_port(d.get("port"), sc)
            return d

        def _key(s):                              # identité « métier » d'un switch
            return ((s.get("transport") or "").lower(), (s.get("host") or "").strip().lower())

        with _lock:
            base = [] if mode == "replace" else _load()
            ids = {s.get("id") for s in base}
            seen = {_key(s) for s in base if s.get("host")}   # anti-doublon (merge idempotent)
            # Le SLOT VSM est une identité au même titre que l'id : c'est lui qui fixe le
            # bloc de targets (slot×100) et le nœud publié au contrôleur. Deux switchs
            # portant le même slot rendaient `_slotted` ambigu — la résolution prenait le
            # premier venu, et un crosspoint demandé sur le slot 3 partait sur le switch A
            # alors que l'opérateur visait le B, en direct. Un slot déjà pris est donc
            # RETIRÉ du switch importé : il reste dans l'inventaire, simplement hors matrice
            # tant qu'on ne lui a pas donné un slot libre — un switch invisible se remarque,
            # un switch qui répond à la place d'un autre ne se remarque pas.
            used_slots = {_switch_slot(s) for s in base if _switch_slot(s)}
            count, skipped, unslotted = 0, 0, 0
            for s in incoming:
                d = clean(s)
                sl = _switch_slot(d)
                if sl is None or sl in used_slots:
                    if sl is not None:
                        unslotted += 1
                    d.pop("slot", None)
                else:
                    used_slots.add(sl)
                # merge idempotent : un switch déjà présent (même transport+hôte) n'est PAS
                # réinjecté → réimporter une sauvegarde ne duplique plus l'inventaire.
                if mode != "replace" and d.get("host") and _key(d) in seen:
                    skipped += 1
                    continue
                if not d.get("id") or d["id"] in ids:   # jamais écraser un id existant
                    d["id"] = uuid.uuid4().hex[:8]
                ids.add(d["id"])
                if d.get("host"):
                    seen.add(_key(d))
                base.append(d)
                count += 1
            _save(base)
        _ember_invalidate()
        return self._send(200, {"ok": True, "count": count, "skipped": skipped,
                                "unslotted": unslotted, "mode": mode})

    def _switch_delete(self, sid):
        with _lock:
            switches = _load()
            switches2 = [s for s in switches if s.get("id") != sid]
            if len(switches2) == len(switches):
                return self._send(404, {"error": "switch inconnu"})
            _save(switches2)
        return self._send(200, {"ok": True})

    # ── Opérations sur un switch ──
    def _resolve(self, sid):
        switches = _load()
        sw = _find(switches, sid)
        if not sw:
            return None, None, None
        return switches, sw, _driver(sw)

    def _snapshot(self, sid):
        """Charge l'état + construit le driver sous verrou BREF, puis rend la main.
        L'I/O réseau via le driver doit se faire HORS verrou : sinon un switch lent/
        hors-ligne (timeout 15 s) bloque le verrou global et fige tout l'outil."""
        with _lock:
            return self._resolve(sid)

    def _save_locked(self, switches):
        """Réécrit l'inventaire ENTIER depuis la liste fournie.

        À n'employer que si cette liste vient d'être relue sous verrou. Après une I/O
        réseau, préférer `_persist_state` : voir pourquoi ci-dessous."""
        with _lock:
            _save(switches)

    def _persist_state(self, sid, sw, keys=("_state",)):
        """Persiste UNIQUEMENT les clés indiquées du switch `sid`, sur l'inventaire relu.

        Les actions sur un port suivent toutes le même schéma : `_snapshot` charge
        l'inventaire sous verrou bref, le verrou est relâché, l'I/O réseau se fait (jusqu'à
        plusieurs secondes, davantage sur un switch qui ne répond pas), puis on persistait
        la liste chargée AVANT cette I/O. Tout ce qu'une autre requête avait écrit entre
        temps — renommage, changement d'identifiants, ajout, suppression, import, changement
        de slot — était donc écrasé sans la moindre erreur. Le serveur étant multi-thread,
        la fenêtre est réelle et s'élargit précisément quand le switch va mal.

        On relit donc l'inventaire au moment d'écrire, et on n'y réinjecte que ce que
        l'action a effectivement modifié. Le reste appartient à qui l'a écrit."""
        with _lock:
            cur = _load()
            entry = _find(cur, sid)
            if entry is None:
                return False        # supprimé entre-temps : ne pas le ressusciter
            for k in keys:
                if k in sw:
                    entry[k] = sw[k]
                else:
                    entry.pop(k, None)
            _save(cur)
        return True

    def _switch_get(self, sid, action):
        if action == "ports":
            qs = parse_qs(urlparse(self.path).query)
            # ?cache=1 → la DERNIÈRE LECTURE RÉUSSIE, tout de suite, sans toucher au switch. La
            # page l'affiche pendant que la lecture live est en route : sur une pile Catalyst en
            # SSH, cette lecture se compte en secondes, et l'écran restait vide tout ce temps.
            if (qs.get("cache") or ["0"])[0] == "1":
                snap = _ports_cache_lire(sid)
                return self._send(200, snap) if snap else self._send(404, {"error": "aucune lecture en cache"})
            # Lecture live (rapide : statique caché + 1 appel show interface status).
            # ?fresh=1 → re-sonde aussi le statique (bouton ↻).
            fresh = (qs.get("fresh") or ["0"])[0] == "1"
            switches, sw, drv = self._snapshot(sid)        # verrou bref
            if not sw:
                return self._send(404, {"error": "switch inconnu"})
            res = drv.list_ports(fresh=fresh)              # I/O réseau HORS verrou
            if (sw.get("transport") or "").lower() == "sim":
                self._persist_state(sid, sw)                # seul le sim mute son _state
            _ports_cache_ecrire(sid, res)
            return self._send(200, res)
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if action == "ptp":
            return self._send(200, drv.get_ptp())          # I/O HORS verrou
        if action == "poe":
            return self._send(200, drv.get_poe())          # I/O HORS verrou
        if action == "clock":
            if "clock" not in drv.capabilities():
                return self._send(400, {"error": "horloge non gérée par ce vendeur"})
            return self._send(200, drv.get_clock())         # I/O HORS verrou
        return self._send(404, {"error": "action inconnue"})

    def _port_config(self, sid):
        """Config CLI d'un port : GET /switches/<id>/ports/config?port=<interface>."""
        port = (parse_qs(urlparse(self.path).query).get("port") or [""])[0]
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        return self._send(200, {"config": drv.get_port_config(port)})   # I/O HORS verrou

    def _port_stats(self, sid):
        """Stats live d'un port : GET /switches/<id>/ports/stats?port=<interface>."""
        port = (parse_qs(urlparse(self.path).query).get("port") or [""])[0]
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        return self._send(200, drv.get_port_stats(port))   # I/O réseau HORS verrou (live 1 s)

    def _switch_post(self, sid, action, body):
        # Snapshot sous verrou bref ; l'I/O réseau (test/écritures) se fait HORS verrou,
        # la persistance via self._save_locked (verrou bref). Évite de geler l'outil sur
        # un switch lent.
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if action == ["test"]:
            return self._send(200, drv.test())
        if action == ["recette", "capture"]:
            # Lancée en arrière-plan : le proxy coupe à 30 s, un switch SSH lent dépasse.
            return self._send(202, recette.lancer_capture(sw, drv, body.get("testeur"), PLUGIN_VERSION))
        if action == ["mgmt-address"]:
            return self._switch_mgmt_address(sid, sw, drv, body)
        if action == ["enable-nxapi"]:
            # Bootstrap SSH : active la NX-API puis bascule le switch en transport nxapi.
            enable_nxapi_via_ssh(sw)
            if (sw.get("transport") or "").lower() != "sim":
                sw["transport"] = "nxapi"
                # Cette action modifie vraiment le transport : c'est la seule clé à
                # réinjecter, avec l'état. Le reste de la fiche appartient à qui l'édite.
                self._persist_state(sid, sw, keys=("_state", "transport"))
            return self._send(200, {"ok": True, "transport": sw.get("transport")})
        if action == ["ports", "admin"]:
            res = drv.set_admin(body.get("port"), bool(body.get("enabled")))
            self._persist_state(sid, sw); return self._send(200, res)
        if action == ["ports", "speed"]:
            if "speed" not in drv.capabilities():
                return self._send(400, {"error": "réglage du débit non pris en charge par ce transport"})
            res = drv.set_speed(body.get("port"), auto=bool(body.get("auto", True)),
                                speed=body.get("speed"))
            self._persist_state(sid, sw); return self._send(200, res)
        if action == ["ports", "vlan"]:
            res = drv.set_vlan(body.get("port"), body.get("vlan"))
            self._persist_state(sid, sw); return self._send(200, res)
        if action == ["ports", "desc"]:
            res = drv.set_desc(body.get("port"), body.get("description"))
            self._persist_state(sid, sw); return self._send(200, res)
        if action == ["ports", "trunk"]:
            res = drv.set_trunk(body.get("port"), body.get("vlans") or [],
                                body.get("mode") or "strict", body.get("native"))
            self._persist_state(sid, sw); return self._send(200, res)
        if action == ["poe", "port"]:
            if "poe_write" not in drv.capabilities():
                return self._send(400, {"error": "commande du PoE non disponible pour ce switch"})
            res = drv.set_poe(body.get("port"), bool(body.get("enabled")))
            self._persist_state(sid, sw); return self._send(200, res)
        if action == ["ptp", "port"]:
            res = drv.set_port_ptp(body.get("port"), bool(body.get("enabled")))
            self._persist_state(sid, sw); return self._send(200, res)
        if action == ["ptp", "cfg"]:
            res = drv.set_port_ptp_cfg(body.get("port"), body.get("cfg") or {})
            self._persist_state(sid, sw); return self._send(200, res)
        if action == ["clock", "preview"]:
            if "clock" not in drv.capabilities():
                return self._send(400, {"error": "horloge non gérée par ce vendeur"})
            return self._send(200, drv.preview_clock(body.get("mode"), body.get("params") or {}))
        if action == ["clock", "apply"]:
            if "clock" not in drv.capabilities():
                return self._send(400, {"error": "horloge non gérée par ce vendeur"})
            print(f"CLOCK {sw.get('name')} mode={body.get('mode')}", flush=True)
            res = drv.set_clock(body.get("mode"), body.get("params") or {})
            self._persist_state(sid, sw); return self._send(200, res)
        if action == ["ports", "clear-counters"]:
            port = (body.get("port") or "").strip()
            if not port:
                return self._send(400, {"error": "port requis"})
            print(f"CLEAR-COUNTERS {sw.get('name')} {port}", flush=True)
            res = drv.clear_counters(port); self._persist_state(sid, sw)
            return self._send(200, res)
        # CLI custom (l'app journalise déjà l'appel POST avec l'utilisateur + payload).
        if action == ["ports", "cli"]:
            port = (body.get("port") or "").strip()
            lines = _cli_lines(body)
            if not port or not lines:
                return self._send(400, {"error": "port et commandes requis"})
            cmds = ["configure terminal", f"interface {port}"] + lines + ["end"]
            print(f"CLI(if) {sw.get('name')} {port}: {lines}", flush=True)
            out = drv.run_cli(cmds); self._persist_state(sid, sw)
            return self._send(200, {"output": out})
        if action == ["cli"]:
            lines = _cli_lines(body)
            if not lines:
                return self._send(400, {"error": "commandes requises"})
            if body.get("config"):
                lines = ["configure terminal"] + lines + ["end"]
            print(f"CLI(global) {sw.get('name')}: {lines}", flush=True)
            out = drv.run_cli(lines); self._persist_state(sid, sw)
            return self._send(200, {"output": out})
        return self._send(404, {"error": "action inconnue"})

    # ── Contribution Ember+ (consommée par le service global services/emberplus) ──
    # L'outil DÉCLARE ici ce qu'il expose ; le service ne connaît aucune sémantique switch.
    # Arbre déclaratif : voir services/emberplus/__init__.py pour le schéma. Le `ref` est opaque
    # (rejoué tel quel au set) et porte l'identité réelle (sid / port / champ).
    def _ember_tree(self):
        # Arbre servi depuis le cache réactif (jamais d'I/O switch en synchrone ici) ;
        # le rafraîchissement se fait en tâche de fond. Cf. _ember_nodes / _ember_refresh.
        return self._send(200, {"label": "Pilotage de switch", "nodes": _ember_nodes()})

    def _ember_set(self, body):
        ref = body.get("ref") or {}
        value = body.get("value")
        sid = ref.get("sid")
        field = ref.get("field")
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if field == "desc":
            res = drv.set_desc(ref.get("port"), value)
            self._persist_state(sid, sw)
            _ember_patch_port(sid, ref.get("port"), "desc", value)
            return self._send(200, {"ok": True, "value": res})
        if field == "vlan":
            res = drv.set_vlan(ref.get("port"), int(value))
            self._persist_state(sid, sw)
            _ember_patch_port(sid, ref.get("port"), "vlan", int(value))
            return self._send(200, {"ok": True, "value": res})
        if field == "admin":
            res = drv.set_admin(ref.get("port"), bool(value))
            self._persist_state(sid, sw)
            _ember_patch_port(sid, ref.get("port"), "admin", bool(value))
            return self._send(200, {"ok": True, "value": res})
        if field == "recall":
            pids = ref.get("pids") or []
            try:
                idx = int(value or 0)
            except (TypeError, ValueError):
                idx = 0
            if idx <= 0 or idx > len(pids):
                return self._send(200, {"ok": True, "value": 0})   # aucun profil → no-op
            res = self._profile_apply(sid, pids[idx - 1], {})
            _ember_invalidate()            # le profil peut changer plusieurs ports → rebuild
            return res
        return self._send(400, {"error": "champ ember inconnu"})

    # ── Adresse d'administration ──
    MGMT_VERIF_S = 25          # attente maximale de la nouvelle adresse
    MGMT_VERIF_PAS = 2.0

    def _switch_mgmt_address(self, sid, sw, drv, body):
        """Change l'adresse d'administration d'un switch, et sa passerelle là où elle existe.

        Tout le soin est EN AMONT. L'écriture coupe la session à l'instant où l'adresse change :
        ce qui n'a pas été validé avant ne pourra plus l'être après, et il ne restera que la
        console. D'où des refus nombreux et explicites plutôt qu'un « on verra bien ».

        La fiche n'est mise à jour QUE si la nouvelle adresse répond. En cas d'échec on ne
        décide pas à la place de l'opérateur : on rend les deux adresses et on le laisse
        trancher une fois qu'il aura regardé — l'équipement peut être dans l'un ou l'autre
        état, et se tromper d'inventaire est le meilleur moyen de perdre un switch deux fois."""
        if not hasattr(drv, "set_mgmt_address"):
            return self._send(400, {"error": "ce type de switch ne sait pas changer son adresse "
                                             "d'administration depuis l'outil."})
        adresse = str(body.get("address") or "").strip()
        passerelle = str(body.get("gateway") or "").strip() or None
        try:
            prefixe = int(body.get("prefix") or 24)
        except (TypeError, ValueError):
            return self._send(400, {"error": "préfixe invalide"})
        if _ip_valide(adresse) is None:
            return self._send(400, {"error": "adresse IPv4 invalide : %s" % adresse})
        if not (1 <= prefixe <= 32):
            return self._send(400, {"error": "préfixe hors bornes (1 à 32)"})
        ancienne = (sw.get("host") or "").strip()
        if adresse == ancienne:
            return self._send(400, {"error": "c'est déjà l'adresse de cet équipement."})
        # SwOS n'a pas de passerelle : l'accepter en silence laisserait croire qu'elle a été
        # posée. On le DIT, et on refuse la saisie plutôt que de l'ignorer.
        sans_passerelle = (sw.get("transport") or "").lower() == "swos"
        if passerelle and sans_passerelle:
            return self._send(400, {"error": "SwOS ne stocke pas de passerelle : sa "
                                             "configuration ne porte que l'adresse. Laissez le "
                                             "champ vide — la joignabilité hors sous-réseau "
                                             "dépend du routeur, pas du switch."})
        if passerelle:
            if _ip_valide(passerelle) is None:
                return self._send(400, {"error": "passerelle IPv4 invalide : %s" % passerelle})
            # LE garde-fou principal. Une passerelle hors du sous-réseau de la nouvelle adresse
            # rend l'équipement injoignable dès qu'on sort de son réseau — et on ne s'en aperçoit
            # qu'après, quand il est trop tard pour corriger à distance.
            if not _meme_reseau(adresse, passerelle, prefixe):
                return self._send(400, {"error": "la passerelle %s n'est pas dans le réseau de "
                                                 "%s/%d — l'équipement deviendrait injoignable "
                                                 "hors de son propre sous-réseau."
                                                 % (passerelle, adresse, prefixe)})
        with _lock:
            switches = _load()
        occupe = self._host_owner(switches, adresse, exclude_id=sid)
        if occupe:
            return self._send(409, {"error": "l'adresse %s est déjà celle de « %s » dans "
                                             "l'inventaire." % (adresse, occupe.get("name"))})
        # Quelqu'un répond déjà à cette adresse : ce n'est pas forcément un switch de l'outil,
        # et poser un doublon d'adresse sur un réseau de production casse les DEUX équipements.
        sonde = dict(sw); sonde["host"] = adresse
        if _reachable(sonde):
            return self._send(409, {"error": "quelque chose répond déjà à %s — refus de créer "
                                             "un doublon d'adresse." % adresse})
        detail = {"name": sw.get("name"), "from": ancienne, "to": adresse,
                  "prefix": prefixe, "gateway": passerelle}
        try:
            pose = drv.set_mgmt_address(adresse, prefixe, passerelle)
        except DriverError as e:
            return self._send(502, {"error": str(e), **detail})
        # Vérification à la NOUVELLE adresse : c'est le seul verdict qui vaille, l'écriture
        # elle-même ne peut pas être acquittée puisqu'elle coupe la liaison.
        fin = time.time() + self.MGMT_VERIF_S
        vu = False
        while time.time() < fin and not vu:
            vu = _reachable(sonde)
            if not vu:
                time.sleep(self.MGMT_VERIF_PAS)
        if vu:
            with _lock:
                switches = _load()
                cible = _find(switches, sid)
                if cible:
                    cible["host"] = adresse
                    _save(switches)
            _static_invalidate(sid)
            _ember_invalidate()
        return self._send(200, {"ok": True, "verified": vu, "applied": pose, **detail,
                                "fiche": adresse if vu else ancienne})

    def _swp08_connect(self, body):
        """Croisement venu du service SW-P-08. Numéros AFFICHÉS (base 1) des deux côtés.

        Les garde-fous sont ceux de l'ancienne matrice Ember+, et pour les mêmes raisons : un
        port trunk est un uplink, le commuter coupe le switch du réseau ; un VLAN inconnu isole
        le port. Le contrôle du VLAN est FAIL-CLOSED — ne pas connaître la base VLAN d'un switch
        n'est pas une autorisation, c'est justement le moment où l'on en sait le moins."""
        try:
            n, src = int(body.get("target")), int(body.get("source"))
        except (TypeError, ValueError):
            return self._send(400, {"error": "target et source (entiers) attendus"})
        cible, motif = _swp08_resolve(n)
        if motif:
            return self._send(404, {"error": motif})
        sw, port, trunk = cible
        if trunk:
            return self._send(409, {"error": "port trunk verrouillé (non commutable)"})
        if src in (SWP08_SRC_TRUNK, SWP08_SRC_ABSENT):
            return self._send(409, {"error": "pseudo-source non commutable"})
        sid = sw.get("id")
        switches, sw, drv = self._snapshot(sid)
        if not sw:
            return self._send(404, {"error": "switch inconnu"})
        if src == SWP08_SRC_SHUT:
            drv.set_admin(port, False)
            self._persist_state(sid, sw)
            _ember_patch_port(sid, port, "admin", False)
            return self._send(200, {"ok": True, "target": n, "source": src})
        vid = src - SWP08_VLAN_OFFSET
        if vid < 1:
            return self._send(400, {"error": f"source {src} invalide (réservée)"})
        connus = _known_vids(sid)
        if not connus:
            return self._send(409, {"error": "base VLAN de ce switch non lue "
                                             "(rafraîchissement en cours) — assignation refusée"})
        if vid not in connus:
            return self._send(409, {"error": f"VLAN {vid} inconnu sur ce switch"})
        drv.set_admin(port, True)
        drv.set_vlan(port, vid)
        self._persist_state(sid, sw)
        _ember_patch_port(sid, port, "admin", True)
        _ember_patch_port(sid, port, "vlan", vid)
        return self._send(200, {"ok": True, "target": n, "source": src})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    _migrate_slots()                                             # fige les slots VSM historiques
    threading.Thread(target=_status_loop, daemon=True).start()   # sondage joignabilité
    threading.Thread(target=_topo_loop, daemon=True).start()     # découverte topologie + débit
    threading.Thread(target=_mon_loop, daemon=True).start()      # échantillonnage des moniteurs (niveau 2)
    threading.Thread(target=_ember_refresh, daemon=True).start() # pré-chauffe l'arbre Ember+
    print(f"switch_ports: prêt sur :8080 (data={STORE}, requests={'oui' if requests else 'non'})",
          flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
