# Contrôles avant reprise après une interruption SSH

Lorsqu'une opération distante (`deploy`, `rollback`, `provision`) perd sa connexion SSH ou que la session de verrouillage est interrompue en cours de mutation, DeployKit enregistre l'opération en statut `uncertain` avec :

- la **dernière étape confirmée** (`last_confirmed_step`),
- l'**étape en cours au moment de la coupure** (`current_step`).

DeployKit ne signale jamais un succès dans ce cas (code de sortie `74`) et bloque toute relance automatique tant que l'état distant n'a pas été vérifié.

## Vérifications obligatoires sur le VPS avant reprise

Remplacer `<app>` et `<domain>` par les valeurs de votre `deploykit.yml` :

1. **Cible active (`current`)** :
   ```bash
   readlink -f /opt/apps/<app>/current
   ```
2. **Dernière bascule enregistrée** :
   ```bash
   cat /opt/apps/<app>/shared/state/activation.json
   ```
3. **État des migrations Django (schéma modifié ou non)** :
   ```bash
   cat /opt/apps/<app>/shared/state/last-migrations.json
   ```
4. **État du service Gunicorn et journaux récents** :
   ```bash
   systemctl status deploykit-<app>-web.service
   journalctl -u deploykit-<app>-web.service -n 50 --no-pager
   ```
5. **Versions effectivement servies via Nginx** :
   ```bash
   curl -fsS -H "Host: <domain>" http://127.0.0.1/healthz/
   curl -fsS -H "Host: <domain>" http://127.0.0.1/deploykit-release.json
   ```

## Reprise après vérification

Une fois l'état distant confirmé (et les éventuelles corrections effectuées), relancer l'opération avec l'option `--acknowledge-uncertain` pour acquitter explicitement l'état précédent.
