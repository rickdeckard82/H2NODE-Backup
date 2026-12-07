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
from app.core.security import utcnow
from app.models import Backup, BackupComponent, Base, Client
from app.services import storage
from app.services.ingest import sha256_file

# Pais antes dos filhos (inserção); o inverso na remoção.
TABLES = ("app_system_user", "app_mfa_recovery_code", "client", "backup", "backup_component")
# Colunas que cada servidor mantém para si (bloqueio de login) ou cadastros que não vão à réplica.
_LOCAL = {
    "app_system_user": {"last_login_at", "failed_login_count", "locked_until", "lockout_strikes"},
    "client": {"ftp_account_id", "pull_credential_id"},
}
_LAST_SYNC = ".replica-last-sync"


def _table(name: str):
    return Base.metadata.tables[name]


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
            for r in db.execute(select(t).order_by(t.c.id)).mappings()
        ]
    # cada servidor tem a sua FERNET_KEY: o segredo do 2FA viaja aberto (só dentro do HTTPS)
    for u in out["app_system_user"]:
        if u.get("mfa_secret"):
            u["mfa_secret"] = crypto.decrypt(u["mfa_secret"])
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
    rows = {n: [_parse(_table(n), r) for r in state.get(n, [])] for n in TABLES}

    for name in reversed(TABLES):
        t = _table(name)
        gone = {i for (i,) in db.execute(select(t.c.id))} - {r["id"] for r in rows[name]}
        if gone:
            db.execute(delete(t).where(t.c.id.in_(gone)))

    changed = 0
    for name in TABLES:
        t = _table(name)
        local = {r["id"]: dict(r) for r in db.execute(select(t)).mappings()}
        for r in rows[name]:
            cur = local.get(r["id"])
            if name == "app_system_user":
                if cur and cur.get("mfa_secret"):
                    try:
                        cur["mfa_secret"] = crypto.decrypt(cur["mfa_secret"])
                    except InvalidToken:  # FERNET_KEY do secundário mudou: regrava com a atual
                        cur["mfa_secret"] = None
                if cur is not None and all(cur.get(k) == v for k, v in r.items()):
                    continue
                if r.get("mfa_secret"):
                    r = {**r, "mfa_secret": crypto.encrypt(r["mfa_secret"])}
            elif cur is not None and all(cur.get(k) == v for k, v in r.items()):
                continue
            if cur is None:
                db.execute(insert(t).values(**r))
            else:
                db.execute(update(t).where(t.c.id == r["id"]).values(**r))
            changed += 1

    if db.bind.dialect.name == "postgresql":
        # ids vêm do principal: acerta as sequências (o secundário pode virar principal)
        for name in TABLES:
            db.execute(text(f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), "
                            f"COALESCE((SELECT MAX(id) FROM {name}), 0) + 1, false)"))
    db.commit()
    removed = _prune_store(db)
    (storage.root() / _LAST_SYNC).write_text(utcnow().isoformat())
    return {"changed": changed, "removed_runs": removed}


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
