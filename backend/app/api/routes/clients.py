from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.deps import client_ip, enforce_csrf, require_admin, require_auditor, require_operator
from app.api.routes.agent_upload import new_token
from app.core.config import settings
from app.core.db import get_db
from app.core.security import utcnow
from app.models import Backup, Client, DeviceCredential, FtpAccount, SystemUser
from app.schemas.client import (
    AgentConfigOut,
    ClientCreate,
    ClientOut,
    ClientUpdate,
    DeviceConfigOut,
    FtpAccountOption,
    UploadTokenOut,
)
from app.services import audit, gpg, receivers, sshkeys, sshpull, storage
from app.services.health import client_health
from app.services.retention import delete_backup_files

router = APIRouter(prefix="/clients", tags=["clients"], dependencies=[Depends(enforce_csrf)])


def _to_out(db: Session, c: Client) -> ClientOut:
    out = ClientOut.model_validate(c)
    out.backup_count = db.execute(
        select(func.count()).select_from(Backup).where(
            Backup.client_id == c.id, Backup.deleted_at.is_(None), Backup.storage_path.is_not(None)
        )
    ).scalar_one()
    out.health = client_health(c)
    out.pull_host_key_fingerprint = sshpull.host_key_fingerprint(c.pull_host_key)
    if c.ftp_account_id:
        acc = db.get(FtpAccount, c.ftp_account_id)
        out.ftp_user = acc.username if acc else None
    return out


def _apply_key(c: Client, key: str | None) -> None:
    if key is None:
        return
    if not key.strip():
        c.ssh_public_key = None
        c.ssh_key_fingerprint = None
        return
    try:
        line, fp = sshkeys.parse_public_key(key)
    except sshkeys.InvalidSshKey as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    c.ssh_public_key = line
    c.ssh_key_fingerprint = fp


def _check_key_unique(db: Session, c: Client) -> None:
    if c.ssh_key_fingerprint and db.execute(
        select(Client.id).where(
            Client.ssh_key_fingerprint == c.ssh_key_fingerprint, Client.id != (c.id or 0)
        )
    ).first():
        # A mesma chave em dois clientes deixaria o sshd usar só a primeira linha.
        raise HTTPException(status.HTTP_409_CONFLICT, "esta chave SSH já pertence a outro cliente")


def _apply_network(db: Session, c: Client) -> None:
    """Coerência dos campos por tipo: equipamento de rede exige fabricante, IP
    de origem e protocolo (e não tem chave SSH); servidor não tem nenhum deles."""
    if c.kind == "network":
        if not (c.vendor and c.mgmt_ip and c.protocol):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "equipamento de rede precisa de fabricante, IP de origem e protocolo")
        c.ssh_public_key = None
        c.ssh_key_fingerprint = None
        if c.vendor == receivers.FILES_VENDOR and c.protocol != "ftp":
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "arquivos e bancos são enviados por FTP")
        _apply_pull(db, c)
        _check_shared_ip(db, c)
        if c.vendor != "fiberhome" or c.protocol != "ftp":
            c.manager_ip = None  # só OLT Fiberhome por FTP tem UNM2000
        if c.manager_ip:
            if c.manager_ip == c.mgmt_ip:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                    "o IP da UNM2000 não pode ser o da própria OLT")
            # O IP da UNM2000 pode ser também de um cadastro FTP (ex.: outro servidor atrás do mesmo
            # NAT) desde que o cadastro tenha conta presa: o login com ela vai para o cadastro e
            # qualquer outra conta é tratada como a UNM2000.
            owner = db.execute(
                select(Client.name).where(Client.mgmt_ip == c.manager_ip, Client.protocol == "ftp",
                                          Client.ftp_account_id.is_(None))
            ).scalars().first()
            if owner:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"o IP {c.manager_ip} também envia por FTP em '{owner}': para dividir o IP com a "
                    f"UNM2000, escolha em '{owner}' uma Conta FTP diferente da que a UNM2000 usa",
                )
        elif c.protocol == "ftp" and c.ftp_account_id is None:
            olt = db.execute(
                select(Client.name).where(Client.manager_ip == c.mgmt_ip, Client.id != (c.id or 0))
            ).scalars().first()
            if olt:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"o IP {c.mgmt_ip} é o da UNM2000 (OLT '{olt}'): para dividir o IP, escolha neste "
                    "cadastro uma Conta FTP diferente da que a UNM2000 usa (é o login que separa os dois)",
                )
    else:
        c.vendor = c.mgmt_ip = c.manager_ip = c.protocol = c.ftp_account_id = None
        c.pull_credential_id = c.pull_port = c.pull_host_key = None
    if c.kind == "network":
        c.upload_token_hash = c.upload_token_hint = None  # só servidores/computadores enviam por HTTPS


