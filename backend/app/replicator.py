"""Replicador (container próprio no principal): espelha backups, clientes e usuários no
servidor secundário a cada REPLICA_INTERVAL_MINUTES. Ver services/replica.py e docs/replica.md.

Uso: python -m app.replicator
"""

import json
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from app.core.config import settings
from app.core.db import SessionLocal
from app.core.logging import configure_logging, logger
from app.core.security import utcnow
from app.models import ReplicaStatus
from app.services import replica, storage

CHUNK = 32 * 1024 * 1024
STATUS_EVERY = 10        # s entre gravações do andamento no banco
SECONDARY_EVERY = 60     # s entre consultas ao disco do secundário durante o envio
PROGRESS_LOG_EVERY = 60  # s entre linhas de progresso de um arquivo grande
SYNC_EVERY = 600         # s de envio entre sincronizações parciais do banco
_stop = False
_last_status = 0.0


def _on_signal(signum, _frame) -> None:  # noqa: ANN001
    global _stop
    _stop = True


def _call(method: str, endpoint: str, body: bytes | None, ctype: str = "application/json", **params) -> dict:
    url = f"{settings.replica_url.rstrip('/')}/api/replica/v1{endpoint}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": f"Bearer {settings.replica_token}", "Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:  # noqa: S310 (URL do .env)
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:  # traz o "detail" do secundário para o log
        detail = exc.read()[:300].decode(errors="replace")
        raise ValueError(f"secundário respondeu {exc.code}: {detail}") from exc


# ───────────── andamento no banco (painel do principal) ─────────────

def _status(force: bool = True, **fields) -> None:
    """Grava o andamento em replica_status (id=1). Melhor esforço: banco fora não para a réplica."""
    global _last_status
    now = time.monotonic()
    if not force and now - _last_status < STATUS_EVERY:
        return
    _last_status = now
    try:
        with SessionLocal() as db:
            row = db.get(ReplicaStatus, 1)
            if row is None:
                row = ReplicaStatus(id=1, last_seen_at=utcnow(), state="idle", files_total=0, files_done=0,
                                    bytes_total=0, bytes_done=0, sec_reachable=False)
                db.add(row)
            for k, v in fields.items():
                setattr(row, k, v)
            row.last_seen_at = utcnow()
            db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("replica_status_failed", error=str(exc))


def _to_dt(v) -> datetime | None:  # noqa: ANN001
    try:
        dt = datetime.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        return None
    return dt.astimezone(UTC).replace(tzinfo=None) if dt and dt.tzinfo else dt


def check_secondary() -> bool:
    """Disco e última sincronização do secundário -> replica_status. False = fora do ar."""
    try:
        r = _call("GET", "/status", None)
    except (OSError, ValueError) as exc:
        _status(sec_reachable=False, sec_checked_at=utcnow())
        logger.warning("replica_secondary_unreachable", error=str(exc))
        return False
    _status(sec_reachable=True, sec_checked_at=utcnow(),
            sec_disk_total=r.get("disk_total"), sec_disk_used=r.get("disk_used"),
            sec_disk_free=r.get("disk_free"), sec_backups_bytes=r.get("backups_bytes"),
            sec_last_sync_at=_to_dt(r.get("last_sync_at")))
    return True


class _Progress:
    def __init__(self, files: int, total: int) -> None:
        self.files_total, self.bytes_total = files, total
        self.files_done = self.bytes_done = 0
        self.last_secondary = self.last_sync = time.monotonic()

    def save(self, force: bool = False, current: str | None = None) -> None:
        _status(force=force, files_total=self.files_total, files_done=self.files_done,
                bytes_total=self.bytes_total, bytes_done=self.bytes_done, current_file=current)


def _upload(f: dict, prog: _Progress | None = None) -> None:
    src = storage.safe_child(storage.root(), *f["path"].split("/"))
    off, size = int(f["have"]), int(f["size"])
    last_log = time.monotonic()
    with open(src, "rb") as fh:
        fh.seek(off)
        while True:
            chunk = fh.read(CHUNK)
            res = _call("PUT", "/files", chunk, "application/octet-stream", path=f["path"],
                        offset=off, size=size, sha256=f.get("sha256") or "")
            new = int(res["have"])
            if prog is not None:
                prog.bytes_done += max(new - off, 0)
                prog.save(current=f["path"])
            off = new
            if time.monotonic() - last_log >= PROGRESS_LOG_EVERY and off < size:
                last_log = time.monotonic()
                pct = round(100 * off / size, 1) if size else 100
                logger.info("replica_sending", path=f["path"], pct=pct)
            if off >= size or not chunk or _stop:
                return


