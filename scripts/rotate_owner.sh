#!/usr/bin/env bash
#
# rotate_owner.sh — transfere a propriedade dos contratos UAIFAI para uma
# chave nova e, opcionalmente, move o saldo de tokens parado na carteira antiga.
#
# Os contratos usam Ownable simples: transferOwnership tem efeito imediato e
# NÃO há como desfazer. Um endereço errado entrega os contratos a uma carteira
# que ninguém controla, para sempre. Por isso este script confere o dono atual,
# valida o endereço novo e exige que você o digite por inteiro antes de assinar.
#
# Nenhuma chave é impressa, logada ou gravada em arquivo. Tudo vem do ambiente.
#
# Variáveis de ambiente (todas obrigatórias, menos as marcadas):
#   OLD_OWNER_KEY          chave privada do dono atual (com ou sem 0x)
#   NEW_OWNER_ADDRESS      endereço do novo dono (0x + 40 hex)
#   CHAIN_RPC_URL          RPC da rede
#   TOKEN_ADDRESS          endereço do UAIFAIToken
#   SBT_REGISTRY_ADDRESS   endereço do UAIFAISBTRegistry
#   MOVE_TOKENS            (opcional) "true" move o saldo de tokens; padrão true
#   ASSUME_YES             (opcional) "1" pula a confirmação interativa
#
# Uso:
#   export OLD_OWNER_KEY=... NEW_OWNER_ADDRESS=0x... CHAIN_RPC_URL=...
#   export TOKEN_ADDRESS=0x... SBT_REGISTRY_ADDRESS=0x...
#   ./scripts/rotate_owner.sh

set -euo pipefail

die() { echo "ERRO: $*" >&2; exit 1; }
need() { [ -n "${!1:-}" ] || die "variável de ambiente $1 não definida"; }

command -v cast >/dev/null || die "cast (Foundry) não encontrado no PATH"

need OLD_OWNER_KEY
need NEW_OWNER_ADDRESS
need CHAIN_RPC_URL
need TOKEN_ADDRESS
need SBT_REGISTRY_ADDRESS
MOVE_TOKENS="${MOVE_TOKENS:-true}"

# Normaliza o prefixo 0x da chave (o .env guarda sem ele).
OLD_OWNER_KEY="0x${OLD_OWNER_KEY#0x}"

# O endereço novo precisa ser 0x + 40 hex. Uma validação simples evita o erro
# mais caro possível aqui.
[[ "$NEW_OWNER_ADDRESS" =~ ^0x[0-9a-fA-F]{40}$ ]] \
  || die "NEW_OWNER_ADDRESS não parece um endereço (0x + 40 hex): $NEW_OWNER_ADDRESS"

ZERO="0x0000000000000000000000000000000000000000"
[ "${NEW_OWNER_ADDRESS,,}" != "$ZERO" ] || die "NEW_OWNER_ADDRESS é o endereço zero"

OLD_OWNER_ADDRESS="$(cast wallet address --private-key "$OLD_OWNER_KEY")"
echo "Dono atual (derivado da chave): $OLD_OWNER_ADDRESS"
echo "Novo dono                     : $NEW_OWNER_ADDRESS"
echo

[ "${NEW_OWNER_ADDRESS,,}" != "${OLD_OWNER_ADDRESS,,}" ] \
  || die "o novo dono é igual ao atual; nada a fazer"

# Confere que a chave fornecida é mesmo a dona dos dois contratos antes de
# tentar qualquer transação — senão transferOwnership reverteria de qualquer
# forma, mas com uma mensagem bem menos clara.
check_owner() {
  local name="$1" addr="$2"
  local current
  current="$(cast call "$addr" "owner()(address)" --rpc-url "$CHAIN_RPC_URL")"
  echo "$name owner() atual: $current"
  [ "${current,,}" = "${OLD_OWNER_ADDRESS,,}" ] \
    || die "$name não pertence à chave fornecida (dono on-chain é $current)"
}
check_owner "UAIFAIToken" "$TOKEN_ADDRESS"
check_owner "SBTRegistry" "$SBT_REGISTRY_ADDRESS"
echo

# Confirmação. Com Ownable simples, não há volta — então pedimos o endereço
# novo digitado por inteiro, não um simples "s/n".
if [ "${ASSUME_YES:-}" != "1" ]; then
  echo "Isto vai transferir a propriedade dos DOIS contratos para:"
  echo "    $NEW_OWNER_ADDRESS"
  echo "Não há como desfazer. Confirme digitando o endereço novo por inteiro:"
  read -r typed
  [ "${typed,,}" = "${NEW_OWNER_ADDRESS,,}" ] || die "o que você digitou não bate; abortado"
  echo
fi

transfer_ownership() {
  local name="$1" addr="$2"
  echo "→ transferOwnership em $name…"
  cast send "$addr" "transferOwnership(address)" "$NEW_OWNER_ADDRESS" \
    --rpc-url "$CHAIN_RPC_URL" --private-key "$OLD_OWNER_KEY" >/dev/null
  # O RPC público balanceia entre nós: a leitura logo após o send pode cair
  # num nó um bloco atrás e ainda devolver o dono antigo. Tenta algumas vezes
  # antes de desistir, em vez de abortar com a transação já minerada.
  local now=""
  for _ in 1 2 3 4 5 6; do
    now="$(cast call "$addr" "owner()(address)" --rpc-url "$CHAIN_RPC_URL")"
    [ "${now,,}" = "${NEW_OWNER_ADDRESS,,}" ] && break
    sleep 3
  done
  [ "${now,,}" = "${NEW_OWNER_ADDRESS,,}" ] \
    || die "$name owner() não mudou após alguns segundos (está $now). PARE e investigue."
  echo "  $name owner() agora: $now  ✓"
}
transfer_ownership "UAIFAIToken" "$TOKEN_ADDRESS"
transfer_ownership "SBTRegistry" "$SBT_REGISTRY_ADDRESS"
echo

# Os tokens parados na carteira antiga: o UAIFAIToken é um ERC-20 comum, então
# transfer() funciona. Move o saldo inteiro para o novo dono.
if [ "$MOVE_TOKENS" = "true" ]; then
  BALANCE="$(cast call "$TOKEN_ADDRESS" "balanceOf(address)(uint256)" \
    "$OLD_OWNER_ADDRESS" --rpc-url "$CHAIN_RPC_URL")"
  # cast devolve algo como "1000000000000000000000000 [1e24]"; fica só o número.
  BALANCE="${BALANCE%% *}"
  if [ "$BALANCE" != "0" ]; then
    echo "→ movendo $BALANCE (wei) de tokens da carteira antiga para a nova…"
    cast send "$TOKEN_ADDRESS" "transfer(address,uint256)" \
      "$NEW_OWNER_ADDRESS" "$BALANCE" \
      --rpc-url "$CHAIN_RPC_URL" --private-key "$OLD_OWNER_KEY" >/dev/null
    echo "  saldo movido  ✓"
  else
    echo "Carteira antiga sem tokens; nada a mover."
  fi
fi

echo
echo "Rotação concluída. Próximos passos (NÃO automatizados):"
echo "  1. Atualize PEACECOIN_OWNER_PRIVATE_KEY no .env do SERVIDOR (não no repo)."
echo "  2. Reinicie API e worker."
echo "  3. Rode: python -m iconomy.ops.chain_status  →  owner() ✓ nos dois."
echo "  4. Mini-smoke: um 'member grant' e uma emissão de SBT com a chave nova."
echo "  5. A chave antiga nunca mais é usada."
