#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""
Pilote « Cisco Catalyst » (IOS / IOS-XE) de l'outil Pilotage de switch — transport `ios_ssh`.

POURQUOI LA CLI ET PAS UNE API. Les trois autres pilotes parlent HTTP à une API
(NX-API, REST RouterOS, blob SwOS). Le Catalyst n'en offre aucune qui couvre le parc :
RESTCONF n'existe qu'à partir d'IOS-XE 16 et seulement sur les Catalyst 9000, et il faut
l'ACTIVER — c'est-à-dire écrire dans la configuration d'un équipement de production avant
d'avoir pu le lire une seule fois. Un 2960 n'en aura jamais. La CLI, elle, est là partout et
depuis toujours, et un switch administrable a déjà SSH ouvert : le pilote n'exige donc rien
de nouveau sur l'équipement, ce qui est la condition pour qu'on puisse le brancher sur le
parc existant sans y toucher.

Le prix est le parsage de texte. Il est payé de deux façons : les sorties standard passent par
les gabarits TextFSM de `ntc-templates` (livrés avec netmiko, donc déjà dans l'image) plutôt
que par des expressions régulières maison, et tout ce qui n'a pas de gabarit est parsé ici,
avec dégradation EN SILENCE — une rubrique illisible disparaît de la fiche, elle ne fait pas
tomber la liste des ports.

LE NOM DES INTERFACES, le piège propre à IOS. Une même interface porte deux noms selon la
commande : `show interfaces status` abrège (« Gi1/0/1 », « Te1/1/1 »), la configuration
développe (« GigabitEthernet1/0/1 »). On ne peut donc pas croiser les deux lectures sans
canoniser. Plutôt qu'une table d'abréviations à maintenir (Tw = TwoGigabit, Twe =
TwentyFiveGig… elle serait fausse au prochain modèle), on APPREND les noms longs de la
configuration et on y rattache les lignes abrégées : c'est la définition même d'une
abréviation IOS — mêmes lettres en tête, même suffixe numérique.

NUMÉROTATION ET FACE AVANT. IOS repart à 1 à chaque famille (« Gi1/0/1…48 » puis
« Te1/1/1…8 »), exactement comme RouterOS (« ether1…24 » puis « sfp-sfpplus1…4 »). On suit
donc la même convention que le pilote RouterOS : les ports sont rendus dans l'ordre physique,
le drapeau `uplink` sépare les deux plans, et c'est l'interface qui les range. ⚠ Une pile de
plusieurs châssis produit deux ports de même numéro (Gi1/0/1 et Gi2/0/1) : la face avant en
superposera un sur l'autre, limite déjà présente sur les autres pilotes.
"""
import re
import threading
import time

try:
    from netmiko import ConnectHandler
    from netmiko.exceptions import (NetmikoAuthenticationException,
                                    NetmikoTimeoutException, NetmikoBaseException)
except ImportError:                       # pas de netmiko → pilote inutilisable, dit clairement
    ConnectHandler = None

    class NetmikoBaseException(Exception):
        pass

    class NetmikoAuthenticationException(NetmikoBaseException):
        pass

    class NetmikoTimeoutException(NetmikoBaseException):
        pass

from common import *


IOS_COMMANDS = ["configure terminal", "ip ssh version 2", "line vty 0 15",
                " transport input ssh", " login local", "end"]
IOS_HINT = ("La session SSH n'aboutit pas. Vérifiez que SSH est ouvert sur le switch et que "
            "le compte est local et de privilège 15 (sinon renseignez l'« enable secret ») :")

# ── Sessions SSH mutualisées ────────────────────────────────────────────────
# Ouvrir une session SSH coûte 2 à 4 secondes — là où un appel NX-API en coûte 0,05. Une
# session par commande rendrait l'outil inutilisable : la fiche d'un switch en enchaîne une
# demi-douzaine. On garde donc la session ouverte entre deux appels, et on la referme après
# un temps d'inactivité (un switch a peu de lignes vty : les monopoliser priverait l'exploitant
# de sa propre console).
#
# Le verrou par switch n'est pas une précaution de style : netmiko lit un flux, deux threads
# qui écrivent dans la même session se volent leurs réponses — l'actualisation de fond et un
# clic de l'exploitant arrivent précisément en même temps. Il est RÉENTRANT pour qu'une méthode
# publique puisse en appeler une autre sans se bloquer elle-même.
_SSH = {}
_SSH_REG = threading.Lock()
_SSH_IDLE = 240.0

# Ce qui coûte cher en CLI et change rarement, gardé plus longtemps qu'en NX-API :
#  - le STATIQUE (modèle, capacités des ports, PoE/PTP) : une heure — sur une pile de cinq
#    C9200L, `show interfaces capabilities` fait ~6 000 lignes ; le bouton ↻ le relit ;
#  - la CONFIGURATION des interfaces : une minute, et oubliée à CHAQUE écriture de l'outil.
#    Le rafraîchissement de 10 s ne relit alors que l'état (`show interfaces status`) et la
#    pile (`show switch detail`), deux sorties courtes.
_STATIC_TTL_CLI = 3600.0
_CFG = {}
_CFG_TTL = 60.0


def _cfg_oublier(sid):
    _CFG.pop(sid, None)


def _ssh_entry(sid):
    with _SSH_REG:
        ent = _SSH.get(sid)
        if ent is None:
            ent = {"conn": None, "ts": 0.0, "lock": threading.RLock()}
            _SSH[sid] = ent
        return ent


def _ssh_drop(sid):
    """Ferme et oublie la session d'un switch (changement d'identifiants, d'adresse, arrêt)."""
    ent = _SSH.get(sid)
    if not ent:
        return
    with ent["lock"]:
        conn, ent["conn"] = ent.get("conn"), None
        if conn is not None:
            try:
                conn.disconnect()
            except Exception:
                pass


class CatalystDriver:
    """Cisco Catalyst (IOS / IOS-XE) par la CLI en SSH. Rien à activer sur l'équipement."""

    VENDOR = "cisco_ios"
    DEVICE_TYPE = "cisco_ios"       # type netmiko ; une sous-classe (Netgear) le remplace
    CAPS = ["ports", "admin", "vlan", "desc", "speed", "poe", "clock", "config_cli",
            "lldp", "fdb", "counters", "transceiver", "save_startup", "ptp"]

    def capabilities(self):
        return list(self.CAPS)

    def __init__(self, sw):
        if ConnectHandler is None:
            raise DriverError("module 'netmiko' absent dans l'image")
        self.sw = sw
        self.sid = sw.get("id") or (sw.get("host") or "")
        self.host = (sw.get("host") or "").strip()
        if not self.host:
            raise DriverError("adresse du switch non renseignée.")
        self.port = int(sw.get("port") or sw.get("ssh_port") or 22)
        self.user = sw.get("username") or ""
        self.password = sw.get("password") or ""
        # L'« enable secret » n'est demandé que s'il diffère : un compte de privilège 15 arrive
        # déjà en mode privilégié, et le secret vaut le plus souvent le mot de passe du compte.
        self.secret = sw.get("secret") or self.password

    # ── Session et envoi de commandes ───────────────────────────────────────
    def _open(self):
        try:
            conn = ConnectHandler(device_type=self.DEVICE_TYPE, host=self.host, port=self.port,
                                  username=self.user, password=self.password,
                                  secret=self.secret, fast_cli=False,
                                  conn_timeout=10, banner_timeout=15, auth_timeout=20)
        except NetmikoAuthenticationException:
            raise DriverError("Authentification SSH refusée — vérifiez l'identifiant / le mot de passe.")
        except NetmikoTimeoutException:
            raise DriverError("Délai dépassé : %s:%d ne répond pas en SSH." % (self.host, self.port),
                              hint=IOS_HINT, commands=IOS_COMMANDS)
        except (NetmikoBaseException, OSError) as e:
            raise DriverError("Connexion SSH impossible : %s" % e, hint=IOS_HINT, commands=IOS_COMMANDS)
        # Mode privilégié : sans lui, `show running-config` est refusé et tout le reste serait
        # faux par omission. Un échec ici ne doit pas pour autant fermer la porte — un compte
        # restreint lit déjà `show interfaces status`, et la fiche vaut mieux que rien ; c'est
        # l'ÉCRITURE qui refusera, avec un message qui dit pourquoi.
        try:
            if not conn.check_enable_mode():
                conn.enable()
        except Exception:
            pass
        return conn

    class _Session:
        """`with drv._session() as c:` — session verrouillée, réouverte si elle est tombée."""

        def __init__(self, drv):
            self.drv, self.ent, self.conn = drv, _ssh_entry(drv.sid), None

        def __enter__(self):
            self.ent["lock"].acquire()
            try:
                conn = self.ent.get("conn")
                if conn is not None:
                    trop_vieille = (time.time() - self.ent["ts"]) > _SSH_IDLE
                    vivante = False
                    if not trop_vieille:
                        try:
                            vivante = bool(conn.is_alive())
                        except Exception:
                            vivante = False
                    if not vivante:
                        try:
                            conn.disconnect()
                        except Exception:
                            pass
                        conn = self.ent["conn"] = None
                if conn is None:
                    conn = self.ent["conn"] = self.drv._open()
                self.conn = conn
                return conn
            except BaseException:
                self.ent["lock"].release()
                raise

        def __exit__(self, exc_type, exc, tb):
            self.ent["ts"] = time.time()
            # Une erreur de TRANSPORT laisse la session dans un état inconnu (réponse
            # partiellement lue) : la garder contaminerait l'appel suivant. Une erreur de
            # COMMANDE (DriverError) ne salit rien — la session reste bonne.
            if exc_type is not None and not issubclass(exc_type, DriverError):
                try:
                    self.conn.disconnect()
                except Exception:
                    pass
                self.ent["conn"] = None
            self.ent["lock"].release()
            return False

    def _session(self):
        return self._Session(self)

    @staticmethod
    def _erreur_cli(txt):
        """Message d'erreur IOS d'une sortie, ou vide. IOS répond en DÉBUT DE LIGNE
        (« % Invalid input detected… », « % Incomplete command. ») : ancrer sur le début de
        ligne évite de prendre un pourcentage de charge pour une erreur."""
        for ligne in (txt or "").splitlines():
            if ligne.startswith("%"):
                m = ligne.strip().lstrip("%").strip()
                if m:
                    return m
        return ""

    def _show(self, conn, cmd, read_timeout=30, textfsm=False, strict=True):
        """Une commande d'affichage. `strict=False` rend "" sur refus (sonde de capacité)."""
        try:
            out = conn.send_command(cmd, use_textfsm=textfsm, read_timeout=read_timeout)
        except NetmikoBaseException as e:
            raise DriverError("SSH : %s" % e)
        if textfsm:
            # TextFSM rend du texte quand AUCUN gabarit ne correspond (sortie inattendue,
            # version d'IOS exotique) : on ne doit pas livrer cette chaîne comme une liste de
            # lignes, l'appelant itérerait sur des caractères.
            if not isinstance(out, list):
                if strict:
                    msg = self._erreur_cli(out if isinstance(out, str) else "")
                    if msg:
                        raise DriverError(msg)
                return []
            return out
        msg = self._erreur_cli(out)
        if msg:
            if strict:
                raise DriverError(msg)
            return ""
        return out

    def _config(self, conn, lines, read_timeout=60):
        """Bloc de configuration (`configure terminal` … `end`) — géré par netmiko.
        Oublie la configuration en cache : la prochaine lecture doit montrer l'écriture."""
        _cfg_oublier(self.sid)
        if not conn.check_enable_mode():
            try:
                conn.enable()
            except Exception:
                raise DriverError("Mode privilégié refusé : écrire exige le privilège 15 "
                                  "(ou l'« enable secret » de l'équipement).")
        try:
            out = conn.send_config_set(lines, read_timeout=read_timeout)
        except NetmikoBaseException as e:
            raise DriverError("SSH : %s" % e)
        msg = self._erreur_cli(out)
        if msg:
            raise DriverError(msg)
        return out

    # ── Noms d'interface : abrégé ↔ long ────────────────────────────────────
    @staticmethod
    def _decoupe(nom):
        """(lettres, suffixe numérique) d'un nom d'interface. ('Gi', '1/0/1')."""
        m = re.match(r"^([A-Za-z\-]+)([\d/.:]*)$", (nom or "").strip())
        return (m.group(1), m.group(2)) if m else ((nom or "").strip(), "")

    @classmethod
    def _canonise(cls, nom, longs):
        """Nom long correspondant à `nom` (éventuellement abrégé), ou `nom` tel quel.
        Une abréviation IOS, c'est le début des lettres et le suffixe numérique intact."""
        nom = (nom or "").strip()
        if nom in longs:
            return nom
        tete, queue = cls._decoupe(nom)
        if not tete:
            return nom
        t = tete.lower()
        for long in longs:
            lt, lq = cls._decoupe(long)
            if lq == queue and lt.lower().startswith(t):
                return long
        return nom

    _LOGIQUES = ("vlan", "port-channel", "loopback", "tunnel", "null", "nve",
                 "appgigabitethernet", "bluetooth", "virtualportgroup", "group-async")

    @classmethod
    def _physique(cls, nom):
        """Un port physique, par opposition aux interfaces logiques (SVI, agrégats, tunnels).
        Le port d'administration hors bande (« GigabitEthernet0/0 ») en EST un : il existe sur
        la face arrière et l'exploitant a le droit de le voir."""
        t = cls._decoupe(nom)[0].lower()
        # Dans les DEUX sens : « Vlan10 » commence par « vlan », mais l'abrégé « Vl10 » de
        # `show interfaces status` est le DÉBUT de « vlan » — et c'est une SVI, pas un port.
        return bool(nom) and not any(t.startswith(x) or (len(t) >= 2 and x.startswith(t))
                                     for x in cls._LOGIQUES)

    @staticmethod
    def _rang(nom):
        """Clé de tri physique : (module, port) lus dans le suffixe « pile/module/port ».
        Un suffixe à deux nombres (« Gi0/1 » d'un 2960) vaut (0, port)."""
        n = [int(x) for x in re.findall(r"\d+", nom or "")]
        if len(n) >= 3:
            return (n[0], n[1], n[2])
        if len(n) == 2:
            return (0, n[0], n[1])
        return (0, 0, n[0] if n else 0)

    @staticmethod
    def _famille_rapide(nom):
        """Vrai si la famille du nom est à 10 Gb/s ou au-delà (donc une cage optique)."""
        t = (nom or "").lower()
        return t.startswith(("tengigabit", "te", "twentyfivegig", "twe", "fortygigabit", "fo",
                             "hundredgig", "hu", "twohundredgig", "fourhundredgig"))

    @staticmethod
    def _media(type_colonne):
        """'sfp' ou 'copper' d'après la colonne Type de `show interfaces status`.
        Une cage VIDE répond « unknown » ou « Not Present » : c'est de l'optique sans module,
        pas du cuivre — la ranger en cuivre afficherait un port d'uplink dans le plan d'accès."""
        t = (type_colonne or "").lower()
        if any(x in t for x in ("base-tx", "basetx", "base-t", "baset", "10/100", "1000baset")):
            return "copper"
        if any(x in t for x in ("sfp", "qsfp", "base-sr", "base-lr", "base-lx", "base-sx",
                                "base-er", "base-zr", "unknown", "not present", "none",
                                "no transceiver", "twinax", "cu1m", "cu3m", "cu5m")):
            return "sfp"
        return "copper"

    @staticmethod
    def _speed_label(mbps):
        try:
            v = int(mbps)
        except (TypeError, ValueError):
            return str(mbps)
        return f"{v // 1000} Gb/s" if v >= 1000 and v % 1000 == 0 else f"{v} Mb/s"

    # ── Identité ────────────────────────────────────────────────────────────
    def _version(self, conn):
        """(modèle, version) — `show version`. Le modèle est le premier matériel listé ;
        sur une pile, c'est celui du maître, ce qui est le modèle du châssis rendu."""
        rows = self._show(conn, "show version", textfsm=True, strict=False)
        if not rows:
            return "", ""
        r = rows[0]
        hw = r.get("hardware") or []
        model = (hw[0] if isinstance(hw, list) and hw else (hw or "")) or ""
        ver = r.get("version") or ""
        return str(model).strip(), ("IOS " + ver if ver else "")

    # ── Pile (stack) ────────────────────────────────────────────────────────
    # Une pile Catalyst est UN équipement administré, mais plusieurs châssis : chaque port porte
    # en tête le numéro de son membre (« Gi3/0/12 » = port 12 du switch 3). Relevé sur une pile
    # client de 5 × C9200L-48T-4X : 260 ports rendus sur UNE face avant, numéros superposés.
    # Deux sources : `show switch detail` (rôle, état, priorité, anneau de pile — change à chaque
    # bascule, donc relu à chaque lecture) et `show version` (modèle et série de chaque membre —
    # statiques, mis en cache).
    @staticmethod
    def _lire_pile(txt):
        """`show switch detail` → {membre: {role, mac, priority, hw, state, active, stack_ports,
        neighbors}}. Les deux tableaux (membres, puis « Stack Port Status ») sont lus par leurs
        lignes ; une ligne qui ne ressemble à rien est ignorée, jamais devinée."""
        membres, section = {}, "membres"
        for ligne in (txt or "").splitlines():
            if "Stack Port Status" in ligne:
                section = "anneau"
                continue
            if section == "membres":
                m = re.match(r"^\s*(\*?)\s*(\d+)\s+(Active|Standby|Member|Master|Slave)\s+"
                             r"([0-9a-fA-F.]+)\s+(\d+)\s+(\S+)\s+(.+?)\s*$", ligne)
                if m:
                    membres[int(m.group(2))] = {
                        "member": int(m.group(2)), "role": m.group(3), "mac": m.group(4),
                        "priority": int(m.group(5)), "hw": m.group(6), "state": m.group(7),
                        "active": m.group(1) == "*" or m.group(3) in ("Active", "Master"),
                        "stack_ports": [], "neighbors": []}
            else:
                m = re.match(r"^\s*(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*$", ligne)
                if m and int(m.group(1)) in membres:
                    k = membres[int(m.group(1))]
                    k["stack_ports"] = [m.group(2), m.group(3)]
                    k["neighbors"] = [m.group(4), m.group(5)]
        return membres

    @staticmethod
    def _lire_membres_version(txt):
        """`show version` → {membre: {model, ports, serial}}.

        Le tableau « Switch Ports Model » donne le modèle de chacun ; les numéros de série sont
        dans des blocs « Switch 0N », SAUF celui du membre actif, qui est en tête de sortie sans
        titre. Lire les séries dans l'ordre d'apparition (comme le fait le gabarit TextFSM)
        attribuerait celle de l'actif au n°1 — faux dès que l'actif n'est plus le n°1."""
        out, actif, cur = {}, None, None
        serie_tete = None
        for ligne in (txt or "").splitlines():
            m = re.match(r"^\s*(\*?)\s+(\d+)\s+(\d+)\s+(\S+)\s+\S+\s+\S+\s+\S+\s*$", ligne)
            if m and re.match(r"^[A-Z0-9][\w-]+$", m.group(4)):
                n = int(m.group(2))
                out.setdefault(n, {})
                out[n].update(model=m.group(4), ports=int(m.group(3)))
                if m.group(1) == "*":
                    actif = n
                continue
            m = re.match(r"^Switch\s+0*(\d+)\s*$", ligne.strip())
            if m:
                cur = int(m.group(1))
                out.setdefault(cur, {})
                continue
            m = re.match(r"^System Serial Number\s*:\s*(\S+)", ligne.strip())
            if m:
                if cur is None:
                    serie_tete = m.group(1)
                else:
                    out[cur]["serial"] = m.group(1)
        if actif is not None and serie_tete:
            out.setdefault(actif, {})["serial"] = serie_tete
        return out

    def _pile(self, conn, static):
        """Membres de la pile, ordonnés, ou [] pour un switch seul."""
        membres = self._lire_pile(self._show(conn, "show switch detail", read_timeout=30,
                                             strict=False))
        if not membres:
            membres = self._lire_pile(self._show(conn, "show switch", read_timeout=30,
                                                 strict=False))
        for n, info in (static.get("_membres") or {}).items():
            membres.setdefault(n, {"member": n, "role": "", "state": "", "active": False,
                                   "stack_ports": [], "neighbors": []})
            membres[n].update({k: v for k, v in info.items() if v})
        return [membres[n] for n in sorted(membres)] if len(membres) > 1 else []

    def test(self):
        with self._session() as c:
            model, ver = self._version(c)
            if not model and not ver:
                # La session est ouverte mais `show version` n'a rien rendu d'exploitable :
                # on le DIT plutôt que de répondre ok sur un libellé de repli.
                raise DriverError("session SSH ouverte, mais « show version » n'a rien rendu "
                                  "d'exploitable — compte trop restreint ?")
            return {"ok": True, "info": (model + (" · " + ver if ver else "")) or "Cisco IOS"}

    # ── Configuration des interfaces (source de vérité des réglages) ────────
    def _cfg_interfaces(self, conn):
        """{nom long: {desc, shutdown, speed, vlan, trunk, ptp}} lu dans la configuration.

        `show interfaces status` ne dit pas la CONFIGURATION mais l'ÉTAT NÉGOCIÉ : il affiche
        « 1000 » sur un port en auto dont le lien est monté à 1 Gb/s, et tronque la description
        à 18 caractères. Seule la configuration fait foi, et l'absence d'une ligne y VAUT le
        défaut (pas de `speed` = auto, pas de `shutdown` = actif)."""
        ent = _CFG.get(self.sid)
        if ent and time.time() - ent[0] < _CFG_TTL:
            return ent[1]
        txt = self._show(conn, "show running-config | section ^interface",
                         read_timeout=90, strict=False)
        out = self._parse_cfg(txt)
        if out:
            _CFG[self.sid] = (time.time(), out)
        return out

    @staticmethod
    def _parse_cfg(txt):
        out, cur = {}, None
        for ligne in (txt or "").splitlines():
            m = re.match(r"^interface (\S+)", ligne)
            if m:
                cur = m.group(1)
                out[cur] = {"desc": "", "shutdown": False, "speed": None,
                            "vlan": None, "trunk": False, "ptp": False}
                continue
            if cur is None:
                continue
            s = ligne.strip()
            if s.startswith("description "):
                out[cur]["desc"] = s[len("description "):]
            elif s == "shutdown":
                out[cur]["shutdown"] = True
            elif s.startswith("speed ") and s.split()[1] != "auto":
                out[cur]["speed"] = s.split()[1]
            elif s.startswith("switchport access vlan "):
                try:
                    out[cur]["vlan"] = int(s.split()[-1])
                except ValueError:
                    pass
            elif s.startswith("switchport mode trunk"):
                out[cur]["trunk"] = True
            elif s.startswith("ptp enable"):
                out[cur]["ptp"] = True
        return out

    def _speed_caps(self, conn):
        """{nom: [{value, label}]} — les débits que CHAQUE port sait tenir.

        UNE commande pour tout le châssis : la capacité est une propriété du matériel, pas de
        la configuration. Un échec ne doit pas faire tomber la liste des ports — on rend un
        dictionnaire vide et le réglage du débit disparaît de la fiche, ce qui vaut mieux
        qu'une page qui ne s'affiche plus."""
        return self._capacites(conn)[0]

    def _capacites(self, conn):
        """({nom: débits}, {nom: 'sfp'|'copper'}) — une seule lecture de `show interfaces
        capabilities`.

        La ligne « Multiple Media Types » est la déclaration du switch lui-même : rj45 ou sfp,
        que la cage soit vide ou non. Relevé sur la pile client : Te2/1/3, sans colonne Type
        dans `show interfaces status`, y est déclaré « sfp ». Elle prime donc sur toute
        déduction tirée du nom ou du module inséré."""
        txt = self._show(conn, "show interfaces capabilities", read_timeout=60, strict=False)
        caps, medias, cur = {}, {}, None
        for ligne in (txt or "").splitlines():
            nu = ligne.strip()
            if nu and not ligne[:1].isspace() and ":" not in nu:
                cur = nu
            elif cur and nu.startswith("Speed:"):
                vals = [v.strip() for v in nu.split(":", 1)[1].split(",") if v.strip().isdigit()]
                if vals:
                    caps[cur] = [{"value": v, "label": self._speed_label(v)} for v in vals]
            elif cur and nu.startswith("Multiple Media Types:"):
                types = nu.split(":", 1)[1].lower()
                if "sfp" in types:
                    medias[cur] = "sfp"
                elif "rj45" in types:
                    medias[cur] = "copper"
        return caps, medias

    @staticmethod
    def _court(mbps):
        """10000 → « 10G », 2500 → « 2.5G », 100 → « 100M »."""
        if mbps >= 1000:
            g = mbps / 1000
            return ("%g" % g) + "G"
        return "%dM" % mbps

    def _libelles(self, low, high, caps):
        """Légende « petits / grands » d'un modèle que personne n'a encore renseigné.

        Les valeurs par défaut du catalogue (10/25G · 100G) décrivent un Nexus : sur un
        C9200L-48T-4X elles annonçaient du 25G et du 100G là où il y a du 1G cuivre et du 10G
        SFP (relevé sur la pile client). Tant que le modèle porte encore ces défauts, on les
        remplace par ce que le switch déclare : le débit le plus élevé de ses ports d'accès,
        puis de ses uplinks. Un libellé saisi à la main dans le catalogue n'est jamais touché."""
        if low != DEFAULT_LOW_LABEL and high != DEFAULT_HIGH_LABEL:
            return low, high
        acces, montants = [], []
        for nom, opts in (caps or {}).items():
            vmax = max((int(o["value"]) for o in opts if str(o.get("value", "")).isdigit()), default=0)
            if not vmax or not self._physique(nom):
                continue
            (montants if (self._famille_rapide(nom) or self._rang(nom)[1] != 0) else acces).append(vmax)
        if low == DEFAULT_LOW_LABEL and acces:
            low = self._court(max(acces))
        if high == DEFAULT_HIGH_LABEL and montants:
            high = self._court(max(montants))
        return low, high

    def _poe_supported(self, conn):
        return bool(self._show(conn, "show power inline", read_timeout=30, strict=False).strip())

    def _ptp_supported(self, conn):
        return bool(self._show(conn, "show ptp clock", read_timeout=20, strict=False).strip())

    def _static(self, conn, fresh=False):
        sid = self.sid
        now = time.time()
        with _STATIC_LOCK:
            ent = _STATIC.get(sid)
            if ent and not fresh and (now - ent["ts"] < _STATIC_TTL_CLI):
                return ent["data"]
        if fresh:
            _cfg_oublier(sid)
        model, os_ver = self._version(conn)
        _ensure_model(model, self.VENDOR)
        entry = _match_model(model)
        low, high = _group_labels(entry)
        caps, medias = self._capacites(conn)
        low, high = self._libelles(low, high, caps)
        data = {"model": model, "os_version": os_ver, "vendor": self.VENDOR,
                "capabilities": self.capabilities(),
                "model_key": (entry or {}).get("key"),
                "has_image": bool((entry or {}).get("image")),
                "low_label": low, "high_label": high,
                "port_blocks": (entry or {}).get("port_blocks") or [],
                "port_types": (entry or {}).get("port_types") or [],
                "poe_supported": self._poe_supported(conn),
                "ptp_supported": self._ptp_supported(conn),
                "_caps": caps, "_medias": medias,
                "_membres": self._lire_membres_version(
                    self._show(conn, "show version", read_timeout=30, strict=False))}
        with _STATIC_LOCK:
            _STATIC[sid] = {"data": data, "ts": now}
        return data

    def list_ports(self, fresh=False):
        with self._session() as c:
            static = self._static(c, fresh=fresh)
            caps = static.get("_caps") or {}
            cfg = self._cfg_interfaces(c)
            longs = [n for n in cfg if self._physique(n)]
            rows = self._show(c, "show interfaces status", textfsm=True, read_timeout=60)
            vus, ports = set(), []
            for r in rows:
                nom = self._canonise(r.get("port") or "", longs)
                if not self._physique(nom) or nom in vus:
                    continue
                vus.add(nom)
                st = (r.get("status") or "").lower()
                k = cfg.get(nom) or {}
                vlan_brut = (r.get("vlan_id") or "").strip()
                try:
                    vlan = int(vlan_brut)
                except ValueError:
                    vlan = k.get("vlan")
                media = self._media(r.get("type"))
                # Type VIDE : cage sans module, ou module que l'équipement ne décrit pas — relevé
                # sur la pile client (Te2/1/3, Te4/1/4). Sans Type, la famille du nom tranche.
                # Pas avant : un 9300-48UXM a des TenGigabitEthernet CUIVRE, déclarés « …10GBaseTX ».
                if not (r.get("type") or "").strip() and self._famille_rapide(nom):
                    media = "sfp"
                media = (static.get("_medias") or {}).get(nom, media)   # la déclaration du switch prime
                ports.append({
                    "name": nom,
                    # `shutdown` dans la configuration est la vérité ; « disabled » dans l'état
                    # en est la conséquence, et vaut de repli quand la configuration est illisible.
                    "enabled": not (k.get("shutdown") if cfg else st == "disabled"),
                    "link": "up" if st == "connected" else "down",
                    "state": st,
                    "vlan": vlan,
                    "trunk": bool(k.get("trunk")) or vlan_brut == "trunk",
                    "desc": k.get("desc") or (r.get("name") or "").strip(),
                    # « a-1000 » = négocié à 1000 en auto. Le préfixe EXACT, pas les caractères
                    # « a » et « - » : `lstrip` rognait « auto » en « uto ».
                    "speed": re.sub(r"^a-", "", r.get("speed") or ""),
                    "duplex": re.sub(r"^a-", "", r.get("duplex") or ""),
                    "auto_neg": not k.get("speed"),
                    "speed_options": caps.get(nom) or caps.get(r.get("port") or "") or [],
                    "kind": media,
                    "media": (r.get("type") or "").strip(),
                    "uplink": self._famille_rapide(nom) or self._rang(nom)[1] != 0 or media == "sfp",
                    # N° de membre de pile : premier nombre d'un nom à trois niveaux
                    # (pile/module/port). Un nom à deux niveaux (« Gi0/1 » d'un 2960) n'en a pas.
                    "member": self._rang(nom)[0] if len(re.findall(r"\d+", nom)) >= 3 else None,
                })
            ports.sort(key=lambda p: self._rang(p["name"]))
            # Un châssis TOUT optique (Catalyst 9300-24S) verrait chacun de ses ports classé
            # en uplink, et son plan d'accès serait vide. Si personne ne reste en accès, c'est
            # qu'il n'y a pas deux plans : tous les ports sont le plan d'accès.
            if ports and all(p["uplink"] for p in ports):
                for p in ports:
                    p["uplink"] = False
            pile = self._pile(c, static)
            for m in pile:
                m["port_count"] = sum(1 for p in ports if p.get("member") == m["member"])
            out = {k: v for k, v in static.items() if not k.startswith("_")}
            out["ports"] = ports
            out["stack"] = pile
            return out

    def list_vlans(self):
        with self._session() as c:
            rows = self._show(c, "show vlan brief", textfsm=True, read_timeout=30, strict=False)
        out = []
        for r in rows:
            try:
                vid = int(r.get("vlan_id"))
            except (TypeError, ValueError):
                continue
            out.append({"vid": vid, "name": (r.get("vlan_name") or "").strip()})
        return out

    # ── Écritures par port ──────────────────────────────────────────────────
    def set_admin(self, name, enabled):
        with self._session() as c:
            self._config(c, [f"interface {name}", "no shutdown" if enabled else "shutdown"])
        return {"name": name, "enabled": bool(enabled)}

    def set_vlan(self, name, vlan):
        # On pose le VLAN d'accès SANS toucher au mode du port : basculer un trunk en accès
        # au passage couperait tous les autres VLAN qu'il transporte, sans l'avoir demandé.
        with self._session() as c:
            self._config(c, [f"interface {name}", f"switchport access vlan {int(vlan)}"])
        return {"name": name, "vlan": int(vlan)}

    def set_desc(self, name, desc):
        d = (desc or "").strip()
        with self._session() as c:
            self._config(c, [f"interface {name}", f"description {d}" if d else "no description"])
        return {"name": name, "desc": d}

    def set_speed(self, name, auto=True, speed=None):
        """Force le débit d'un port, ou lui rend l'auto-négociation."""
        with self._session() as c:
            if auto:
                self._config(c, [f"interface {name}", "speed auto"])
                return {"name": name, "auto_neg": True, "speed": None}
            caps = (self._static(c).get("_caps") or {})
            valides = [o["value"] for o in (caps.get(name) or [])]
            if valides and str(speed) not in valides:
                raise DriverError(f"débit non pris en charge par {name} : {speed}")
            self._config(c, [f"interface {name}", f"speed {int(speed)}"])
        return {"name": name, "auto_neg": False, "speed": str(speed)}

    def get_port_config(self, name):
        with self._session() as c:
            return self._show(c, f"show running-config interface {name}", read_timeout=30)

    # ── Adresse d'administration ────────────────────────────────────────────
    def set_mgmt_address(self, address, prefix, gateway=None):
        """Change l'adresse d'administration, et la route par défaut.

        On REFUSE de deviner l'interface : `show ip interface brief` doit montrer l'adresse
        actuelle, et c'est celle-là qu'on modifie. La ROUTE part AVANT l'adresse, parce que la
        session meurt à l'instant où l'adresse change — l'ordre inverse laisserait l'équipement
        sans chemin de retour."""
        courante = (self.sw.get("host") or "").strip()
        with self._session() as c:
            rows = self._show(c, "show ip interface brief", textfsm=True, read_timeout=30,
                              strict=False)
            iface = next((r.get("interface") for r in rows
                          if (r.get("ip_address") or "").strip() == courante), None)
            if not iface:
                raise DriverError("aucune interface ne porte %s (show ip interface brief) — "
                                  "refus de choisir à sa place." % courante)
            masque = _masque_de(prefix)
            cmds = []
            if gateway:
                cmds.append("ip route 0.0.0.0 0.0.0.0 %s" % gateway)
            cmds += ["interface %s" % iface, "ip address %s %s" % (address, masque)]
            try:
                self._config(c, cmds)
            except DriverError:
                pass          # ATTENDU : la réponse ne revient pas, la session tombe avec l'adresse
        _ssh_drop(self.sid)   # la session pointe une adresse qui n'existe plus
        return {"address": address, "prefix": int(prefix), "gateway": gateway,
                "interface": iface, "vrf": None}

    # ── CLI, configuration, compteurs ───────────────────────────────────────
    def run_cli(self, lines, timeout=30):
        """Commandes brutes en une session ; sortie annotée (`# <cmd>` puis la réponse).

        Les lignes de CONFIGURATION sont reconnues et envoyées comme telles : taper
        « configure terminal » dans l'onglet CLI doit faire ce qu'il dit, pas échouer parce que
        le pilote aurait décidé que seules les commandes d'affichage ont droit de cité."""
        if not lines:
            return ""
        out = []
        with self._session() as c:
            i = 0
            while i < len(lines):
                cmd = (lines[i] or "").strip()
                if not cmd:
                    i += 1
                    continue
                if re.match(r"^conf(igure)?(\s+t(erminal)?)?$", cmd, re.I):
                    bloc = []
                    i += 1
                    while i < len(lines) and not re.match(r"^end$", (lines[i] or "").strip(), re.I):
                        bloc.append(lines[i])
                        i += 1
                    i += 1                                   # consomme le « end »
                    out.append("# " + cmd + "\n" + (self._config(c, bloc, read_timeout=timeout) or ""))
                    continue
                rep = self._show(c, cmd, read_timeout=timeout).rstrip()
                out.append("# " + cmd + ("\n" + rep if rep else ""))
                i += 1
        return "\n".join(out)

    def fetch_startup_config(self):
        """La startup-config TELLE QU'ELLE EST AVANT d'écrire par-dessus — le seul exemplaire
        de l'ancienne configuration, que `write memory` va justement remplacer."""
        with self._session() as c:
            return self._show(c, "show startup-config", read_timeout=120, strict=False)

    def save_running_config(self):
        """`write memory` plutôt que `copy running-config startup-config` : sur IOS la copie
        POSE UNE QUESTION (« Destination filename [startup-config]? ») et la session attend une
        réponse que personne n'enverra. `write memory` fait la même chose sans rien demander.

        On attend largement : un délai dépassé ne prouve RIEN — l'écriture a pu aboutir côté
        équipement pendant qu'on renonçait à l'écoute, et on rendrait un échec sur un
        enregistrement réussi."""
        with self._session() as c:
            if not c.check_enable_mode():
                try:
                    c.enable()
                except Exception:
                    raise DriverError("Mode privilégié refusé : enregistrer exige le privilège 15.")
            try:
                out = c.send_command("write memory", read_timeout=180,
                                     expect_string=r"[>#]")
            except NetmikoBaseException as e:
                raise DriverError("SSH : %s" % e)
        msg = self._erreur_cli(out)
        if msg:
            raise DriverError(msg)
        return "# write memory\n" + (out or "").rstrip()

    def clear_counters(self, name):
        """`clear counters <if>` — IOS demande une CONFIRMATION. La poser sans la lever
        laisserait la session bloquée sur « [confirm] » et la commande suivante lirait cette
        invite comme sa propre réponse."""
        with self._session() as c:
            try:
                out = c.send_command_timing(f"clear counters {name}", read_timeout=30)
                if "confirm" in (out or "").lower():
                    c.send_command_timing("\n", read_timeout=30)
            except NetmikoBaseException as e:
                raise DriverError("SSH : %s" % e)
        return {"ok": True, "name": name}

    # ── Statistiques et transceiver ─────────────────────────────────────────
    def get_port_stats(self, name):
        """`rate` (débit), `stats` (compteurs), `transceiver` (SFP + DOM).

        ⚠ LE DÉBIT EST UNE MOYENNE SUR 5 MINUTES. C'est le `load-interval` par défaut d'IOS,
        et c'est une différence de NATURE avec les 30 secondes du Nexus : un flux qui vient de
        démarrer n'apparaît ici qu'au bout de plusieurs minutes. L'abaisser (`load-interval
        30`) est une écriture de configuration — à la main de l'exploitant, pas de l'outil."""
        rate, stats = {}, {}
        with self._session() as c:
            rows = self._show(c, f"show interfaces {name}", textfsm=True, read_timeout=30,
                              strict=False)
            r = rows[0] if rows else {}
            bande = 0
            if r:
                def i(k):
                    try:
                        return int(r.get(k) or 0)
                    except (TypeError, ValueError):
                        return 0
                m = re.match(r"(\d+)", str(r.get("bandwidth") or ""))
                bande = int(m.group(1)) * 1000 if m else 0      # « 1000000 Kbit » → bit/s
                rate = {"rx_bps": i("input_rate"), "tx_bps": i("output_rate"),
                        "rx_pps": str(r.get("input_pps") or ""), "tx_pps": str(r.get("output_pps") or ""),
                        "rx_summary": "", "tx_summary": "",
                        "speed": str(r.get("speed") or ""), "duplex": str(r.get("duplex") or ""),
                        "state": str(r.get("link_status") or ""),
                        # Les moyennes IOS sont sur 5 min : le dire là où la valeur est lue,
                        # pour qu'une interface ne la présente pas comme un instantané.
                        "window_s": 300}
                stats = {
                    "in": {"pkts": i("input_packets"), "bytes": 0, "ucast": 0, "mcast": 0, "bcast": 0},
                    "out": {"pkts": i("output_packets"), "bytes": 0, "ucast": 0, "mcast": 0, "bcast": 0},
                    "errors": {"in_err": i("input_errors"), "out_err": i("output_errors"),
                               "crc": i("crc"), "giants": i("giants"), "runts": i("runts"),
                               "overrun": i("overrun"), "underrun": 0,
                               "in_disc": 0, "out_disc": i("queue_output_drops"),
                               "deferred": 0},
                    "load": {"rx_pct": round(i("input_rate") / bande * 100) if bande else 0,
                             "tx_pct": round(i("output_rate") / bande * 100) if bande else 0},
                    "reset_cntr": 0, "cleared_since": ""}
            xcvr = self._transceiver(c, name)
        return {"rate": rate, "stats": stats, "transceiver": xcvr}

    # Rubriques DOM reconnues, dans l'ordre où IOS les présente. La clé d'identification est
    # l'UNITÉ en tête de la colonne — le libellé, lui, change d'une version à l'autre.
    _DOM_BLOCS = [("temperature", "Température", "°C", ("celsius",)),
                  ("voltage", "Tension", "V", ("volts",)),
                  ("current", "Courant", "mA", ("milliamperes", "ma)")),
                  ("tx_pwr", "Puissance Tx", "dBm", ("dbm",)),
                  ("rx_pwr", "Puissance Rx", "dBm", ("dbm",))]

    def _transceiver(self, conn, name):
        """SFP présent, identité (via `show inventory`) et mesures DOM avec seuils.

        ⚠ Parsage de colonnes : le DOM n'a pas de gabarit TextFSM et la mise en page de
        `show interfaces … transceiver detail` varie selon la plateforme. À la moindre
        incertitude on rend `present` sans mesures plutôt qu'une valeur inventée — un chiffre
        faux sur une puissance optique enverrait chercher une panne là où il n'y en a pas."""
        txt = self._show(conn, f"show interfaces {name} transceiver detail",
                         read_timeout=30, strict=False)
        if not (txt or "").strip():
            txt = self._show(conn, f"show interfaces {name} transceiver", read_timeout=30,
                             strict=False)
        if not (txt or "").strip() or "not present" in txt.lower():
            return {"present": False}
        xcvr = {"present": True}
        ident = self._inventaire(conn, name)
        xcvr.update(ident)
        dom, bloc_dbm = [], 0
        attendu = None
        for ligne in txt.splitlines():
            bas = ligne.lower()
            if "(" in bas and ")" in bas:
                for cle, label, unite, marqueurs in self._DOM_BLOCS:
                    if any(mk in bas for mk in marqueurs) and ("port" in bas or "threshold" in bas):
                        if unite == "dBm":
                            bloc_dbm += 1
                            cle, label = ("tx_pwr", "Puissance Tx") if bloc_dbm == 1 else ("rx_pwr", "Puissance Rx")
                        attendu = (cle, label, unite)
                        break
            if attendu is None:
                continue
            champs = ligne.split()
            if len(champs) < 2:
                continue
            tete = self._decoupe(champs[0])
            if not tete[1] or not self._canonise(champs[0], [name]) == name:
                continue
            nombres = []
            for v in champs[1:]:
                try:
                    nombres.append(float(v))
                except ValueError:
                    nombres = []
                    break
            if not nombres:
                continue
            cle, label, unite = attendu
            mesure = {"key": cle, "label": label, "value": nombres[0], "unit": unite,
                      "alrm_hi": None, "warn_hi": None, "warn_lo": None, "alrm_lo": None,
                      "status": "ok"}
            if len(nombres) >= 5:       # valeur + 4 seuils : alarme haute, alerte haute, basse, basse
                mesure.update(alrm_hi=nombres[1], warn_hi=nombres[2],
                              warn_lo=nombres[3], alrm_lo=nombres[4])
                v, ah, wh, wl, al = nombres[0], nombres[1], nombres[2], nombres[3], nombres[4]
                if v >= ah or v <= al:
                    mesure["status"] = "alarm"
                elif v >= wh or v <= wl:
                    mesure["status"] = "warn"
            dom.append(mesure)
            attendu = None
        if dom:
            xcvr["dom"] = dom
        return xcvr

    def _inventaire(self, conn, name):
        """{type, vendor, part, serial} du module optique, lus dans `show inventory`.
        IOS y nomme l'emplacement par le nom ABRÉGÉ du port — d'où la canonisation."""
        txt = self._show(conn, "show inventory", read_timeout=45, strict=False)
        bloc, trouve = None, {}
        for ligne in (txt or "").splitlines():
            m = re.search(r'NAME:\s*"([^"]+)".*?DESCR:\s*"([^"]*)"', ligne)
            if m:
                bloc = (m.group(1).strip(), m.group(2).strip())
                continue
            if bloc and self._canonise(bloc[0], [name]) == name:
                p = re.search(r"PID:\s*(\S*)", ligne)
                s = re.search(r"SN:\s*(\S*)", ligne)
                trouve = {"type": bloc[1], "part": (p.group(1) if p else "").strip(","),
                          "serial": (s.group(1) if s else ""), "vendor": "Cisco"}
                break
        return trouve

    # ── PoE — la fonction où un Catalyst se distingue d'un Nexus ────────────
    def get_poe(self):
        with self._session() as c:
            if not self._poe_supported(c):
                return {"supported": False, "ports": []}
            rows = self._show(c, "show power inline", textfsm=True, read_timeout=30, strict=False)
            # Noms ABRÉGÉS dans `show power inline` : on les rend sous le nom long des ports,
            # sinon la fiche ne raccroche la puissance à aucun port.
            longs = [n for n in self._cfg_interfaces(c) if self._physique(n)]
        ports = []
        for r in rows:
            nom = self._canonise((r.get("interface") or "").strip(), longs)
            if not nom:
                continue
            ports.append({"name": nom,
                          "state": (r.get("operational_status") or "").strip(),
                          "admin": (r.get("admin_status") or "").strip(),
                          "watts": r.get("power"), "max_watts": r.get("max"),
                          "class": (r.get("class") or "").strip(),
                          "device": (r.get("device") or "").strip()})
        return {"supported": True, "ports": ports}

    # ── PTP (Catalyst 9000 ; absent des plateformes plus anciennes) ─────────
    def get_ptp(self):
        with self._session() as c:
            txt = self._show(c, "show ptp clock", read_timeout=20, strict=False)
            if not (txt or "").strip():
                return {"supported": False, "clock": {}, "ports": [],
                        "error": "PTP absent de cette plateforme IOS."}
            horloge = {}
            for ligne in txt.splitlines():
                if ":" not in ligne:
                    continue
                k, v = ligne.split(":", 1)
                horloge[k.strip().lower()] = v.strip()
            brief = self._show(c, "show ptp port", read_timeout=30, strict=False)
            cfg = self._cfg_interfaces(c)
        ports, cur = [], None
        for ligne in (brief or "").splitlines():
            m = re.match(r"^PTP Port Dataset:\s*(\S+)", ligne.strip())
            if m:
                cur = m.group(1)
                ports.append({"name": cur, "role": "—", "enabled": True,
                              "profile": "", "sync": None, "announce": None, "delayreq": None})
                continue
            if ports and re.match(r"^\s*Port state:", ligne):
                ports[-1]["role"] = ligne.split(":", 1)[1].strip().capitalize() or "—"
        if not ports:
            ports = [{"name": n, "role": "—", "enabled": True, "profile": "",
                      "sync": None, "announce": None, "delayreq": None}
                     for n, k in sorted(cfg.items()) if k.get("ptp")]
        return {"supported": True,
                "clock": {"state": horloge.get("clock state") or horloge.get("state") or "—",
                          "type": horloge.get("clock mode") or horloge.get("ptp mode") or "—",
                          "domain": horloge.get("domain") or horloge.get("domain number"),
                          "priority1": horloge.get("priority1"), "priority2": horloge.get("priority2"),
                          "offset_ns": horloge.get("offset from master"),
                          "mpd_ns": horloge.get("mean path delay"),
                          "steps_removed": horloge.get("steps removed"),
                          "local_time": horloge.get("local clock time")},
                "grandmaster": {}, "profiles": ["default", "smpte-2059-2", "aes67"],
                "ports": ports}

    def set_port_ptp(self, name, enabled):
        with self._session() as c:
            self._config(c, [f"interface {name}", "ptp enable" if enabled else "no ptp enable"])
        return {"name": name, "enabled": bool(enabled)}

    def set_port_ptp_cfg(self, name, cfg):
        """Activation + intervalles PTP. IOS n'accepte PAS de nom de profil sur la ligne
        d'intervalle (contrairement à NX-OS) : le profil se choisit au niveau de l'horloge,
        `ptp profile …` en configuration globale. On ne le pousse donc pas ici plutôt que de
        produire une ligne que l'équipement refusera."""
        def iv(cle):
            v = cfg.get(cle)
            if v in (None, ""):
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                raise DriverError(f"Intervalle PTP « {cle} » invalide : « {v} » (entier attendu).")
        cmds = [f"interface {name}"]
        if cfg.get("enabled") is False:
            cmds.append("no ptp enable")
        else:
            if cfg.get("enabled") is True:
                cmds.append("ptp enable")
            if iv("sync") is not None:
                cmds.append(f"ptp sync interval {iv('sync')}")
            if iv("announce") is not None:
                cmds.append(f"ptp announce interval {iv('announce')}")
            if iv("delayreq") is not None:
                cmds.append(f"ptp delay-req interval {iv('delayreq')}")
        with self._session() as c:
            self._config(c, cmds)
        return {"name": name, "ok": True}

    # ── Horloge système ─────────────────────────────────────────────────────
    def get_clock(self):
        out = {"supported": True, "time": "", "timezone": "", "ntp_servers": [],
               "ntp_source": "", "peers": [], "ptp_supported": False}
        with self._session() as c:
            out["time"] = (self._show(c, "show clock", read_timeout=20, strict=False) or "").strip()
            txt = self._show(c, "show running-config | include ^ntp|^clock ",
                             read_timeout=45, strict=False)
            for ln in (txt or "").splitlines():
                s = ln.strip()
                if s.startswith("ntp server "):
                    out["ntp_servers"].append(s[len("ntp server "):].strip())
                elif s.startswith("ntp source "):
                    out["ntp_source"] = s[len("ntp source "):].strip()
                elif s.startswith("clock timezone "):
                    out["timezone"] = s[len("clock timezone "):].strip()
            # `show ntp associations` : « * » devant un pair = celui sur lequel l'horloge est
            # réglée, « + » = candidat retenu. Sans gabarit TextFSM fiable, on lit les colonnes.
            assoc = self._show(c, "show ntp associations", read_timeout=30, strict=False)
            for ln in (assoc or "").splitlines():
                m = re.match(r"^\s*([*+#x\-~ ])\s*~?(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s+(\d+)\s+"
                             r"(\d+)\s+(\d+)\s+(\d+)\s+([\d.]+)", ln)
                if not m:
                    continue
                out["peers"].append({"remote": m.group(2), "local": m.group(3),
                                     "stratum": m.group(4), "poll": m.group(6),
                                     "reach": m.group(7), "delay": m.group(8),
                                     "vrf": "", "synced": m.group(1) == "*"})
            out["ptp_supported"] = self._ptp_supported(c)
        return out

    def preview_clock(self, mode, params):
        return {"commands": build_clock_commands(mode, params, dialecte="ios")}

    def set_clock(self, mode, params):
        cmds = build_clock_commands(mode, params, dialecte="ios")
        if not cmds:
            return {"ok": True, "commands": [], "output": ""}
        return {"ok": True, "commands": cmds, "output": self.run_cli(cmds)}

    # ── Gabarit de configuration ────────────────────────────────────────────
    def apply_template(self, tpl, include_l3):
        site = _site_of(self.sw)
        vlans = _resolve_vlans(tpl, site)
        cmds = []
        if include_l3 and vlans:
            cmds.append("ip routing")
        for v in vlans:
            cmds += [f"vlan {v['id']}", f"name {v['name']}", "exit"]
        if include_l3:
            for v in vlans:
                if not v.get("cidr"):
                    continue
                masque = _masque_de(int((tpl.get("mask") or 24)))
                cmds += [f"interface Vlan{v['id']}", f"ip address {v['gw']} {masque}",
                         "no shutdown", "exit"]
        raw = (tpl.get("raw_cli") or {}).get("cisco_ios") or ""
        if raw.strip():
            cmds += _subst(raw, site).splitlines()
        with self._session() as c:
            self._config(c, cmds, read_timeout=120)
        return {"ok": True, "applied": len(vlans)}

    # ── Voisinage et table d'@MAC ───────────────────────────────────────────
    def discover_neighbors(self):
        with self._session() as c:
            rows = self._show(c, "show lldp neighbors detail", textfsm=True, read_timeout=45,
                              strict=False)
            out = [{"local_port": (r.get("local_interface") or "").strip(),
                    "name": (r.get("neighbor_name") or "").strip(),
                    "ip": (r.get("mgmt_address") or "").strip(),
                    "mac": self._mac_colon(r.get("mac_address") or r.get("chassis_id") or ""),
                    "remote_port": (r.get("neighbor_port_id") or r.get("neighbor_interface") or "").strip()}
                   for r in rows]
            out = [v for v in out if v["name"] or v["remote_port"]]
            if out:
                return out
            # CDP en second : souvent actif par défaut là où LLDP n'a jamais été activé.
            rows = self._show(c, "show cdp neighbors detail", textfsm=True, read_timeout=45,
                              strict=False)
        return [{"local_port": (r.get("local_interface") or "").strip(),
                 "name": re.sub(r"\(.*\)$", "", r.get("neighbor_name") or "").strip(),
                 "ip": (r.get("mgmt_address") or "").strip(), "mac": "",
                 "remote_port": (r.get("neighbor_interface") or "").strip()} for r in rows]

    def mac_table(self):
        with self._session() as c:
            rows = self._show(c, "show mac address-table", textfsm=True, read_timeout=60,
                              strict=False)
        out = []
        for r in rows:
            mac = self._mac_colon(r.get("destination_address") or "")
            if not mac:
                continue
            ports = r.get("destination_port") or []
            if not isinstance(ports, list):
                ports = [ports]
            for p in ports:
                p = (p or "").strip()
                if not p or p.lower() in ("cpu", "drop", "switch"):
                    continue
                out.append({"mac": mac, "port": p, "vlan": r.get("vlan_id"),
                            "dynamic": (r.get("type") or "").lower().startswith("dynamic")})
        return out

    @staticmethod
    def _mac_colon(s):
        h = "".join(ch for ch in (s or "") if ch in "0123456789abcdefABCDEF").lower()
        return ":".join(h[i:i + 2] for i in range(0, 12, 2)) if len(h) == 12 else (s or "").lower()

    def port_rates(self, names):
        """Débits de plusieurs ports. UNE lecture pour tout le châssis : 54 `show interfaces
        <if>` prendraient une minute, `show interfaces` en prend une seconde.

        ⚠ Comme get_port_stats : moyenne IOS sur 5 minutes (load-interval par défaut)."""
        if not names:
            return {}
        with self._session() as c:
            cfg = self._cfg_interfaces(c)
            rows = self._show(c, "show interfaces", textfsm=True, read_timeout=120, strict=False)
        longs = [n for n in cfg if self._physique(n)] or list(names)
        voulus, out = set(names), {}
        for r in rows:
            n = self._canonise((r.get("interface") or "").strip(), longs)
            if n not in voulus:
                continue
            try:
                out[n] = {"rx_bps": int(r.get("input_rate") or 0),
                          "tx_bps": int(r.get("output_rate") or 0)}
            except (TypeError, ValueError):
                out[n] = {"rx_bps": 0, "tx_bps": 0}
        return out
