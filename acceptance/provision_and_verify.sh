#!/usr/bin/env bash
# Bootstrap Ubuntu 24.04 target, provision A & B, deploy a1 & b1, and verify Nginx routing (#33).
set -euo pipefail

INVENTORY="${INVENTORY:-acceptance/.generated/inventory.ini}"
KNOWN_HOSTS="${KNOWN_HOSTS:-acceptance/.generated/known_hosts}"
RELEASES_DIR="${RELEASES_DIR:-acceptance/.generated/releases}"
ALPHA_DOMAIN="${ALPHA_DOMAIN:-alpha.recette.local}"
BETA_DOMAIN="${BETA_DOMAIN:-beta.recette.local}"

if [ ! -f "$INVENTORY" ]; then
  echo "Inventory not found: ${INVENTORY}. Run acceptance/multipass-up.sh or set INVENTORY." >&2
  exit 1
fi

export ANSIBLE_ROLES_PATH="src/deploykit/ansible/roles"
export ANSIBLE_HOST_KEY_CHECKING="True"
if [ -f "$KNOWN_HOSTS" ]; then
  export ANSIBLE_SSH_ARGS="-o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=${KNOWN_HOSTS}"
fi

echo "1. Building witness release archives (app_alpha a1/a2, app_beta b1)..."
MANIFEST_JSON="$(uv run --no-sync python acceptance/build_witness_releases.py --output-dir "$RELEASES_DIR")"
A1_PATH="$(printf '%s' "$MANIFEST_JSON" | uv run --no-sync python -c 'import json,sys; print(json.load(sys.stdin)["a1"]["archive_path"])')"
A1_SHA="$(printf '%s' "$MANIFEST_JSON" | uv run --no-sync python -c 'import json,sys; print(json.load(sys.stdin)["a1"]["sha256"])')"
B1_PATH="$(printf '%s' "$MANIFEST_JSON" | uv run --no-sync python -c 'import json,sys; print(json.load(sys.stdin)["b1"]["archive_path"])')"
B1_SHA="$(printf '%s' "$MANIFEST_JSON" | uv run --no-sync python -c 'import json,sys; print(json.load(sys.stdin)["b1"]["sha256"])')"

echo "2. Bootstrapping Ubuntu 24.04 base stack (systemd, Nginx, PostgreSQL)..."
uv run --no-sync ansible-playbook -i "$INVENTORY" src/deploykit/ansible/playbooks/bootstrap.yml

echo "3. Verifying systemd, Nginx, and PostgreSQL on target..."
uv run --no-sync ansible all -i "$INVENTORY" -b -m shell \
  -a "systemctl is-active nginx && systemctl is-active postgresql && pg_isready -h localhost"

echo "4. Provisioning app_alpha (${ALPHA_DOMAIN}) and app_beta (${BETA_DOMAIN})..."
ALPHA_DB_PASS="${ALPHA_DB_PASS:-recette_alpha_db_pass}"
BETA_DB_PASS="${BETA_DB_PASS:-recette_beta_db_pass}"

ALPHA_ENV="$(printf 'DJANGO_ALLOWED_HOSTS=%s,localhost,127.0.0.1\nPOSTGRES_DB=app_alpha\nPOSTGRES_USER=app_alpha\nPOSTGRES_PASSWORD=%s\nPOSTGRES_HOST=127.0.0.1\n' "$ALPHA_DOMAIN" "$ALPHA_DB_PASS")"
BETA_ENV="$(printf 'DJANGO_ALLOWED_HOSTS=%s,localhost,127.0.0.1\nPOSTGRES_DB=app_beta\nPOSTGRES_USER=app_beta\nPOSTGRES_PASSWORD=%s\nPOSTGRES_HOST=127.0.0.1\n' "$BETA_DOMAIN" "$BETA_DB_PASS")"

uv run --no-sync ansible-playbook -i "$INVENTORY" src/deploykit/ansible/playbooks/provision.yml \
  -e "app_name=app_alpha" -e "app_domain=${ALPHA_DOMAIN}" -e "app_db_password=${ALPHA_DB_PASS}" \
  -e "{\"app_env_content\": $(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$ALPHA_ENV")}"
uv run --no-sync ansible-playbook -i "$INVENTORY" src/deploykit/ansible/playbooks/provision.yml \
  -e "app_name=app_beta" -e "app_domain=${BETA_DOMAIN}" -e "app_db_password=${BETA_DB_PASS}" \
  -e "{\"app_env_content\": $(python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$BETA_ENV")}"

echo "5. Deploying a1 (app_alpha) and b1 (app_beta)..."
uv run --no-sync ansible-playbook -i "$INVENTORY" \
  src/deploykit/ansible/playbooks/prepare_release.yml \
  src/deploykit/ansible/playbooks/activate_release.yml \
  -e "app_name=app_alpha app_domain=${ALPHA_DOMAIN} release_id=a1 allow_migrations=true archive_src=${A1_PATH} archive_sha256=${A1_SHA}"

uv run --no-sync ansible-playbook -i "$INVENTORY" \
  src/deploykit/ansible/playbooks/prepare_release.yml \
  src/deploykit/ansible/playbooks/activate_release.yml \
  -e "app_name=app_beta app_domain=${BETA_DOMAIN} release_id=b1 allow_migrations=true archive_src=${B1_PATH} archive_sha256=${B1_SHA}"

echo "6. Verifying distinct Nginx responses for app_alpha and app_beta..."
uv run --no-sync ansible all -i "$INVENTORY" -b -m shell -a "
set -eu
curl -fsS -H 'Host: ${ALPHA_DOMAIN}' http://127.0.0.1/api/version/ | grep -q '\"app\": \"app_alpha\"'
curl -fsS -H 'Host: ${ALPHA_DOMAIN}' http://127.0.0.1/api/version/ | grep -q '\"release_id\": \"a1\"'
curl -fsS -H 'Host: ${ALPHA_DOMAIN}' http://127.0.0.1/dashboard/42 | grep -q 'id=\"root\"'
curl -fsS -H 'Host: ${BETA_DOMAIN}' http://127.0.0.1/api/version/ | grep -q '\"app\": \"app_beta\"'
curl -fsS -H 'Host: ${BETA_DOMAIN}' http://127.0.0.1/api/version/ | grep -q '\"release_id\": \"b1\"'
"
echo "Acceptance target ready: app_alpha=a1 (${ALPHA_DOMAIN}) and app_beta=b1 (${BETA_DOMAIN})."
