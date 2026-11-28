# Parcours de recette : livraison de A par un deuxième utilisateur

Ce parcours valide qu'un collègue (sans accès SSH local sur le VPS) peut livrer une nouvelle version de l'application **A (`app_alpha`)** depuis GitHub Actions, vérifier le rendu React + API, et constater que l'application témoin **B (`app_beta`)** reste joignable.

## 1. Déclencher la livraison depuis GitHub Actions

1. Ouvrir l'onglet **Actions** du dépôt GitHub → sélectionner **CD · Deploy Recette** (`.github/workflows/cd-deploy.yml`).
2. Cliquer sur **Run workflow** depuis la branche `main` avec :
   - `target_name`: `recette`
   - `app_name`: `app_alpha`
   - `app_domain`: `alpha.recette.local` (ou le domaine de recette configuré)
   - `release_id`: `a2`
   - `allow_migrations`: `false` (sauf si des migrations sont attendues)
3. Attendre la fin du run et vérifier dans le **Job Summary** (`GITHUB_STEP_SUMMARY`) :
   - statut **SUCCEEDED**,
   - révisions backend et frontend consignées,
   - empreinte **SHA-256** de l'archive validée,
   - versions HTTP observées : backend = `a2`, frontend = `a2`.

## 2. Vérifier le navigateur (route profonde React + nouvelle API + témoin B)

### Vérification automatisée (Playwright pour Python + pytest)

Installer Playwright dans un environnement dédié (`uv pip install playwright && playwright install chromium`), puis exécuter :

```bash
DEPLOYKIT_E2E_ALPHA_URL=http://alpha.recette.local \
DEPLOYKIT_E2E_BETA_URL=http://beta.recette.local \
DEPLOYKIT_E2E_EXPECTED_RELEASE=a2 \
uv run --no-sync pytest -v acceptance/test_browser_e2e.py
```

Le test automatisé vérifie :
- ouverture et **rechargement** d'une route profonde React (`/dashboard/projects/42`),
- affichage dans la page de la donnée issue de la nouvelle API (`/api/version/` → `app_alpha:a2`),
- marqueur frontend `/deploykit-release.json` égal à `a2`,
- disponibilité continue du témoin **B** (`/healthz/` et `/api/version/` → `app_beta`).

## 3. Fiche de consignation de la recette

| Champ | Valeur relevée |
| --- | --- |
| Opérateur (2e utilisateur) | _à compléter_ |
| Date / heure | _à compléter_ |
| Révision Git (backend / frontend) | _à compléter_ |
| Empreinte SHA-256 de l'archive | _à compléter_ |
| Release attendue / observée (A) | `a2` / _à compléter_ |
| Route profonde React + reload OK | _oui / non_ |
| Donnée nouvelle API visible dans la page | _oui / non_ |
| Témoin B joignable pendant et après | _oui / non_ |
| Interventions manuelles nécessaires | _aucune / détailler_ |
| Retour sur la clarté du parcours | _à compléter_ |
