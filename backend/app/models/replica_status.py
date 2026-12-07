from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ReplicaStatus(Base):
    """Linha única (id=1) gravada pelo replicator do principal — o painel mostra o andamento
    da réplica e o disco do secundário.

    `last_seen_at` é renovado a cada minuto, também ocioso e durante envios longos: sem sinal =
    replicator parado. `state`: idle (em dia) | syncing (ciclo em andamento) | error (último
    ciclo falhou). `sec_*` = o que o secundário respondeu em GET /api/replica/v1/status."""

    __tablename__ = "replica_status"

    id: Mapped[int] = mapped_column(primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime)
    state: Mapped[str] = mapped_column(String(16), default="idle")
    cycle_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    files_total: Mapped[int] = mapped_column(Integer, default=0)
    files_done: Mapped[int] = mapped_column(Integer, default=0)
    bytes_total: Mapped[int] = mapped_column(BigInteger, default=0)
    bytes_done: Mapped[int] = mapped_column(BigInteger, default=0)
    current_file: Mapped[str | None] = mapped_column(String(400), nullable=True)
    sec_reachable: Mapped[bool] = mapped_column(Boolean, default=False)
    sec_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sec_disk_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sec_disk_used: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sec_disk_free: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sec_backups_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sec_last_sync_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
