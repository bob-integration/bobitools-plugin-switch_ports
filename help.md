# Pilotage de switch (Cisco NX-OS · MikroTik RouterOS · SwOS)

Outil **`runtime=docker`** : il tourne dans un conteneur Docker isolé (avec `requests` pour
la NX-API), l'application sert son interface et **proxifie** les appels. L'outil est
**autonome** : son inventaire de switchs et les identifiants vivent dans un **volume Docker**
(`/data`), jamais renvoyés au navigateur.

## Démarrer

1. Ouvrir l'outil (`/t/switch_ports`) → **Démarrer** dans la barre d'état (build + run).
2. **+ Ajouter un switch** :
   - **Simulé** : aucun matériel requis, pour découvrir l'outil.
   - **Cisco NX-OS (NX-API)** : hôte/IP, identifiants, schéma (https), port (443).
   - **MikroTik SwOS** : hôte/IP, identifiants (auth Digest), schéma `http`.
   - **MikroTik RouterOS** : hôte/IP, identifiants, schéma (https), port (443) — cf. ci-dessous.
3. **Tester** vérifie la connexion. Puis onglets **Ports / PTP / Horloge / PoE**.

### Schéma et port : ils vont par paire

Le schéma est pré-rempli **selon le transport** — `http`/80 pour SwOS, `https`/443 pour NX-OS
et RouterOS — et se réajuste quand on change de transport, tant qu'on ne l'a pas choisi
soi-même. Laisser le port vide est le cas normal : il est dérivé du schéma.

> **Le port ne survit pas au changement de schéma.** Un port qui n'est que le défaut de
> l'autre schéma (443 en `http`, 80 en `https`) est une valeur résiduelle : il est abandonné.
> Sans cela, passer un switch en `http` en gardant 443 donne un `http://switch:443` tout aussi
> muet — et l'on conclut à tort que le schéma n'était pas en cause. Un port réellement choisi
> (8080, 8291…) est conservé.

**SwOS + `https` est refusé** : SwOS ne fait pas de TLS. Le motif s'affiche à l'enregistrement,
plutôt qu'un timeout de trois secondes à chaque sondage de joignabilité.

## Activer la NX-API sur le switch (sans licence)

```
switch# configure terminal
switch(config)# feature nxapi
switch(config)# nxapi https port 443      ! HTTPS conseillé
```

Aucune licence n'est nécessaire. Un compte avec les droits de configuration suffit.

## Brancher un MikroTik

Le même constructeur, **deux systèmes qui n'ont rien en commun** côté pilotage. Un CRS peut
porter l'un ou l'autre : c'est le système installé qui décide du transport à choisir, pas le
modèle.

**SwOS** (le switch pur) — pas d'API : l'outil lit les points `.b` de l'interface web, en
authentification *Digest*, schéma `http`.

**RouterOS v7** — API REST. À activer sur l'équipement :

```
/ip service enable www          # ou www-ssl pour du HTTPS
/ip service set www port=80
```

La **v7 est obligatoire** : l'API REST n'existe pas en v6, et l'outil le dit explicitement
plutôt que d'échouer en silence.

### Le VLAN sur RouterOS : ce qu'il faut avoir préparé

SwOS est un switch, ses ports sont commutés d'office. RouterOS est un **routeur** : la
commutation y est facultative. Deux prérequis, à faire une fois, avant que l'outil puisse
affecter des VLAN :

1. Les ports doivent être **membres d'un bridge** (`/interface/bridge/port`). Un port hors
   bridge n'a pas de VLAN d'accès — l'outil refuse l'opération en le disant.
2. Le bridge doit avoir **`vlan-filtering=yes`**. Sans lui, la configuration VLAN est écrite
   mais **inerte** : l'outil l'applique et joint un avertissement, il ne l'active pas
   lui-même — basculer un bridge en filtrage sur un routeur en production coupe le trafic
   qui n'a pas encore été déclaré.

L'outil ne crée ni le bridge ni les ports de bridge : ce sont des décisions d'architecture,
pas des réglages.

### Anti-verrouillage

Le pilote **refuse** de basculer en VLAN une interface qui porte une adresse IP du routeur,
et de supprimer un VLAN dont l'interface `/interface/vlan` porte une adresse IP. C'est la
transposition de l'anti-lockout SwOS, adaptée au modèle : sur un routeur le chemin
d'administration est une **interface**, pas un numéro de VLAN déduit du plan d'adressage.

## Fonctions

| Onglet | Lecture | Écriture |
|---|---|---|
| **Ports** | nom, link/admin, VLAN, description, débit | activer/désactiver (`[no] shutdown`), VLAN d'accès |
| **PTP** | horloge (mode, domaine, offset, état) + rôle par port | activer/désactiver `ptp` par interface |
| **Horloge** | `show clock`, fuseau, serveurs NTP + statut de synchro des pairs | régler l'heure : **locale** (`clock set`), **NTP** (`ntp server … use-vrf`, VRF `management` par défaut), **PTP** (fuseau seul — le PTP discipline l'horloge du fabric, pas l'horloge système) |
| **PoE** | état + watts (si supporté) | — *(absent sur Nexus → onglet masqué)* |

Chaque action d'écriture est tracée dans **Réglages → Journal** (audit).

