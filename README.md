# deploy_kits
DeployKit automatise le déploiement natif de Django et React sur VPS avec Python et Ansible.

## Principes de développement

- **KISS** — Choisir la solution la plus simple qui satisfait les critères du ticket et rend les cas d’échec compréhensibles. Une fonction suffit souvent pour une étape de livraison.
- **SOLID** — Donner à chaque composant une responsabilité claire. Par exemple, le modèle de configuration valide les champs et la CLI présente les erreurs. Introduire une interface lorsqu’elle facilite un remplacement ou un test concret.
- **DRY** — Définir chaque règle métier à un seul endroit. Par exemple, le déploiement et le rollback devraient partager la même vérification de version HTTP. Mutualiser deux traitements quand ils doivent évoluer ensemble.

En revue de PR, appliquer ces principes avec discernement, en tenant compte de la lisibilité, de la fiabilité et du coût de maintenance.
