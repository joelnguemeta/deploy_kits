# DeployKit (`deploy_kits`)

DeployKit automatise le déploiement natif multi-applications de **Django + React** sur VPS **Ubuntu 24.04** avec Python (Typer + Pydantic v2) et Ansible embarqué.

## Installation

Prérequis : Python 3.12+ et [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync --locked
# Avec Ansible, ansible-lint et Molecule :
uv sync --locked --group ansible
```

## Commandes CLI (`deploykit`)

| Commande | Rôle |
| --- | --- |
| `deploykit validate [deploykit.yml]` | Valide le fichier `deploykit.yml` hors ligne sans exposer de secret. |
| `deploykit package --app ... --release-id ...` | Assemble `backend/`, `frontend_dist/` (+ marqueur `deploykit-release.json`) et `manifest.json` en `.tar.gz` avec empreinte SHA-256. |
| `deploykit lock --config ... --scope app\|vps -- <cmd>` | Acquiert le verrou noyau (`fcntl.flock`, ordre canonique `vps.lock` → `app-<app>.lock`) avant toute mutation et journalise les étapes confirmées (détection de coupure SSH, code `74`). |
| `deploykit status --config ... [--include-logs] [--json]` | Affiche la dernière étape confirmée, la phase avant/après bascule, la cible `current`, l'état des migrations et les versions HTTP observables (backend + frontend). |
| `deploykit logs --config ...` | Collecte un extrait borné et filtré de `deploykit-<app>-web.service` en masquant les secrets connus. |
| `deploykit rollback --config ...` | Restaure sous verrou la release précédente après contrôle fail-closed de compatibilité du schéma, puis vérifie les versions servies en HTTP. |

Un exemple de configuration est fourni dans [`examples/deploykit.yml`](examples/deploykit.yml).

## Playbooks Ansible embarqués

Embarqués dans le wheel sous `src/deploykit/ansible/` :

- `playbooks/bootstrap.yml` : socle Ubuntu 24.04 (PostgreSQL localhost, Nginx avec rejet `444` par défaut, `/opt/apps`, `/run/deploykit/locks`).
- `playbooks/provision.yml` : isolation multi-applications (`app_isolation`, `postgresql_app`, `gunicorn_app` sur socket Unix, `nginx_app` avec fallback SPA, `/api/`, `/admin/`, `/healthz/`, `/static/`, `/media/`).
- `playbooks/prepare_release.yml` : transfert et vérification SHA-256/intégrité (`release_prepare`), virtualenv dédié (`release_venv`), `collectstatic` isolé (`release_static`) et migrations contrôlées (`release_migrate`) sans modifier `current`.
- `playbooks/activate_release.yml` : bascule atomique de `current` + redémarrage ciblé du service (`release_activate`) puis contrôle HTTP backend + frontend via Nginx (`release_verify`).

## Workflows CI/CD

- `.github/workflows/ci-python.yml` : `ruff`, `ty`, `pytest` (sans secret).
- `.github/workflows/ci-ansible.yml` : `ansible-lint` (profil `production`) + Molecule sur Ubuntu 24.04 systemd.
- `.github/workflows/ci-distribution.yml` : construction et vérification du wheel hors checkout (`scripts/verify_wheel.py`).
- `.github/workflows/ci-release.yml` : workflow réutilisable (`workflow_call`) construisant, publiant et vérifiant l'archive de release.
- `.github/workflows/cd-deploy.yml` : livraison manuelle (`workflow_dispatch`) vers l'environnement `recette`, clé hôte SSH vérifiée avant mutation, concurrence par cible + application (`cancel-in-progress: false`), et résumé vérifié dans `GITHUB_STEP_SUMMARY`.

## Recette et exploitation

- [VM de recette Ubuntu 24.04 (Multipass / SSH) et applications témoins A & B](docs/acceptance-vm.md)
- [Livraison de A par un deuxième utilisateur et test navigateur Playwright](docs/acceptance-second-user.md)
- [Scénario de panne Gunicorn, diagnostic filtré et récupération](docs/acceptance-failure-recovery.md)
- [Contrôles avant reprise après une interruption SSH](docs/recovery.md)

## Principes de développement

- **KISS** — Choisir la solution la plus simple qui satisfait les critères du ticket et rend les cas d’échec compréhensibles. Une fonction suffit souvent pour une étape de livraison.
- **SOLID** — Donner à chaque composant une responsabilité claire. Par exemple, le modèle de configuration valide les champs et la CLI présente les erreurs. Introduire une interface lorsqu’elle facilite un remplacement ou un test concret.
- **DRY** — Définir chaque règle métier à un seul endroit. Par exemple, le déploiement et le rollback devraient partager la même vérification de version HTTP. Mutualiser deux traitements quand ils doivent évoluer ensemble.

En revue de PR, appliquer ces principes avec discernement, en tenant compte de la lisibilité, de la fiabilité et du coût de maintenance.