def _check_shared_ip(db: Session, c: Client) -> None:
    """O mesmo IP pode ter vários cadastros, desde que o receptor saiba de quem é cada envio:
    - SSH (MikroTik): o coletor é quem conecta — não disputa o IP com ninguém;
    - TFTP: não tem login — um cadastro TFTP por IP;
    - FTP: o login distingue — com mais de um cadastro FTP no IP, cada um precisa da sua conta."""
    if c.protocol != "ftp":
        c.ftp_account_id = None
    elif c.ftp_account_id is not None:
        acc = db.get(FtpAccount, c.ftp_account_id)
        if acc is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "conta FTP não encontrada")
    if c.protocol == "ssh":
        return
    others = db.execute(
        select(Client).where(Client.mgmt_ip == c.mgmt_ip, Client.id != (c.id or 0),
                             Client.protocol == c.protocol)
    ).scalars().all()
    if not others:
        return
    names = ", ".join(f"'{o.name}'" for o in others)
    if c.protocol == "tftp":
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"o IP {c.mgmt_ip} já envia por TFTP em {names} — TFTP não tem login, então "
                            "é um cadastro TFTP por IP")
    if c.ftp_account_id is None or any(o.ftp_account_id is None for o in others):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"o IP {c.mgmt_ip} já envia por FTP em {names}: para dividir o IP, escolha uma conta FTP "
            "diferente em cada cadastro (é o login que diz de quem é o arquivo)",
        )
    clash = [o.name for o in others if o.ftp_account_id == c.ftp_account_id]
    if clash:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"a conta FTP escolhida já é usada com o IP {c.mgmt_ip} em '{clash[0]}'")


def _apply_pull(db: Session, c: Client) -> None:
    """MikroTik e Ubiquiti são coletados por SSH: exigem credencial (do mesmo fabricante)
    e intervalo; os outros fabricantes não usam nada disso."""
    if (c.vendor in sshpull.PULL_COMMANDS) != (c.protocol == "ssh"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "MikroTik e Ubiquiti são coletados por SSH (e só eles usam SSH)")
    if c.protocol != "ssh":
        c.pull_credential_id = c.pull_port = c.pull_host_key = None
        c.pull_next_at = c.pull_error = None
        return
    cred = db.get(DeviceCredential, c.pull_credential_id) if c.pull_credential_id else None
    if cred is None or cred.vendor != c.vendor:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "escolha a credencial de acesso")
    if c.expected_interval_hours < 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "equipamento coletado por SSH precisa de um intervalo de coleta (em horas)")


def _sync_all(db: Session) -> None:
    sshkeys.sync_authorized_keys(db)
    receivers.sync(db)


@router.get("", response_model=list[ClientOut])
def list_clients(
    db: Session = Depends(get_db),
    _: SystemUser = Depends(require_auditor),
    q: str | None = Query(None, max_length=100),
    kind: str | None = Query(None, pattern="^(server|network)$"),
    vendor: str | None = Query(None, max_length=16),
) -> list[ClientOut]:
    stmt = select(Client)
    if kind:
        stmt = stmt.where(Client.kind == kind)
    if vendor:
        stmt = stmt.where(Client.vendor == vendor)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Client.name.ilike(like), Client.slug.ilike(like),
                              Client.hostname.ilike(like), Client.mgmt_ip.ilike(like)))
    return [_to_out(db, c) for c in db.execute(stmt.order_by(Client.name)).scalars()]


@router.get("/ftp-account-options", response_model=list[FtpAccountOption])
def ftp_account_options(
    db: Session = Depends(get_db), _: SystemUser = Depends(require_operator)
) -> list[FtpAccountOption]:
    """Contas FTP para o cadastro (só id e usuário: a gestão das contas é do admin)."""
    return [FtpAccountOption(id=a.id, username=a.username, is_active=a.is_active)
            for a in db.execute(select(FtpAccount).order_by(FtpAccount.username)).scalars()]


