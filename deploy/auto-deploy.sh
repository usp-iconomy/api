#!/usr/bin/env bash
# Deploy automático da API na VPS (chamado pelo CI via ssh-deploy.sh).
# Roda da cópia instalada em ~/iconomy/bin, nunca do checkout que ele reseta;
# se o commit alvo traz outra versão deste script, ela é instalada e assume.
set -euo pipefail

ROOT=${ICONOMY_ROOT:-$HOME/iconomy}
REPO=$ROOT/api
DEPLOY_DIR=$REPO/deploy
ENV_FILE=$DEPLOY_DIR/.env
SELF=$ROOT/bin/auto-deploy.sh
IMAGE=usp-iconomy-api
IMAGE_LABEL=br.usp.iconomy.api
KEEP_IMAGES=${KEEP_IMAGES:-4}
HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-300}
COMPOSE=(docker compose -f compose.vps.yml)

target=${1:-}
if [[ -n $target && ! $target =~ ^[0-9a-f]{7,40}$ ]]; then
  echo "SHA inválido" >&2
  exit 2
fi

if [[ -z ${AUTO_DEPLOY_LOCKED:-} ]]; then
  exec 9>"$ROOT/deploy.lock"
  flock -w 1200 9 || { echo "outro deploy segura o lock há 20 min" >&2; exit 75; }
  export AUTO_DEPLOY_LOCKED=1
  exec > >(tee -a "$ROOT/deploy.log") 2>&1
fi

log() { printf '%s [deploy] %s\n' "$(date -u +%FT%TZ)" "$*"; }
image_tag() { sed -n 's/^IMAGE_TAG=//p' "$ENV_FILE"; }
set_tag() { sed -i "s/^IMAGE_TAG=.*/IMAGE_TAG=$1/" "$ENV_FILE"; }
env_value() { sed -n "s/^$1=//p" "$ENV_FILE" | tr -d "\"'"; }

cd "$REPO"
git fetch --quiet origin main
if [[ -n $target ]]; then
  sha=$(git rev-parse --verify --quiet "$target^{commit}") || { log "commit $target não existe"; exit 1; }
  git merge-base --is-ancestor "$sha" origin/main || { log "$sha não está na main"; exit 1; }
else
  sha=$(git rev-parse origin/main)
fi

if [[ -z ${AUTO_DEPLOY_REEXEC:-} ]]; then
  candidate=$(mktemp "$ROOT/bin/.auto-deploy.XXXXXX")
  if git show "$sha:deploy/auto-deploy.sh" >"$candidate" 2>/dev/null && ! cmp -s "$candidate" "$SELF"; then
    chmod 755 "$candidate"
    mv -f "$candidate" "$SELF"
    log "auto-deploy.sh atualizado a partir de ${sha:0:7}; reexecutando"
    AUTO_DEPLOY_REEXEC=1 exec "$SELF" "$sha"
  fi
  rm -f "$candidate"
fi

deployed=$(git rev-parse HEAD)
if [[ $sha != "$deployed" ]] && git merge-base --is-ancestor "$sha" "$deployed"; then
  # Run antigo que saiu da fila depois de um deploy mais novo: não volta versão.
  log "${sha:0:7} é anterior ao implantado (${deployed:0:7}); nada a fazer"
  exit 0
fi

dirty=$(git status --porcelain --untracked-files=no)
if [[ -n $dirty ]]; then
  log "arquivos versionados alterados na VPS; o reset os apagaria. Abortando:"
  printf '%s\n' "$dirty"
  exit 1
fi

prev_sha=$(git rev-parse HEAD)
prev_tag=$(image_tag)
new_tag=${sha:0:7}
switched=0

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) svc id status
  for svc in api worker; do
    while :; do
      id=$("${COMPOSE[@]}" ps -q "$svc")
      status=$(docker inspect -f '{{.State.Health.Status}}' "$id" 2>/dev/null || echo ausente)
      [[ $status == healthy ]] && break
      if [[ $status == unhealthy ]] || ((SECONDS >= deadline)); then
        log "$svc não ficou healthy (estado: $status)"
        return 1
      fi
      sleep 5
    done
    log "$svc healthy"
  done
}

on_exit() {
  local rc=$1
  trap - EXIT
  ((rc == 0)) && exit 0
  set +e
  log "deploy de $new_tag falhou (código $rc); voltando para ${prev_sha:0:7} / IMAGE_TAG=$prev_tag"
  git -C "$REPO" reset --hard --quiet "$prev_sha"
  if ((switched)); then
    set_tag "$prev_tag"
    if cd "$DEPLOY_DIR" && "${COMPOSE[@]}" up -d && wait_healthy; then
      log "rollback concluído"
    else
      log "ROLLBACK FALHOU: intervenção manual necessária"
    fi
  fi
  exit "$rc"
}
trap 'on_exit $?' EXIT

log "deploy ${prev_sha:0:7} -> $new_tag (IMAGE_TAG atual: $prev_tag)"
git reset --hard --quiet "$sha"

log "build de $IMAGE:$new_tag"
docker build --quiet --label "$IMAGE_LABEL=1" -t "$IMAGE:$new_tag" "$REPO" >/dev/null

cd "$DEPLOY_DIR"
set_tag "$new_tag"
switched=1
log "subindo a stack (migrate roda antes de api/worker)"
"${COMPOSE[@]}" up -d
wait_healthy

for svc in api worker; do
  running=$(docker inspect -f '{{.Config.Image}}' "$("${COMPOSE[@]}" ps -q "$svc")")
  [[ $running == "$IMAGE:$new_tag" ]] || { log "$svc roda $running, esperado $IMAGE:$new_tag"; exit 1; }
done

health_url=${HEALTH_URL:-https://$(env_value API_HOST)/health/live}
log "conferindo $health_url"
curl -fsS --max-time 10 --retry 6 --retry-delay 5 --retry-all-errors "$health_url" >/dev/null

log "limpando imagens antigas (mantém as $KEEP_IMAGES mais recentes)"
old_tags=$(docker images "$IMAGE" --format '{{.Tag}}' | grep -E '^[0-9a-f]{7,40}$' |
  tail -n +"$((KEEP_IMAGES + 1))" || true)
for tag in $old_tags; do
  [[ $tag == "$new_tag" || $tag == "$prev_tag" ]] && continue
  if docker rmi "$IMAGE:$tag" >/dev/null 2>&1; then log "removida $IMAGE:$tag"; fi
done
docker image prune -f --filter "label=$IMAGE_LABEL" >/dev/null || true

log "deploy de $new_tag concluído"
