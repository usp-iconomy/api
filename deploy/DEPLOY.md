# Deploy do piloto — runbook (Bloco 7) ⛔

> A sequência que você executa para colocar o piloto no ar. Os passos marcados
> ⛔ dependem de recursos externos (VM, DNS, SMTP, chaves) que só você provê.
> A mecânica dos containers está no [`README.md`](README.md); aqui é a **ordem**
> e a **verificação**.
>
> Regra de ouro: **chaves que já circularam em chat não vão para produção.**
> Veja o item 3.

---

## Antes de tocar no servidor — pré-requisitos ⛔

| # | O que | Como saber que está pronto |
|---|---|---|
| 1 | **VM com Docker** (2 vCPU / 4 GB; Keycloak sozinho usa ~1 GB) | `docker version` e `docker compose version` respondem |
| 2 | **Firewall** só com 22, 80, 443 abertos | Portas de banco/redis/API nunca ficam públicas |
| 3 | **DNS**: registros A de `APP_HOST` e `AUTH_HOST` → IP da VM | `dig +short app.seu-dominio` devolve o IP |
| 4 | **SMTP transacional** com domínio verificado (SPF/DKIM) | Um teste de envio chega numa caixa real. É obrigatório: o realm exige verificação de e-mail, sem SMTP ninguém conclui o cadastro |
| 5 | **Chaves de produção** geradas e guardadas (item 3 abaixo) | Nenhuma reaproveita chave que apareceu em conversa |

Decida os dois hostnames agora: `APP_HOST` (o app, ex.: `app.uspiconomy.org`) e
`AUTH_HOST` (o Keycloak, ex.: `auth.uspiconomy.org`).

---

## 1. Preparar a VM

- Instale Docker + Compose plugin.
- Abra só 22/80/443 no firewall.
- Clone os repositórios `api` e `front` lado a lado (o compose do front usa
  `context: ../../front`).

## 2. DNS ⛔

Aponte os registros A de `APP_HOST` e `AUTH_HOST` para o IP da VM **antes** de
subir — o Caddy tira certificado TLS via ACME na primeira subida e precisa do
DNS já resolvendo, senão o handshake ACME falha.

## 3. Chaves de produção ⛔ — nenhuma reaproveitada de chat

| Chave | O que fazer |
|---|---|
| **Owner dos contratos** | A chave nova `0xd6e7…` foi gerada por você no seu terminal e **nunca** passou por chat — pode reusar. Confirme com `cast wallet address --private-key <ela>`. |
| **Relayer** | A antiga (`0x1510…`) **circulou em chat**. Rotacione antes do piloto: gere, financie e troque. Passo a passo em [`../../docs/ROTACAO_OWNER.md`](../../docs/ROTACAO_OWNER.md), seção "A chave do relayer". |
| **`PEACECOIN_KEY_ENCRYPTION_KEY`** | Gere uma **nova** para o banco de produção (que começa vazio). É uma chave Fernet, não hex: `docker run --rm usp-iconomy-api:local python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Sem ela a aplicação **se recusa a subir** (trava do Bloco 4.2); perdê-la torna as carteiras dos testadores irrecuperáveis. Guarde cópia em dois lugares fora da VM. |
| **`AUTH_SECRET`** (Auth.js) | `openssl rand -base64 32`. |

Use um RPC **dedicado** (chave de provedor), não o público — o piloto depende
dele e o público é frágil (ver `docs/HANDOFF.md`, seção 3).

## 4. Preencher o `.env`

```sh
cd api/deploy
cp .env.example .env
# edite .env com os valores reais, localmente, nunca no repositório
```

Pontos que mais quebram se errados:
- `IMAGE_TAG` = o **SHA do commit** que está sendo implantado (permite rollback
  por tag; `local` é só para teste).
- `ENV=staging` (o piloto roda assim; ativa a trava fail-fast do Bloco 4.2).
- `OIDC_ISSUER=https://AUTH_HOST/realms/iconomy` tem de bater **exato** com o
  `iss` dos tokens — mesmo host, mesmo esquema.
- `WELCOME_GRANT_TOKENS` > 0, senão o testador nasce sem saldo e não transaciona.
- `ADMIN_IP_ALLOWLIST` não pode ficar vazio — o Caddy recusa a config. Use o(s)
  IP(s) de quem administra.
- Senhas de banco só com letras, números, `_` e `-` (entram nas URLs Postgres).

Guarde uma cópia recuperável do `.env` e da chave de cifra **fora da VM**.

## 5. Subir a stack

```sh
# da raiz do workspace
docker compose --env-file api/deploy/.env -f api/deploy/compose.prod.yml up -d --build
```

Acompanhe o `migrate` concluir antes de API/worker (o compose já espera por
isso):

```sh
docker compose --env-file api/deploy/.env -f api/deploy/compose.prod.yml logs -f migrate
```

Veja todos saudáveis:

```sh
docker compose --env-file api/deploy/.env -f api/deploy/compose.prod.yml ps
```

> Se `api` ou `worker` ficam reiniciando, quase sempre é a trava do Bloco 4.2:
> alguma chave da chain faltando no `.env`. Os logs dizem qual.

## 6. Verificar a chain

```sh
docker compose --env-file api/deploy/.env -f api/deploy/compose.prod.yml \
  exec api python -m iconomy.ops.chain_status
```

Tem de terminar em **`Tudo OK`**, com `owner()` batendo nos dois contratos e o
relayer acima de `RELAYER_MIN_ETH`.

## 7. Confirmar TLS e o fluxo de cadastro ⛔

