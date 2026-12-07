from pydantic import BaseModel

from app.schemas.common import UtcDatetime


class DailyPoint(BaseModel):
    date: str  # YYYY-MM-DD no fuso do usuário
    ok: int = 0
    warning: int = 0
    failed: int = 0
    bytes: int = 0


class StoragePoint(BaseModel):
    date: str
    used_bytes: int
    free_bytes: int
    backups_bytes: int


class ClientSize(BaseModel):
    id: int
    name: str
    slug: str
    stored_bytes: int


class RecentProblem(BaseModel):
    id: int
    client_name: str
    received_at: UtcDatetime
    status: str
    verify_status: str
    message: str | None


class OverdueClient(BaseModel):
    id: int
    name: str
    slug: str
    health: str
    last_backup_at: UtcDatetime | None
    expected_interval_hours: int


class WorkerInfo(BaseModel):
    online: bool
    last_seen_at: UtcDatetime | None
    deep_verify: bool
    message: str | None
    busy_with: str | None = None
    busy_since: UtcDatetime | None = None


class ReplicaInfo(BaseModel):
    """Só no principal com REPLICA_URL: andamento da réplica e disco do secundário."""

    url: str
    online: bool                 # replicator com sinal nos últimos 5 min
    state: str                   # idle | syncing | error | unknown (replicator nunca rodou)
    reachable: bool              # secundário respondeu na última consulta
    checked_at: UtcDatetime | None = None
    last_seen_at: UtcDatetime | None = None
    cycle_started_at: UtcDatetime | None = None
    last_ok_at: UtcDatetime | None = None
    last_error_at: UtcDatetime | None = None
    last_error: str | None = None
    files_total: int = 0
    files_done: int = 0
    bytes_total: int = 0
    bytes_done: int = 0
    current_file: str | None = None
    disk_total_bytes: int | None = None
    disk_used_bytes: int | None = None
    disk_free_bytes: int | None = None
    backups_bytes: int | None = None
    last_sync_at: UtcDatetime | None = None


class DashboardOut(BaseModel):
    days: int
    clients_total: int
    clients_active: int
    servers_active: int = 0
    devices_active: int = 0
    clients_health: dict[str, int]
    last24h: dict[str, int]
    window: dict[str, int]
    success_rate: float | None
    bytes_window: int
    daily: list[DailyPoint]
    verification: dict[str, int]
    disk_total_bytes: int
    disk_used_bytes: int
    disk_free_bytes: int
    backups_bytes: int
    storage_history: list[StoragePoint]
    top_clients: list[ClientSize]
    recent_problems: list[RecentProblem]
    overdue_clients: list[OverdueClient]
    worker: WorkerInfo
    replica: ReplicaInfo | None = None
