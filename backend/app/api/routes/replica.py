"""Recebe a réplica do servidor principal (só existe com REPLICA_ROLE=secondary).

Só gravação, como /agent/v1: o principal diz o que tem, manda o que falta e o estado do
banco. Nada aqui lê conteúdo de backup. `Authorization: Bearer <REPLICA_TOKEN>`.
"""

import hmac
import os

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import get_db
from app.core.logging import logger
from app.services import replica, storage

CHUNK_MAX = 32 * 1024 * 1024
DISK_RESERVE = 2 * 1024 ** 3


def replica_auth(request: Request) -> None:
    if not settings.is_secondary or len(settings.replica_token) < 32:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "não encontrado")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.encode(), settings.replica_token.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "token inválido",
                            headers={"WWW-Authenticate": "Bearer"})


router = APIRouter(prefix="/replica/v1", tags=["replica"], dependencies=[Depends(replica_auth)])


def _path(path: str):
    try:
        return replica.store_file(path)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.get("/status")
def status_() -> dict:
    """Para o painel do principal: disco do secundário e quanto de backup já chegou."""
    disk = storage.disk_usage()
    last = replica.last_sync_at()
    return {"disk_total": disk.total, "disk_used": disk.used, "disk_free": disk.free,
            "backups_bytes": replica.store_bytes(),
            "last_sync_at": last.isoformat() if last else None}


@router.post("/plan")
def plan(body: dict) -> dict:
    files = body.get("files")
    if not isinstance(files, list):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "files ausente")
    for f in files:
        _path(str(f.get("path", "")))
    return {"need": replica.needed(files)}


@router.put("/files")
async def put_chunk(
    request: Request,
    path: str = Query(max_length=400),
    offset: int = Query(ge=0),
    size: int = Query(ge=0),
    sha256: str = Query(default="", pattern=r"^([0-9a-f]{64})?$"),
) -> dict:
    p = _path(path)
    part = replica.part_of(p)
    current = part.stat().st_size if part.is_file() else 0
    if offset != current:
        raise HTTPException(status.HTTP_409_CONFLICT, f"offset esperado: {current}")
    if storage.disk_usage().free < DISK_RESERVE + CHUNK_MAX:
        raise HTTPException(status.HTTP_507_INSUFFICIENT_STORAGE, "secundário sem espaço em disco")
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    received = 0
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        async for chunk in request.stream():
            received += len(chunk)
            if received > CHUNK_MAX or current + received > size:
                raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "pedaço além do tamanho declarado")
            os.write(fd, chunk)
    except BaseException:
        os.ftruncate(fd, current)  # não deixa pedaço pela metade
        raise
    finally:
        os.close(fd)
    have = current + received
    if have == size:
        try:
            # hash de centenas de GB leva minutos: fora do laço de eventos (senão o gunicorn mata o worker)
            await run_in_threadpool(replica.finish, p, sha256 or None)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return {"have": have}


@router.post("/sync")
def sync(state: dict, db: Session = Depends(get_db)) -> dict:
    try:
        res = replica.apply_state(db, state)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    logger.info("replica_synced", **res)
    return res