@router.get("/{client_id}", response_model=ClientOut)
def get_client(
    client_id: int, db: Session = Depends(get_db), _: SystemUser = Depends(require_auditor)
) -> ClientOut:
    c = db.get(Client, client_id)
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "não encontrado")
    return _to_out(db, c)


@router.post("", response_model=ClientOut, status_code=status.HTTP_201_CREATED)
def create_client(
    body: ClientCreate, request: Request,
    db: Session = Depends(get_db), actor: SystemUser = Depends(require_operator),
) -> ClientOut:
    if db.execute(select(Client.id).where(Client.slug == body.slug)).first():
        raise HTTPException(status.HTTP_409_CONFLICT, "já existe um cliente com este identificador")
    c = Client(
        slug=body.slug, name=body.name, description=body.description, is_active=body.is_active,
        kind=body.kind, vendor=body.vendor, mgmt_ip=body.mgmt_ip, manager_ip=body.manager_ip,
        protocol=body.protocol, ftp_account_id=body.ftp_account_id,
        pull_credential_id=body.pull_credential_id, pull_port=body.pull_port,
        expected_interval_hours=body.expected_interval_hours,
        retention_days=body.retention_days, retention_min_keep=body.retention_min_keep,
    )
    if c.kind == "server":
        _apply_key(c, body.ssh_public_key)
        _check_key_unique(db, c)
    _apply_network(db, c)
    db.add(c)
    db.flush()
    audit.record(db, action="create", entity_type="client", entity_id=c.id,
                 actor_id=actor.id, actor_username=actor.username, ip_address=client_ip(request),
                 after={"slug": c.slug, "name": c.name, "kind": c.kind, "ssh_key": c.ssh_key_fingerprint,
                        "mgmt_ip": c.mgmt_ip, "manager_ip": c.manager_ip, "protocol": c.protocol,
                        "ftp_account_id": c.ftp_account_id,
                        "pull_credential_id": c.pull_credential_id, "pull_port": c.pull_port})
    db.commit()
    storage.ensure_client_dirs(c.slug)
    _sync_all(db)
    return _to_out(db, c)


@router.patch("/{client_id}", response_model=ClientOut)
def update_client(
    client_id: int, body: ClientUpdate, request: Request,
    db: Session = Depends(get_db), actor: SystemUser = Depends(require_operator),
) -> ClientOut:
    c = db.get(Client, client_id)
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "não encontrado")
    fields = ("name", "description", "is_active", "expected_interval_hours", "retention_days",
              "retention_min_keep", "vendor", "mgmt_ip", "protocol", "pull_credential_id")
    before = {f: getattr(c, f) for f in (*fields, "manager_ip", "pull_port", "ftp_account_id")
              if f != "description"} | {
        "ssh_key": c.ssh_key_fingerprint
    }
    old_ip, old_port = c.mgmt_ip, c.pull_port
    for field in fields:
        v = getattr(body, field)
        if v is not None:
            setattr(c, field, v)
    if "manager_ip" in body.model_fields_set:
        c.manager_ip = body.manager_ip  # None/"" remove
    if "pull_port" in body.model_fields_set:
        c.pull_port = body.pull_port
    if "ftp_account_id" in body.model_fields_set:
        c.ftp_account_id = body.ftp_account_id  # null = qualquer conta
    if c.protocol == "ssh" and (c.mgmt_ip != old_ip or c.pull_port != old_port):
        c.pull_host_key = None  # outro endereço = outro equipamento: fixa a chave de novo
    if c.kind == "server":
        _apply_key(c, body.ssh_public_key)
        _check_key_unique(db, c)
    _apply_network(db, c)
    audit.record(db, action="update", entity_type="client", entity_id=c.id,
                 actor_id=actor.id, actor_username=actor.username, ip_address=client_ip(request),
                 before=before,
                 after={f: getattr(c, f) for f in (*fields, "manager_ip", "pull_port", "ftp_account_id")
                        if f != "description"}
                 | {"ssh_key": c.ssh_key_fingerprint})
    db.commit()
    _sync_all(db)
    return _to_out(db, c)


