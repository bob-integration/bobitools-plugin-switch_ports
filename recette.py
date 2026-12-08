#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""
Recette des pilotes — faire valider sur le terrain ce qui a été écrit sans matériel.

Deux objets, pour deux besoins différents :

  - la CAPTURE : sur un switch choisi, l'outil lance toutes les LECTURES de son pilote et
    garde, côte à côte, ce que l'équipement a répondu (sorties brutes) et ce que le pilote en a
    compris. C'est elle qui permet de corriger un parseur sans avoir l'équipement sous la main :
    la sortie brute d'un vrai switch vaut mieux que toute documentation.
  - les TESTS : une liste par pilote, geste et résultat attendu, que le testeur marque OK / KO /
    bloqué avec un commentaire. La version de l'outil est notée avec chaque résultat, et un test
    porte `refaire_des` — la version à partir de laquelle un résultat antérieur ne vaut plus
    (on l'avance quand on corrige ce qu'il éprouve).

LECTURE SEULE. La capture fait ce que fait l'ouverture d'un switch dans l'outil, et rien de
plus : aucune commande de configuration n'y figure. Les sorties de configuration passent par
`masquer`, qui retire mots de passe, communautés et clés AVANT l'enregistrement — la capture
est lisible par tout compte qui a accès à l'outil.

