#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""
Pilote « Netgear » — switchs administrables complets (famille M4xxx, gamme AV M4250 / M4300 /
M4350), transport `netgear_ssh`.

PÉRIMÈTRE. Les Netgear « fully managed » partagent une même ligne de commande (héritée de
FASTPATH, proche de celle de Cisco sans en être), que netmiko connaît sous `netgear_prosafe`.
Les « smart managed » (GS7xx et consorts) n'ont qu'une interface web : ils relèvent du pilote
SNMP générique, pas de celui-ci.

HÉRITAGE. La mécanique SSH (session mutualisée et verrouillée par switch, envoi des commandes,
bloc de configuration, onglet CLI) est celle du pilote Catalyst, et c'est elle seule qu'on
hérite. TOUT ce qui produit une commande ou lit une sortie est redéfini ici — y compris pour
refuser : une méthode IOS héritée par mégarde enverrait une syntaxe Cisco à un Netgear.

PAS DE GABARITS. ntc-templates n'a rien pour Netgear. Les tableaux de ce CLI ont une forme
constante — un ou plusieurs lignes d'en-tête, une ligne de tirets qui découpe les colonnes,
puis les données alignées — et `_tableau` les lit TOUS de la même façon, en nommant chaque
colonne par son en-tête. Les fiches « Clé.......... valeur » le sont par `_fiche`. Un nom de
colonne inattendu laisse sa rubrique vide ; il ne fait pas tomber la liste des ports.

