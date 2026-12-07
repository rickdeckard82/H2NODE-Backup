"""Réplica num servidor secundário (ver docs/replica.md).

O principal (app.replicator) manda ao secundário, por HTTPS (routes/replica.py):
  1. a lista dos arquivos .gpg guardados   -> o secundário diz o que falta (`needed`);
  2. os pedaços que faltam                 -> gravados em <arquivo>.part e renomeados no fim;
  3. o estado do banco (`export_state`)    -> espelhado no secundário (`apply_state`).

Os arquivos viajam e ficam como estão: cifrados com a chave pública. Nada é decifrado.
"""

import contextlib
import enum
import os
from datetime import datetime
from pathlib import Path

from cryptography.fernet import InvalidToken
from sqlalchemy import DateTime, delete, func, insert, select, text, update

from app.core import crypto
from app.core.config import settings
from app.core.security import utcnow
from app.models import Backup, BackupComponent, Base, Client
from app.services import storage
from app.services.ingest import sha256_file

# Pais antes dos filhos (inserção); o inverso na remoção. Tudo o que o secundário precisa para
# virar principal só trocando REPLICA_ROLE no .env.
TABLES = ("app_system_user", "app_mfa_recovery_code", "ftp_account", "device_credential", "client",
          "backup", "backup_component", "firmware_settings", "firmware_note", "monitoring_settings")
# Colunas que cada servidor mantém para si (bloqueio de login).
_LOCAL = {
    "app_system_user": {"last_login_at", "failed_login_count", "locked_until", "lockout_strikes",
                        "mfa_last_step"},
}
# Cifradas com a FERNET_KEY de cada servidor: viajam abertas (só dentro do HTTPS) e são recifradas.
_SECRET = {"app_system_user": "mfa_secret", "device_credential": "password_enc"}
_LAST_SYNC = ".replica-last-sync"


def _table(name: str):
    return Base.metadata.tables[name]


def _pk(t) -> str:  # noqa: ANN001
    return next(iter(t.primary_key.columns)).name  # firmware_note usa o nome do arquivo


def _jsonable(v):
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, enum.Enum):
        return v.value
    return v


# ───────────────────────────── principal ─────────────────────────────

def export_state(db) -> dict:
    out: dict = {}
    for name in TABLES:
        t, skip = _table(name), _LOCAL.get(name, set())
        out[name] = [
            {k: _jsonable(v) for k, v in r.items() if k not in skip}
            for r in db.execute(select(t).order_by(t.c[_pk(t)])).mappings()
        ]
    for name, col in _SECRET.items():
        for r in out[name]:
            if r.get(col):
                r[col] = crypto.decrypt(r[col])
    out["files"] = _files(db)
    return out


def _files(db) -> list[dict]:
    sha = {(b, f): s for b, f, s in db.execute(
        select(BackupComponent.backup_id, BackupComponent.file_name, BackupComponent.sha256))}
    files = []
    live = select(Backup.id, Backup.storage_path).where(
        Backup.deleted_at.is_(None), Backup.storage_path.is_not(None))
    for bid, sp in db.execute(live):
        try:
            d = storage.safe_child(storage.root(), *sp.split("/"))
        except ValueError:
            continue
        if not d.is_dir():
            continue
        for f in sorted(d.iterdir()):
            if f.is_file() and not f.is_symlink():
                files.append({"path": f"{sp}/{f.name}", "size": f.stat().st_size,
                              "sha256": sha.get((bid, f.name))})
    return files


# ───────────────────────────── secundário ─────────────────────────────

def store_file(path: str) -> Path:
    """`store/<cliente>/<execução>/<arquivo>` vindo do principal -> caminho seguro em store/."""
    parts = path.split("/")
    if len(parts) != 4 or parts[0] != "store":
        raise ValueError(f"caminho inválido: {path!r}")
    return storage.safe_child(storage.store(), *parts[1:])


def part_of(p: Path) -> Path:
    return p.with_name(p.name + ".part")


def needed(files: list[dict]) -> list[dict]:
    need = []
    for f in files:
        p, size = store_file(str(f["path"])), int(f["size"])
        if p.is_file() and p.stat().st_size == size:
            continue
        part = part_of(p)
        have = part.stat().st_size if part.is_file() else 0
        if have > size:
            part.unlink()
            have = 0
        need.append({"path": f["path"], "size": size, "sha256": f.get("sha256"), "have": have})
    return need


def finish(p: Path, sha256: str | None) -> None:
    """Arquivo completo: confere o SHA-256 (quando o principal sabe) e tira o .part."""
    part = part_of(p)
    if sha256 and sha256_file(part) != sha256:
        part.unlink()
        raise ValueError("SHA-256 não confere; o arquivo será enviado de novo")
    os.replace(part, p)


