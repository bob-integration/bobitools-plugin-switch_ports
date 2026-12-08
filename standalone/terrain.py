#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""
« Pilotage de switch » en version TERRAIN : un exécutable, aucune installation.

Pour mettre un switch en service sur site depuis un portable — lui poser son adresse et sa
passerelle, appliquer un gabarit VLAN et un plan de ports, vérifier. Rien d'autre : c'est un
assistant de mise en service, pas une instance Bobi.Tools de plus.

CE QUI TOURNE ICI est exactement le code de l'outil hébergé : `server.py`, `common.py` et
`drivers/` sont repris SANS MODIFICATION. Ce fichier n'ajoute que ce que le socle fournissait —
servir la page, et reproduire le `ctx` que l'interface attend (`api`, `toast`, `t` : ses trois
seuls usages, vérifiés). Toute divergence de comportement entre le terrain et le central serait
une seconde vérité, et c'est précisément ce qu'on refuse.

CE QUI NE SUIT PAS, faute d'appartenir à l'outil : la grille SW-P-08 et l'arbre Ember+ (ils
vivent dans le socle), les comptes, l'audit, les groupes. Aucun n'est utile pour mettre un
switch en service.

L'INVENTAIRE part VIERGE et vit à côté de l'exécutable (`donnees/`). C'est délibéré : les mots
de passe d'administration y sont écrits en clair — acceptable dans un volume Docker sur un
serveur contrôlé, beaucoup moins sur un portable qui sort du bâtiment. Pour emporter un
inventaire, passer par l'export SANS mots de passe de l'instance centrale.
"""
import http.server
import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.request
import webbrowser

RACINE = os.path.dirname(os.path.abspath(__file__))
# PyInstaller déplie le paquet dans un dossier temporaire (_MEIPASS) ; hors paquet, les
# fichiers de l'outil sont dans le dossier parent. Les données, elles, restent TOUJOURS à côté
# de l'exécutable — un dossier temporaire disparaît à la fermeture, et l'inventaire avec.
EMBARQUE = getattr(sys, "_MEIPASS", None)
OUTIL = EMBARQUE or os.path.dirname(RACINE)
DONNEES = os.path.join(
    os.path.dirname(sys.executable) if EMBARQUE else RACINE, "donnees")

sys.path.insert(0, OUTIL)
os.environ.setdefault("DATA_DIR", DONNEES)
os.makedirs(DONNEES, exist_ok=True)

PORT_OUTIL = 8099          # serveur de l'outil, en local uniquement
PORT_UI = 8098             # page servie au navigateur


def _libre(port):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _choisir(port):
    """Premier port libre à partir de celui-ci. Un portable a souvent déjà quelque chose sur
    8080 ; échouer là-dessus serait un obstacle absurde pour un outil de terrain."""
    for p in range(port, port + 40):
        if _libre(p):
            return p
    raise SystemExit("aucun port libre entre %d et %d" % (port, port + 40))


def _lire(nom, base=None):
    """Lit un fichier embarqué. Dans le paquet PyInstaller tout est à plat sous `_MEIPASS` ;
    hors paquet, les fichiers de l'outil sont chez lui et `static_css/` reste ici — d'où les
    deux racines essayées, plutôt qu'un chemin qui ne vaudrait que dans un des deux cas."""
    for racine in ([base] if base else [OUTIL, RACINE]):
        chemin = os.path.join(racine, nom)
        if os.path.exists(chemin):
            with open(chemin, encoding="utf-8") as f:
                return f.read()
    raise FileNotFoundError(nom)


