# Servidor secundário (réplica)

Um segundo H2NODE Backup que recebe do principal, a cada `REPLICA_INTERVAL_MINUTES`
(padrão 15):

- os **arquivos de backup** (`store/`), do jeito que estão: **cifrados** com a chave pública.
  Nada é decifrado no caminho nem no secundário;
- os **servidores e equipamentos** cadastrados, o **histórico de backups** (com componentes,
  status e verificação);
- os **usuários do painel**, com senha, papel e 2FA (segredo e códigos de recuperação).

O painel do secundário é o mesmo do principal, com uma faixa azul no topo
("Servidor secundário") e **só leitura**: dá para entrar, consultar, **baixar** e
**decifrar/restaurar** backups (ver [restore.md](restore.md)). Alterações de cadastro são
recusadas, porque o próximo ciclo as sobrescreveria — altere no principal. Senha, 2FA e fuso da
própria conta também vêm do principal: trocá-los no secundário vale só até a próxima sincronização.

O que **não** vai para o secundário: contas FTP, credenciais MikroTik, firmwares, configurações
do Zabbix, auditoria e sessões. O secundário também não recebe nada de agentes ou equipamentos
(worker, sshd, FTP/TFTP e coletor ficam ociosos).

## Como funciona

O serviço `replicator` do principal (sai para a rede; lê `/data` só leitura) faz, por HTTPS,
autenticado com `REPLICA_TOKEN`:

1. `POST /api/replica/v1/plan` — lista dos `.gpg` guardados; o secundário responde o que falta;
2. `PUT /api/replica/v1/files` — envia o que falta em pedaços de 32 MiB, com retomada; no fim o
   secundário confere o SHA-256 do arquivo cifrado;
3. `POST /api/replica/v1/sync` — estado do banco. O secundário espelha: o que sumiu do principal
   (retenção, exclusão) some também, inclusive os arquivos. Numa carga longa (como a primeira),
   o estado também é enviado a cada 10 minutos entre um arquivo e outro, para o painel do
   secundário ir mostrando o que já chegou;
4. `GET /api/replica/v1/status` — disco do secundário (total, usado, livre), bytes em `store/` e a
   última sincronização. Consultado no início e no fim de cada ciclo e a cada minuto durante o envio.

Proteção: se o principal mandar **zero clientes** com o secundário tendo algum (banco do principal
vazio ou reinstalado), a sincronização é recusada e nada é apagado.

## Instalação

1. Instale o secundário como o principal ([deploy.md](deploy.md)), com seu próprio domínio e
   certificado. Use **a mesma chave pública GPG** (`secrets/backup-key.pub.asc`) — a privada só é
   necessária onde for decifrar.
2. Gere o token (o mesmo nos dois): `openssl rand -hex 32`.
3. `.env` do **secundário**:

   ```bash
   REPLICA_ROLE=secondary
   REPLICA_TOKEN=<token>
   ```

4. `.env` do **principal**:

   ```bash
   REPLICA_URL=https://backup2.example.com
   REPLICA_TOKEN=<token>
   REPLICA_INTERVAL_MINUTES=15
   ```

5. `docker compose up -d --build` nos dois. No secundário, libere a 443 no ufw para o IP do
   principal (e para quem for usar o painel); as portas de recepção (2222, 21, 69) não precisam
   ficar abertas.
6. Acompanhe no **painel do principal**: o cartão "Servidor secundário" mostra o estado
   (em dia, sincronizando com o progresso, falha, fora do ar ou replicator parado), a última
   sincronização e o disco do secundário. No log, `docker compose logs -f replicator`:
   `replica_started` (quantos arquivos e bytes faltam), `replica_file_sent` a cada arquivo,
   `replica_sending` com o percentual de arquivos grandes, `replica_partial_sync`, e no fim
   `replica_done` ou `replica_failed` com o motivo. No secundário, a faixa do topo mostra a última
   sincronização.

A primeira carga envia todo o `store/` e pode demorar; os ciclos seguintes só mandam o novo.
Depois da primeira sincronização, os usuários do secundário passam a ser os do principal (o admin
inicial do secundário deixa de existir, se não estiver lá).

## Se o principal cair

- **Só restaurar:** entre no painel do secundário com o seu usuário do principal, baixe o backup e
  decifre ([restore.md](restore.md)).
- **Promover o secundário:** troque `REPLICA_ROLE=secondary` por `primary` (e esvazie
  `REPLICA_URL`), `docker compose up -d`, aponte o DNS/`SSH_PUBLIC_HOST` para ele e coloque a
  chave privada em `secrets/private/` se quiser a verificação profunda. As chaves SSH dos agentes
  e os tokens dos clientes Windows já vieram do principal; refaça no painel as contas FTP e as
  credenciais MikroTik, que não são replicadas.
