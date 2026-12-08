#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""
Pilote SNMP GÉNÉRIQUE — transport `snmp`. Lecture par défaut ; écriture RÉDUITE sur option.

Le filet du parc : tout switch administrable parle SNMP, quelle que soit sa marque. Ce pilote
ne lit QUE des MIB normalisées (IF-MIB, BRIDGE-MIB, Q-BRIDGE-MIB, LLDP-MIB,
POWER-ETHERNET-MIB, ENTITY-MIB).

L'ÉCRITURE est un dépannage, pas un pilotage, et elle est bornée de trois façons :
  - TROIS gestes seulement, ceux que les MIB normalisées savent faire à peu près partout :
    activer/couper un port (`ifAdminStatus`), sa description (`ifAlias`), le PoE
    (`pethPsePortAdminEnable`). Pas de VLAN : Q-BRIDGE en écriture casse sur Cisco IOS et se
    comporte différemment d'une marque à l'autre. Pas de débit : MAU-MIB est rarement là.
  - SUR OPTION, switch par switch (`snmp_write`), et en SNMPv3 authPriv SEULEMENT. Une
    communauté v2c en écriture circule en clair et donne tout pouvoir à quiconque l'a lue ;
    on ne la propose pas.
  - VÉRIFIÉE avant d'être offerte : on réécrit à l'identique la description d'un port (geste
    sans effet), et seuls les switchs qui l'acceptent montrent les boutons. Un switch qui
    refuserait chaque écriture avec « notWritable » ne doit pas exposer de commandes mortes.
⚠ NON ENREGISTRÉ : aucune MIB normalisée ne sauvegarde la configuration. Ce qu'on écrit vit dans
la configuration COURANTE et disparaît au redémarrage si personne ne l'enregistre sur
l'équipement. L'interface le dit à chaque geste.

CE QUE L'AGENT EXPOSE, ET RIEN DE PLUS. Les MIB sont optionnelles et chaque constructeur en
choisit une partie. Relevé sur le CRS354 en SwOS 2.19 d'essai (192.0.2.11) : IF-MIB complète
(60 ports, compteurs 64 bits) et la table MAC de BRIDGE-MIB — mais ni Q-BRIDGE (pas de VLAN),
ni LLDP, ni PoE, ni ENTITY. Chaque rubrique est donc lue À PART et une MIB absente vide sa
rubrique sans faire tomber les autres. Un agent qui ne sait pas dire le VLAN d'un port rend
`vlan: None`, pas un VLAN 1 inventé.

LE NOM DES PORTS. `ifName` n'est pas toujours un identifiant : SwOS y met le LIBELLÉ saisi par
l'exploitant (« PVE_ILO »). Le nom d'un port doit pourtant être stable (il indexe la face
avant et la numérotation SW-P-08) : on garde `ifName` quand il a la forme d'un identifiant
d'interface (« Gi1/0/1 », « ether3 », « 1/1/12 »), sinon on nomme « PortN » d'après le rang, et
le libellé passe en description — ce qu'il est.

LES DÉBITS. SNMP donne des COMPTEURS, pas des débits. Le débit est la différence entre deux
lectures rapportée au temps écoulé ; on mémorise donc la lecture précédente par switch. La
première lecture d'un port ne peut rien dire : on en prend une seconde une seconde plus tard
plutôt que d'afficher zéro, ce qui serait faux.

