# Servidor secundário (réplica)

Um segundo H2NODE Backup que recebe do principal, a cada `REPLICA_INTERVAL_MINUTES`
(padrão 15):

- os **arquivos de backup** (`store/`), do jeito que estão: **cifrados** com a chave pública.
  Nada é decifrado no caminho nem no secundário;
- os **servidores e equipamentos** cadastrados, o **histórico de backups** (com componentes,
  status e verificação);
- os **usuários do painel**, com senha, papel e 2FA (segredo e códigos de recuperação);
- as **configurações**: contas FTP, usuários de acesso do MikroTik e do Ubiquiti (senha recifrada com a
  `FERNET_KEY` do secundário), FTP de firmwares (acesso e comentários) e Zabbix (token e redes).

O painel do secundário é o mesmo do principal, com uma faixa azul no topo
("Servidor secundário") e **só leitura**: dá para entrar, consultar, **baixar** e
**decifrar/restaurar** backups (ver [restore.md](restore.md)). Alterações de cadastro são
recusadas, porque o próximo ciclo as sobrescreveria — altere no principal. Senha, 2FA e fuso da
própria conta também vêm do principal: trocá-los no secundário vale só até a próxima sincronização.

O que **não** vai para o secundário: os arquivos de firmware, a auditoria e as sessões. As
chaves (GPG e a chave de host do SSH) são copiadas uma vez na instalação (passo 2 abaixo). O
secundário também não recebe nada de agentes ou equipamentos e não coleta os MikroTiks e rádios Ubiquiti (worker,
sshd, FTP/TFTP e coletor ficam ociosos), mesmo tendo as credenciais.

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

Proteções:

- se o principal mandar **zero clientes** com o secundário tendo algum (banco do principal vazio
  ou reinstalado), a sincronização é recusada e nada é apagado;
- se a sincronização apagaria mais de `REPLICA_MAX_DELETE_PCT` (padrão 20%) dos backups guardados
  no secundário, por exemplo com o banco do principal restaurado de um dump antigo, ela é recusada
  (`replica_failed` com o motivo no log do principal). Se a remoção for intencional, aumente o valor
  no `.env` do **secundário** (100 = sem trava), `docker compose up -d` e volte ao valor depois.

## Instalação

1. Instale o secundário como o principal ([deploy.md](deploy.md)), com seu próprio domínio e
   certificado.
2. Copie as **chaves** do principal (uma vez; elas não mudam):
   - **GPG:** a pasta `secrets/` inteira (a pública cifra; a privada, em `secrets/private/`, só é
     usada depois de promover, para a verificação profunda — sem ela o secundário só não verifica);
   - **chave de host do SSH**, para os agentes (que conferem a chave do servidor) aceitarem o
     secundário depois de promovido:

     ```bash
     # no principal
     docker run --rm -v h2node-backup_ssh_hostkeys:/k alpine tar czf - -C /k . > hostkeys.tgz
     # copie hostkeys.tgz para o secundário e, lá:
     docker compose stop sshd
     docker run --rm -i -v h2node-backup_ssh_hostkeys:/k alpine sh -c 'rm -f /k/*; tar xzf - -C /k' < hostkeys.tgz
     docker compose up -d sshd && rm hostkeys.tgz
     ```

     Com `VOLUME_PREFIX` diferente no `.env`, troque `h2node-backup` pelo prefixo. Confira em
     **Chaves e servidor** que o fingerprint do host ficou igual nos dois.
3. Gere o token (o mesmo nos dois): `openssl rand -hex 32`.
4. `.env` do **secundário**:

   ```bash
   REPLICA_ROLE=secondary
   REPLICA_TOKEN=<token>
   ```

5. `.env` do **principal**:

   ```bash
   REPLICA_URL=https://backup2.example.com
   REPLICA_TOKEN=<token>
   REPLICA_INTERVAL_MINUTES=15
   ```

6. `docker compose up -d --build` nos dois. No secundário, libere a 443 no ufw para o IP do
   principal (e para quem for usar o painel); as portas de recepção (2222, 21, 69) não precisam
   ficar abertas.
7. Acompanhe no **painel do principal**: o cartão "Servidor secundário" mostra o estado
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
  `REPLICA_URL`), `docker compose up -d` e aponte o DNS/`SSH_PUBLIC_HOST` para ele. Já está tudo
  lá: servidores, equipamentos, usuários, contas FTP, usuários de acesso do MikroTik e do Ubiquiti, FTP de
  firmwares, Zabbix, as chaves SSH dos agentes e os tokens dos clientes Windows. O coletor volta
  a buscar os MikroTiks e rádios Ubiquiti e os receptores FTP/TFTP voltam a aceitar os equipamentos. Só os arquivos
  de firmware precisam ser enviados de novo.
