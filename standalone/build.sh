#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Construit l'exécutable « Pilotage de switch — terrain ».
#
# À lancer SUR LA MACHINE CIBLE : PyInstaller ne fait pas de compilation croisée, un binaire
# macOS se construit sur macOS. C'est la seule contrainte réelle de ce script.
#
#   ./build.sh            → dist/pilotage-switch
#
set -euo pipefail
ICI="$(cd "$(dirname "$0")" && pwd)"
OUTIL="$(dirname "$ICI")"
SOCLE="$(dirname "$(dirname "$OUTIL")")"

# base.css : copié depuis le socle quand on est dans le dépôt, déjà présent quand on part du
# zip téléchargé depuis l'interface. Jamais dupliqué DANS le dépôt : une seconde copie
# divergerait sans que personne ne s'en aperçoive, et l'outil de terrain finirait par ne plus
# ressembler à l'outil central.
mkdir -p "$ICI/static_css"
if [ -f "$SOCLE/static/css/base.css" ]; then
  cp "$SOCLE/static/css/base.css" "$ICI/static_css/base.css"
elif [ ! -f "$ICI/static_css/base.css" ]; then
  echo "base.css introuvable — récupérez le zip complet depuis l'interface." >&2
  exit 1
fi

cd "$ICI"
PY="${PYTHON:-python3}"
"$PY" -m pip install --quiet --upgrade pyinstaller requests netmiko

# ⚠ POURQUOI CETTE LISTE. PyInstaller devine les dépendances en analysant le point d'entrée ;
# or `server.py`, `common.py` et `drivers/` arrivent ici comme des DONNÉES (--add-data), et sont
# importés à l'exécution. Leurs imports ne sont donc jamais vus, et le binaire se construit sans
# eux : il tombe au premier lancement sur un « No module named 'uuid' », puis sur le suivant.
# On déclare donc explicitement tout ce que le code embarqué importe.
CACHES=(
  base64 errno ftplib hashlib io json os random re socket subprocess threading time unicodedata
  uuid zipfile http.server urllib.parse urllib.request urllib.error webbrowser
  requests requests.auth urllib3 netmiko
)
ARGS_CACHES=()
for m in "${CACHES[@]}"; do ARGS_CACHES+=(--hidden-import "$m"); done

# La liste ci-dessus est écrite à la main : elle se périmerait dès qu'un pilote importerait
# autre chose, et l'oubli ne se verrait qu'au premier lancement du binaire — chez quelqu'un
# d'autre, sur le terrain. On la confronte donc au code, ici, pendant qu'on peut encore agir.
MANQUE=$("$PY" - "$OUTIL" <<'PYEOF'
import ast, os, sys
declares = set("""base64 errno ftplib hashlib io json os random re socket subprocess threading
time unicodedata uuid zipfile http.server urllib.parse urllib.request urllib.error webbrowser
requests requests.auth urllib3 netmiko""".split())
locaux = {"common", "drivers", "server", "terrain"}
base = sys.argv[1]
fichiers = [os.path.join(base, f) for f in ("server.py", "common.py")]
d = os.path.join(base, "drivers")
fichiers += [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".py")] if os.path.isdir(d) else []
vus = set()
for f in fichiers:
    try:
        arbre = ast.parse(open(f, encoding="utf-8").read())
    except (OSError, SyntaxError):
        continue
    for n in ast.walk(arbre):
        if isinstance(n, ast.Import):
            vus |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
            vus.add(n.module.split(".")[0])
manquants = sorted(m for m in vus - locaux
                   if m not in {d.split(".")[0] for d in declares})
print(" ".join(manquants))
PYEOF
)
if [ -n "$MANQUE" ]; then
  echo "⚠ Modules importés par le code embarqué mais ABSENTS de la liste CACHES : $MANQUE" >&2
  echo "  Ajoutez-les à CACHES dans ce script, sinon le binaire tombera au lancement." >&2
  exit 1
fi

"$PY" -m PyInstaller \
  --onefile \
  --name pilotage-switch \
  --distpath "$ICI/dist" \
  --workpath "$ICI/build" \
  --specpath "$ICI/build" \
  --add-data "$OUTIL/page.html:." \
  --add-data "$OUTIL/page.js:." \
  --add-data "$OUTIL/page.css:." \
  --add-data "$OUTIL/server.py:." \
  --add-data "$OUTIL/common.py:." \
  --add-data "$OUTIL/drivers:drivers" \
  --add-data "$ICI/static_css/base.css:static_css" \
  "${ARGS_CACHES[@]}" \
  terrain.py

echo
echo "Exécutable : $ICI/dist/pilotage-switch"
echo "Les données (inventaire, sauvegardes) seront créées dans ./donnees à côté de lui."