OUTILLAGE. Les binaires net-snmp (`snmpbulkwalk`, `snmpget`), installés dans l'image : éprouvés,
v2c et v3, et indépendants de toute bibliothèque Python dont l'API change à chaque version
majeure. Sortie forcée en numérique (`-On -Oe -Ot`) et chaînes en hexadécimal (`-Ox`) : aucun
fichier de MIB n'est nécessaire, et un octet non imprimable ne casse pas le parsage.
"""
import re
import shutil
import subprocess
import threading
import time

from common import *

# ── OID (tout en numérique : aucune MIB à charger) ──────────────────────────
SYS_DESCR = "1.3.6.1.2.1.1.1.0"
SYS_NAME = "1.3.6.1.2.1.1.5.0"
SYS_UPTIME = "1.3.6.1.2.1.1.3.0"
IF_DESCR = "1.3.6.1.2.1.2.2.1.2"
IF_TYPE = "1.3.6.1.2.1.2.2.1.3"
IF_ADMIN = "1.3.6.1.2.1.2.2.1.7"
IF_OPER = "1.3.6.1.2.1.2.2.1.8"
IF_IN_DISC = "1.3.6.1.2.1.2.2.1.13"
IF_IN_ERR = "1.3.6.1.2.1.2.2.1.14"
IF_OUT_DISC = "1.3.6.1.2.1.2.2.1.19"
IF_OUT_ERR = "1.3.6.1.2.1.2.2.1.20"
IF_NAME = "1.3.6.1.2.1.31.1.1.1.1"
IF_HC_IN = "1.3.6.1.2.1.31.1.1.1.6"
IF_HC_IN_UC = "1.3.6.1.2.1.31.1.1.1.7"
IF_HC_IN_MC = "1.3.6.1.2.1.31.1.1.1.8"
IF_HC_IN_BC = "1.3.6.1.2.1.31.1.1.1.9"
IF_HC_OUT = "1.3.6.1.2.1.31.1.1.1.10"
IF_HC_OUT_UC = "1.3.6.1.2.1.31.1.1.1.11"
IF_HC_OUT_MC = "1.3.6.1.2.1.31.1.1.1.12"
IF_HC_OUT_BC = "1.3.6.1.2.1.31.1.1.1.13"
IF_HIGH_SPEED = "1.3.6.1.2.1.31.1.1.1.15"
IF_ALIAS = "1.3.6.1.2.1.31.1.1.1.18"
BASE_PORT_IFINDEX = "1.3.6.1.2.1.17.1.4.1.2"
DOT1D_FDB_PORT = "1.3.6.1.2.1.17.4.3.1.2"
DOT1Q_FDB_PORT = "1.3.6.1.2.1.17.7.1.2.2.1.2"
DOT1Q_PVID = "1.3.6.1.2.1.17.7.1.4.5.1.1"
DOT1Q_VLAN_NAME = "1.3.6.1.2.1.17.7.1.4.3.1.1"
DOT1Q_VLAN_EGRESS = "1.3.6.1.2.1.17.7.1.4.3.1.2"
DOT1Q_VLAN_UNTAG = "1.3.6.1.2.1.17.7.1.4.3.1.4"
LLDP_LOC_PORT_ID = "1.0.8802.1.1.2.1.3.7.1.3"
LLDP_LOC_PORT_DESC = "1.0.8802.1.1.2.1.3.7.1.4"
LLDP_REM_CHASSIS = "1.0.8802.1.1.2.1.4.1.1.5"
LLDP_REM_PORT_ID = "1.0.8802.1.1.2.1.4.1.1.7"
LLDP_REM_PORT_DESC = "1.0.8802.1.1.2.1.4.1.1.8"
LLDP_REM_SYS_NAME = "1.0.8802.1.1.2.1.4.1.1.9"
LLDP_REM_MAN_ADDR = "1.0.8802.1.1.2.1.4.2.1.3"
PETH_ADMIN = "1.3.6.1.2.1.105.1.1.1.3"
PETH_DETECT = "1.3.6.1.2.1.105.1.1.1.6"
PETH_CLASS = "1.3.6.1.2.1.105.1.1.1.10"
ENT_MODEL = "1.3.6.1.2.1.47.1.1.1.1.13"
ENT_SW_REV = "1.3.6.1.2.1.47.1.1.1.1.10"

# Types d'interface PHYSIQUES (IANAifType) : ethernetCsmacd, fastEther, gigabitEthernet…
_PHYS_TYPES = {6, 62, 69, 117}
_PETH_ETAT = {1: "disabled", 2: "searching", 3: "on", 4: "fault", 5: "test", 6: "fault"}

SNMP_HINT = ("L'agent SNMP ne répond pas. Vérifiez qu'il est activé sur le switch, que la "
             "communauté (v2c) ou l'utilisateur (v3) est le bon, et qu'aucun filtre n'écarte "
             "l'adresse de Bobi.Tools. SNMP est en UDP 161 : un pare-feu le bloque sans bruit.")

# Sonde d'écriture : {sid: (horodatage, accepté, raison)}. Une heure — c'est une ÉCRITURE,
# même neutre, et certains équipements la journalisent : on ne la répète pas à chaque lecture.
_SONDE = {}
_SONDE_TTL = 3600.0


def snmp_oublier(sid):
    """À appeler quand la fiche change (identifiants, option d'écriture) : la sonde est à refaire."""
    _SONDE.pop(sid, None)


# Lectures précédentes des compteurs, pour en tirer des débits : {sid: {ifIndex: (t, in, out)}}
_COMPTEURS = {}
_COMPTEURS_LOCK = threading.Lock()


def _hex_bytes(txt):
    return bytes(int(x, 16) for x in re.findall(r"[0-9A-Fa-f]{2}", txt or ""))


def _texte(v):
    """Valeur SNMP → texte lisible (les chaînes arrivent en octets, cf. -Ox)."""
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).replace(b"\x00", b"").decode("utf-8", "replace").strip()
    return "" if v is None else str(v).strip()


def _mac(v):
    b = bytes(v) if isinstance(v, (bytes, bytearray)) else b""
    return ":".join("%02x" % x for x in b) if len(b) == 6 else ""