# ── La page : le fragment de l'outil, dans une coquille minimale ────────────────────────────
# Les styles viennent du socle (`base.css`) pour que l'outil ait le même aspect qu'en central —
# un opérateur qui passe de l'un à l'autre doit reconnaître ce qu'il regarde.
GABARIT = """<!doctype html>
<html lang="fr" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pilotage de switch — terrain</title>
<style>%(socle)s</style>
<style>%(outil)s</style>
<style>
  body { margin: 0; background: var(--bg); color: var(--text);
         font-family: var(--font-base); font-size: var(--font-size); }
  .terrain-bar { display: flex; align-items: center; gap: 10px; padding: 10px 18px;
      border-bottom: 1px solid var(--border); background: var(--bg-elev); }
  .terrain-bar b { color: var(--text-strong); font-weight: 600; }
  .terrain-tag { font-size: 0.72em; text-transform: uppercase; letter-spacing: 0.06em;
      padding: 2px 7px; border-radius: var(--radius-small);
      background: var(--status-warning-bg); color: var(--status-warning-fg); }
  .terrain-bar .muted { margin-left: auto; font-size: 0.84em; }
  #hote { padding: 18px; }
  .bt-toast { position: fixed; right: 18px; bottom: 18px; z-index: 999;
      background: var(--bg-elev); border: 1px solid var(--border);
      border-radius: var(--radius); padding: 10px 14px; max-width: 420px; }
  .bt-toast.error { border-color: var(--status-stopped-fg); color: var(--status-stopped-fg); }
  .bt-toast.warning { border-color: var(--status-warning-fg); color: var(--status-warning-fg); }
</style>
</head>
<body>
<div class="terrain-bar">
  <b>Pilotage de switch</b>
  <span class="terrain-tag">terrain</span>
  <span class="muted">inventaire local — %(donnees)s</span>
</div>
<div id="hote"></div>
<script>
// Le `ctx` que le socle fournit à un outil. L'interface n'en utilise que trois membres —
// api, toast et t — donc il n'y a rien de plus à imiter.
const CTX = {
  type: "switch_ports",
  runtime: "standalone",
  t: (cle, defaut) => defaut || cle,
  toast: (msg, genre) => {
    const d = document.createElement("div");
    d.className = "bt-toast " + (genre || "info");
    d.textContent = msg;
    document.body.appendChild(d);
    setTimeout(() => d.remove(), genre === "error" ? 8000 : 4000);
  },
  api: async (chemin, opts = {}) => {
    const url = "/api/tools/switch_ports/" + String(chemin).replace(/^\\//, "");
    const init = { method: opts.method || (opts.body ? "POST" : "GET"),
                   headers: { "Content-Type": "application/json" } };
    if (opts.body !== undefined) init.body = JSON.stringify(opts.body);
    const r = await fetch(url, init);
    const txt = await r.text();
    let data; try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = { error: txt }; }
    if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
    return data;
  },
};
</script>
<script>%(js)s</script>
<script>
document.getElementById("hote").innerHTML = %(html)s;
window.BTTools.switch_ports.mount(document.getElementById("hote"), CTX);
</script>
</body>
</html>
"""


class Page(http.server.BaseHTTPRequestHandler):
    """Sert la page, et proxifie /api/tools/switch_ports/* vers le serveur de l'outil —
    exactement ce que fait `routes.api_tool_dispatch` en central."""

    PREFIXE = "/api/tools/switch_ports/"

    def _proxy(self, methode):
        chemin = self.path[len(self.PREFIXE) - 1:]
        taille = int(self.headers.get("Content-Length") or 0)
        corps = self.rfile.read(taille) if taille else None
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (PORT_OUTIL, chemin), data=corps, method=methode,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as rep:
                brut, code, ctype = rep.read(), rep.status, rep.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as e:
            brut, code, ctype = e.read(), e.code, e.headers.get("Content-Type", "application/json")
        except Exception as e:
            brut, code, ctype = json.dumps({"error": str(e)}).encode(), 502, "application/json"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(brut)))
        self.end_headers()
        self.wfile.write(brut)

    def do_GET(self):
        if self.path.startswith(self.PREFIXE):
            return self._proxy("GET")
        if self.path not in ("/", "/index.html"):
            self.send_error(404)
            return
        page = GABARIT % {
            "socle": _lire(os.path.join("static_css", "base.css")),
            "outil": _lire("page.css"),
            "js": _lire("page.js"),
            "html": json.dumps(_lire("page.html")),
            "donnees": DONNEES,
        }
        brut = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(brut)))
        self.end_headers()
        self.wfile.write(brut)

    def do_POST(self):
        return self._proxy("POST") if self.path.startswith(self.PREFIXE) else self.send_error(404)

    def do_PUT(self):
        return self._proxy("PUT") if self.path.startswith(self.PREFIXE) else self.send_error(404)

    def do_DELETE(self):
        return self._proxy("DELETE") if self.path.startswith(self.PREFIXE) else self.send_error(404)

    def log_message(self, *args):
        pass


def main():
    global PORT_OUTIL, PORT_UI
    PORT_OUTIL, PORT_UI = _choisir(PORT_OUTIL), _choisir(PORT_UI)
    os.environ["DATA_DIR"] = DONNEES

    # Le serveur de l'outil, importé tel quel : c'est lui qui parle aux switchs.
    import server as outil
    outil.DATA_DIR = DONNEES
    outil.STORE = os.path.join(DONNEES, "switches.json")
    threading.Thread(
        target=lambda: http.server.ThreadingHTTPServer(("127.0.0.1", PORT_OUTIL), outil.Handler).serve_forever(),
        daemon=True).start()

    url = "http://127.0.0.1:%d/" % PORT_UI
    print("Pilotage de switch — terrain")
    print("  interface : %s" % url)
    print("  données   : %s" % DONNEES)
    print("  (Ctrl-C pour quitter)")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        http.server.ThreadingHTTPServer(("127.0.0.1", PORT_UI), Page).serve_forever()
    except KeyboardInterrupt:
        print("\narrêt.")


if __name__ == "__main__":
    main()