def run_once() -> dict:
    started = utcnow()
    _status(state="syncing", cycle_started_at=started, current_file=None)
    check_secondary()
    with SessionLocal() as db:
        state = replica.export_state(db)
    need = _call("POST", "/plan", json.dumps({"files": state["files"]}).encode())["need"]
    # do secundário só vale o "have": caminho, tamanho e hash saem da NOSSA lista (nunca netin/ etc.)
    mine = {f["path"]: f for f in state["files"]}
    need = [{**mine[n["path"]], "have": int(n["have"])} for n in need if n.get("path") in mine]
    prog = _Progress(len(need), sum(max(int(f["size"]) - f["have"], 0) for f in need))
    prog.save(force=True)
    logger.info("replica_started", files=len(state["files"]), files_needed=prog.files_total,
                bytes_needed=prog.bytes_total)
    failed = synced_partial = 0
    for i, f in enumerate(need, 1):
        if _stop:
            break
        try:
            _upload(f, prog)
            logger.info("replica_file_sent", path=f["path"], size=int(f["size"]), n=i, of=len(need))
        except (OSError, ValueError, urllib.error.URLError) as exc:
            failed += 1  # tenta de novo no próximo ciclo, retomando de onde parou
            logger.warning("replica_upload_failed", path=f["path"], error=str(exc))
        prog.files_done = i
        prog.save(force=True)
        now = time.monotonic()
        if now - prog.last_secondary >= SECONDARY_EVERY:
            prog.last_secondary = now
            check_secondary()
        if i < len(need) and now - prog.last_sync >= SYNC_EVERY:
            # carga longa: o painel do secundário vai mostrando o que já existe, sem esperar tudo
            prog.last_sync = now
            try:
                _call("POST", "/sync", json.dumps(state).encode())
                synced_partial += 1
                logger.info("replica_partial_sync", files_done=i, of=len(need))
            except (OSError, ValueError, urllib.error.URLError) as exc:
                logger.warning("replica_partial_sync_failed", error=str(exc))
    # shortcut: manda o estado inteiro a cada ciclo; com dezenas de milhares de backups,
    # mandar só o que mudou
    res = _call("POST", "/sync", json.dumps(state).encode())
    check_secondary()
    _status(state="idle", last_ok_at=utcnow(), current_file=None, last_error=None)
    return {"sent_files": len(need) - failed, "failed_files": failed,
            "partial_syncs": synced_partial, **res}


def _heartbeat_loop() -> None:
    """Sinal de vida a cada 30 s, também enquanto espera um hash ou um /sync longo no secundário."""
    while not _stop:
        _status()
        time.sleep(30)


def main() -> None:
    configure_logging()
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    enabled = bool(settings.replica_url) and not settings.is_secondary
    if enabled and len(settings.replica_token) < 32:
        logger.error("replica_disabled", reason="REPLICA_TOKEN precisa de 32+ caracteres")
        enabled = False
    if enabled and not settings.replica_url.startswith("https://"):
        # leva hashes de senha e segredos de 2FA: nunca sem TLS
        logger.error("replica_disabled", reason="REPLICA_URL precisa começar com https://")
        enabled = False
    if not enabled:
        logger.info("replica_disabled", reason="REPLICA_URL vazio ou este é o secundário")
    else:
        threading.Thread(target=_heartbeat_loop, name="heartbeat", daemon=True).start()
    while not _stop:
        if enabled:
            started = time.monotonic()
            try:
                res = run_once()
                logger.info("replica_done", seconds=round(time.monotonic() - started), **res)
            except Exception as exc:  # noqa: BLE001  (secundário fora do ar: tenta no próximo ciclo)
                logger.error("replica_failed", error=str(exc))
                _status(state="error", last_error_at=utcnow(), last_error=str(exc)[:500], current_file=None)
        for _ in range(settings.replica_interval_minutes * 60):
            if _stop:
                break
            time.sleep(1)


if __name__ == "__main__":
    main()