La capture tourne en ARRIÈRE-PLAN : le proxy de l'application coupe à 30 s, et un switch lent
en SSH dépasse ce temps sans être en panne. L'interface suit l'avancement.
"""
import json
import os
import re
import subprocess
import threading
import time
import uuid

from common import DATA_DIR, DriverError

RECETTE_FILE = os.path.join(DATA_DIR, "recette.json")
CAPTURES_DIR = os.path.join(DATA_DIR, "recette")
_lock = threading.Lock()
_en_cours = set()              # switchs en cours de capture (une à la fois par switch)

STATUTS = ("a_faire", "ok", "ko", "bloque")
_MAX_BRUT = 200_000            # caractères par sortie brute
_MAX_JSON = 60_000             # caractères par résultat interprété


# ─── Catalogue des tests ─────────────────────────────────────────────────────
# `refaire_des` : un résultat noté sur une version ANTÉRIEURE est affiché « à refaire ».
CATALOGUE = [
    {"groupe": "Netgear GS516UP (SNMP)", "tests": [
        {"id": "gs516-snmp-actif", "nature": "préparation", "titre": "Activer SNMP sur le switch",
         "etapes": ["Dans l'interface web du GS516UP, activer SNMP.",
                    "Créer une communauté v2c en lecture (pour les essais en lecture).",
                    "Pour les essais d'écriture : créer un utilisateur SNMPv3 en authPriv (SHA + AES) avec droits d'écriture."],
         "attendu": "SNMP actif ; communauté et utilisateur v3 connus."},
        {"id": "gs516-ajout", "nature": "lecture", "titre": "Ajouter le switch en « SNMP générique »",
         "etapes": ["+ Ajouter un switch → vendeur « SNMP générique ».",
                    "Identifiant vide, communauté dans le champ mot de passe.",
                    "Enregistrer, puis « Tester »."],
         "attendu": "Le test répond avec le nom et la description du GS516UP ; la pastille du parc passe au vert."},
        {"id": "gs516-capture", "nature": "lecture", "titre": "Lancer une capture",
         "etapes": ["Recette → Captures → choisir le GS516UP → Capturer."],
         "attendu": "Capture terminée. C'est elle qui servira à corriger le pilote : la lancer même si tout le reste semble bon."},
        {"id": "gs516-ports", "nature": "lecture", "titre": "Ports, liens et débits",
         "etapes": ["Ouvrir le switch, onglet Ports.",
                    "Comparer avec la face avant : nombre de ports, liens montés, descriptions.",
                    "Ouvrir un port chargé et regarder le débit."],
         "attendu": "16 ports (+ éventuels SFP), liens conformes aux voyants, débits cohérents."},
        {"id": "gs516-vlan", "nature": "lecture", "titre": "VLAN des ports",
         "etapes": ["Sur des ports dont on connaît le VLAN d'accès, comparer avec l'interface web."],
         "attendu": "Le VLAN affiché est celui de l'interface web. S'il est vide partout, le noter : le switch n'expose pas Q-BRIDGE."},
        {"id": "gs516-poe-lecture", "nature": "lecture", "titre": "PoE en lecture",
         "etapes": ["Onglet PoE (s'il apparaît)."],
         "attendu": "Les ports alimentés sont « on », les autres « searching » ou « disabled ». Si l'onglet n'apparaît pas, le noter."},
        {"id": "gs516-lldp-mac", "nature": "lecture", "titre": "Voisins LLDP et table MAC",
         "etapes": ["Diagnostic → Connecté, et la table MAC du switch."],
         "attendu": "Les équipements branchés apparaissent sur le bon port."},
        {"id": "gs516-ecriture-sonde", "nature": "écriture", "titre": "Autoriser l'écriture SNMP",
         "etapes": ["Modifier le switch : utilisateur v3, mot de passe SHA, mot de passe AES, cocher « Écriture SNMP ».",
                    "Enregistrer, puis rouvrir le switch."],
         "attendu": "Les boutons activer/couper et description apparaissent dans la fiche d'un port. S'ils n'apparaissent pas, relever le message affiché."},
        {"id": "gs516-ecriture-desc", "nature": "écriture", "titre": "Écrire une description",
         "etapes": ["Sur un port libre, poser la description « essai recette », puis la vérifier dans l'interface web.",
                    "Remettre la description d'origine."],
         "attendu": "La description apparaît dans l'interface web du switch."},
        {"id": "gs516-ecriture-port", "nature": "écriture", "titre": "Couper / réactiver un port",
         "etapes": ["Sur un port LIBRE (rien de branché d'important) : couper, vérifier, réactiver."],
         "attendu": "Le port passe désactivé puis actif. Si le switch refuse, relever le message."},
        {"id": "gs516-ecriture-poe", "nature": "écriture", "titre": "Couper / rétablir le PoE",
         "etapes": ["Sur un port alimentant un appareil SANS enjeu : couper le PoE, constater l'extinction, rétablir."],
         "attendu": "L'appareil s'éteint puis redémarre."},
        {"id": "gs516-ecriture-volatile", "nature": "écriture", "titre": "Non-enregistrement",
         "etapes": ["Après un changement de description, redémarrer le switch SANS enregistrer dans l'interface web."],
         "attendu": "Le changement a disparu — c'est le comportement annoncé. S'il a survécu, le noter : le switch enregistre seul."},
    ]},
    {"groupe": "Netgear M4xxx / AV Line (SSH)", "tests": [
        {"id": "ng-ajout", "nature": "lecture", "titre": "Ajouter et tester",
         "etapes": ["Vendeur « Netgear M4xxx / AV Line (SSH) », compte SSH, enable secret si besoin.", "Tester."],
         "attendu": "Modèle et version de firmware affichés."},
        {"id": "ng-capture", "nature": "lecture", "titre": "Lancer une capture",
         "etapes": ["Recette → Captures → Capturer."], "attendu": "Capture terminée."},
        {"id": "ng-ports", "nature": "lecture", "titre": "Ports",
         "etapes": ["Comparer la liste des ports avec la face avant : nombre, liens, VLAN, descriptions, cuivre / SFP."],
         "attendu": "Conforme. Les cages SFP sont rangées à part (uplinks)."},
        {"id": "ng-poe-lldp-mac", "nature": "lecture", "titre": "PoE, LLDP, table MAC",
         "etapes": ["Onglet PoE, Diagnostic → Connecté, table MAC."], "attendu": "Conformes à l'interface web."},
        {"id": "ng-desc-admin", "nature": "écriture", "titre": "Description et activer/couper",
         "etapes": ["Sur un port libre : description, couper, réactiver, remettre la description."],
         "attendu": "Chaque geste est visible dans l'interface web du switch."},
        {"id": "ng-vlan", "nature": "écriture", "titre": "Changer le VLAN d'accès",
         "etapes": ["Sur un port libre en accès, changer le VLAN, puis vérifier l'appartenance dans l'interface web.",
                    "Remettre le VLAN d'origine."],
         "attendu": "Le port n'appartient (sans étiquette) qu'au nouveau VLAN, plus à l'ancien."},
        {"id": "ng-save", "nature": "écriture", "titre": "Enregistrer la configuration",
         "etapes": ["Bouton d'enregistrement de la configuration."], "attendu": "Enregistré sans blocage."},
    ]},
    {"groupe": "Cisco Catalyst (SSH)", "tests": [
        {"id": "cat-ajout", "nature": "lecture", "titre": "Ajouter et tester",
         "etapes": ["Vendeur « Cisco Catalyst », compte SSH (privilège 15 de préférence).", "Tester."],
         "attendu": "Modèle et version d'IOS affichés."},
        {"id": "cat-capture", "nature": "lecture", "titre": "Lancer une capture",
         "etapes": ["Recette → Captures → Capturer."], "attendu": "Capture terminée."},
        {"id": "cat-ports", "nature": "lecture", "titre": "Ports, PoE, SFP",
         "etapes": ["Comparer ports, VLAN, descriptions complètes, PoE et mesures optiques d'un SFP."],
         "attendu": "Conforme à `show interfaces status` et `show power inline`."},
        {"id": "cat-pile", "nature": "lecture", "titre": "Pile (stack) : une face par membre",
         "etapes": ["Ouvrir une pile, onglet Ports, vue Faceplate.",
                    "Comparer chaque bandeau avec `show switch detail` : n°, rôle, modèle, état, ports de pile.",
                    "Vérifier les cages SFP vides (rangées en optique) et l'absence des Port-channel."],
         "attendu": "Une face par membre, dans l'ordre de la pile ; l'anneau ouvert, s'il l'est, est signalé en tête."},
        {"id": "cat-ecritures", "nature": "écriture", "titre": "Description, activer/couper, VLAN, débit",
         "etapes": ["Sur un port libre, chaque geste puis retour à l'état initial."], "attendu": "Conforme à `show running-config interface`."},
    ]},
]


def _tous_les_tests():
    for g in CATALOGUE:
        for t in g["tests"]:
            yield g["groupe"], t


def _version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")) or (0,)


# ─── Persistance ─────────────────────────────────────────────────────────────
def _charger():
    try:
        with open(RECETTE_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _ecrire(d):
    tmp = RECETTE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, RECETTE_FILE)


def etat(version):
    """Catalogue + résultats + index des captures, pour l'écran Recette."""
    with _lock:
        d = _charger()
    res = d.get("resultats") or {}
    groupes = []
    for g in CATALOGUE:
        tests = []
        for t in g["tests"]:
            r = res.get(t["id"]) or {}
            perime = bool(r) and r.get("statut") not in (None, "a_faire") and \
                _version_tuple(r.get("version")) < _version_tuple(t.get("refaire_des"))
            tests.append(dict(t, resultat=r, a_refaire=perime))
        groupes.append({"groupe": g["groupe"], "tests": tests})
    caps = sorted(d.get("captures") or [], key=lambda c: c.get("debut", ""), reverse=True)
    return {"version": version, "groupes": groupes, "captures": caps, "statuts": STATUTS}