- Abra `https://APP_HOST` no navegador: cadeado válido (certificado ACME).
- **Registre a sua própria conta.** O e-mail de verificação tem de chegar numa
  **caixa real** (não há Mailpit em produção). Clique no link, escolha o papel.
- De dentro do container do front, confirme que ele resolve o Keycloak público
  (o comando está no [`README.md`](README.md), seção "Preparar a configuração").

## 8. Virar administrador

O papel `admin` não é autoatribuível. Promova a sua conta direto no banco:

```sh
docker compose --env-file api/deploy/.env -f api/deploy/compose.prod.yml \
  exec api python -m iconomy.ops.member promote --email SEU_EMAIL --role admin
```

### Cursos de demonstração com aulas

Para a apresentação, publique 3 cursos com 3 aulas do YouTube cada. O instrutor é um
membro que já entrou ao menos uma vez (pode ser a sua conta). Rodar de novo não duplica.

```sh
docker compose --env-file api/deploy/.env -f api/deploy/compose.prod.yml \
  exec api python -m iconomy.ops.courses seed-demo --instructor-email SEU_EMAIL
```

As aulas só aparecem para quem se matriculou no curso.

## 9. Smoke de produção

Com duas contas de teste (coloque os dois e-mails na
`WELCOME_GRANT_EMAIL_ALLOWLIST` se ela não estiver vazia):

1. **Cadastro + verificação** de e-mail numa caixa real das duas.
2. **Grant** chega sozinho (boas-vindas) — perfil mostra "pontos chegando",
   depois o saldo. Se demorar, `member show --email …`.
3. **Reconhecimento**: A envia pontos para B com mensagem ≥ 10 caracteres →
   feed em ≤ 30 s, saldo com o bônus ARIGATO.
4. **Matrícula** num curso aberto.
5. **Conclusão** → Token Alma em `/achievements` (crie um curso Tipo 1 que
   emite Token Alma com `minTokenSends: 1`, como no smoke da Sepolia).
6. **Alarme de gas**: confirme que `ALERT_WEBHOOK_URL` recebe uma mensagem se o
   relayer cair abaixo do mínimo (pode testar baixando `RELAYER_MIN_ETH`
   temporariamente e esperando um ciclo do cron).

Referência dos fluxos: [`../../docs/SMOKE_SEPOLIA.md`](../../docs/SMOKE_SEPOLIA.md).

## 10. Backup e rollback

- **Backup**: instale o cron diário do [`README.md`](README.md) (seção
  "Backups") com um `BACKUP_REMOTE` real, e **faça uma restauração de teste**
  em banco descartável antes de convidar testadores.
- **Rollback**: as imagens são tagueadas pelo SHA (`IMAGE_TAG`). Voltar =
  trocar a tag no `.env` e `up -d` de novo. Migrations só vão para frente — se
  uma precisar voltar, restaure o backup.

## 11. Deploy automático (VPS)

Todo push na `main` roda `.github/workflows/deploy.yml`: testes num runner do
GitHub e, se passarem, `ssh` na VPS com uma chave que só dispara o deploy.

- **Na VPS**: `~/iconomy/bin/ssh-deploy` (cópia de `deploy/ssh-deploy.sh`) é o
  forced command da chave no `~/.ssh/authorized_keys`:
  `restrict,command="/home/tiago/iconomy/bin/ssh-deploy" ssh-ed25519 ...`.
  Ele só aceita um SHA e chama `~/iconomy/bin/auto-deploy.sh`, que se
  atualiza sozinho a partir do commit implantado. O `ssh-deploy` não: se mudar
  no repo, copie-o à mão.
- **O que o deploy faz**: lock (`~/iconomy/deploy.lock`), reset do checkout
  para o SHA (só commits da `main`; aborta se houver arquivo versionado
  alterado na VPS), build de `usp-iconomy-api:<sha7>`, troca do `IMAGE_TAG`,
  `up -d` (migrate antes de api/worker), espera api e worker `healthy` e
  confere `https://$API_HOST/health/live`. Se falhar, volta o checkout e o
  `IMAGE_TAG` anteriores. Log em `~/iconomy/deploy.log`.
- **Secrets do repo**: `DEPLOY_SSH_KEY`, `DEPLOY_HOST`, `DEPLOY_USER`,
  `DEPLOY_KNOWN_HOSTS`. Para revogar, apague a linha
  `usp-iconomy-gha-deploy` do `authorized_keys`.
- Mudanças no nginx do host não entram no deploy automático (precisam de sudo).

---

## Critério de aceite do Bloco 7

- [ ] `APP_HOST` e `AUTH_HOST` abrem com HTTPS válido; a API não tem porta pública
- [ ] `migrate` concluiu; `api`, `worker`, `keycloak`, `front`, `postgres`,
      `redis`, `caddy` todos `healthy`
- [ ] `chain_status` → `Tudo OK` dentro do container
- [ ] Você se cadastrou, recebeu o e-mail numa caixa real e confirmou
- [ ] `member promote` te tornou admin
- [ ] Smoke de produção: grant, reconhecimento, feed, matrícula, conquista
- [ ] `WELCOME_GRANT_EMAIL_ALLOWLIST` restringe quem recebe pontos (se usada)
- [ ] Alarme de gas testado; cron de backup ativo e uma restauração testada
- [ ] Nenhuma chave reaproveitada de chat; `.env` só no servidor, cópia fora da VM

Fechado isto, siga para o **Bloco 8** (faixa de piloto, termo LGPD, runbook de
operação) antes de convidar as 10–20 pessoas.
