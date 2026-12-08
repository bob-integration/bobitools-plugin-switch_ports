# Pilotage de switch — version terrain

Un exécutable, aucune installation. Pour mettre un switch en service sur site depuis un
portable : lui poser son adresse et sa passerelle, appliquer un gabarit VLAN et un plan de
ports, vérifier.

## Construire

À lancer **sur la machine cible** — PyInstaller ne fait pas de compilation croisée, un binaire
macOS se construit sur macOS :

```bash
cd plugins/switch_ports/standalone
./build.sh
```

Le script **vérifie d'abord** que rien ne manque : PyInstaller devine les dépendances en
analysant le point d'entrée, or le code de l'outil lui arrive comme de simples données et ses
imports ne sont jamais vus. Ils sont donc déclarés explicitement, et confrontés au code à chaque
construction — un oubli ne se verrait sinon qu'au premier lancement, sur le terrain, chez
quelqu'un d'autre.

Résultat : `dist/pilotage-switch`, 40 à 60 Mo. Aucune dépendance à installer sur la machine qui
l'utilisera — ni Python, ni Docker.

## Le mettre à disposition

Une fois construit, déposez `dist/pilotage-switch` depuis l'instance centrale :
**Outils → Inventaire → Version terrain (portable)…**. Les suivants n'auront plus qu'à le
télécharger — sans dépôt git, sans terminal.

L'écran affiche la version de l'outil à côté du binaire, et signale quand celui-ci a vieilli :
un exécutable ne se met pas à jour tout seul.

## Utiliser

Double-cliquer, ou en ligne de commande :

```bash
./pilotage-switch
```

Un navigateur s'ouvre sur `http://127.0.0.1:8098/`. Les ports sont choisis libres au démarrage :
un portable a souvent déjà quelque chose sur 8080.

L'inventaire, les gabarits et les sauvegardes vivent dans un dossier **`donnees/`** créé à côté
de l'exécutable. Le déplacer déplace tout ; le supprimer repart de zéro.

## Ce qui est identique au central

Le code qui parle aux switchs est **le même fichier** — `server.py`, `common.py`, `drivers/`,
repris sans modification. Les trois transports (NX-OS, RouterOS, SwOS), les garde-fous, les
points de restauration, les libellés : tout se comporte comme en central. Une divergence serait
une seconde vérité, et c'est ce qu'on refuse.

## Ce qui ne suit pas

| | Pourquoi |
|---|---|
| **Grille SW-P-08**, arbre Ember+ | Ils vivent dans le socle, pas dans l'outil |
| Comptes, rôles, groupes | Idem — un seul opérateur, devant sa machine |
| Journal d'audit | Idem |
| Alertes e-mail | Dépendent du service Mail du socle |

Aucun n'est utile pour mettre un switch en service.

## L'inventaire part vierge, et c'est voulu

Les mots de passe d'administration sont stockés **en clair** dans `donnees/switches.json`.
Acceptable dans un volume Docker sur un serveur contrôlé ; beaucoup moins sur un portable qui
sort du bâtiment.

Pour emporter un inventaire malgré tout, utiliser l'export **sans mots de passe** de l'instance
centrale, et les ressaisir sur place. Et chiffrer le disque du portable — c'est la seule
protection qui vaille si la machine est perdue.

Ce qui est fait sur le terrain **ne remonte pas tout seul** : au retour, exporter depuis le
portable et réimporter en central, ou ressaisir. C'est un geste explicite, donc oubliable —
mieux vaut le savoir.
