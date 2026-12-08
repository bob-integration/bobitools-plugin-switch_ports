# Pilotage de switch — plugin Bobi.Tools

Pilotage et supervision d'un parc de switchs depuis [Bobi.Tools](https://github.com/bob-integration/bobitools),
quelle que soit la marque : chaque modèle est un **pilote**, l'interface est la même pour tous.
Les gestes qui peuvent couper le réseau sont refusés quand l'outil n'a pas de quoi juger —
jamais devinés.

## Ce que fait l'outil

- **Parc multi-switchs** : statut, emplacement, recherche, lecture de fond mise en cache (un
  switch s'affiche tout de suite, même lent à lire).
- **Vue faceplate** (ports dans leur disposition réelle, photo mappée possible) et **vue
  tableau** : état, admin, VLAN, description, débit, statistiques, PoE.
- **Gestes** : VLAN d'un port, activation / coupure, renommage, trunks, table des VLAN,
  instantané de configuration et restauration, CLI libre, PTP, réglage de l'horloge
  (local / NTP / PTP).
- **Transceivers SFP / DOM** : puissance optique, température, seuils — rubrique distincte des
  statistiques de trafic.
- **Gabarits de configuration** : mise en service d'un switch neuf, VLAN standards, import des
  gabarits depuis **NetBox**, portage des modèles d'une instance à l'autre.
- **Supervision** : état des liens, alertes par e-mail via le service
  [mail](https://github.com/bob-integration/bobitools-service-mail).
- **Grille VLAN pilotable depuis un contrôleur** broadcast, en **SW-P-08** et en **Ember+**
  (service [emberplus](https://github.com/bob-integration/bobitools-service-emberplus)) :
  affecter le VLAN d'un port depuis un pupitre de production.
- **Inventaire publié** : l'outil est propriétaire de l'inventaire des switchs et le partage en
  lecture seule aux autres outils (cibles de tests, supervision multicast).
- **Version terrain** : un exécutable portable (`standalone/`) pour intervenir sans installer
  Bobi.Tools.

## Pilotes

| Marque / OS | Accès | Écriture |
| --- | --- | --- |
| Cisco NX-OS (Nexus) | NX-API HTTPS | oui |
| Cisco Catalyst IOS / IOS-XE | SSH | oui |
| Netgear M4xxx | SSH | oui |
| MikroTik RouterOS v7 | REST | oui |
| MikroTik SwOS | HTTP (digest) | oui |
| Toute marque | SNMP v2c / v3 | lecture ; écriture sur option, en v3 authPriv seulement |
| Switch simulé | — | pour essayer l'outil sans matériel |

Un pilote inconnu est **refusé** à l'enregistrement, au lieu de devenir un switch simulé.

## À savoir

- **Le plan d'adressage est une donnée de l'installation, pas du code.** Un gabarit porte son
  premier octet (`net_prefix`), un switch son numéro de site et son **VLAN d'administration**
  (`mgmt_vlan`). Rien n'est supposé : sans `mgmt_vlan` renseigné, poser un trunk ou retirer un
  VLAN est refusé en nommant ce qui manque — un anti-verrouillage qui protège le mauvais VLAN
  est pire qu'un refus, parce qu'il rassure.
- **Un trunk est un uplink** : le casser coupe le switch du réseau. Le geste est une permission
  séparée, et le VLAN d'administration est protégé.
- Les écritures sont soumises aux **droits fins** de Bobi.Tools (permissions par geste,
  périmètres par switch) ; un contrôleur Ember+ / SW-P-08 est un appelant comme un autre et
  passe par les mêmes règles.
- Aucun verrou n'est tenu pendant l'entrée-sortie réseau d'un switch : un switch injoignable ne
  gèle pas l'outil.

## Prérequis

- **Docker** : l'outil tourne dans son propre conteneur (`runtime: docker`), construit
  localement par Bobi.Tools.
- Accès réseau du serveur vers l'administration des switchs, et un compte par switch. Les
  identifiants vivent dans le volume de l'outil ; ils sont masqués dans l'audit et retirés des
  exports, sauf export de sauvegarde explicite (un POST, réservé — en GET, une URL rejouable
  aurait livré les accès de tout le fabric à un simple lecteur).

## Installation

Dans Bobi.Tools : **Réglages → Outils → Catalogue**, bouton « Installer ». Ou, sur une machine
neuve, en une ligne :

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/bob-integration/bobitools/main/get.sh) --outils switch_ports
```

L'aide complète est dans [`help.md`](help.md), affichée dans Bobi.Tools (menu « ? » → Aide).

## Pour les développeurs

- `drivers/` : un fichier par OS, contrat commun (lecture, gestes, instantanés) ; `sim.py` sert
  de référence de comportement.
- `server.py` : l'API de l'outil dans le conteneur ; `common.py` : inventaire, gabarits,
  résolution des VLAN.
- `page.html` / `page.js` / `page.css` : l'interface ; `i18n/` : les traductions.
- `recette.py` : la recette de validation ; `meta.json` : le journal des versions.
- `standalone/` : la version terrain et son script de construction.

## In English

Multi-vendor switch management for Bobi.Tools: inventory, faceplate and table views, port VLAN /
admin / description, trunks, VLAN table, config snapshots, SFP-DOM optics, PoE, PTP and clock
settings, config templates with NetBox import, link supervision with e-mail alerts, and a VLAN
grid drivable from a broadcast controller over SW-P-08 or Ember+. Drivers: Cisco NX-OS, Cisco
Catalyst, Netgear M4xxx, MikroTik RouterOS v7 and SwOS, any vendor read-only over SNMP, plus a
built-in simulated switch. The addressing plan is installation data, never hard-coded: without a
declared management VLAN, trunk and VLAN-removal gestures are refused rather than guessed. Runs
in its own Docker container.

## Licence

GPL-3.0-or-later — © 2026 BOBI SAS. Voir [LICENSE](LICENSE).