@router.delete("/{client_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_client(
    client_id: int, request: Request,
    purge_backups: bool = Query(False),
    db: Session = Depends(get_db), actor: SystemUser = Depends(require_admin),
) -> None:
    """Remove o cadastro e o acesso (SSH/IP liberado). Com `purge_backups`, apaga
    também do disco os backups guardados e as pastas do cliente; sem ele, recusa
    se ainda houver backups (o painel oferece desativar para mantê-los)."""
    c = db.get(Client, client_id)
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "não encontrado")
    stored = list(db.execute(
        select(Backup).where(
            Backup.client_id == c.id, Backup.deleted_at.is_(None), Backup.storage_path.is_not(None)
        )
    ).scalars())
    if stored and not purge_backups:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"o cliente ainda tem {len(stored)} backup(s) guardado(s) — "
            "desative-o ou exclua os backups antes",
        )
    if purge_backups:
        try:
            for b in stored:
                delete_backup_files(b)
            # Sobras: envios incompletos em incoming/ e a pasta vazia em store/.
            for base in (storage.incoming(), storage.store()):
                storage.remove_tree(storage.safe_child(base, c.slug))
        except (ValueError, OSError) as exc:
            # Arquivos já apagados ficam marcados; o cadastro só sai com o disco limpo.
            db.commit()
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"falha ao apagar: {exc}") from exc
    db.delete(c)
    audit.record(db, action="delete", entity_type="client", entity_id=client_id,
                 actor_id=actor.id, actor_username=actor.username, ip_address=client_ip(request),
                 before={"slug": c.slug, "name": c.name, "kind": c.kind,
                         "backups_removed": len(stored) if purge_backups else 0})
    db.commit()
    _sync_all(db)


def _server_client(db: Session, client_id: int) -> Client:
    c = db.get(Client, client_id)
    if c is None or c.kind != "server":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "servidor não encontrado")
    return c


@router.post("/{client_id}/upload-token", response_model=UploadTokenOut)
def create_upload_token(
    client_id: int, request: Request,
    db: Session = Depends(get_db), actor: SystemUser = Depends(require_operator),
) -> UploadTokenOut:
    """Gera (ou troca) o token do envio por HTTPS — o antigo para de funcionar na hora.
    O token aparece só nesta resposta."""
    c = _server_client(db, client_id)
    token, digest, hint = new_token()
    before = c.upload_token_hint
    c.upload_token_hash, c.upload_token_hint = digest, hint
    audit.record(db, action="upload_token", entity_type="client", entity_id=c.id,
                 actor_id=actor.id, actor_username=actor.username, ip_address=client_ip(request),
                 before={"token_hint": before}, after={"token_hint": hint})
    db.commit()
    pub = gpg.public_key_info()
    return UploadTokenOut(token=token, hint=hint, server_url=settings.frontend_origin.rstrip("/"),
                          public_key_fingerprint=pub.fingerprint if pub else None)


@router.delete("/{client_id}/upload-token", status_code=status.HTTP_204_NO_CONTENT)
def revoke_upload_token(
    client_id: int, request: Request,
    db: Session = Depends(get_db), actor: SystemUser = Depends(require_operator),
) -> None:
    c = _server_client(db, client_id)
    before = c.upload_token_hint
    c.upload_token_hash = c.upload_token_hint = None
    audit.record(db, action="upload_token_revoke", entity_type="client", entity_id=c.id,
                 actor_id=actor.id, actor_username=actor.username, ip_address=client_ip(request),
                 before={"token_hint": before})
    db.commit()


def _pull_client(db: Session, client_id: int) -> Client:
    c = db.get(Client, client_id)
    if c is None or c.protocol != "ssh":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "equipamento coletado por SSH não encontrado")
    return c


@router.post("/{client_id}/pull-now", response_model=ClientOut)
def pull_now(
    client_id: int, request: Request,
    db: Session = Depends(get_db), actor: SystemUser = Depends(require_operator),
) -> ClientOut:
    """Agenda a coleta para o próximo ciclo do puller (alguns segundos)."""
    c = _pull_client(db, client_id)
    if not c.is_active:
        raise HTTPException(status.HTTP_409_CONFLICT, "equipamento inativo")
    c.pull_next_at = utcnow()
    audit.record(db, action="pull_now", entity_type="client", entity_id=c.id,
                 actor_id=actor.id, actor_username=actor.username, ip_address=client_ip(request))
    db.commit()
    return _to_out(db, c)


