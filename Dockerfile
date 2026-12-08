# SPDX-License-Identifier: GPL-3.0-or-later
# Image autonome de l'outil « Pilotage de switch ». Tout ce dont l'outil a besoin vit
# ICI (pas dans le venv de l'app) — c'est l'intérêt du runtime=docker : isolation + deps
# bundlées. Ici : requests pour parler à la NX-API Cisco (HTTPS JSON-RPC).
FROM python:3.13-slim

# Dépendances de l'outil : requests (NX-API HTTP) + netmiko (SSH : bootstrap NX-API,
# et base pour les fonctions non couvertes par l'API).
RUN pip install --no-cache-dir requests netmiko
# net-snmp (snmpget / snmpbulkwalk) : pilote SNMP générique, en lecture seule. Les binaires
# plutôt qu'une bibliothèque Python : v2c et v3 éprouvés, et aucune MIB à installer (tout est
# interrogé en OID numériques).
RUN apt-get update && apt-get install -y --no-install-recommends snmp \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# Package : serveur HTTP + socle partagé + un fichier par type de switch (drivers/).
# plugin.json voyage avec le code : l'outil y lit sa propre version, pour l'afficher à côté
# d'un exécutable terrain déposé — un binaire ne se met pas à jour tout seul, encore faut-il
# pouvoir constater qu'il a vieilli.
COPY server.py common.py recette.py plugin.json /app/
COPY drivers /app/drivers
# L'UI et le lanceur terrain : ils ne servent pas au conteneur lui-même, mais l'écran « Version
# terrain » livre les SOURCES en zip, et il ne peut livrer que ce qu'il a. Sans eux, « déposez
# un exécutable » supposait d'avoir déjà le dépôt git — précisément ce qu'on veut éviter.
COPY page.html page.js page.css /app/
COPY standalone /app/standalone

# Inventaire des switchs (+ identifiants) persisté dans un volume monté par l'app sur /data
# (cf. docker.volume du plugin.json) → survit aux redéploiements du conteneur.
VOLUME ["/data"]

# Port HTTP interne — DOIT correspondre à docker.port du plugin.json. L'app publie ce
# port sur 127.0.0.1:<aléatoire> et proxifie /api/tools/switch_ports/* vers lui.
EXPOSE 8080

CMD ["python", "-u", "/app/server.py"]