def noter(test_id, statut, commentaire, testeur, version):
    if statut not in STATUTS:
        raise DriverError("statut inconnu : %s" % statut)
    if not any(t["id"] == test_id for _, t in _tous_les_tests()):
        raise DriverError("test inconnu : %s" % test_id)
    entree = {"statut": statut, "commentaire": (commentaire or "").strip()[:4000],
              "testeur": (testeur or "").strip()[:120], "version": version,
              "date": time.strftime("%Y-%m-%dT%H:%M:%S")}
    with _lock:
        d = _charger()
        res = d.setdefault("resultats", {})
        avant = res.get(test_id)
        hist = (avant or {}).get("historique") or []
        if avant:
            hist = ([{k: avant.get(k) for k in ("statut", "commentaire", "testeur", "version", "date")}]
                    + hist)[:30]
        res[test_id] = dict(entree, historique=hist)
        _ecrire(d)
    return res[test_id]


# ─── Masquage des secrets dans les sorties brutes ───────────────────────────
_SECRETS = re.compile(
    r"(?i)\b(password|passwd|secret|community|key-string|key|pre-shared-key|psk|"
    r"auth|priv|md5|sha)\b(\s+)(.+)$")


def masquer(txt):
    """Retire de chaque ligne ce qui suit un mot de passe, une communauté, une clé.
    Trop large plutôt que pas assez : une ligne masquée à tort coûte une relecture, un mot de
    passe enregistré en clair dans une capture partagée ne se rattrape pas."""
    out = []
    for ligne in (txt or "").splitlines():
        out.append(_SECRETS.sub(lambda m: m.group(1) + m.group(2) + "<masqué>", ligne))
    return "\n".join(out)