@router.post("/{client_id}/accept-host-key", response_model=ClientOut)
def accept_host_key(
    client_id: int, request: Request,
    db: Session = Depends(get_db), actor: SystemUser = Depends(require_operator),
) -> ClientOut:
    """Esquece a chave de host fixada: a próxima coleta (já agendada) fixa a que vier."""
    c = _pull_client(db, client_id)
    before = sshpull.host_key_fingerprint(c.pull_host_key)
    c.pull_host_key = None
    c.pull_next_at = utcnow()
    audit.record(db, action="accept_host_key", entity_type="client", entity_id=c.id,
                 actor_id=actor.id, actor_username=actor.username, ip_address=client_ip(request),
                 before={"host_key": before})
    db.commit()
    return _to_out(db, c)


def render_agent_config(c: Client, fingerprint: str | None) -> str:
    return f"""# /etc/h2node-backup/agent.conf — gerado pelo H2NODE Backup para "{c.name}"
# Permissões obrigatórias: dono root, modo 600 (o agente se recusa a rodar se não for).

CLIENT_ID="{c.slug}"
SERVER_HOST="{settings.ssh_public_host}"
SERVER_PORT="{settings.ssh_public_port}"
SERVER_USER="{settings.ssh_user}"
SSH_KEY="/etc/h2node-backup/id_ed25519"
KNOWN_HOSTS="/etc/h2node-backup/known_hosts"

# Chave pública GPG do servidor (baixe em Configuração → Chaves e servidor).
GPG_PUBLIC_KEY="/etc/h2node-backup/backup-key.pub.asc"
# O agente confere a chave antes de cifrar — evita cifrar para a chave errada.
GPG_FINGERPRINT="{fingerprint or 'PREENCHA-COM-A-IMPRESSAO-DIGITAL'}"

# Pasta temporária local (só arquivos JÁ cifrados ficam aqui; apagados ao final).
WORK_DIR="/var/tmp/h2node-backup"

# ---- Pastas ----
BACKUP_PATHS=(
  "/etc"
  # "/var/www"
  # "/home"
)
EXCLUDES=(
  # "/var/www/*/cache"
  # "*.tmp"
)
ONE_FILE_SYSTEM="no"

# ---- Arquivos como estão (ex.: backups de conta do cPanel) ----
# Cada arquivo é cifrado como está e enviado um a um (cifra, envia, apaga): a pasta
# WORK_DIR só precisa caber o MAIOR arquivo. "@latest" = a pasta datada mais recente.
BACKUP_FILES=(
  # só a pasta de HOJE (2026-10-16): se o backup de hoje não existir, o agente acusa falha
  # "/backup/cpanel/@today/accounts/*.tar.gz"
)
# "@yesterday" = a pasta de ONTEM: para rodar o agente no dia seguinte ao backup do WHM (backup
# demorado), com o cron nos dias seguintes (WHM seg/qua/sex -> agente ter/qui/sáb: "0 22 * * 2,4,6").
# "@latest" no lugar de "@today" pega a pasta datada mais recente (reenvia a de ontem se a de hoje falhar).
# Arquivo alterado há menos de FILES_MIN_AGE_MINUTES (padrão 10) ainda está em gravação: não é enviado.
# Servidor cPanel: o agente confere se TODAS as contas (/var/cpanel/users) têm backup na pasta
# ".../accounts/" do dia; cada conta que faltar vira falha no painel (backup do WHM ainda rodando
# ou conta pulada). Respeita contas com backup desligado e "Backup Suspended Accounts".
# CPANEL_CHECK_ACCOUNTS="auto"   # auto (padrão) | no
# Pastas pequenas (ex.: a pasta "system" do cPanel) vão inteiras, em BACKUP_PATHS, também com "@today":
#   BACKUP_PATHS=( "/etc" "/backup/cpanel/@today/system" )

# ---- MySQL / MariaDB ----  (autenticação: unix_socket do root ou MYSQL_DEFAULTS_FILE)
MYSQL_ENABLED="no"
MYSQL_DATABASES=( "all" )
MYSQL_DEFAULTS_FILE=""          # ex.: /etc/h2node-backup/mysql.cnf ([client] user/password), modo 600
MYSQL_DUMP_OPTS=""

# ---- PostgreSQL ----  (roda pg_dump como o usuário do SO abaixo, via peer)
POSTGRES_ENABLED="no"
POSTGRES_DATABASES=( "all" )
POSTGRES_OS_USER="postgres"
POSTGRES_GLOBALS="yes"          # inclui roles/tablespaces (pg_dumpall --globals-only)

# ---- SQL Server (mssql-server para Linux) ----
MSSQL_ENABLED="no"
MSSQL_DATABASES=( "all" )
MSSQL_SERVER="localhost"
MSSQL_USER="sa"
MSSQL_PASSWORD_FILE="/etc/h2node-backup/mssql.pass"   # modo 600
MSSQL_BACKUP_DIR="/var/opt/mssql/data/h2node-backup" # gravável pelo usuário mssql

# ---- Envio ----
BWLIMIT=""                      # KB/s (vazio = sem limite)
UPLOAD_RETRIES="3"
LOG_FILE="/var/log/h2node-backup.log"
"""


