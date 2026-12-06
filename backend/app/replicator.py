"""Replicador (container próprio no principal): espelha backups, clientes e usuários no
servidor secundário a cada REPLICA_INTERVAL_MINUTES. Ver services/replica.py e docs/replica.md.

Uso: python -m app.replicator
"""

import json
import signal
import time
import urllib.error
import urllib.parse
import urllib.request

from app.core.config import settings
from app.core.db import SessionLocal
from app.core.logging import configure_logging, logger
from app.services import replica, storage

CHUNK = 32 * 1024 * 1024
_stop = False


def _on_signal(signum, _frame) -> None:  # noqa: ANN001
    global _stop
    _stop = True


def _call(method: str, endpoint: str, body: bytes, ctype: str = "application/json", **params) -> dict:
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


def _upload(f: dict) -> None:
    src = storage.safe_child(storage.root(), *f["path"].split("/"))
    off, size = int(f["have"]), int(f["size"])
    with open(src, "rb") as fh:
        fh.seek(off)
        while True:
            chunk = fh.read(CHUNK)
            res = _call("PUT", "/files", chunk, "application/octet-stream", path=f["path"],
                        offset=off, size=size, sha256=f.get("sha256") or "")
            off = int(res["have"])
            if off >= size or not chunk or _stop:
                return


def run_once() -> dict:
    with SessionLocal() as db:
        state = replica.export_state(db)
    need = _call("POST", "/plan", json.dumps({"files": state["files"]}).encode())["need"]
    # do secundário só vale o "have": caminho, tamanho e hash saem da NOSSA lista (nunca netin/ etc.)
    mine = {f["path"]: f for f in state["files"]}
    need = [{**mine[n["path"]], "have": int(n["have"])} for n in need if n.get("path") in mine]
    failed = 0
    for f in need:
        if _stop:
            break
        try:
            _upload(f)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            failed += 1  # tenta de novo no próximo ciclo, retomando de onde parou
            logger.warning("replica_upload_failed", path=f["path"], error=str(exc))
    # shortcut: manda o estado inteiro a cada ciclo; com dezenas de milhares de backups,
    # mandar só o que mudou
    res = _call("POST", "/sync", json.dumps(state).encode())
    return {"sent_files": len(need) - failed, "failed_files": failed, **res}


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
    while not _stop:
        if enabled:
            started = time.monotonic()
            try:
                res = run_once()
                logger.info("replica_done", seconds=round(time.monotonic() - started), **res)
            except Exception as exc:  # noqa: BLE001  (secundário fora do ar: tenta no próximo ciclo)
                logger.error("replica_failed", error=str(exc))
        for _ in range(settings.replica_interval_minutes * 60):
            if _stop:
                break
            time.sleep(1)


if __name__ == "__main__":
    main()