# ─── Capture ─────────────────────────────────────────────────────────────────
_CMD_IOS = ["show version", "show switch detail", "show inventory", "show interfaces status",
            "show interfaces capabilities", "show vlan brief", "show power inline",
            "show lldp neighbors detail", "show cdp neighbors detail", "show mac address-table",
            "show interfaces transceiver", "show clock", "show ntp associations",
            "show ptp clock", "show running-config | section ^interface"]
_CMD_NETGEAR = ["show hardware", "show version", "show interfaces status all", "show port all",
                "show vlan brief", "show poe port info all", "show poe port all",
                "show lldp remote-device all", "show mac-addr-table",
                "show fiber-ports optics all", "show sntp", "show running-config"]
_OID_SNMP = [("système", "1.3.6.1.2.1.1"), ("ifDescr", "1.3.6.1.2.1.2.2.1.2"),
             ("ifType", "1.3.6.1.2.1.2.2.1.3"), ("ifAdminStatus", "1.3.6.1.2.1.2.2.1.7"),
             ("ifOperStatus", "1.3.6.1.2.1.2.2.1.8"), ("ifName", "1.3.6.1.2.1.31.1.1.1.1"),
             ("ifHighSpeed", "1.3.6.1.2.1.31.1.1.1.15"), ("ifAlias", "1.3.6.1.2.1.31.1.1.1.18"),
             ("dot1dBasePortIfIndex", "1.3.6.1.2.1.17.1.4.1.2"),
             ("dot1qPvid", "1.3.6.1.2.1.17.7.1.4.5.1.1"),
             ("dot1qVlanStaticName", "1.3.6.1.2.1.17.7.1.4.3.1.1"),
             ("dot1qVlanStaticEgressPorts", "1.3.6.1.2.1.17.7.1.4.3.1.2"),
             ("dot1qVlanStaticUntaggedPorts", "1.3.6.1.2.1.17.7.1.4.3.1.4"),
             ("dot1qTpFdbPort", "1.3.6.1.2.1.17.7.1.2.2.1.2"),
             ("dot1dTpFdbPort", "1.3.6.1.2.1.17.4.3.1.2"),
             ("LLDP local", "1.0.8802.1.1.2.1.3.7"), ("LLDP distant", "1.0.8802.1.1.2.1.4"),
             ("POWER-ETHERNET-MIB", "1.3.6.1.2.1.105"),
             ("ENTITY (modèle, version)", "1.3.6.1.2.1.47.1.1.1.1.13")]


def _brut_ssh(drv, cmds, journal):
    with drv._session() as c:
        for cmd in cmds:
            t = time.time()
            try:
                txt = c.send_command(cmd, read_timeout=90)
                journal.append({"type": "brut", "commande": cmd, "ms": int((time.time() - t) * 1000),
                                "sortie": masquer(txt)[:_MAX_BRUT]})
            except Exception as e:
                journal.append({"type": "brut", "commande": cmd, "erreur": str(e)[:500]})


def _brut_snmp(drv, journal):
    for libelle, oid in _OID_SNMP:
        cmd = ["snmpbulkwalk"] + drv._auth() + ["-On", "-t", "2", "-r", "1", "-Cr25",
                                                drv._cible(), oid]
        t = time.time()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            journal.append({"type": "brut", "commande": "snmpbulkwalk %s  (%s)" % (oid, libelle),
                            "ms": int((time.time() - t) * 1000),
                            "sortie": (p.stdout or "")[:_MAX_BRUT],
                            **({"erreur": p.stderr.strip()[:500]} if p.returncode and p.stderr else {})})
        except subprocess.TimeoutExpired:
            journal.append({"type": "brut", "commande": "snmpbulkwalk " + oid, "erreur": "délai dépassé"})


def _interprete(journal, libelle, fn):
    t = time.time()
    try:
        r = fn()
        txt = json.dumps(r, ensure_ascii=False, default=str, indent=1)
        journal.append({"type": "interprete", "commande": libelle, "ms": int((time.time() - t) * 1000),
                        "sortie": txt[:_MAX_JSON] + ("\n… (tronqué)" if len(txt) > _MAX_JSON else "")})
        return r
    except Exception as e:
        journal.append({"type": "interprete", "commande": libelle, "ms": int((time.time() - t) * 1000),
                        "erreur": "%s: %s" % (type(e).__name__, str(e)[:800])})
        return None


