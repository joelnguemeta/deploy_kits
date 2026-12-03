#!/usr/bin/env bash
# Provision a disposable Ubuntu 24.04 Multipass VM for DeployKit acceptance (issue #33).
set -euo pipefail

VM_NAME="${VM_NAME:-deploykit-recette}"
SSH_KEY_PATH="${SSH_KEY_PATH:-$HOME/.ssh/id_ed25519}"
OUT_DIR="${OUT_DIR:-acceptance/.generated}"

if ! command -v multipass >/dev/null 2>&1; then
  echo "Multipass is required on macOS (brew install --cask multipass)." >&2
  exit 1
fi

if [ ! -f "${SSH_KEY_PATH}.pub" ]; then
  echo "Public SSH key not found at ${SSH_KEY_PATH}.pub. Set SSH_KEY_PATH to an existing key." >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
PUB_KEY="$(cat "${SSH_KEY_PATH}.pub")"

CLOUD_INIT="${OUT_DIR}/cloud-init.yml"
cat > "$CLOUD_INIT" <<EOF
#cloud-config
users:
  - name: deploy
    groups: sudo
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys:
      - ${PUB_KEY}
EOF

echo "Launching Ubuntu 24.04 Multipass VM '${VM_NAME}'..."
multipass launch 24.04 \
  --name "$VM_NAME" \
  --cpus 2 \
  --memory 2G \
  --disk 15G \
  --cloud-init "$CLOUD_INIT"

VM_IP="$(multipass info "$VM_NAME" --format json | python3 -c 'import json,sys; d=json.load(sys.stdin)["info"]; v=next(iter(d.values())); print(v["ipv4"][0] if v.get("ipv4") else "")')"
if [ -z "$VM_IP" ]; then
  echo "Unable to determine IPv4 address for VM '${VM_NAME}'." >&2
  exit 1
fi

KNOWN_HOSTS="${OUT_DIR}/known_hosts"
ssh-keyscan -T 10 -t ed25519 "$VM_IP" > "$KNOWN_HOSTS"

INVENTORY="${OUT_DIR}/inventory.ini"
cat > "$INVENTORY" <<EOF
[recette]
${VM_IP} ansible_user=deploy ansible_ssh_private_key_file=${SSH_KEY_PATH}
EOF

echo "VM ready: name=${VM_NAME} ip=${VM_IP}"
echo "Inventory: ${INVENTORY}"
echo "Known hosts: ${KNOWN_HOSTS}"