@router.get("/{client_id}/agent-config", response_model=AgentConfigOut)
def agent_config(
    client_id: int, db: Session = Depends(get_db), _: SystemUser = Depends(require_operator)
) -> AgentConfigOut:
    c = db.get(Client, client_id)
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "não encontrado")
    if c.kind != "server":
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "equipamento de rede não usa o agente — veja device-config")
    pub = gpg.public_key_info()
    host_line, _fp = sshkeys.host_key()
    return AgentConfigOut(
        filename="agent.conf",
        content=render_agent_config(c, pub.fingerprint if pub else None),
        known_hosts=sshkeys.known_hosts_line(host_line) if host_line else None,
        public_key_available=pub is not None,
    )


def render_device_commands(c: Client, host: str, ftp_user: str) -> tuple[str, list[str]]:
    """Comandos a colar no equipamento para ele enviar a configuração para cá."""
    notes: list[str] = []
    if c.vendor == "datacom" and c.protocol == "tftp":
        cmds = (
            "show running-config | save overwrite config.txt\n"
            f"copy file config.txt tftp://{host}/{c.slug}/ source {c.mgmt_ip}"
        )
        notes.append("O DmOS envia sob comando: agende os dois comandos na sua automação "
                     "(ou rode-os após cada alteração).")
    elif c.vendor == "huawei" and c.protocol == "ftp":
        cmds = (
            "system-view\n"
            "set save-configuration delay 1\n"
            f"set save-configuration backup-to-server server {host} transport-type ftp "
            f"user {ftp_user} password <SENHA-FTP> path ./{c.mgmt_ip}"
        )
        notes.append("O VRP envia a cada salvamento da configuração (sob demanda: use intervalo 0).")
    elif c.vendor == "juniper" and c.protocol == "ftp":
        cmds = (
            "configure\n"
            "set system archival configuration transfer-on-commit\n"
            f'set system archival configuration archive-sites "ftp://{ftp_user}:<SENHA-FTP>@{host}"\n'
            "commit"
        )
        notes.append("O Junos envia um .conf.gz a cada commit (sob demanda: use intervalo 0).")
    elif c.vendor == "a10" and c.protocol == "ftp":
        cmds = (
            "# Em modo config (use-mgmt-port só se a saída for pela interface de gerência):\n"
            f"backup system ftp://{ftp_user}@{host}/{c.slug}.tar.gz\n"
            "# periódico (a cada N dias; depois, write memory para não perder o agendamento):\n"
            f"backup-periodic system day 1 ftp://{ftp_user}@{host}/{c.slug}.tar.gz\n"
            "write memory"
        )
        notes.append("O ACOS pede a senha da conta FTP ao executar o comando (ou use a GUI: System → "
                     "Maintenance → Backup → System, protocolo FTP).")
        notes.append("O ACOS envia sob comando ou por agendamento: ajuste o intervalo esperado ao "
                     "backup-periodic (ex.: 24 h).")
    elif c.vendor == "fiberhome" and c.protocol == "ftp":
        cmds = (
            "# Na UNM2000: tarefa de exportação de configuração com destino FTP (cada OLT envia direto)\n"
            f"servidor FTP : {host}   (porta 21, modo passivo)\n"
            f"usuário      : {ftp_user}\n"
            "senha        : <SENHA-FTP>"
        )
        notes.append("Cada OLT envia o próprio arquivo direto ao servidor, a partir do IP dela: cadastre UM "
                     "equipamento por OLT (IP de origem = IP da OLT).")
        if c.manager_ip:
            notes.append(f"A UNM2000 ({c.manager_ip}) também pode usar o FTP: ela apaga/renomeia o arquivo "
                         "que a OLT enviou e o servidor responde sucesso sem alterar nada. Libere esse IP "
                         "no ufw (scripts/ufw-setup.sh device <IP> ftp).")
        else:
            notes.append("Informe o IP da UNM2000 no cadastro: sem ele a UNM2000 é recusada ao tentar "
                         "apagar/renomear o arquivo e acusa falha de conexão.")
        notes.append("O intervalo esperado segue a tarefa de exportação da UNM2000 (ex.: 24 h).")
    elif c.vendor == receivers.FILES_VENDOR:
        cmds = (
            "# ~/.netrc (modo 600) — a senha fora da linha de comando e do script:\n"
            f"machine {host} login {ftp_user} password <SENHA-FTP>\n"
            "\n"
            "# vários arquivos na mesma conexão = uma execução com uma parte por arquivo (curl):\n"
            f'curl -sS --fail --ftp-pasv --netrc -T "{{/backup/banco.sql,/backup/docs.zip}}" ftp://{host}/\n'
            "\n"
            "# vários de uma vez (lftp):\n"
            f'lftp -e "mput /backup/*.zip; bye" {host}'
        )
        notes.append("Cada conexão FTP vira uma execução, com uma parte por arquivo: envie o dump e os "
                     "arquivos na mesma conexão (curl -T \"{a,b}\" ou lftp mput). Cada parte é testada pela "
                     "extensão: .sql/.sql.gz (dump do mysqldump/pg_dump com o marcador de fim), .zip (CRC de "
                     "tudo), .tar.gz/.gz, .pdf e texto (.conf, .txt, .csv…); outros formatos só são "
                     "guardados.")
        notes.append("Gere o dump SEM --skip-comments: é o comentário final que prova que ele terminou. "
                     "SQL sem o cabeçalho do mysqldump/pg_dump fica com aviso.")
        notes.append(f"Limite por arquivo: {settings.net_files_max_mb} MB (NET_FILES_MAX_MB). Envie só "
                     "depois que o arquivo estiver pronto (dump terminado, zip fechado).")
        notes.append("Ajuste o intervalo esperado à frequência do agendamento (ex.: 24 h) para ser alertado "
                     "se o envio parar.")
    elif c.protocol == "tftp":
        cmds = f"# envie o arquivo de configuração por TFTP (modo octet) para\ntftp://{host}/{c.slug}/config.txt"
    else:
        cmds = f"# envie o arquivo de configuração por FTP\nftp://{ftp_user}:<SENHA-FTP>@{host}/"
    notes.append(f"O servidor só aceita o envio a partir do IP {c.mgmt_ip} (identifica o equipamento).")
    if c.protocol == "ftp":
        notes.append("Troque <SENHA-FTP> pela senha da conta FTP (Configuração → Contas FTP).")
    return cmds, notes


