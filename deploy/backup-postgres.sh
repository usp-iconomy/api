#!/bin/sh
set -eu
umask 077

if [ -z "${BACKUP_DIR:-}" ] || [ "$BACKUP_DIR" = "/" ]; then
  echo "Defina BACKUP_DIR para um diretório persistente de backup." >&2
  exit 2
fi
case "$BACKUP_DIR" in
  /*) ;;
  *) echo "BACKUP_DIR precisa ser um caminho absoluto." >&2; exit 2 ;;
esac

deploy_dir="$(CDPATH= cd -- "$(dirname "$0")" && pwd)"
compose_file="$deploy_dir/compose.prod.yml"
project_name="${COMPOSE_PROJECT_NAME:-usp-iconomy}"
timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
destination="$BACKUP_DIR/$timestamp"
partial="$destination.partial"
mkdir -p "$partial"
trap 'rm -rf -- "$partial"' EXIT

docker compose --project-name "$project_name" --env-file "$deploy_dir/.env" --file "$compose_file" exec --no-TTY postgres \
  sh -c 'pg_dump --format=custom --username "$POSTGRES_USER" "$POSTGRES_DB"' \
  > "$partial/app.dump"
docker compose --project-name "$project_name" --env-file "$deploy_dir/.env" --file "$compose_file" exec --no-TTY postgres \
  sh -c 'pg_dump --format=custom --username "$KEYCLOAK_DB_USER" keycloak' \
  > "$partial/keycloak.dump"
mv "$partial" "$destination"

if [ -n "${BACKUP_REMOTE:-}" ]; then
  if ! command -v rclone >/dev/null 2>&1; then
    echo "BACKUP_REMOTE está configurado, mas rclone não está instalado." >&2
    exit 3
  fi
  rclone copy "$destination" "${BACKUP_REMOTE%/}/$timestamp"
  rclone delete "${BACKUP_REMOTE%/}" --min-age 14d
else
  echo "BACKUP_REMOTE não definido; a cópia permanece somente neste host." >&2
fi

find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -mtime +14 -exec rm -rf -- {} +
if [ -n "${BACKUP_REMOTE:-}" ]; then
  echo "Backup local e remoto criado em $timestamp."
else
  echo "Backup criado em $destination; configure BACKUP_REMOTE para cópia fora deste host." >&2
fi