def _executer(cid, sw, drv, version):
    journal = []
    statut = "termine"
    try:
        t = (sw.get("transport") or "").lower()
        _interprete(journal, "test()", drv.test)
        if t == "ios_ssh":
            _brut_ssh(drv, _CMD_IOS, journal)
        elif t == "netgear_ssh":
            _brut_ssh(drv, _CMD_NETGEAR, journal)
        elif t == "snmp":
            _brut_snmp(drv, journal)
        lp = _interprete(journal, "list_ports()", lambda: drv.list_ports(fresh=True))
        for nom in ("list_vlans", "get_poe", "discover_neighbors", "mac_table", "get_clock", "get_ptp"):
            if hasattr(drv, nom):
                _interprete(journal, nom + "()", getattr(drv, nom))
        ports = (lp or {}).get("ports") or []
        actif = next((p["name"] for p in ports if p.get("link") == "up"), None)
        if actif and hasattr(drv, "get_port_stats"):
            _interprete(journal, "get_port_stats(%r)" % actif, lambda: drv.get_port_stats(actif))
        optique = next((p["name"] for p in ports if p.get("kind") == "sfp" and p.get("link") == "up"), None)
        if optique and optique != actif and hasattr(drv, "get_port_stats"):
            _interprete(journal, "get_port_stats(%r)" % optique, lambda: drv.get_port_stats(optique))
        if t == "snmp":
            _interprete(journal, "écriture permise (sans sonder)",
                        lambda: dict(zip(("permise", "raison"), drv._ecriture_permise())))
    except Exception as e:
        statut = "echec"
        journal.append({"type": "interprete", "commande": "capture", "erreur": str(e)[:800]})
    erreurs = sum(1 for j in journal if j.get("erreur"))
    with open(os.path.join(CAPTURES_DIR, cid + ".json"), "w", encoding="utf-8") as f:
        json.dump({"id": cid, "journal": journal}, f, ensure_ascii=False)
    with _lock:
        d = _charger()
        for c in d.get("captures") or []:
            if c["id"] == cid:
                c.update(statut=statut, fin=time.strftime("%Y-%m-%dT%H:%M:%S"),
                         erreurs=erreurs, elements=len(journal))
        _ecrire(d)
        _en_cours.discard(sw.get("id"))


def lancer_capture(sw, drv, testeur, version):
    sid = sw.get("id")
    with _lock:
        if sid in _en_cours:
            raise DriverError("une capture de ce switch est déjà en cours.")
        _en_cours.add(sid)
        os.makedirs(CAPTURES_DIR, exist_ok=True)
        cid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        meta = {"id": cid, "switch_id": sid, "switch": sw.get("name") or "",
                "hote": sw.get("host") or "", "transport": sw.get("transport") or "",
                "version": version, "testeur": (testeur or "").strip()[:120],
                "debut": time.strftime("%Y-%m-%dT%H:%M:%S"), "statut": "en_cours"}
        d = _charger()
        d.setdefault("captures", []).append(meta)
        _ecrire(d)
    threading.Thread(target=_executer, args=(cid, sw, drv, version), daemon=True).start()
    return meta


def lire_capture(cid):
    if not re.match(r"^[\w\-]+$", cid or ""):
        raise DriverError("identifiant de capture invalide")
    with _lock:
        meta = next((c for c in _charger().get("captures") or [] if c["id"] == cid), None)
    if not meta:
        return None
    try:
        with open(os.path.join(CAPTURES_DIR, cid + ".json"), encoding="utf-8") as f:
            corps = json.load(f)
    except (FileNotFoundError, ValueError):
        corps = {"journal": []}
    return dict(meta, journal=corps.get("journal") or [])


def supprimer_capture(cid):
    if not re.match(r"^[\w\-]+$", cid or ""):
        raise DriverError("identifiant de capture invalide")
    with _lock:
        d = _charger()
        avant = len(d.get("captures") or [])
        d["captures"] = [c for c in d.get("captures") or []
                         if not (c["id"] == cid and c.get("statut") != "en_cours")]
        if len(d["captures"]) == avant:
            return False
        _ecrire(d)
    try:
        os.remove(os.path.join(CAPTURES_DIR, cid + ".json"))
    except FileNotFoundError:
        pass
    return True