@router.get("/{client_id}/device-config", response_model=DeviceConfigOut)
def device_config(
    client_id: int, db: Session = Depends(get_db), _: SystemUser = Depends(require_operator),
    ftp_user: str | None = Query(None, max_length=64),
) -> DeviceConfigOut:
    c = db.get(Client, client_id)
    if c is None or c.kind != "network":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "equipamento não encontrado")
    bound = db.get(FtpAccount, c.ftp_account_id) if c.ftp_account_id else None
    accounts = [bound.username] if bound and bound.is_active else [] if bound else [
        a.username for a in db.execute(
            select(FtpAccount).where(FtpAccount.is_active.is_(True)).order_by(FtpAccount.username)
        ).scalars()
    ]
    user = ftp_user if ftp_user in accounts else (accounts[0] if accounts else None)
    cmds, notes = render_device_commands(c, settings.net_host, user or "<usuario-ftp>")
    if c.protocol == "ftp" and not accounts:
        notes.insert(0, f"A conta FTP '{bound.username}' deste cadastro está inativa." if bound else
                     "Nenhuma conta FTP ativa — crie uma em Configuração → Contas FTP.")
    elif bound:
        notes.append(f"Só a conta FTP '{bound.username}' envia por este cadastro.")
    return DeviceConfigOut(vendor=c.vendor or "generic", protocol=c.protocol or "",
                           server_host=settings.net_host, ftp_user=user, ftp_accounts=accounts,
                           commands=cmds, notes=notes)
