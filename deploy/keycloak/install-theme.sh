#!/usr/bin/env bash
# Instala o tema de login do Keycloak (usp-iconomy-theme.jar) em deploy/keycloak/providers/
# e recria o container keycloak só quando o jar muda. Idempotente: pode rodar a cada deploy.
#
#   deploy/keycloak/install-theme.sh caminho.jar   # instala um jar local (artifact do workflow do front)
#   deploy/keycloak/install-theme.sh               # baixa de KEYCLOAK_THEME_URL, se definida
#
# O repo do front (viniciomendesr/usp-iconomy-front) é privado: sem URL pública
# padrão. Variáveis: KEYCLOAK_THEME_URL (URL do jar; o .sha256 fica em "$URL.sha256"),
# COMPOSE_FILE (padrão compose.vps.yml, relativo a deploy/).
set -euo pipefail

THEME_URL=${KEYCLOAK_THEME_URL:-}
THEME_NAME=usp-iconomy
KC_DIR=$(cd "$(dirname "$0")" && pwd)
DEPLOY_DIR=$(dirname "$KC_DIR")
PROVIDERS=$KC_DIR/providers
TARGET=$PROVIDERS/usp-iconomy-theme.jar
COMPOSE=(docker compose -f "$DEPLOY_DIR/${COMPOSE_FILE:-compose.vps.yml}")

log() { echo "[install-theme] $*"; }

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

if [[ $# -ge 1 ]]; then
  cp "$1" "$tmp/theme.jar"
elif [[ -z $THEME_URL ]]; then
  if [[ -f $TARGET ]]; then
    log "nenhum jar informado; mantenho o instalado."
    exit 0
  fi
  log "informe o jar: install-theme.sh caminho.jar" >&2
  exit 1
else
  if ! curl -fsSL --retry 3 -o "$tmp/theme.jar" "$THEME_URL" ||
     ! curl -fsSL --retry 3 -o "$tmp/theme.jar.sha256" "$THEME_URL.sha256"; then
    if [[ -f $TARGET ]]; then
      log "não consegui baixar $THEME_URL; mantenho o jar instalado."
      exit 0
    fi
    log "não consegui baixar $THEME_URL e não há jar instalado." >&2
    exit 1
  fi
  expected=$(awk '{print $1}' "$tmp/theme.jar.sha256")
  actual=$(sha256sum "$tmp/theme.jar" | awk '{print $1}')
  if [[ $expected != "$actual" ]]; then
    log "sha256 não confere ($actual != $expected); nada instalado." >&2
    exit 1
  fi
fi

unzip -l "$tmp/theme.jar" >"$tmp/listing" 2>/dev/null || true
grep -q "theme/$THEME_NAME/login/" "$tmp/listing" || {
  log "o jar não contém o tema $THEME_NAME; nada instalado." >&2
  exit 1
}

mkdir -p "$PROVIDERS"
if [[ -f $TARGET ]] && cmp -s "$tmp/theme.jar" "$TARGET"; then
  log "tema já atualizado ($(sha256sum "$TARGET" | cut -c1-12)); keycloak não reiniciado."
  exit 0
fi

[[ -f $TARGET ]] && cp -p "$TARGET" "$TARGET.prev"
install -m 0644 "$tmp/theme.jar" "$TARGET.new"
mv -f "$TARGET.new" "$TARGET"
log "jar instalado ($(sha256sum "$TARGET" | cut -c1-12)); recriando o keycloak."

wait_healthy() {
  local id status
  id=$("${COMPOSE[@]}" ps -q keycloak)
  for _ in $(seq 1 60); do
    status=$(docker inspect -f '{{.State.Health.Status}}' "$id" 2>/dev/null || echo missing)
    [[ $status == healthy ]] && return 0
    sleep 5
  done
  return 1
}

# O jar é montado por bind mount e não entra no hash do compose: só o recreate o carrega.
"${COMPOSE[@]}" up -d --no-deps --force-recreate keycloak
if wait_healthy; then
  log "keycloak saudável com o tema novo."
  exit 0
fi

log "keycloak não ficou saudável; voltando ao jar anterior." >&2
if [[ -f $TARGET.prev ]]; then mv -f "$TARGET.prev" "$TARGET"; else rm -f "$TARGET"; fi
"${COMPOSE[@]}" up -d --no-deps --force-recreate keycloak
wait_healthy || log "keycloak continua sem saúde depois do rollback; veja os logs." >&2
exit 1