class SnmpDriver:
    """Lecture seule, toutes marques, par les MIB normalisées."""

    VENDOR = "snmp_generic"
    CAPS = ["ports", "counters", "fdb", "lldp", "poe"]
    CAPS_ECRITURE = ["admin", "desc", "poe_write", "volatile_write"]

    def capabilities(self):
        ok, _ = self.ecriture()
        return list(self.CAPS) + (list(self.CAPS_ECRITURE) if ok else ["read_only"])

    def __init__(self, sw):
        if not shutil.which("snmpbulkwalk"):
            raise DriverError("outils net-snmp absents de l'image (snmpbulkwalk).")
        self.sw = sw
        self.sid = sw.get("id") or (sw.get("host") or "")
        self.host = (sw.get("host") or "").strip()
        if not self.host:
            raise DriverError("adresse du switch non renseignée.")
        self.port = int(sw.get("port") or 161)

    # ── Transport ────────────────────────────────────────────────────────────
    def _auth(self):
        """Arguments d'authentification. Sans identifiant : v2c, la communauté est dans le
        champ mot de passe (défaut « public »). Avec un identifiant : v3, SHA pour
        l'authentification et AES pour le chiffrement si un second secret est fourni."""
        user = (self.sw.get("username") or "").strip()
        pwd = self.sw.get("password") or ""
        if not user:
            return ["-v2c", "-c", pwd or "public"]
        args = ["-v3", "-u", user]
        priv = self.sw.get("secret") or ""
        if pwd and priv:
            args += ["-l", "authPriv", "-a", "SHA", "-A", pwd, "-x", "AES", "-X", priv]
        elif pwd:
            args += ["-l", "authNoPriv", "-a", "SHA", "-A", pwd]
        else:
            args += ["-l", "noAuthNoPriv"]
        return args

    def _cible(self):
        return "udp:%s:%d" % (self.host, self.port)

    def _run(self, outil, oids, timeout_s=2, essais=1, budget=60):
        cmd = [outil] + self._auth() + ["-On", "-Oe", "-Ot", "-Ox", "-t", str(timeout_s),
                                        "-r", str(essais)]
        if outil == "snmpbulkwalk":
            cmd += ["-Cr25"]
        cmd += [self._cible()] + list(oids)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=budget)
        except subprocess.TimeoutExpired:
            raise DriverError("SNMP : pas de réponse de %s en %d s." % (self.host, budget),
                              hint=SNMP_HINT)
        err = (p.stderr or "").strip()
        if p.returncode != 0 and not p.stdout.strip():
            if "Timeout" in err or "No Response" in err:
                raise DriverError("SNMP : %s ne répond pas (UDP %d)." % (self.host, self.port),
                                  hint=SNMP_HINT)
            if "Authentication" in err or "authorizationError" in err or "Unknown user" in err:
                raise DriverError("SNMP : authentification refusée — communauté ou "
                                  "utilisateur v3 erroné.")
            raise DriverError("SNMP : %s" % (err.splitlines()[0] if err else "échec"))
        return self._parse(p.stdout)

    @staticmethod
    def _parse(txt):
        """Sortie net-snmp → [(oid, valeur)]. Les chaînes hexadécimales longues se
        poursuivent sur les lignes suivantes : une ligne qui ne commence pas par « . » est la
        suite de la valeur précédente."""
        out = []
        for ligne in (txt or "").splitlines():
            m = re.match(r"^\.?([\d.]+)\s*=\s*(.*)$", ligne)
            if not m:
                if out and isinstance(out[-1][1], (bytes, bytearray)):
                    out[-1] = (out[-1][0], out[-1][1] + _hex_bytes(ligne))
                continue
            oid, brut = m.group(1), m.group(2).strip()
            if brut.startswith(("No Such", "No more variables")):
                continue
            if brut == '""':
                out.append((oid, b""))
                continue
            t, _, v = brut.partition(":")
            t, v = t.strip(), v.strip()
            if t == "Hex-STRING":
                out.append((oid, _hex_bytes(v)))
            elif t == "STRING":
                out.append((oid, v.strip('"').encode()))
            elif t in ("INTEGER", "Gauge32", "Counter32", "Counter64", "Timeticks", "Unsigned32"):
                mm = re.match(r"-?\d+", v)
                out.append((oid, int(mm.group(0)) if mm else None))
            else:
                out.append((oid, v))
        return out

    def _set(self, oid, type_, valeur):
        """Un `snmpset`. Les refus SNMP sont laconiques (« notWritable ») : on les traduit, sans
        quoi l'exploitant ne sait pas s'il a mal saisi ou si l'équipement refuse."""
        cmd = ["snmpset"] + self._auth() + ["-On", "-t", "3", "-r", "1", self._cible(),
                                            oid, type_, valeur]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            raise DriverError("SNMP : pas de réponse à l'écriture (le geste a pu aboutir — "
                              "relisez l'état avant de recommencer).")
        if p.returncode == 0:
            return True
        err = (p.stderr or "") + (p.stdout or "")
        for motif, msg in (("notWritable", "l'équipement n'autorise pas l'écriture de cet objet"),
                           ("noAccess", "l'utilisateur SNMP n'a pas le droit d'écrire (vue en lecture seule)"),
                           ("readOnly", "l'utilisateur SNMP n'a pas le droit d'écrire (vue en lecture seule)"),
                           ("authorizationError", "l'utilisateur SNMP n'a pas le droit d'écrire"),
                           ("noSuchName", "objet absent de l'agent"),
                           ("noCreation", "objet absent de l'agent"),
                           ("wrongValue", "valeur refusée par l'équipement"),
                           ("inconsistentValue", "valeur refusée par l'équipement (incohérente avec son état)"),
                           ("wrongLength", "valeur trop longue pour l'équipement"),
                           # genError : la réponse d'un agent qui EXPOSE l'objet mais ne sait pas
                           # le modifier — mesuré sur net-snmp pour ifAdminStatus.
                           ("genError", "l'équipement expose cet objet mais refuse de le modifier"),
                           ("commitFailed", "l'équipement a refusé d'appliquer la valeur"),
                           ("undoFailed", "l'équipement a refusé d'appliquer la valeur"),
                           ("resourceUnavailable", "l'équipement manque de ressources pour l'appliquer"),
                           ("Timeout", "pas de réponse de l'agent"),
                           ("Authentication", "authentification SNMPv3 refusée")):
            if motif in err:
                raise DriverError("Écriture SNMP refusée : %s." % msg)
        raison = next((l.split(":", 1)[1].strip() for l in err.splitlines() if l.startswith("Reason:")),
                      (err.strip().splitlines() or ["échec"])[0])
        raise DriverError("Écriture SNMP refusée : %s" % raison)

    # ── Écriture : autorisation et sonde ─────────────────────────────────────
    def _ecriture_permise(self):
        """(bool, raison) — l'option et les identifiants, SANS toucher au réseau."""
        if not self.sw.get("snmp_write"):
            return False, "écriture SNMP non autorisée pour ce switch (option désactivée)."
        if not ((self.sw.get("username") or "").strip() and self.sw.get("password")
                and self.sw.get("secret")):
            return False, ("l'écriture SNMP exige SNMPv3 chiffré : utilisateur, mot de passe "
                           "SHA et mot de passe AES.")
        return True, ""

    def ecriture(self, fresh=False):
        """(bool, raison) — l'écriture est-elle offerte ? Permise, PUIS vérifiée par une
        écriture neutre : la description du premier port réécrite telle qu'elle est."""
        ok, raison = self._ecriture_permise()
        if not ok:
            return False, raison
        ent = _SONDE.get(self.sid)
        if ent and not fresh and time.time() - ent[0] < _SONDE_TTL:
            return ent[1], ent[2]
        try:
            ifs = self._interfaces()
            if not ifs:
                raise DriverError("aucun port à sonder")
            idx = ifs[0]["ifindex"]
            brut = self._walk_int(IF_ALIAS).get(idx)
            actuel = bytes(brut) if isinstance(brut, (bytes, bytearray)) else b""
            if actuel:
                self._set("%s.%d" % (IF_ALIAS, idx), "x", actuel.hex())
            else:
                self._set("%s.%d" % (IF_ALIAS, idx), "s", "")
            res = (time.time(), True, "")
        except DriverError as e:
            res = (time.time(), False, str(e))
        _SONDE[self.sid] = res
        return res[1], res[2]

    def _exiger_ecriture(self):
        ok, raison = self.ecriture()
        if not ok:
            raise DriverError("Écriture impossible : " + raison)

    def _get(self, *oids):
        return dict(self._run("snmpget", oids, budget=10))

    def _walk(self, base, budget=60):
        """{suffixe d'index: valeur} d'une colonne. Une colonne absente rend {} — c'est le
        cas ordinaire d'une MIB que l'agent n'implémente pas, pas une erreur."""
        try:
            rows = self._run("snmpbulkwalk", [base], budget=budget)
        except DriverError as e:
            if "ne répond pas" in str(e) or "authentification" in str(e):
                raise
            return {}
        pfx = base + "."
        return {oid[len(pfx):]: v for oid, v in rows if oid.startswith(pfx)}

    def _walk_int(self, base):
        out = {}
        for k, v in self._walk(base).items():
            try:
                out[int(k)] = v
            except ValueError:
                continue
        return out

    # ── Identité ─────────────────────────────────────────────────────────────
    def _identite(self):
        g = self._get(SYS_DESCR, SYS_NAME)
        descr = _texte(g.get(SYS_DESCR))
        model = ""
        for v in self._walk(ENT_MODEL).values():
            if _texte(v):
                model = _texte(v)
                break
        if not model and descr:
            # « CRS354-48G-4S+2Q+ SwOS v2.19 », « Cisco IOS Software, C2960… » : le premier mot
            # ressemble à un modèle s'il porte des chiffres ; sinon on garde la description.
            premier = descr.split()[0]
            model = premier if re.search(r"\d", premier) else descr[:40]
        return model, descr[:120], _texte(g.get(SYS_NAME))

    def test(self):
        model, descr, nom = self._identite()
        if not descr and not model:
            raise DriverError("l'agent répond mais ne décrit pas l'équipement (sysDescr vide).")
        return {"ok": True, "info": " · ".join(x for x in (nom, descr) if x) or model}

    def _static(self, fresh=False):
        now = time.time()
        with _STATIC_LOCK:
            ent = _STATIC.get(self.sid)
            if ent and not fresh and (now - ent["ts"] < _STATIC_TTL):
                return ent["data"]
        model, descr, nom = self._identite()
        _ensure_model(model, self.VENDOR)
        entry = _match_model(model)
        low, high = _group_labels(entry)
        poe = bool(self._walk(PETH_DETECT))
        data = {"model": model, "os_version": descr, "vendor": self.VENDOR,
                "model_key": (entry or {}).get("key"),
                "has_image": bool((entry or {}).get("image")),
                "low_label": low, "high_label": high,
                "port_blocks": (entry or {}).get("port_blocks") or [],
                "port_types": (entry or {}).get("port_types") or [],
                "poe_supported": poe, "ptp_supported": False}
        with _STATIC_LOCK:
            _STATIC[self.sid] = {"data": data, "ts": now}
        return data

    # ── Ports ────────────────────────────────────────────────────────────────
    _IDENT = re.compile(r"^(?:[A-Za-z][A-Za-z\-+]*\s?)?\d+(?:[/.:\-]\d+)*$")

    def _interfaces(self):
        """[{ifindex, name, desc, …}] des ports PHYSIQUES, dans l'ordre des ifIndex.

        La règle vaut pour TOUT le châssis, jamais port par port. Mesuré sur SwOS : les ports
        jamais renommés gardent « SFP3 » ou « QSFP+1.1 », les autres portent un libellé. Trancher
        port par port mélangeait « Port49 » et « SFP3 » sur la même face — et surtout, renommer
        un port sur l'équipement aurait changé son NOM dans l'outil, donc perdu ce qui s'y
        rattache (libellé SW-P-08, surveillance). Dès qu'un seul `ifName` n'est pas un
        identifiant, ou qu'il y a un doublon, l'agent n'en fournit pas : tout passe en « PortN »,
        stable tant que le matériel ne change pas."""
        types = self._walk_int(IF_TYPE)
        noms = self._walk_int(IF_NAME)
        descrs = self._walk_int(IF_DESCR)
        alias = self._walk_int(IF_ALIAS)
        phys = sorted(i for i, t in types.items() if t in _PHYS_TYPES)
        if not phys:                                # agent qui ne type pas ses interfaces
            phys = sorted(set(noms) | set(descrs))
        ifnames = {idx: _texte(noms.get(idx)) or _texte(descrs.get(idx)) for idx in phys}
        valeurs = [ifnames[i] for i in phys]
        identifiants = all(v and self._IDENT.match(v) for v in valeurs) and \
            len(set(valeurs)) == len(valeurs)
        out = []
        for rang, idx in enumerate(phys, 1):
            ifname = ifnames[idx]
            libelle = _texte(alias.get(idx))
            if identifiants:
                nom = ifname
            else:
                nom = "Port%d" % rang
                if ifname and not libelle:
                    libelle = ifname                # le « nom » SwOS est en fait un libellé
            out.append({"ifindex": idx, "name": nom, "desc": libelle, "ifname": ifname})
        return out

    def _par_nom(self, name):
        for i in self._interfaces():
            if i["name"] == name:
                return i
        raise DriverError("port inconnu : %s" % name)

    def _pvid(self):
        """{ifIndex: VLAN natif}. Q-BRIDGE indexe par PORT DE PONT, pas par ifIndex : la
        table dot1dBasePortIfIndex fait le lien (les deux coïncident souvent, pas toujours)."""
        pvid = self._walk_int(DOT1Q_PVID)
        if not pvid:
            return {}
        pont = self._walk_int(BASE_PORT_IFINDEX)
        return {pont.get(bp, bp): v for bp, v in pvid.items()}

    def _trunks(self):
        """ifIndex portant AU MOINS DEUX VLAN étiquetés (egress hors untagged). Les tables
        sont des masques de ports de pont, bit de poids fort = port 1."""
        egress = self._walk_int(DOT1Q_VLAN_EGRESS)
        if not egress:
            return set()
        untag = self._walk_int(DOT1Q_VLAN_UNTAG)
        pont = self._walk_int(BASE_PORT_IFINDEX)
        compte = {}
        for vid, masque in egress.items():
            if not isinstance(masque, (bytes, bytearray)):
                continue
            nu = untag.get(vid) if isinstance(untag.get(vid), (bytes, bytearray)) else b""
            for o, octet in enumerate(masque):
                u = nu[o] if o < len(nu) else 0
                tag = octet & ~u
                for b in range(8):
                    if tag & (0x80 >> b):
                        bp = o * 8 + b + 1
                        compte[bp] = compte.get(bp, 0) + 1
        return {pont.get(bp, bp) for bp, n in compte.items() if n >= 2}

    @staticmethod
    def _media(ifname, vitesse_mbps):
        """'sfp' ou 'copper'. Le nom ne tranche que s'il COMMENCE par une forme d'identifiant
        optique (« SFP3 », « QSFP+1.1 », « sfp-sfpplus1 », « TenGigabitEthernet1/1/1 »).

        Jamais un mot cherché DANS le nom : sur SwOS le nom est un libellé libre, et le parc
        porte des « CONV_FIBRE_3 » — des convertisseurs branchés sur des ports CUIVRE, que la
        recherche de « fibre » rangeait en uplink optique. À défaut, le débit du lien monté."""
        n = (ifname or "").strip().lower()
        if re.match(r"^(q?sfp(28|\+|plus|-)?\d|xfp\d|sfp-sfpplus\d|tengig|te\d|xe-\d|et-\d|"
                    r"fortygig|hundredgig|twentyfivegig)", n):
            return "sfp"
        return "sfp" if (vitesse_mbps or 0) >= 10000 else "copper"

    def list_ports(self, fresh=False):
        static = self._static(fresh=fresh)
        ifs = self._interfaces()
        admin = self._walk_int(IF_ADMIN)
        oper = self._walk_int(IF_OPER)
        vit = self._walk_int(IF_HIGH_SPEED)
        pvid = self._pvid()
        trunks = self._trunks()
        ports = []
        for i in ifs:
            idx = i["ifindex"]
            v = vit.get(idx) or 0
            # Le média se lit dans le nom d'ORIGINE (« SFP3 », « QSFP+1.1 ») même quand le port
            # est rendu « PortN » ; à défaut, le débit du lien monté tranche.
            media = self._media(i["ifname"] or i["name"], v)
            ports.append({
                "name": i["name"], "ifindex": idx,
                "enabled": admin.get(idx, 1) == 1,
                "link": "up" if oper.get(idx) == 1 else "down",
                "vlan": pvid.get(idx),
                "trunk": idx in trunks,
                "desc": i["desc"],
                # ifHighSpeed vaut le débit du LIEN monté, et 0 (ou le nominal) lien tombé :
                # un port vide ne dit rien de sa capacité.
                "speed": str(v) if (v and oper.get(idx) == 1) else "",
                "auto_neg": True, "speed_options": [],
                "kind": media, "uplink": media == "sfp",
            })
        if ports and all(p["uplink"] for p in ports):
            for p in ports:
                p["uplink"] = False
        out = {k: v for k, v in static.items() if not k.startswith("_")}
        ok, raison = self.ecriture()
        out["capabilities"] = self.capabilities()
        out["read_only"] = not ok
        out["write_note"] = ("Écriture SNMP : rien n'est enregistré sur l'équipement — perdu au "
                             "redémarrage s'il n'est pas sauvegardé." if ok else raison)
        out["ports"] = ports
        return out

    def list_vlans(self):
        noms = self._walk_int(DOT1Q_VLAN_NAME)
        return [{"vid": vid, "name": _texte(n)} for vid, n in sorted(noms.items())]

    # ── Compteurs et débits ──────────────────────────────────────────────────
    def _octets(self, ifindexes):
        """{ifIndex: (t, in, out)} — compteurs 64 bits d'un ensemble de ports."""
        ins, outs = self._walk_int(IF_HC_IN), self._walk_int(IF_HC_OUT)
        t = time.time()
        return {i: (t, ins.get(i) or 0, outs.get(i) or 0) for i in ifindexes}

    _ECART_MIN = 1.5      # s — en deçà, deux lectures voient le MÊME compteur

    def _debits(self, ifindexes):
        """{ifIndex: (rx_bps, tx_bps)} par différence avec la lecture précédente.

        Deux garde-fous, tous deux contre un FAUX ZÉRO. Sans lecture précédente, on en refait
        une un peu plus tard : afficher 0 en attendant serait affirmer un port silencieux qu'on
        n'a simplement pas mesuré. Et deux lectures trop rapprochées (la fiche et le tableau de
        bord qui interrogent coup sur coup — mesuré : 0,1 s) voient le même compteur, l'agent
        ne le rafraîchissant pas à chaque requête : on rend alors le dernier débit calculé."""
        with _COMPTEURS_LOCK:
            avant = dict(_COMPTEURS.get(self.sid) or {})
        now = time.time()
        if ifindexes and all(i in avant and now - avant[i][0] < self._ECART_MIN
                             and avant[i][3] is not None for i in ifindexes):
            return {i: (avant[i][3], avant[i][4]) for i in ifindexes}
        if any(i not in avant for i in ifindexes):
            for i, (t, a, b) in self._octets(ifindexes).items():
                avant[i] = (t, a, b, None, None)
            time.sleep(self._ECART_MIN)
        maintenant = self._octets(ifindexes)
        out, memo = {}, {}
        for i in ifindexes:
            t0, i0, o0 = avant.get(i, (maintenant[i][0],) + maintenant[i][1:] + (None, None))[:3]
            t1, i1, o1 = maintenant[i]
            dt = t1 - t0
            if dt < self._ECART_MIN and i in avant and avant[i][3] is not None:
                out[i] = (avant[i][3], avant[i][4])
                memo[i] = avant[i]                  # on garde l'ancienne base de calcul
                continue
            if dt <= 0 or i1 < i0 or o1 < o0:       # remise à zéro du compteur ou redémarrage
                out[i] = (0, 0)
            else:
                out[i] = (int((i1 - i0) * 8 / dt), int((o1 - o0) * 8 / dt))
            memo[i] = (t1, i1, o1, out[i][0], out[i][1])
        with _COMPTEURS_LOCK:
            _COMPTEURS.setdefault(self.sid, {}).update(memo)
        return out

    def get_port_stats(self, name):
        p = self._par_nom(name)
        idx = p["ifindex"]
        rx, tx = self._debits([idx])[idx]
        vit = self._walk_int(IF_HIGH_SPEED).get(idx) or 0
        oper = self._walk_int(IF_OPER).get(idx)

        def col(oid):
            return int(self._walk_int(oid).get(idx) or 0)
        bande = vit * 1_000_000
        stats = {
            "in": {"pkts": col(IF_HC_IN_UC) + col(IF_HC_IN_MC) + col(IF_HC_IN_BC),
                   "bytes": col(IF_HC_IN), "ucast": col(IF_HC_IN_UC),
                   "mcast": col(IF_HC_IN_MC), "bcast": col(IF_HC_IN_BC)},
            "out": {"pkts": col(IF_HC_OUT_UC) + col(IF_HC_OUT_MC) + col(IF_HC_OUT_BC),
                    "bytes": col(IF_HC_OUT), "ucast": col(IF_HC_OUT_UC),
                    "mcast": col(IF_HC_OUT_MC), "bcast": col(IF_HC_OUT_BC)},
            "errors": {"in_err": col(IF_IN_ERR), "out_err": col(IF_OUT_ERR), "crc": 0,
                       "giants": 0, "runts": 0, "overrun": 0, "underrun": 0,
                       "in_disc": col(IF_IN_DISC), "out_disc": col(IF_OUT_DISC), "deferred": 0},
            "load": {"rx_pct": round(rx / bande * 100) if bande else 0,
                     "tx_pct": round(tx / bande * 100) if bande else 0},
            "reset_cntr": 0, "cleared_since": ""}
        rate = {"rx_bps": rx, "tx_bps": tx, "rx_summary": "", "tx_summary": "",
                "rx_pps": "", "tx_pps": "", "speed": str(vit) if vit else "",
                "duplex": "", "state": "up" if oper == 1 else "down"}
        return {"rate": rate, "stats": stats, "transceiver": {"present": False}}

    def port_rates(self, names):
        if not names:
            return {}
        par_nom = {i["name"]: i["ifindex"] for i in self._interfaces()}
        idx = [par_nom[n] for n in names if n in par_nom]
        d = self._debits(idx) if idx else {}
        return {n: {"rx_bps": d[par_nom[n]][0], "tx_bps": d[par_nom[n]][1]}
                for n in names if n in par_nom and par_nom[n] in d}

    def get_port_config(self, name):
        """Pas de configuration lisible en SNMP : on rend ce que l'agent dit du port, et on
        le dit — mieux qu'un panneau vide qu'on prendrait pour une panne."""
        p = self._par_nom(name)
        idx = p["ifindex"]
        lignes = ["! Lecture SNMP (pas de configuration CLI sur ce transport)",
                  "! ifIndex      %d" % idx,
                  "! ifName       %s" % (p["ifname"] or "—"),
                  "! description  %s" % (p["desc"] or "—")]
        return "\n".join(lignes)

    # ── Voisinage, table MAC, PoE ────────────────────────────────────────────
    def mac_table(self):
        pont = self._walk_int(BASE_PORT_IFINDEX)
        noms = {i["ifindex"]: i["name"] for i in self._interfaces()}
        out = []
        q = self._walk(DOT1Q_FDB_PORT)                 # index : fdbId.m1.m2.m3.m4.m5.m6
        if q:
            for suffixe, bp in q.items():
                parts = suffixe.split(".")
                if len(parts) != 7 or not bp:
                    continue
                mac = ":".join("%02x" % int(x) for x in parts[1:])
                out.append({"mac": mac, "port": noms.get(pont.get(bp, bp), str(bp)),
                            "vlan": int(parts[0]), "dynamic": True})
            return out
        for suffixe, bp in self._walk(DOT1D_FDB_PORT).items():   # index : m1…m6, sans VLAN
            parts = suffixe.split(".")
            if len(parts) != 6 or not bp:
                continue
            mac = ":".join("%02x" % int(x) for x in parts)
            out.append({"mac": mac, "port": noms.get(pont.get(bp, bp), str(bp)),
                        "vlan": None, "dynamic": True})
        return out

    def discover_neighbors(self):
        """Voisins LLDP. Le `lldpLocPortNum` n'est attaché par la norme ni à l'ifIndex ni au
        port de pont : on le rapproche par l'identifiant ou la description que l'agent annonce
        pour ce port, et seulement à défaut par l'ifIndex de même numéro."""
        noms = self._walk(LLDP_REM_SYS_NAME)
        if not noms:
            return []
        port_id = self._walk(LLDP_REM_PORT_ID)
        port_desc = self._walk(LLDP_REM_PORT_DESC)
        chassis = self._walk(LLDP_REM_CHASSIS)
        ifs = self._interfaces()
        par_idx = {i["ifindex"]: i["name"] for i in ifs}
        par_texte = {}
        for i in ifs:
            for t in (i["ifname"], i["name"], i["desc"]):
                if t:
                    par_texte.setdefault(t, i["name"])
        loc = {}
        for col in (LLDP_LOC_PORT_ID, LLDP_LOC_PORT_DESC):
            for k, v in self._walk(col).items():
                try:
                    n = int(k)
                except ValueError:
                    continue
                if n not in loc and _texte(v) in par_texte:
                    loc[n] = par_texte[_texte(v)]
        adresses = {}
        for suffixe in self._walk(LLDP_REM_MAN_ADDR):
            p = suffixe.split(".")
            # timeMark.localPort.remIndex.sousType(1=IPv4).longueur(4).a.b.c.d
            if len(p) >= 9 and p[3] == "1" and p[4] == "4":
                adresses[".".join(p[:3])] = ".".join(p[5:9])
        out = []
        for suffixe, nom in noms.items():
            p = suffixe.split(".")
            if len(p) < 3:
                continue
            try:
                num = int(p[1])
            except ValueError:
                continue
            pid = port_id.get(suffixe)
            rport = _mac(pid) or _texte(pid) or _texte(port_desc.get(suffixe))
            out.append({"local_port": loc.get(num) or par_idx.get(num) or str(num),
                        "name": _texte(nom),
                        "ip": adresses.get(".".join(p[:3]), ""),
                        "mac": _mac(chassis.get(suffixe)),
                        "remote_port": rport})
        return out

    def _poe_index(self, etat=None):
        """[(suffixe PoE, nom de port)]. L'index PoE (groupe.port) n'est attaché à rien par la
        norme : ifIndex s'il existe, sinon rang du port. UNE seule règle pour la lecture et
        l'écriture — sinon on couperait le PoE d'un autre port que celui qu'on affiche."""
        etat = self._walk(PETH_DETECT) if etat is None else etat
        ifs = self._interfaces()
        par_idx = {i["ifindex"]: i["name"] for i in ifs}
        out = []
        for suffixe in sorted(etat, key=lambda k: [int(x) for x in k.split(".") if x.isdigit()]):
            try:
                n = int(suffixe.split(".")[-1])
            except ValueError:
                continue
            out.append((suffixe, par_idx.get(n) or (ifs[n - 1]["name"] if 0 < n <= len(ifs) else str(n))))
        return out

    def get_poe(self):
        etat = self._walk(PETH_DETECT)
        if not etat:
            return {"supported": False, "ports": []}
        admin = self._walk(PETH_ADMIN)
        classe = self._walk(PETH_CLASS)
        ok, _ = self.ecriture()
        out = []
        for suffixe, nom in self._poe_index(etat):
            v = etat.get(suffixe)
            c = classe.get(suffixe)
            out.append({"name": nom, "state": _PETH_ETAT.get(v, str(v)),
                        "admin": "auto" if admin.get(suffixe) == 1 else "off",
                        "watts": None,                # la MIB normalisée ne donne pas la puissance par port
                        "class": str(c - 1) if isinstance(c, int) and c >= 1 else ""})
        return {"supported": True, "ports": out, "writable": ok}

    def get_ptp(self):
        return {"supported": False, "clock": {}, "ports": [],
                "error": "PTP non exposé par les MIB normalisées."}

    # ── Écritures RÉDUITES (sur option, SNMPv3 authPriv, vérifiées par la sonde) ──
    def set_admin(self, name, enabled):
        self._exiger_ecriture()
        idx = self._par_nom(name)["ifindex"]
        self._set("%s.%d" % (IF_ADMIN, idx), "i", "1" if enabled else "2")
        return {"name": name, "enabled": bool(enabled), "volatile": True}

    def set_desc(self, name, desc):
        self._exiger_ecriture()
        d = (desc or "").strip()
        idx = self._par_nom(name)["ifindex"]
        # En hexadécimal : un accent ou une apostrophe passent tels quels, sans dépendre de la
        # façon dont snmpset interpréterait la chaîne.
        if d:
            self._set("%s.%d" % (IF_ALIAS, idx), "x", d.encode("utf-8").hex())
        else:
            self._set("%s.%d" % (IF_ALIAS, idx), "s", "")
        return {"name": name, "desc": d, "volatile": True}

    def set_poe(self, name, enabled):
        self._exiger_ecriture()
        suffixe = next((sfx for sfx, nom in self._poe_index() if nom == name), None)
        if suffixe is None:
            raise DriverError("pas de PoE sur %s (absent de POWER-ETHERNET-MIB)." % name)
        self._set("%s.%s" % (PETH_ADMIN, suffixe), "i", "1" if enabled else "2")
        return {"name": name, "enabled": bool(enabled), "volatile": True}

    # ── Hors de portée du SNMP générique : refusé, et dit tel ────────────────
    def _lecture_seule(self, *a, **k):
        raise DriverError("Hors de portée du pilote SNMP générique : ce réglage se fait sur "
                          "l'équipement, ou par un pilote dédié à sa marque.")

    set_vlan = set_speed = set_port_ptp = set_port_ptp_cfg = _lecture_seule
    set_mgmt_address = apply_template = run_cli = clear_counters = _lecture_seule
    save_running_config = fetch_startup_config = _lecture_seule

    def get_clock(self):
        return {"supported": False}


def snmp_joignable(sw, timeout_s=1, essais=2):
    """Joignabilité d'un agent SNMP. Un test de connexion TCP n'a aucun sens ici : SNMP est
    en UDP, sans poignée de main — seule une vraie requête (sysUpTime) dit si l'agent vit."""
    try:
        d = SnmpDriver(sw)
        rows = d._run("snmpget", [SYS_UPTIME], timeout_s=timeout_s, essais=essais, budget=8)
        return bool(rows)
    except DriverError:
        return False