def _parse(t, row: dict) -> dict:
    out = {}
    for k, v in row.items():
        if k not in t.c:
            continue  # coluna que este servidor ainda não tem (versões diferentes)
        if isinstance(v, str) and isinstance(t.c[k].type, DateTime):
            v = datetime.fromisoformat(v)
        out[k] = v
    return out


def apply_state(db, state: dict) -> dict:
    if not state.get("client") and db.scalar(select(func.count()).select_from(Client)):
        raise ValueError("o principal mandou zero clientes; recusado para não esvaziar a réplica")
    if "backup" in state:
        _check_mass_delete(db, state["backup"])
    # tabela ausente = principal de versão mais antiga: fica como está (nada é apagado)
    names = [n for n in TABLES if n in state]
    rows = {n: [_parse(_table(n), r) for r in state[n]] for n in names}

    for name in reversed(names):
        t, pk = _table(name), _pk(_table(name))
        gone = {i for (i,) in db.execute(select(t.c[pk]))} - {r[pk] for r in rows[name]}
        if not gone:
            continue
        # quem aponta para o que vai sumir (ex.: MikroTik -> credencial apagada no principal) solta
        # a referência; o valor certo volta logo abaixo, com o resto da linha
        for other in names:
            for fk in _table(other).foreign_keys:
                if fk.column.table is t and fk.parent.nullable:
                    db.execute(update(_table(other)).where(fk.parent.in_(gone))
                               .values({fk.parent.name: None}))
        db.execute(delete(t).where(t.c[pk].in_(gone)))

    changed = 0
    for name in names:
        t, pk, sec = _table(name), _pk(_table(name)), _SECRET.get(name)
        local = {r[pk]: dict(r) for r in db.execute(select(t)).mappings()}
        for r in rows[name]:
            cur = local.get(r[pk])
            if sec and cur and cur.get(sec):
                try:
                    cur[sec] = crypto.decrypt(cur[sec])
                except InvalidToken:  # FERNET_KEY do secundário mudou: regrava com a atual
                    cur[sec] = None
            if cur is not None and all(cur.get(k) == v for k, v in r.items()):
                continue
            if sec and r.get(sec):
                r = {**r, sec: crypto.encrypt(r[sec])}
            if cur is None:
                db.execute(insert(t).values(**r))
            else:
                db.execute(update(t).where(t.c[pk] == r[pk]).values(**r))
            changed += 1

    if db.bind.dialect.name == "postgresql":
        # ids vêm do principal: acerta as sequências (o secundário pode virar principal)
        for name in names:
            if _pk(_table(name)) == "id":
                db.execute(text(f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), "
                                f"COALESCE((SELECT MAX(id) FROM {name}), 0) + 1, false)"))
    db.commit()
    removed = _prune_store(db)
    (storage.root() / _LAST_SYNC).write_text(utcnow().isoformat())
    return {"changed": changed, "removed_runs": removed}


def _check_mass_delete(db, backups: list[dict]) -> None:
    """Banco do principal restaurado de um dump antigo não pode levar junto os backups novos daqui."""
    here = set(db.scalars(select(Backup.storage_path).where(
        Backup.deleted_at.is_(None), Backup.storage_path.is_not(None))))
    there = {b["storage_path"] for b in backups if b.get("storage_path") and not b.get("deleted_at")}
    gone = len(here - there)
    if len(here) >= 20 and gone * 100 > len(here) * settings.replica_max_delete_pct:
        raise ValueError(
            f"a sincronização apagaria {gone} de {len(here)} backups guardados aqui (mais de "
            f"{settings.replica_max_delete_pct}%); recusada. Se for intencional, aumente "
            "REPLICA_MAX_DELETE_PCT no .env do secundário")


def _prune_store(db) -> int:
    """Apaga de store/ as execuções que o principal apagou (retenção, exclusão, cliente removido)."""
    live = set(db.scalars(select(Backup.storage_path).where(
        Backup.deleted_at.is_(None), Backup.storage_path.is_not(None))))
    removed = 0
    if not storage.store().is_dir():
        return 0
    for cdir in storage.store().iterdir():
        if not cdir.is_dir() or cdir.is_symlink():
            continue
        for rdir in cdir.iterdir():
            if f"store/{cdir.name}/{rdir.name}" not in live:
                storage.remove_tree(rdir)
                removed += 1
        if not any(cdir.iterdir()):
            cdir.rmdir()
    return removed


def store_bytes() -> int:
    """Bytes em store/ (inclusive .part de envios em andamento)."""
    total = 0
    for dirpath, _dirs, files in os.walk(storage.store()):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(dirpath, name)).st_size
    return total


def last_sync_at() -> datetime | None:
    try:
        return datetime.fromisoformat((storage.root() / _LAST_SYNC).read_text().strip())
    except (OSError, ValueError):
        return None
