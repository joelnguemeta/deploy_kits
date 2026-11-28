# VM de recette Ubuntu 24.04 et applications témoins (A & B)

Ce guide permet de préparer une cible Ubuntu 24.04 reproductible avec deux applications isolées :

- **Application A (`app_alpha`)** : Django + React, livrée avec deux versions identifiables (`a1` = `Alpha v1`, `a2` = `Alpha v2`).
- **Application témoin B (`app_beta`)** : Django + React indépendante (`b1` = `Beta witness`), servant à vérifier la non-régression multi-applications.

## Option 1 — VM Ubuntu 24.04 jetable sur macOS (Multipass)

```bash
bash acceptance/multipass-up.sh
```

Le script crée la VM `deploykit-recette` (Ubuntu 24.04, 2 vCPU, 2 Go RAM), configure l'utilisateur SSH `deploy`, enregistre la clé hôte dans `acceptance/.generated/known_hosts` et génère `acceptance/.generated/inventory.ini`.

## Option 2 — VPS Ubuntu 24.04 distant via inventaire SSH

Créer votre propre inventaire SSH (et fichier `known_hosts` vérifié) :

```ini
[recette]
203.0.113.10 ansible_user=deploy ansible_ssh_private_key_file=~/.ssh/deploykit_recette
```

Puis exporter `INVENTORY` et `KNOWN_HOSTS` avant l'étape suivante.

## Provisionnement et vérification initiale (systemd, Nginx, PostgreSQL, A & B)

```bash
bash acceptance/provision_and_verify.sh
```

Ce script :
1. Construit les trois archives vérifiées (`a1`, `a2` pour `app_alpha`, `b1` pour `app_beta`) via `acceptance/build_witness_releases.py`.
2. Exécute `bootstrap.yml` et vérifie `systemd`, `nginx` et `postgresql` (`pg_isready`).
3. Provisionne `app_alpha` (`alpha.recette.local`) et `app_beta` (`beta.recette.local`).
4. Déploie `a1` sur `app_alpha` et `b1` sur `app_beta`.
5. Vérifie leurs réponses distinctes via Nginx (`/api/version/`, `/healthz/`, `/deploykit-release.json` et la route React profonde `/dashboard/42`).

## Nettoyage de la VM jetable

```bash
multipass delete --purge deploykit-recette
rm -rf acceptance/.generated
```
