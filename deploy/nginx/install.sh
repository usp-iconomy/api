#!/bin/sh
# Gera os vhosts a partir de deploy/.env e instala no nginx do host.
#   ./install.sh render   -> só gera em deploy/nginx/out/ (sem sudo)
#   ./install.sh install  -> gera, copia para /etc/nginx, testa e recarrega
# Os certificados (certbot) precisam existir antes do install.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
envfile="$here/../.env"
[ -f "$envfile" ] || { echo "falta $envfile" >&2; exit 1; }

get() { sed -n "s/^$1=//p" "$envfile" | tail -1; }
API_HOST=$(get API_HOST); AUTH_HOST=$(get AUTH_HOST)
API_LOCAL_PORT=$(get API_LOCAL_PORT); AUTH_LOCAL_PORT=$(get AUTH_LOCAL_PORT)
API_LOCAL_PORT=${API_LOCAL_PORT:-8200}; AUTH_LOCAL_PORT=${AUTH_LOCAL_PORT:-8280}
allow=$(get ADMIN_IP_ALLOWLIST)
[ -n "$API_HOST" ] && [ -n "$AUTH_HOST" ] || { echo "API_HOST e AUTH_HOST são obrigatórios" >&2; exit 1; }

ADMIN_ALLOW_RULES=""
for ip in $allow; do
  ADMIN_ALLOW_RULES="${ADMIN_ALLOW_RULES}        allow ${ip};
"
done
export API_HOST AUTH_HOST API_LOCAL_PORT AUTH_LOCAL_PORT ADMIN_ALLOW_RULES

vars='${API_HOST} ${AUTH_HOST} ${API_LOCAL_PORT} ${AUTH_LOCAL_PORT} ${ADMIN_ALLOW_RULES}'
mkdir -p "$here/out"
envsubst "$vars" < "$here/api.conf.template"  > "$here/out/iconomy-api.conf"
envsubst "$vars" < "$here/auth.conf.template" > "$here/out/iconomy-auth.conf"
echo "gerado em $here/out/"

[ "${1:-render}" = install ] || exit 0
sudo install -m 644 "$here/iconomy-limits.conf" /etc/nginx/conf.d/iconomy-limits.conf
sudo install -m 644 "$here/out/iconomy-api.conf"  /etc/nginx/sites-available/iconomy-api
sudo install -m 644 "$here/out/iconomy-auth.conf" /etc/nginx/sites-available/iconomy-auth
sudo ln -sf /etc/nginx/sites-available/iconomy-api  /etc/nginx/sites-enabled/iconomy-api
sudo ln -sf /etc/nginx/sites-available/iconomy-auth /etc/nginx/sites-enabled/iconomy-auth
sudo nginx -t
sudo systemctl reload nginx
echo "nginx recarregado"
