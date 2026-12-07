#!/usr/bin/env bash
# Forced command da chave de deploy do CI (authorized_keys). Instalado fora do
# checkout, em ~/iconomy/bin/ssh-deploy, para sobreviver ao reset do repo.
# Aceita só um SHA opcional; qualquer outro comando é recusado sem executar.
set -euo pipefail

cmd=${SSH_ORIGINAL_COMMAND:-}
if [[ -z $cmd ]]; then
  exec "$HOME/iconomy/bin/auto-deploy.sh"
elif [[ $cmd =~ ^[0-9a-f]{7,40}$ ]]; then
  exec "$HOME/iconomy/bin/auto-deploy.sh" "$cmd"
fi

echo "recusado: esta chave só aceita um SHA de commit (hex, 7-40 caracteres)" >&2
exit 2
