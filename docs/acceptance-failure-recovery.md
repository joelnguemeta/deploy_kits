# Recette de panne Gunicorn et récupération (rollback)

Ce scénario valide qu'un opérateur peut diagnostiquer un échec de démarrage Gunicorn sur **A (`app_alpha`)**, vérifier que le témoin **B (`app_beta`)** reste disponible en continu, puis restaurer une release compatible et vérifier sa version en HTTP.

## 1. Construire la release défaillante (`a_broken`)

```bash
uv run --no-sync python acceptance/failure_recovery_drill.py build-broken \
  --output-dir acceptance/.generated/releases \
  --app app_alpha \
  --release-id a_broken
```

La release `a_broken` possède un `wsgi.py` qui lève une exception au démarrage de Gunicorn (sans modifier le schéma PostgreSQL).

## 2. Sonder le témoin B en parallèle pendant la livraison et la reprise

Dans un second terminal, lancer la sonde horodatée sur **B (`beta.recette.local`)** :

```bash
uv run --no-sync python acceptance/failure_recovery_drill.py poll-witness \
  --base-url http://<VM_IP> \
  --domain beta.recette.local \
  --duration 60 \
  --interval 1 > acceptance/.generated/witness-b.json
```

## 3. Livrer `a_broken` sur A puis lire le diagnostic filtré

1. Déployer `a_broken` sur `app_alpha` (la livraison échoue lors de l'activation / vérification HTTP).
2. Inspecter l'état et les journaux Gunicorn filtrés (aucun secret, aucun log de B) :
   ```bash
   deploykit status --config deploykit.yml --include-logs
   ```
3. Identifier :
   - l'étape en défaut (`activate_release` / `verify_http`),
   - la cause racine dans l'extrait Gunicorn (`Simulated Gunicorn startup failure`),
   - la version HTTP observée (`unknown (service unavailable)`),
   - l'état des migrations (`schema_changed=false`).

## 4. Restaurer la release compatible et vérifier sa version

```bash
deploykit rollback --config deploykit.yml
```

Vérifier :
- `current` pointe de nouveau vers la release précédente (`a2` ou `a1`),
- les versions HTTP backend (`/healthz/`) et frontend (`/deploykit-release.json`) concordent,
- toutes les sondes horodatées du témoin **B** dans `acceptance/.generated/witness-b.json` affichent `status: "ok"`.

## 5. Consignation

| Champ | Résultat |
| --- | --- |
| Étape en défaut identifiée | _à compléter_ |
| Cause lisible sans fuite de secret | _oui / non_ |
| Release restaurée et vérifiée en HTTP | _à compléter_ |
| Témoin B 100 % joignable (horodatages) | _oui / non_ |
| Aide ou ajustement requis | _aucun / détailler_ |