### Ce que sait faire chaque transport

Les onglets s'adaptent : une fonction non gérée par le transport n'est pas affichée.

| | NX-OS | SwOS | RouterOS |
|---|:--:|:--:|:--:|
| Ports (état, activation, description) | ● | ● | ● |
| VLAN d'accès | ● | ● | ● |
| **Trunk** (VLAN tagués, VLAN natif) | — | ● | ● |
| **Table VLAN** (créer / renommer / retirer) | — | ● | ● |
| Point de restauration L2 (rollback sans reboot) | — | ● | ● |
| Sauvegarde de configuration | — | ● *(dans l'outil)* | ● *(export texte dans l'outil + backup natif sur l'équipement)* |
| Application depuis NetBox | — | ● | ● |
| **Rappel d'un profil de config** | — | ● | ● |
| **Remplissage** (réinitialiser et rejouer) | — | — | ● |
| **Plan de ports** (rôle par position) | — | ● | ● |
| Table MAC / compteurs / transceiver | ● | ● | ● |
| LLDP (voisins) | ● | — | ● |
| PTP, horloge | ● | — | — |
| PoE | ● | — | ● *(selon le modèle)* |
| CLI brute | ● | — | — *(REST, pas de session CLI)* |

### Rappeler un profil : un clone n'est pas un gabarit

Un profil est capturé sur un équipement : il contient donc **l'adresse par laquelle on joint ce
switch-là** et le nom qu'il porte. Rejoué tel quel sur un autre, il met deux équipements à la même
adresse — et on perd les deux. C'est la mauvaise surprise classique du « je copie la config d'un
MikroTik dans un autre ».

L'outil ne masque pas ces lignes et ne les interdit pas — il refuse de les **pré-cocher** :

| Marquée | Pourquoi |
|---|---|
| `identité de l'équipement` | le nom du switch — rejoué, tout le parc s'appelle pareil |
| `adressage propre à l'équipement` | une adresse IP, dont celle de management |
| `destructif` | toute suppression |

Tout le reste est coché d'avance. Une action marquée s'applique parce que quelqu'un l'a lue et
cochée. Et quand l'application ne dit pas explicitement ce qu'elle veut — c'est le cas d'un rappel
déclenché depuis un contrôleur broadcast, qui envoie un numéro de profil et ne coche rien — les
actions marquées sont **sautées**, et le compte des sautées est rendu.

Par-dessus, l'anti-lockout du pilote refuse, quoi qu'on coche : de toucher l'adresse par laquelle
l'outil parle au switch, de désactiver ou de sortir du bridge une interface qui porte une IP du
routeur, et de supprimer un bridge qui en porte une.

Un **point de restauration** est pris automatiquement avant toute application (sans redémarrage,
contrairement aux sauvegardes binaires).

## Découvrir un équipement dont on ignore l'adresse

*Outils → Outillage → Découvrir les équipements…* écoute les annonces que les MikroTik diffusent
sur le réseau local — le même mécanisme que celui dont Winbox se sert pour les lister. L'écran
affiche l'identité, l'adresse actuelle, l'adresse MAC et le modèle, et propose d'ajouter la fiche
en pré-remplissant le formulaire.

C'est la réponse à la situation du terrain : le switch est branché, mais on ignore son adresse.
Un MikroTik sorti du carton répond en `192.168.88.1` ; une fois repéré, *Adresse…* lui pose la
bonne.

> **C'est une fonction de la version terrain.** Depuis l'instance centrale, l'outil tourne dans
> un conteneur que la diffusion ne traverse pas : l'entrée de menu y est **désactivée**, avec le
> motif au survol. Elle ne trouverait rien quel que soit le matériel branché, et une liste vide
> se lirait comme une panne.
>
> La découverte **ne traverse pas non plus les routeurs** : seul le segment de la machine qui
> écoute est visible. Et elle ne permet pas de se *connecter* sans adresse : Winbox le fait par
> un canal propriétaire qui ne porte ni l'API REST de RouterOS ni les points `.b` de SwOS. On
> apprend l'adresse, ce qui suffit.

## Version terrain (portable, sans installation)

Le dossier `standalone/` produit un **exécutable autonome** de cet outil : on le double-clique
sur un portable, un navigateur s'ouvre, et on met un switch en service sur site — adresse,
passerelle, gabarit VLAN, plan de ports. Ni Python ni Docker à installer.

**Où le récupérer** : *Outils → Outillage → Version terrain (portable)…*. L'écran sert
l'exécutable s'il a été déposé, et affiche sinon la marche à suivre pour le construire.

Un exécutable se construit **sur la machine cible** — on ne fabrique pas un binaire macOS depuis
un serveur Linux :

```bash
cd plugins/switch_ports/standalone && ./build.sh
```

Le résultat (`dist/pilotage-switch`) se **dépose** ensuite depuis ce même écran, pour que les
suivants n'aient plus qu'à le télécharger. La version de l'outil est affichée à côté : un binaire
ne se met pas à jour tout seul, et l'écran signale quand il a vieilli.

C'est **le même code** qui parle aux switchs — `server.py`, `common.py` et `drivers/` repris
sans modification — donc le même comportement qu'en central. Ce qui ne suit pas appartient au
socle et non à l'outil : la grille SW-P-08, l'arbre Ember+, les comptes, l'audit.

> **L'inventaire part vierge, délibérément.** Les mots de passe d'administration sont stockés en
> clair : acceptable dans un volume Docker sur un serveur contrôlé, beaucoup moins sur un
> portable qui sort du bâtiment. Pour en emporter un, passer par l'export **sans mots de passe**.
> Et ce qui est fait sur le terrain ne remonte pas tout seul.

Détails dans `standalone/README.md`.

## Se repérer dans l'outil

Deux endroits, et une seule règle pour savoir lequel : **ce qui existe sans switch est de la
bibliothèque ; ce qui appartient à un exemplaire vit dans son onglet.**

**Outils → Bibliothèque** — les objets qu'on écrit une fois et qu'on applique partout :

| | Ce que c'est |
|---|---|
| **Gabarits VLAN** | les mêmes VLAN, numéros et noms sur toute l'infra |
| **Plans de ports** | le rôle d'un port par **position**, attaché à un **usage** |
| **Modèles de façade** | la géométrie et la photo d'un modèle d'équipement |

> **⚠ Les passerelles L3 ne se posent que sur le cœur.** Un gabarit crée les VLAN ; il peut
> aussi poser **une adresse IP par VLAN** (`10.<site>.<vlan>.254`), et cette option est
> **décochée par défaut**. Sur un switch ordinaire, ces adresses entrent en **conflit avec le
> routeur qui les porte déjà** — trente VLAN, trente doublons. Le cas normal est de configurer
> un switch, pas de lui donner le rôle de routeur.
>
> Par sécurité, l'outil refuse d'écrire une adresse à laquelle un autre équipement répond déjà,
> et le dit dans le rapport.

**Onglet Configuration d'un switch** — ce qui ne se transporte pas, rangé par le geste :

- **Mettre en service** — l'assistant en trois étapes, et sa variante brutale *Repartir de
  zéro* qui réinitialise l'équipement au lieu d'écrire par-dessus ;
- **Comparer** — les *profils*, pour voir où en est ce switch par rapport à ce qu'on attend ;
- **Revenir en arrière** — les *points de restauration* (sans redémarrage) et les *sauvegardes*
  (avec).

Les autres menus rangent le reste par usage : **NetBox** (drift, ports ↔ NetBox),
**Diagnostic** (connecté, topologie, supervision), **Contrôleur** (slots VSM), **Outillage**
(découverte, version terrain) et **Inventaire** (export, import). Les actions qui portent sur le
switch sélectionné — *Tester*, *Modifier*, *Adresse…*, *Supprimer* — sont sur la première ligne,
avec son sélecteur.

**Outillage** répond à une question différente des autres : non pas « que faire sur ce switch »,
mais « comment me servir de l'outil, ailleurs ou autrement » — trouver un équipement dont on
ignore l'adresse, ou emporter l'outil sur un portable.

> **Le piège que ce rangement évite.** Un profil contient le nom des interfaces et l'adresse de
> l'équipement qui l'a produit : il compare un switch à lui-même. L'appliquer à son voisin y
> emporte l'adresse du premier. C'est pour ça que profils et gabarits ne sont pas au même
> endroit.

## Importer des gabarits depuis NetBox

*Outils → Bibliothèque → Gabarits VLAN → Importer depuis NetBox…* lit les VLAN et préfixes du
référentiel — **NetBox n'est jamais écrit par ce chemin** — et en déduit un gabarit **par site**,
d'après le plan d'adressage `10.<site>.<vlan>.0/xx`.

L'aperçu liste ce qu'il propose, et **chaque site se coche séparément** : NetBox décrit souvent
bien plus de sites qu'on n'en exploite, et les reprendre tous encombre le catalogue de gabarits
qu'on n'appliquera jamais.

La colonne **Ici** dit ce que l'import écraserait : un gabarit ajusté à la main mérite qu'on le
sache **avant** de cocher. La confirmation rappelle combien seront remplacés.

## Porter les modèles d'une instance à l'autre

L'écran **Modèles** a ses boutons **Exporter** et **Importer…**. Ils emportent le catalogue
complet : libellés, groupes de débit, **plages de types de ports**, **mapping de façade**
(`port_blocks`) et les **images**, encodées dans le même fichier JSON.

> **Pourquoi un export dédié.** Le catalogue est de la **donnée** : il vit dans le volume Docker
> de l'outil. Ni le paquet `.bobitool` ni la mise à jour inter-instances ne l'emportent — ces
> deux-là transportent du **code**. Sans cet export, un mapping patiemment calé sur une photo
> serait à refaire sur chaque instance.

**À l'import, rien n'est décidé à ta place.** Un écran de revue liste ce que contient le
fichier, ce qui existe déjà ici, et coche chaque modèle séparément. Là où **les deux côtés ont
une image**, il demande laquelle garder — écraser en silence un calage fait à la main serait le
plus sûr moyen de perdre son travail. Un modèle importé perd son drapeau *auto* : il a été repris
délibérément, ce n'est plus un brouillon.

Ordre de grandeur : un catalogue de treize modèles dont sept illustrés pèse environ 380 ko.

## Mettre en service un switch neuf

Onglet **Configuration** d'un switch, groupe *Mettre en service* : les trois étapes à la suite,
dans un seul écran.

```
1 · Adresse d'administration    coupe la liaison, donc en premier
2 · Gabarit VLAN                CRÉE les VLAN
3 · Plan de ports               POSE les ports dans ces VLAN
```

L'ordre n'est pas une commodité : l'adresse coupe la liaison, et un plan pose les ports dans des
VLAN qu'il ne crée pas. Chaque étape est facultative — on laisse vide ce qui est déjà fait.

**L'écran vérifie la couverture avant d'écrire** : si le gabarit choisi ne contient pas les VLAN
que le plan exige, il le dit et nomme les manquants. C'est l'erreur que l'ordre seul ne protège
pas — les gabarits par site du parc, par exemple, n'ont pas le VLAN 666 qu'utilise le plan
« Péli BridgeM Tx ».

> **Sur RouterOS, le filtrage VLAN s'arme en dernier.** Sans `vlan-filtering=yes`, l'équipement
> accepte les pvid et les appartenances mais n'en tient aucun compte : tous les ports restent en
> **VLAN 1**, et le rapport annonce un succès. L'outil **arme donc le filtrage après** avoir posé
> le plan — jamais avant.
>
> C'est l'ordre qui protège, le même que celui du script de remplissage : tant que le bridge ne
> filtre pas, rien n'est appliqué, donc rien ne peut se couper ; armer en dernier ne coupe que ce
> qui n'a **pas** été déclaré. Une case permet de s'en charger soi-même sur un équipement en
> service, si l'on préfère choisir le moment.

> **Au premier échec, la suite est abandonnée.** Enchaîner sur un switch qu'on vient de perdre,
> ou poser des ports dans des VLAN qui n'ont pas été créés, ne produirait que des dégâts plus
> difficiles à lire. Le bilan dit quelle étape a échoué et pourquoi.

L'orchestrateur n'écrit rien lui-même : il appelle les trois chemins déjà éprouvés, avec leurs
garde-fous — anti-verrouillage sur l'adresse, point de restauration automatique avant le plan.

## Changer l'adresse d'administration

Bouton **Adresse…** dans la barre d'outils, sur le switch sélectionné. Le geste s'applique aux
trois transports, mais pas de la même façon — parce que les équipements ne stockent pas la même
chose.

| Transport | Ce qui est écrit |
|---|---|
| **RouterOS** | l'entrée `/ip/address` qui porte l'adresse actuelle, puis la route `0.0.0.0/0` |
| **NX-OS** | l'interface qui porte l'adresse actuelle, puis la route par défaut de sa VRF |
| **SwOS** | l'adresse seule — **SwOS ne stocke ni passerelle ni masque** |

> **⚠ La liaison est coupée par l'opération elle-même.** On administre l'équipement *par*
> l'adresse qu'on change. La passerelle est donc posée **avant** l'adresse, puis l'outil
> interroge la **nouvelle** adresse pendant 25 secondes — c'est le seul verdict qui vaille,
> l'écriture ne pouvant pas être acquittée. Si rien ne répond, il ne reste que la console.

**Ce que l'outil refuse**, et il vaut mieux qu'il refuse avant qu'après :

- une adresse ou une passerelle qui n'est pas une IPv4 valide, un préfixe hors de 1–32 ;
- une **passerelle hors du réseau de la nouvelle adresse** — l'équipement deviendrait
  injoignable dès qu'on sort de son propre sous-réseau, et on ne s'en apercevrait qu'après ;
- une adresse **déjà portée par une autre fiche** de l'inventaire ;
- une adresse à laquelle **quelque chose répond déjà** — poser un doublon casse les deux
  équipements ;
- une passerelle saisie sur du **SwOS**, qui ne sait pas la stocker : l'accepter en silence
  laisserait croire qu'elle a été posée ;
- une interface **devinée** : si aucune entrée ne porte l'adresse actuelle, l'outil s'arrête
  plutôt que de choisir `mgmt0` ou une autre à sa place.

**Après coup.** Si la nouvelle adresse répond, la fiche est mise à jour toute seule. Sinon
l'écran propose de la basculer quand même, sans le décider : l'équipement peut être à l'ancienne
adresse si le changement a échoué, ou à la nouvelle sans être joignable depuis l'application.
C'est à l'opérateur de trancher une fois qu'il a regardé.

### Les quatre objets de la configuration

Ils ne servent pas au même usage, et deux d'entre eux seulement se transportent d'un switch à
l'autre :

| Objet | Ce qu'il écrit sur le switch | Portée | Se transporte |
|---|---|---|---|
| **Gabarit VLAN** | **la table VLAN** — crée les VLAN, leurs numéros et leurs noms | toute l'infra | oui |
| **Plan de ports** | **les ports** — quel port dans quel VLAN, qui est trunk | un **usage** (« pélicase Tx ») | oui, entre switchs du même usage |
| **Profil** | la config L2 d'un exemplaire, pour **comparer** | un exemplaire | non |
| **Sauvegarde** | tout, pour **y revenir** | un exemplaire | non |

> **⚠ Gabarit puis plan, dans cet ordre.** Ce sont les deux moitiés d'une configuration, et elles
> ne se recouvrent pas : le **gabarit crée les VLAN**, le **plan y pose les ports**. Un plan qui
> demande le VLAN 666 sur un switch qui ne l'a pas écrirait des ports **dans le vide** — sur un
> bridge filtrant, ces ports ne commutent rien, et rien ne le signalerait. L'outil refuse donc
> l'application et nomme les VLAN manquants ; le rapprochement les affiche avant même qu'on
> clique.

Mettre un switch neuf en service, c'est donc : **adresse** → **gabarit VLAN** → **plan de
ports** → vérifier.

Confondre les quatre objets, c'est aussi ce qui fait qu'on emporte par accident l'adresse d'un
switch dans un autre. Un profil contient le nom des interfaces et l'adresse de l'équipement qui
l'a produit : il est fait pour comparer un switch à lui-même, pas pour peupler son voisin.

### Le plan de ports : par position, jamais par nom

Un plan dit **où sont les rôles** : « de 1 à 23 en accès VLAN 10, la 24 en trunk 10,99 ». Il
désigne les ports par leur **position**, celle-là même qui porte la numérotation SW-P-08 et les
plages du catalogue de modèles. `ether24-Trunk` n'existe que sur l'équipement qui a reçu ce nom ;
la 24ᵉ position existe partout.

Il s'attache à un **usage**, pas à un modèle : deux pélicases Tx et Rx sont souvent le même
matériel avec des rôles différents. C'est le matériel qui valide à l'application — un plan qui
demande une position 24 sur un switch qui n'en a que 12 le dit, et applique le reste.

Une position porte un **rôle de câblage**, pas seulement un VLAN :

| Rôle | Câblage | Une dérive veut dire |
|---|---|---|
| `machine` | équipement fixe du pélicase | quelque chose a bougé qui n'aurait pas dû — c'est marqué |
| `patch` | vers le patch, usage libre | le contrôleur a fait son travail — c'est normal |
| `trunk` | l'uplink | liste de VLAN, ou **tout** avec des exclusions |

Aucun n'est verrouillé côté contrôleur : sur le terrain, ne pas pouvoir déplacer un VLAN coûte
plus cher qu'un déplacement par erreur.

Un port d'accès n'est conforme que s'il est **membre untagged** du VLAN, pas seulement s'il en
porte le `pvid` : avec un bridge filtrant, c'est l'appartenance qui autorise la trame. Un port
au bon pvid mais membre de rien ne fait rien passer, et le diff le dit.

**Un plan se capture, il ne s'écrit pas.** On règle un équipement — à l'écran ou depuis le
contrôleur — puis « Capturer le plan de ce switch » fige le résultat sous un nom d'usage. Le modèle
décrit alors ce qui marche, pas ce qu'on croyait vouloir.

Une seule chose n'est pas déduite : **`machine` ou `patch`**. Rien sur le fil ne distingue un port
câblé à un équipement fixe d'un port qui va au patch. La capture rend tout en `patch` ; c'est à
toi de marquer les ports machine dans l'éditeur, une fois par famille.

La **base** d'un équipement est générée, pas recopiée : l'outil lit sa disposition réelle et
demande seulement **sur quelle position poser le trunk** — et, si on le veut, sur quelle position
poser un **port d'administration**. Le même générateur sert un hEX PoE à 6 ports et un CRS328 à 28.

Le trunk et l'admin reçoivent un **commentaire** (« Trunk », « Admin »), à la manière d'une
`description` Cisco — jamais un renommage. Un nom d'interface est référencé par tout le reste du
script et doit donc précéder ses usages ; un commentaire ne porte rien et ne peut casser personne.

Le **port d'administration** permet de rejoindre l'équipement sans passer par l'uplink. Il
n'élargit pas la surface d'attaque — qui a l'accès physique au coffre peut déjà se brancher sur le
trunk — mais il évite un déplacement le jour où l'amont ne porte pas le bon VLAN.

Et la préparation d'un pélicase ne connaît **aucun VLAN métier** : la base universelle pose le
bridge, l'uplink qui transporte tout, le parking, une adresse et un nom. L'affectation des VLAN
vient ensuite, et c'est elle qu'on capture.

La **dernière plage qui couvre une position l'emporte** : on écrit « 1–28 en accès 10 », puis
« 24 en trunk », et non l'inverse.

La comparaison et l'application passent par le même écran que le rappel de profil : on coche, on
applique, un point de restauration est pris avant d'écrire.

### Remplir : rapprocher ou remplir, ce n'est pas le même geste

| | Rapprochement | Remplissage |
|---|---|---|
| Pour | un switch **en service** | un switch **neuf**, ou à ramener d'un coup à un état connu |
| Comment | diff, on coche, on écrit élément par élément | réinitialisation, puis rejeu du script au démarrage |
| Réversible | oui — point de restauration automatique | non — l'équipement redémarre vide |

On ne rejoue **jamais** une configuration par-dessus une autre : l'import s'arrête au premier
doublon et laisse un état bâtard. Le remplissage repart donc d'un équipement vide.

**Deux familles de scripts, deux traitements.** Un *export brut* de RouterOS pose son adresse sur
une interface physique, en ligne 122 sur 141 : l'outil la hisse en tête et retire le doublon. Un
script *autoporteur* — dont l'adresse vit sur une interface qu'il crée lui-même, un
`099_VLAN_Mgmt` par exemple — n'est **ni préfixé ni amputé** : son ordre est sa sûreté. L'outil le
reconnaît tout seul, en regardant si l'interface qui porte l'adresse figure parmi celles que le
script fabrique.

Sur un script autoporteur, l'adresse, la passerelle et l'**identité** sont réécrites pour
l'équipement visé — l'identité venant de l'inventaire. C'est ce qui permet de remplir treize
pélicases depuis un seul gabarit sans qu'ils portent tous le nom du premier.

**Un export n'est pas un gabarit.** RouterOS exporte l'état *final* d'un bridge, `vlan-filtering=yes`
compris, sur la ligne qui le crée — donc avant que la table VLAN existe. Rejoué, un échec en cours
de route laisse un bridge qui filtre sans rien connaître : un équipement muet. Un script écrit à la
main garde l'ordre qui protège — construire d'abord, armer en dernière ligne — et s'enregistre
comme source par `POST switches/<sid>/configs/import`.

L'écran demande l'**adresse de la cible** — elle n'est jamais héritée de la source. Un profil ou une
sauvegarde porte l'adresse de l'équipement d'où il vient ; l'hériter mettrait deux switchs à la même
adresse. L'outil refuse d'ailleurs une adresse qui ne correspond pas à celle de l'inventaire : sinon
il perdrait l'équipement de vue au moment précis où il redémarre.

Puis vient l'**aperçu du script exact**, lignes retirées comprises et la raison de leur retrait. On
efface un switch après avoir lu ce qui le remplacera, pas avant. Une sauvegarde texte est prise juste
avant, et elle reste dans l'outil — hors de portée du reset.

Enfin l'attente est **sondée** : l'outil dit « revenu après 84 s » parce qu'il a interrogé
l'équipement, pas parce qu'il l'espère. S'il ne revient pas, il le dit aussi, et rappelle où se
trouve la sauvegarde.

### Où vit une sauvegarde

Sauvegarder un switch produit **deux exemplaires**, et ils ne protègent pas des mêmes choses :

| Exemplaire | Où | Ce qu'il vaut |
|---|---|---|
| **Export texte** | dans le volume de l'outil | survit à tout ce qui arrive à l'équipement, lisible, copiable |
| **Backup natif** | sur l'équipement | rappel **atomique**, et capture ce que l'export ne dit pas (certificats, clés) |

Le natif seul ne suffit pas : **`reset-configuration` efface les fichiers de l'équipement**, backups
compris. Une sauvegarde prise juste avant une remise à zéro disparaît donc avec elle — mesuré.
Seul survit l'`auto-before-reset.backup` que RouterOS écrit lui-même en réinitialisant.

L'écran le dit : une sauvegarde marquée `dans l'outil` a sa copie hors équipement ; une marquée
`absent de l'équipement` a perdu son backup natif — son bouton **Rappeler** disparaît, et il reste
le bouton **Texte** pour lire et copier l'export conservé.

### Repartir d'un switch vierge : l'accès d'abord

Un profil peut aussi servir à **remplir** un équipement remis à zéro, plutôt qu'à en rapprocher un
qui tourne. Le script que l'outil rend (« Voir » sur un profil) s'ouvre pour ça par un préambule :

```
/ip address add address=… interface=…
/ip route add dst-address=0.0.0.0/0 gateway=…
/ip service set [ find name=www ] disabled=no
```

Ce n'est pas de la coquetterie d'ordre. Un import RouterOS **s'arrête à la première ligne fautive et
ne revient pas en arrière**. Dans l'export que le switch produit lui-même, l'adresse d'administration
arrive en ligne 122 sur 141 : la moindre erreur au-dessus laisse un équipement muet, donc un
déplacement. Et la route compte autant que l'adresse — dès que l'administrateur n'est pas dans le
même sous-réseau, la réponse du switch part par la passerelle par défaut.

Pour la même raison, le **renommage** d'une interface fait partie du profil et s'applique avant tout
ce qui désigne l'interface par son nouveau nom.

**Le reset efface les fichiers de l'équipement.** `/system reset-configuration` emporte les
sauvegardes qui y sont stockées ; seul survit l'`auto-before-reset.backup` que RouterOS écrit
lui-même en réinitialisant. Une sauvegarde posée sur le switch n'est donc pas un filet contre un
reset — l'export texte, sorti de la boîte, en est un.

*Note sur l'export :* `/file` ne renvoie le contenu d'un fichier que s'il est petit. Au-delà,
l'outil rapatrie l'export par **FTP** ; le service `ftp` doit être actif sur l'équipement.

## Supervision & alertes e-mail

La vue **Supervision** (barre d'outils) couvre tout le parc :

- **Niveau 1 (auto)** — joignabilité des switchs vérifiée toutes les 30 s ; chaque transition
  (injoignable / redevenu joignable) est journalisée.
- **Niveau 2 (opt-in)** — depuis le détail d'un port, « 🔔 Surveiller… » pose un *moniteur*
  (métrique + seuil : erreurs, DOM Rx/Tx, température SFP, débit) échantillonné toutes les 60 s.
  Seuls les changements d'état (entrée en alerte / retour dans les seuils) sont journalisés.

**Alertes e-mail (carte « Alertes e-mail » de la Supervision).** Ces événements — panne **et**
retour à la normale — peuvent être remontés par e-mail via le **service Mail** global de
Bobi.Tools : on coche *Envoyer les alertes par e-mail* et, au besoin, on précise des
destinataires (vide = destinataires d'alerte par défaut du service). Un bouton *Envoyer un test*
valide la chaîne de bout en bout.

> Prérequis (administrateur) : dans **Réglages → Mail**, configurer le SMTP, **activer** le
> service et renseigner le **token (outils Docker)** ; puis **redéployer** l'outil
> (Réglages → Plugins) pour que le token soit injecté dans le conteneur. L'outil joint l'app
> hôte sur `host.docker.internal` ; l'envoi est *best-effort* et n'interrompt jamais la
> supervision.

## Grille VLAN en SW-P-08 (le pilotage de référence)

Le parc s'expose au contrôleur broadcast comme un **routeur SW-P-08**, sur une matrice dédiée
(réglage `swp08_vlan_matrix`, par défaut la **10**). Les ports sont les *destinations*, les VLAN
sont les *sources* : affecter un VLAN à un port, c'est faire un point de croisement.

Le service Ember+ continue de publier son ancienne matrice « Affectation VLAN » pendant la
transition — voir la section suivante. Les deux écrivent par le même chemin dans l'outil, donc
il n'y a **qu'une vérité matérielle**, seulement deux portes.

### Pourquoi ce protocole

Ember+ n'émet que des numéros : chaque crosspoint se câble à la main au contrôleur, un par un.
SW-P-08 est un protocole de routeur — le parc s'y ingère en bloc, avec ses noms.

### Douze caractères, et pas un de plus

Le protocole ne transporte que **4, 8 ou 12 caractères** par libellé, et le contrôleur **tronque
en silence**. Mesuré sur le VSM de production : 1992 sources sur 2000 arrivaient sous une seule
et même chaîne, parce que leurs noms ne différaient qu'au treizième caractère.

D'où la règle qui gouverne tout le nommage : **le discriminant tient en tête**.

| | Forme | Exemple |
|---|---|---|
| **Destination** (port) | `CODE Type-numéro` | `B01SW Eth-48` · `B01SW SFP-49` |
| **Source** (VLAN) | `VID_Nom` | `2_002_VLAN_E` (tronqué à 12) |

Le **code SW-P-08** se saisit dans la fiche du switch (5 caractères). Laissé vide, il est déduit
du nom — initiales des mots puis les chiffres : « Switch - Baie 01 » donne `SB01`, « Switch
B13-1 » donne `SB131`, « Péli BridgeM Tx #4 » donne `PBT4`. Si la proposition tombe sur un code
déjà pris, elle **s'écarte d'elle-même** en suffixant.

Le champ **se remplit pendant qu'on tape le nom** : on voit la proposition, et on l'ajuste si
elle ne convient pas. Dès qu'on y touche, elle cesse de suivre le nom — le champ appartient alors
à celui qui l'a écrit.

> Seul un code **saisi** est refusé en doublon. Bloquer sur une proposition automatique laissait
> l'opérateur sans issue : le champ était vide, et le message parlait d'un code qu'il n'avait pas
> écrit.
>
> En **édition**, le champ n'est jamais réécrit : le code d'un switch en service est l'identifiant
> auquel le contrôleur lie son câblage, et le remplacer d'office le déplacerait.

**Le numéro est celui de la FAMILLE, pas la position sur le châssis** — parce que c'est ainsi que
les équipements numérotent, et donc ce que l'exploitant lit sur la face avant :

| Transport | Ce que l'équipement rend | Ce qu'on publie |
|---|---|---|
| RouterOS | `ether1…24`, `sfp-sfpplus1…4` | `Eth-1…24`, `SFP-1…4` |
| RouterOS | `sfp+1…12`, `sfp28-1…2` | `SFP-1…12`, `S28-1…2` |
| NX-OS | `Ethernet1/1…54` | `Eth-1…54` |
| SwOS | `Port1…60`, sans type | `Eth-1…48`, `SFP-1…4`, `QSFP-1…8` |

Quand le nom **porte** son numéro, on le lit tel quel : c'est la vérité de l'équipement. SwOS,
lui, ne dit rien — ni le type, ni le rang dans la famille : c'est l'écran **Modèles** qui fournit
le découpage, avec ses plages (`1-48 Eth, 49-52 SFP, 53-60 QSFP`). Sans elles, ses douze ports
optiques se lisent tous « SFP ».

> **Pourquoi distinguer SFP+ et SFP28.** Sur un CCR2004, `sfp+1…12` et `sfp28-1…2` repartent
> **chacune à 1** : les confondre produirait deux ports nommés `SFP-1` sur le même switch, donc
> deux destinations indiscernables au contrôleur.

**Les cages éclatées.** Une cage QSFP+ se présente comme **quatre ports consécutifs**. Le suffixe
`×4` d'une plage le dit — `53-60 QSFP×4` — et les ports se nomment alors par **cage et voie**,
`QSFP-1.1` à `QSFP-2.4`, comme la sérigraphie. Sans ce suffixe ils se numéroteraient 1 à 8.

Ces mêmes plages servent aux **classes de blocs** du mappage de façade : le sélecteur propose
*cuivre · SFP · SFP28 · QSFP*, et résout par les plages quand elles sont saisies. Une seule
saisie, deux usages — pas deux vérités à tenir d'accord.

> **⚠ Sur SwOS, filtrer un bloc par MOTIF DE NOM ne marche pas.** SwOS nomme ses ports `Port1` à
> `PortN`, et rien d'autre : un motif « SFP+ » ou « QSFP+ » — ce que porte la sérigraphie — ne
> trouve alors aucun port, et le bloc reste vide sans rien dire. Choisissez la **classe**, qui se
> résout par les plages du modèle. Le motif garde son utilité là où l'équipement nomme vraiment
> ses ports, RouterOS et NX-OS.

Si `CODE QSFP-12` déborde des douze caractères, c'est le **type** qui s'abrège en `Q-12`, jamais
le numéro — seul discriminant.

### Numérotation

Identique à celle de la matrice Ember+ qu'elle remplace, pour ne rien renuméroter :

| Grandeur | Formule | Exemple — slot 2, port 19 |
|---|---|---|
| Destination affichée | `slot × 100 + position` | **219** |
| Source affichée | `VID + 10` | VLAN 82 → **92** |

La grille est **pré-dimensionnée** : 32 slots, soit les destinations 100 à 3299, et les VLAN 1 à
4094 en sources. Elle ne change donc jamais de taille — ajouter un switch ne modifie que des
libellés. Les destinations sans port réel portent le libellé d'inoccupation et sont épinglées sur
la source **Inexistant**.

| Source | Effet |
|---|---|
| **1** — `SHUT` | désactive le port |
| **2** — `TRUNK` | pseudo-source : les ports trunk y sont épinglés et **verrouillés** |
| **3** — `INEXISTANT` | pseudo-source des destinations sans port réel |
| **4 – 10** | réservé |
| **11 et +** | VLAN d'accès `source − 10` |

> **⚠ Ce qui est refusé, et pourquoi.** Un port **trunk** n'est pas commutable : c'est un uplink,
> le basculer coupe le switch du réseau. Les pseudo-sources ne sont pas assignables. Et un VLAN
> **inconnu du switch** est refusé — y compris quand sa base VLAN n'a pas encore été lue : ne rien
> savoir n'est pas une autorisation, et une affectation vers un VLAN inexistant isole le port.

### Autorisation d'écriture

`swp08_vlan_write_allow` filtre par adresse. Laissé vide, il **hérite** de `swp08_write_allow`
(la liste de l'IPG) plutôt que d'ouvrir en grand. Commuter un VLAN sur le fabric n'ayant pas le
même poids que router un signal, la liste séparée permet de restreindre l'un sans l'autre.

### Fraîcheur

Le service relit le plan de l'outil au plus toutes les 10 secondes, et l'outil le sert depuis son
cache de fond — **aucune lecture réseau vers les switchs sur le chemin d'affichage**. Après une
écriture, le plan est relu immédiatement pour que le tally suivant reflète le geste. Si l'outil ne
répond pas, le dernier plan connu est conservé : une grille qui disparaît casse une configuration
de contrôleur, des libellés d'une minute ne coûtent rien.

## Ce que l'arbre Ember+ porte encore

La matrice « Affectation VLAN » a été **retirée** : elle faisait double emploi avec la grille
SW-P-08 ci-dessus, et deux portes vers le même geste n'apportaient rien. Sa numérotation a été
reprise à l'identique, donc un port connu sous le numéro 219 se retrouve au même endroit.

L'outil reste un contributeur Ember+ pour ce qui n'est pas du routage — et c'est ce qu'Ember+
fait bien, un paramètre se lisant et s'écrivant à l'unité :

- **un nœud par switch**, portant son **nom** d'inventaire, avec *Joignable* et *Adresse* ;
- **par port** : *Description* et *Activé*, modifiables ;
- **Rappel config** : l'énumération des profils L2 applicables au switch.

> **⚠ Le nom du switch est un contrat.** Le nom d'inventaire est l'**identifiant Ember+** du
> nœud, et un contrôleur broadcast lie son câblage à l'identifiant, pas au numéro de chemin :
> **renommer un switch déplace son câblage**. Fixez le nom **avant** de câbler l'arbre. Deux
> switchs de même nom donnent deux nœuds indistinguables — le cas est signalé dans le journal
> de l'outil, mais rien n'est renommé d'office.

## Sécurité

Les identifiants sont stockés dans le volume du conteneur (root-only, isolé), jamais
exposés au navigateur. Le chiffrement au repos et le transport SSH (netmiko) sont prévus
(voir `meta.json` → Bugs connus).

## Anatomie (gabarit runtime=docker)

| Fichier | Rôle |
|---|---|
| `plugin.json` | manifeste : `runtime: docker`, `docker.{image,port,build,volume}` |
| `Dockerfile` | image autonome (+ `pip install requests`) |
| `server.py` | service HTTP du conteneur : inventaire + drivers `NxapiDriver` / `SimDriver` |
| `page.html/js/css` | UI servie par l'app, parle au conteneur via `ctx.api(...)` |