⚠ NON VALIDÉ SUR MATÉRIEL. Écrit d'après la documentation CLI des M4300 / M4250 / M4350 et
éprouvé sur des sorties reconstituées. Les noms de colonnes sont cherchés par mots-clés
justement pour absorber les écarts entre versions de firmware, mais le premier équipement
réel dira ce qui reste à ajuster.
"""
import re
import time

from common import *
from .catalyst import (CatalystDriver, NetmikoBaseException, _CFG, _CFG_TTL, _STATIC_TTL_CLI,
                       _cfg_oublier)


class NetgearDriver(CatalystDriver):
    VENDOR = "netgear"
    DEVICE_TYPE = "netgear_prosafe"
    CAPS = ["ports", "admin", "vlan", "desc", "poe", "config_cli", "lldp", "fdb",
            "counters", "transceiver", "save_startup"]

    # ── Lecture des sorties ─────────────────────────────────────────────────
    @staticmethod
    def _erreur_cli(txt):
        """Erreurs du CLI Netgear : « % Invalid input… » comme IOS, mais aussi des phrases
        entières en début de ligne (« Error! … », « An invalid interface has been used… »)."""
        for ligne in (txt or "").splitlines():
            s = ligne.strip()
            if s.startswith("%") or re.match(r"^(Error[!:]|An invalid|Invalid )", s):
                m = s.lstrip("%").strip()
                if m:
                    return m
        return ""

    @staticmethod
    def _tableau(txt):
        """Tableau à colonnes → [{en-tête normalisé: valeur}].

        La ligne de tirets fait foi pour les bornes : chaque suite de « - » est une colonne,
        qui court jusqu'au début de la suivante. L'en-tête d'une colonne est la réunion des
        lignes d'en-tête au-dessus d'elle (« Link » + « State » → « link state »)."""
        lignes = (txt or "").splitlines()
        i_tirets = next((i for i, l in enumerate(lignes)
                         if l.strip() and set(l.strip()) <= {"-", " "} and "--" in l), None)
        if i_tirets is None:
            return []
        tirets = lignes[i_tirets]
        bornes = [m.start() for m in re.finditer(r"-+", tirets)]
        if not bornes:
            return []
        spans = [(b, bornes[k + 1] if k + 1 < len(bornes) else None) for k, b in enumerate(bornes)]
        entete = []
        for l in lignes[max(0, i_tirets - 3):i_tirets]:
            if not l.strip():
                entete = []                 # une ligne vide sépare un titre de l'en-tête
                continue
            entete.append(l)
        noms = []
        for a, b in spans:
            mots = " ".join((l[a:b] if b else l[a:]).strip() for l in entete)
            noms.append(re.sub(r"\s+", " ", mots).strip().lower())
        out = []
        for l in lignes[i_tirets + 1:]:
            if not l.strip():
                if out:
                    break                   # fin du tableau
                continue
            if set(l.strip()) <= {"-", " "}:
                continue
            ligne = {}
            for (a, b), nom in zip(spans, noms):
                ligne[nom] = (l[a:b] if b else l[a:]).strip()
            out.append(ligne)
        return out

    @staticmethod
    def _col(ligne, *cles):
        """Valeur de la première colonne dont l'en-tête CONTIENT l'un des mots-clés."""
        for c in cles:
            for nom, v in ligne.items():
                if c in nom:
                    return v
        return ""

    @staticmethod
    def _fiche(txt):
        """« Clé.......... valeur » → {clé en minuscules: valeur}."""
        out = {}
        for l in (txt or "").splitlines():
            m = re.match(r"^\s*(.+?)\s*\.{2,}\s*(.*)$", l)
            if m:
                out[m.group(1).strip().lower()] = m.group(2).strip()
        return out

    @staticmethod
    def _mbps(statut):
        """« 1000 Full » → « 1000 », « 10G Full » → « 10000 », « 2.5G » → « 2500 »."""
        m = re.match(r"^\s*([\d.]+)\s*([GM]?)", statut or "", re.I)
        if not m:
            return ""
        v = float(m.group(1))
        return str(int(v * 1000)) if m.group(2).upper() == "G" else str(int(v))

    # ── Noms d'interface ────────────────────────────────────────────────────
    @staticmethod
    def _physique(nom):
        """Port physique : « 0/1 » (autonome) ou « 1/0/1 » (unité de pile). Les interfaces
        logiques ont leur propre numérotation — agrégats « 0/3/1 » ou « lag 1 », routage
        « 0/4/1 » ou « vlan 10 », et en autonome « 3/1 », « 4/1 »."""
        n = (nom or "").strip().lower()
        if not n or re.match(r"^(lag|vlan|tunnel|loopback|ch|po)\b", n):
            return False
        parts = n.split("/")
        if not all(p.isdigit() for p in parts):
            return False
        if len(parts) == 3:
            return parts[0] != "0"
        if len(parts) == 2:
            return int(parts[0]) < 3
        return False

    @staticmethod
    def _rang(nom):
        n = [int(x) for x in re.findall(r"\d+", nom or "")]
        return tuple(n) if n else (0,)

    # ── Identité ────────────────────────────────────────────────────────────
    def _version(self, conn):
        f = self._fiche(self._show(conn, "show hardware", read_timeout=30, strict=False))
        if not f:
            f = self._fiche(self._show(conn, "show version", read_timeout=30, strict=False))
        model = f.get("machine model") or ""
        if not model:
            descr = f.get("system description") or f.get("machine type") or ""
            model = descr.split()[0] if descr else ""
        ver = f.get("software version") or ""
        return model, ("Netgear " + ver if ver else "")

    def test(self):
        with self._session() as c:
            model, ver = self._version(c)
        if not model and not ver:
            raise DriverError("session SSH ouverte, mais « show hardware » n'a rien rendu "
                              "d'exploitable — compte trop restreint ?")
        return {"ok": True, "info": (model + (" · " + ver if ver else "")) or "Netgear"}

    # ── Configuration des interfaces ────────────────────────────────────────
    def _cfg_interfaces(self, conn):
        """{port: {desc, shutdown, pvid, tagged, forced}} depuis `show running-config`.

        Les blocs Netgear se ferment par « exit » ; la description est entre guillemets
        simples ou doubles selon le firmware. Comme ailleurs, une ligne absente VAUT le défaut."""
        ent = _CFG.get(self.sid)              # même règle que le Catalyst : 1 min, oubliée à l'écriture
        if ent and time.time() - ent[0] < _CFG_TTL:
            return ent[1]
        txt = self._show(conn, "show running-config", read_timeout=120, strict=False)
        out = self._parse_cfg(txt)
        if out:
            _CFG[self.sid] = (time.time(), out)
        return out

    def _parse_cfg(self, txt):
        out, cur = {}, None
        for ligne in (txt or "").splitlines():
            s = ligne.strip()
            m = re.match(r"^interface\s+(\S+)$", s)
            if m:
                cur = m.group(1)
                out[cur] = {"desc": "", "shutdown": False, "pvid": None, "tagged": [],
                            "forced": False}
                continue
            if cur is None:
                continue
            if s == "exit":
                cur = None
            elif s.startswith("description "):
                out[cur]["desc"] = s[len("description "):].strip().strip("'\"")
            elif s == "shutdown":
                out[cur]["shutdown"] = True
            elif s.startswith("vlan pvid "):
                try:
                    out[cur]["pvid"] = int(s.split()[-1])
                except ValueError:
                    pass
            elif s.startswith("vlan tagging "):
                out[cur]["tagged"] += self._liste_vlans(s[len("vlan tagging "):])
            elif s == "no auto-negotiate" or s.startswith("speed "):
                out[cur]["forced"] = True
        return out

    @staticmethod
    def _liste_vlans(txt):
        """« 10,20-22 » → [10, 20, 21, 22]."""
        out = []
        for morceau in (txt or "").replace(" ", "").split(","):
            if "-" in morceau:
                a, _, b = morceau.partition("-")
                if a.isdigit() and b.isdigit():
                    out += list(range(int(a), int(b) + 1))
            elif morceau.isdigit():
                out.append(int(morceau))
        return out

    def _static(self, conn, fresh=False):
        now = time.time()
        with _STATIC_LOCK:
            ent = _STATIC.get(self.sid)
            if ent and not fresh and (now - ent["ts"] < _STATIC_TTL_CLI):
                return ent["data"]
        if fresh:
            _cfg_oublier(self.sid)
        model, os_ver = self._version(conn)
        _ensure_model(model, self.VENDOR)
        entry = _match_model(model)
        low, high = _group_labels(entry)
        data = {"model": model, "os_version": os_ver, "vendor": self.VENDOR,
                "capabilities": self.capabilities(),
                "model_key": (entry or {}).get("key"),
                "has_image": bool((entry or {}).get("image")),
                "low_label": low, "high_label": high,
                "port_blocks": (entry or {}).get("port_blocks") or [],
                "port_types": (entry or {}).get("port_types") or [],
                "poe_supported": bool(self._poe_lignes(conn)),
                "ptp_supported": False}
        with _STATIC_LOCK:
            _STATIC[self.sid] = {"data": data, "ts": now}
        return data

    @staticmethod
    def _media(type_colonne, mbps):
        t = (type_colonne or "").lower()
        # « Unknown » / « Not Present » : une cage optique SANS module. Un port cuivre se
        # déclare toujours « Copper » ; le classer en cuivre afficherait une cage vide
        # dans le plan d'accès.
        if any(x in t for x in ("fiber", "fibre", "sfp", "base-sr", "base-lr", "base-lx",
                                "base-sx", "gbase-x", "dac", "twinax", "unknown", "not present")):
            return "sfp"
        if "copper" in t or "base-t" in t or "cuivre" in t:
            return "copper"
        try:
            return "sfp" if int(mbps or 0) >= 10000 else "copper"
        except ValueError:
            return "copper"

    def _etat_ports(self, conn):
        """[{port, link, phys, media, vlan, name}] — `show interfaces status all`, à défaut
        `show port all` (firmwares plus anciens, sans colonne de média)."""
        rows = self._tableau(self._show(conn, "show interfaces status all",
                                        read_timeout=60, strict=False))
        if rows:
            return [{"port": self._col(r, "port", "intf", "interface"),
                     "link": self._col(r, "link state", "link status", "link"),
                     "phys": self._col(r, "physical status"),
                     "media": self._col(r, "media"),
                     "vlan": self._col(r, "vlan"),
                     "name": self._col(r, "name")} for r in rows]
        rows = self._tableau(self._show(conn, "show port all", read_timeout=60, strict=False))
        return [{"port": self._col(r, "intf", "interface", "port"),
                 "link": self._col(r, "link status"),
                 "phys": self._col(r, "physical status"),
                 "media": "", "vlan": "", "name": "",
                 "admin": self._col(r, "admin mode")} for r in rows]

    def list_ports(self, fresh=False):
        with self._session() as c:
            static = self._static(c, fresh=fresh)
            cfg = self._cfg_interfaces(c)
            etat = self._etat_ports(c)
        ports, vus = [], set()
        for r in etat:
            nom = r["port"]
            if not self._physique(nom) or nom in vus:
                continue
            vus.add(nom)
            k = cfg.get(nom) or {}
            mbps = self._mbps(r["phys"])
            vlan = k.get("pvid")
            if vlan is None:
                try:
                    vlan = int(r["vlan"])
                except (TypeError, ValueError):
                    vlan = None
            admin = (r.get("admin") or "").lower()
            ports.append({
                "name": nom,
                "enabled": not (k.get("shutdown") if cfg else admin.startswith("disable")),
                "link": "up" if (r["link"] or "").lower().startswith("up") else "down",
                "vlan": vlan,
                "trunk": len(k.get("tagged") or []) >= 1 or (r["vlan"] or "").lower() == "trunk",
                "desc": k.get("desc") or r["name"],
                "speed": mbps,
                "auto_neg": not k.get("forced"),
                "speed_options": [],
                "kind": self._media(r["media"], mbps),
                "media": r["media"],
                "uplink": False,
            })
        ports.sort(key=lambda p: self._rang(p["name"]))
        for p in ports:
            p["uplink"] = p["kind"] == "sfp"
        if ports and all(p["uplink"] for p in ports):
            for p in ports:
                p["uplink"] = False
        out = {k: v for k, v in static.items() if not k.startswith("_")}
        out["ports"] = ports
        return out

    def list_vlans(self):
        with self._session() as c:
            rows = self._tableau(self._show(c, "show vlan brief", read_timeout=30, strict=False))
        out = []
        for r in rows:
            try:
                vid = int(self._col(r, "vlan id", "vlan"))
            except ValueError:
                continue
            out.append({"vid": vid, "name": self._col(r, "vlan name", "name")})
        return out

    # ── Écritures ───────────────────────────────────────────────────────────
    def set_admin(self, name, enabled):
        with self._session() as c:
            self._config(c, [f"interface {name}", "no shutdown" if enabled else "shutdown", "exit"])
        return {"name": name, "enabled": bool(enabled)}

    def set_desc(self, name, desc):
        # Les guillemets du texte sont retirés : la description est elle-même entre guillemets,
        # et un guillemet orphelin ferait refuser la ligne entière.
        d = (desc or "").strip().replace('"', "").replace("'", "’")
        with self._session() as c:
            self._config(c, [f"interface {name}",
                             f'description "{d}"' if d else "no description", "exit"])
        return {"name": name, "desc": d}

    def set_vlan(self, name, vlan):
        """VLAN d'accès. Sur ce CLI, le PVID seul ne suffit pas : un port reçoit sans étiquette
        sur son PVID mais n'ÉMET sur un VLAN que s'il en est MEMBRE (`vlan participation`).
        On pose donc le PVID, l'appartenance au nouveau VLAN, et on retire l'appartenance à
        l'ANCIEN VLAN d'accès — sinon le port resterait dans les deux.

        Refusé sur un port qui porte des VLAN étiquetés : y changer le PVID, c'est changer le
        VLAN natif d'un trunk, un geste d'une autre nature que celui que propose ce bouton."""
        v = int(vlan)
        with self._session() as c:
            k = self._cfg_interfaces(c).get(name) or {}
            if k.get("tagged"):
                raise DriverError(f"{name} porte des VLAN étiquetés (trunk) : changer son PVID "
                                  "changerait le VLAN natif. À faire sur l'équipement.")
            ancien = k.get("pvid") or 1
            cmds = [f"interface {name}", f"vlan participation include {v}", f"vlan pvid {v}"]
            if ancien != v:
                cmds.append(f"vlan participation exclude {ancien}")
            cmds.append("exit")
            self._config(c, cmds)
        return {"name": name, "vlan": v}

    def get_port_config(self, name):
        with self._session() as c:
            return self._show(c, f"show running-config interface {name}", read_timeout=30)

    def save_running_config(self):
        """`write memory confirm` (via netmiko) : la forme sans question. `write memory` seul
        demande « Are you sure…? (y/n) », et une session qui attend une réponse est une
        session bloquée."""
        with self._session() as c:
            try:
                out = c.save_config()
            except NetmikoBaseException as e:
                raise DriverError("SSH : %s" % e)
        msg = self._erreur_cli(out)
        if msg:
            raise DriverError(msg)
        return "# write memory confirm\n" + (out or "").rstrip()

    def clear_counters(self, name):
        """`clear counters <port>` demande confirmation (y/n) : on la donne, sinon la session
        reste suspendue à la question."""
        with self._session() as c:
            try:
                out = c.send_command_timing(f"clear counters {name}", read_timeout=30)
                if "(y/n)" in (out or "").lower() or "are you sure" in (out or "").lower():
                    c.send_command_timing("y", read_timeout=30)
            except NetmikoBaseException as e:
                raise DriverError("SSH : %s" % e)
        return {"ok": True, "name": name}

    # ── Statistiques ────────────────────────────────────────────────────────
    def _compteurs(self, conn, name):
        return self._fiche(self._show(conn, f"show interface {name}", read_timeout=30, strict=False))

    @staticmethod
    def _n(f, *cles):
        for c in cles:
            for k, v in f.items():
                if c in k:
                    m = re.match(r"\d+", v or "")
                    if m:
                        return int(m.group(0))
        return 0

    def get_port_stats(self, name):
        """⚠ Comme sur IOS, les débits sont des moyennes sur le `Load Interval` de l'équipement
        (300 s d'usine) ; la fenêtre réelle est relue et rendue avec la valeur."""
        with self._session() as c:
            f = self._compteurs(c, name)
            xcvr = self._transceiver(c, name)
        fenetre = self._n(f, "load interval") or 300
        rate = {"rx_bps": self._n(f, "bits per second received"),
                "tx_bps": self._n(f, "bits per second transmitted"),
                "rx_pps": str(self._n(f, "packets per second received")),
                "tx_pps": str(self._n(f, "packets per second transmitted")),
                "rx_summary": "", "tx_summary": "", "speed": "", "duplex": "", "state": "",
                "window_s": fenetre}
        stats = {"in": {"pkts": self._n(f, "packets received without error"), "bytes": 0,
                        "ucast": 0, "mcast": 0, "bcast": self._n(f, "broadcast packets received")},
                 "out": {"pkts": self._n(f, "packets transmitted without error"), "bytes": 0,
                         "ucast": 0, "mcast": 0, "bcast": 0},
                 "errors": {"in_err": self._n(f, "packets received with error"),
                            "out_err": self._n(f, "transmit packet errors"),
                            "crc": 0, "giants": 0, "runts": 0, "overrun": 0, "underrun": 0,
                            "in_disc": self._n(f, "receive packets discarded"),
                            "out_disc": self._n(f, "transmit packets discarded"), "deferred": 0},
                 "load": {"rx_pct": 0, "tx_pct": 0},
                 "reset_cntr": self._n(f, "link down events"),
                 "cleared_since": next((v for k, v in f.items() if "since counters last cleared" in k), "")}
        return {"rate": rate, "stats": stats, "transceiver": xcvr}

    def port_rates(self, names):
        """Une lecture PAR port : ce CLI n'a pas de commande qui rende les débits de tout le
        châssis d'un coup. Acceptable pour les quelques ports d'un tableau de bord ; c'est
        aussi pourquoi le pilote SNMP reste le meilleur outil pour surveiller tout un châssis."""
        out = {}
        if not names:
            return out
        with self._session() as c:
            for n in names:
                f = self._compteurs(c, n)
                out[n] = {"rx_bps": self._n(f, "bits per second received"),
                          "tx_bps": self._n(f, "bits per second transmitted")}
        return out

    _DOM = [("temp", "temperature", "Température", "°C"), ("volt", "voltage", "Tension", "V"),
            ("current", "current", "Courant", "mA"), ("output", "tx_pwr", "Puissance Tx", "dBm"),
            ("input", "rx_pwr", "Puissance Rx", "dBm")]

    def _transceiver(self, conn, name):
        """`show fiber-ports optics <port>` : mesures DOM sans seuils (ce CLI ne les donne pas
        dans ce tableau — le statut reste donc « ok », jamais une alerte inventée)."""
        rows = self._tableau(self._show(conn, f"show fiber-ports optics {name}",
                                        read_timeout=30, strict=False))
        row = next((r for r in rows if self._col(r, "port", "intf") == name), None)
        if not row:
            return {"present": False}
        x = {"present": True}
        info = self._fiche(self._show(conn, f"show fiber-ports optics-info {name}",
                                      read_timeout=30, strict=False))
        x.update({"vendor": info.get("vendor name", ""), "part": info.get("vendor part number", ""),
                  "serial": info.get("serial number", ""), "type": info.get("compliance", "")})
        dom = []
        for mot, cle, label, unite in self._DOM:
            v = self._col(row, mot)
            try:
                val = float(v)
            except ValueError:
                continue
            dom.append({"key": cle, "label": label, "value": val, "unit": unite,
                        "alrm_hi": None, "warn_hi": None, "warn_lo": None, "alrm_lo": None,
                        "status": "ok"})
        if dom:
            x["dom"] = dom
        return x

    # ── PoE, voisins, table MAC ─────────────────────────────────────────────
    def _poe_lignes(self, conn):
        for cmd in ("show poe port info all", "show poe port all"):
            rows = self._tableau(self._show(conn, cmd, read_timeout=30, strict=False))
            if rows:
                return rows
        return []

    def get_poe(self):
        with self._session() as c:
            rows = self._poe_lignes(c)
        if not rows:
            return {"supported": False, "ports": []}
        out = []
        for r in rows:
            nom = self._col(r, "intf", "interface", "port")
            if not self._physique(nom):
                continue
            puissance = self._col(r, "output power", "power (w)", "power(w)", "output")
            out.append({"name": nom, "state": self._col(r, "status", "state"),
                        "admin": self._col(r, "admin"),
                        "watts": puissance or None, "class": self._col(r, "class")})
        return {"supported": True, "ports": out}

    def discover_neighbors(self):
        with self._session() as c:
            rows = self._tableau(self._show(c, "show lldp remote-device all",
                                            read_timeout=45, strict=False))
        out = []
        for r in rows:
            loc = self._col(r, "interface", "intf")
            nom = self._col(r, "system name")
            if not loc or not (nom or self._col(r, "port id")):
                continue
            ch = self._col(r, "chassis id")
            out.append({"local_port": loc, "name": nom, "ip": "",
                        "mac": ch.lower() if re.match(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$", ch, re.I) else "",
                        "remote_port": self._col(r, "port id")})
        return out

    def mac_table(self):
        with self._session() as c:
            rows = self._tableau(self._show(c, "show mac-addr-table", read_timeout=60, strict=False))
        out = []
        for r in rows:
            mac = self._mac_colon(self._col(r, "mac address", "mac"))
            port = self._col(r, "interface", "port")
            if not mac or not self._physique(port):
                continue
            try:
                vlan = int(self._col(r, "vlan id", "vlan"))
            except ValueError:
                vlan = None
            out.append({"mac": mac, "port": port, "vlan": vlan,
                        "dynamic": self._col(r, "status").lower().startswith("learn")})
        return out

    # ── Hors de portée de ce pilote (pour l'instant) : refusé, et dit tel ───
    def _non_pris_en_charge(self, *a, **k):
        raise DriverError("Pas encore pris en charge par le pilote Netgear : à faire sur "
                          "l'équipement (ou par l'onglet CLI).")

    # Héritées du Catalyst mais en syntaxe IOS : les laisser passer enverrait du Cisco à un
    # Netgear. Le débit attend la liste des modes réellement acceptés par port, que seul un
    # équipement réel permettra d'établir ; l'horloge Netgear passe par SNTP, autre syntaxe.
    set_speed = set_mgmt_address = apply_template = _non_pris_en_charge
    set_port_ptp = set_port_ptp_cfg = set_clock = preview_clock = _non_pris_en_charge

    def get_ptp(self):
        return {"supported": False, "clock": {}, "ports": [],
                "error": "PTP non géré par le pilote Netgear."}

    def get_clock(self):
        return {"supported": False}
