# Empacotamento de produção

Esta configuração mantém a API sem portas publicadas. O Caddy expõe somente
`APP_HOST` e `AUTH_HOST`; o front chama a API pela rede privada do Compose.

## Preparar a configuração

Copie `api/deploy/.env.example` para `api/deploy/.env` e preencha os valores no
servidor. Use senhas de banco compostas por letras, números, `_` e `-`, pois
elas entram nas URLs PostgreSQL da API. `ADMIN_IP_ALLOWLIST` aceita endereços
IP/CIDR separados por espaços. Não coloque esse arquivo no repositório.

O realm é importado somente na primeira inicialização. A importação usa os
placeholders do Keycloak para hosts, SMTP e texto do termo. Se o realm já
existir, alterações posteriores devem ser aplicadas no console administrativo.
O serviço `keycloak` não recebe as chaves da chain; somente API e worker
recebem o arquivo completo de ambiente.

Subindo a partir da raiz do workspace:

```sh
docker compose --env-file api/deploy/.env -f api/deploy/compose.prod.yml up --build
```

`api`, `worker` e `migrate` usam a mesma imagem `usp-iconomy-api`. Defina
`IMAGE_TAG` como o SHA da versão implantada para permitir rollback por tag; o
valor `local` serve apenas para validação local.

O nome público usado pelo container do front precisa resolver para o serviço
Keycloak a partir do container. O teste pode ser feito com:

```sh
docker compose --env-file api/deploy/.env -f api/deploy/compose.prod.yml exec front \
  node -e "fetch(process.env.AUTH_KEYCLOAK_ISSUER).then(r => console.log(r.status))"
```

## Tema de login do Keycloak (VPS)

As telas do Keycloak usam o tema `usp-iconomy`, construído no repositório
`viniciomendesr/usp-iconomy-front` (`keycloak-theme/`). O workflow do front
guarda o jar como artifact do run; como o repositório é privado, a VPS não o
baixa sozinha. Na VPS o jar fica em `keycloak/providers/` (fora do git),
montado em `/opt/keycloak/providers` pelo `compose.vps.yml`.

```sh
gh run download -R viniciomendesr/usp-iconomy-front -n usp-iconomy-theme   # na sua máquina
scp usp-iconomy-theme.jar vps:/tmp/ && ssh vps '~/iconomy/api/deploy/keycloak/install-theme.sh /tmp/usp-iconomy-theme.jar'
```

O script só recria o `keycloak` quando o jar muda, espera o healthcheck e, se o
Keycloak não subir, volta ao jar anterior. Pode rodar a cada deploy. O realm já
importado precisa do tema escolhido uma vez (`loginTheme=usp-iconomy`, via
console ou `kcadm.sh`); o `realm-iconomy-realm.json` já traz isso para
instalações novas.

## Imagens e segredos

Os Dockerfiles excluem `.env` dos contextos. Chaves e credenciais são passadas
em runtime pelos serviços que precisam delas. API, worker e migrate usam a
mesma imagem da API; o migrate termina antes de API e worker iniciarem.

## Backups

`backup-postgres.sh` gera dumps customizados dos bancos da aplicação e do
Keycloak, mantém 14 dias localmente e, quando `BACKUP_REMOTE` está definido,
envia cada conjunto para um destino rclone e remove cópias remotas com mais de
14 dias. Configure o rclone no usuário do host com um destino dedicado ao
piloto. Sem `BACKUP_REMOTE`, o script avisa que a cópia está apenas local.

Para agendar diariamente às 03:15 UTC, configure no crontab do usuário que
executa Docker (substitua o destino pelo remoto configurado no rclone):

```cron
CRON_TZ=UTC
15 3 * * * BACKUP_DIR=/var/backups/uaifai BACKUP_REMOTE=s3:bucket/uaifai-pilot COMPOSE_PROJECT_NAME=usp-iconomy /caminho/para/api/deploy/backup-postgres.sh >> /var/log/uaifai-backup.log 2>&1
```

O teste de restauração usa `pg_restore` em bancos descartáveis; execute-o antes
de convidar testadores e repita após mudanças de versão do PostgreSQL.
Mantenha uma cópia recuperável do `.env` de produção e de
`PEACECOIN_KEY_ENCRYPTION_KEY` em um gerenciador de segredos fora da VM. Não
envie esses valores sem criptografia ao remoto dos dumps. Teste o acesso à
cópia sem colocar os segredos em logs ou no repositório.
