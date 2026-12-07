import hashlib

import pytest

from app.core.config import settings
from app.core.crypto import decrypt, encrypt
from app.models import Backup, BackupComponent, BackupStatus, Client, SystemRole, SystemUser
from app.services import replica
from tests.conftest import login, make_user

TOKEN = "r" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _primary(db, data):
    admin = db.query(SystemUser).one()
    admin.mfa_secret = encrypt("JBSWY3DPEHPK3PXP")
    c = Client(slug="web01", name="Web 01")
    db.add(c)
    db.flush()
    run = data / "store" / "web01" / "r1"
    run.mkdir(parents=True)
    blob = b"cifrado" * 1000
    (run / "files.tar.gz.gpg").write_bytes(blob)
    b = Backup(client_id=c.id, run_name="r1", status=BackupStatus.ok, storage_path="store/web01/r1")
    b.components.append(BackupComponent(kind="files", name="/etc", file_name="files.tar.gz.gpg",
                                        status="ok", sha256=hashlib.sha256(blob).hexdigest()))
    db.add(b)
    db.commit()
    return blob


def test_replica_files_and_state(client, seeded, isolated_paths, monkeypatch):
    blob = _primary(seeded, isolated_paths / "data")
    state = replica.export_state(seeded)
    assert state["app_system_user"][0]["mfa_secret"] == "JBSWY3DPEHPK3PXP"  # viaja aberto, recifrado lá
    assert "failed_login_count" not in state["app_system_user"][0]
    [f] = state["files"]
    assert f["path"] == "store/web01/r1/files.tar.gz.gpg" and f["size"] == len(blob)

    # daqui em diante: o secundário, com disco vazio
    sec = isolated_paths / "sec"
    sec.mkdir()
    monkeypatch.setattr(settings, "storage_path", str(sec))
    monkeypatch.setattr(settings, "replica_role", "secondary")
    monkeypatch.setattr(settings, "replica_token", TOKEN)

    assert client.post("/api/replica/v1/plan", json={"files": state["files"]}).status_code == 401
    bad = client.post("/api/replica/v1/plan", json={"files": [{"path": "store/../x/y", "size": 1}]},
                      headers=AUTH)
    assert bad.status_code == 400
    [need] = client.post("/api/replica/v1/plan", json={"files": state["files"]}, headers=AUTH).json()["need"]
    assert need["have"] == 0

    q = {"path": f["path"], "size": len(blob), "sha256": f["sha256"]}
    half = len(blob) // 2
    r = client.put("/api/replica/v1/files", params={**q, "offset": 0}, content=blob[:half], headers=AUTH)
    assert r.json() == {"have": half}
    assert client.post("/api/replica/v1/plan", json={"files": state["files"]},
                       headers=AUTH).json()["need"][0]["have"] == half
    assert client.put("/api/replica/v1/files", params={**q, "offset": 0}, content=b"x",
                      headers=AUTH).status_code == 409
    r = client.put("/api/replica/v1/files", params={**q, "offset": half}, content=blob[half:], headers=AUTH)
    assert r.json() == {"have": len(blob)}
    assert (sec / f["path"]).read_bytes() == blob
    plan = client.post("/api/replica/v1/plan", json={"files": state["files"]}, headers=AUTH)
    assert plan.json() == {"need": []}

    # SHA-256 errado: descarta e pede de novo
    q2 = {"path": "store/web01/r1/outro.gpg", "size": 3, "sha256": "0" * 64, "offset": 0}
    assert client.put("/api/replica/v1/files", params=q2, content=b"abc", headers=AUTH).status_code == 422
    assert not (sec / "store/web01/r1/outro.gpg").exists()
    assert not (sec / "store/web01/r1/outro.gpg.part").exists()

    # o secundário divergiu: perdeu o backup, ganhou um usuário e uma execução velha
    seeded.query(BackupComponent).delete()
    seeded.query(Backup).delete()
    make_user(seeded, "intruso", SystemRole.admin)
    (sec / "store/web01/velha").mkdir()
    (sec / "store/web01/velha/x.gpg").write_bytes(b"x")

    res = client.post("/api/replica/v1/sync", json=state, headers=AUTH)
    assert res.status_code == 200, res.text
    seeded.expire_all()
    assert [u.username for u in seeded.query(SystemUser)] == ["admin"]
    assert decrypt(seeded.query(SystemUser).one().mfa_secret) == "JBSWY3DPEHPK3PXP"
    assert seeded.query(Backup).one().components[0].file_name == "files.tar.gz.gpg"
    assert not (sec / "store/web01/velha").exists()
    assert (sec / f["path"]).exists()
    assert replica.last_sync_at() is not None

    # FERNET_KEY do secundário trocada: o segredo antigo não decifra e é regravado
    seeded.query(SystemUser).one().mfa_secret = "lixo-de-outra-chave"
    seeded.commit()
    assert client.post("/api/replica/v1/sync", json=state, headers=AUTH).status_code == 200
    seeded.expire_all()
    assert decrypt(seeded.query(SystemUser).one().mfa_secret) == "JBSWY3DPEHPK3PXP"

    # estado vazio não apaga a réplica
    assert client.post("/api/replica/v1/sync", json={"client": []}, headers=AUTH).status_code == 409

    # painel do secundário: entra, consulta, mas não altera
    login(client)
    assert client.get("/api/auth/me").json()["replica_role"] == "secondary"
    assert client.get("/api/clients").status_code == 200
    r = client.post("/api/clients", json={"slug": "novo", "name": "Novo"})
    assert r.status_code == 403 and "secundário" in r.json()["detail"]


def test_replica_api_off_on_primary(client):
    assert client.post("/api/replica/v1/plan", json={"files": []}, headers=AUTH).status_code == 404


def test_replicator_upload_resumes_in_chunks(isolated_paths, monkeypatch):
    from app import replicator

    f = isolated_paths / "data" / "store" / "web01" / "r1" / "a.gpg"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"0123456789")
    calls = []

    def fake_call(method, endpoint, body, ctype="application/json", **params):
        calls.append((endpoint, params["offset"], body))
        return {"have": params["offset"] + len(body)}

    monkeypatch.setattr(replicator, "CHUNK", 4)
    monkeypatch.setattr(replicator, "_call", fake_call)
    replicator._upload({"path": "store/web01/r1/a.gpg", "size": 10, "have": 2, "sha256": None})
    assert calls == [("/files", 2, b"2345"), ("/files", 6, b"6789")]


def test_needed_keeps_good_copy_until_new_one_checks_out(isolated_paths):
    p = isolated_paths / "data" / "store" / "web01" / "r1" / "a.gpg"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"integro")
    # o principal agora tem o arquivo truncado: pede de novo, mas sem apagar a cópia boa
    [n] = replica.needed([{"path": "store/web01/r1/a.gpg", "size": 3, "sha256": "0" * 64}])
    assert n["have"] == 0 and p.read_bytes() == b"integro"
    replica.part_of(p).write_bytes(b"cor")
    with pytest.raises(ValueError):
        replica.finish(p, "0" * 64)
    assert p.read_bytes() == b"integro"


def test_replicator_sends_only_its_own_files(isolated_paths, monkeypatch):
    from contextlib import nullcontext

    from app import replicator

    data = isolated_paths / "data"
    for rel in ("store/web01/r1/a.gpg", "netin/b1/senhas.cfg"):
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_bytes(b"conteudo")
    mine = {"path": "store/web01/r1/a.gpg", "size": 8, "sha256": None}
    sent = []

    def fake_call(method, endpoint, body, ctype="application/json", **params):
        if endpoint == "/plan":  # secundário malicioso pede um arquivo em claro
            return {"need": [{"path": "netin/b1/senhas.cfg", "size": 8, "have": 0},
                             {"path": mine["path"], "size": 999, "have": 0}]}
        if endpoint == "/files":
            sent.append((params["path"], params["size"]))
            return {"have": params["offset"] + len(body)}
        return {}

    monkeypatch.setattr(replicator, "SessionLocal", lambda: nullcontext(None))
    monkeypatch.setattr(replica, "export_state", lambda db: {"files": [mine]})
    monkeypatch.setattr(replicator, "_call", fake_call)
    assert replicator.run_once()["sent_files"] == 1
    assert sent == [("store/web01/r1/a.gpg", 8)]


def test_secondary_status_reports_disk(client, isolated_paths, monkeypatch):
    monkeypatch.setattr(settings, "replica_role", "secondary")
    monkeypatch.setattr(settings, "replica_token", TOKEN)
    run = isolated_paths / "data" / "store" / "web01" / "r1"
    run.mkdir(parents=True)
    (run / "a.gpg").write_bytes(b"x" * 10)
    (run / "b.gpg.part").write_bytes(b"x" * 5)
    assert client.get("/api/replica/v1/status").status_code == 401
    r = client.get("/api/replica/v1/status", headers=AUTH).json()
    assert r["backups_bytes"] == 15 and r["disk_total"] > 0 and r["last_sync_at"] is None


def test_replicator_records_progress_and_dashboard_shows_it(auth_client, seeded, isolated_paths, monkeypatch):
    from app import replicator
    from app.models import ReplicaStatus
    from tests.conftest import TestSession

    data = isolated_paths / "data"
    (data / "store/web01/r1").mkdir(parents=True)
    (data / "store/web01/r1/a.gpg").write_bytes(b"0123456789")
    files = [{"path": "store/web01/r1/a.gpg", "size": 10, "sha256": None}]
    calls = []

    def fake_call(method, endpoint, body, ctype="application/json", **params):
        calls.append(endpoint)
        if endpoint == "/status":
            return {"disk_total": 1000, "disk_used": 400, "disk_free": 600, "backups_bytes": 10,
                    "last_sync_at": "2026-12-07T10:00:00+00:00"}
        if endpoint == "/plan":
            return {"need": [{"path": files[0]["path"], "have": 0}]}
        if endpoint == "/files":
            return {"have": params["offset"] + len(body)}
        return {"changed": 0, "removed_runs": 0}

    monkeypatch.setattr(settings, "replica_url", "https://bkp-2.example.com")
    monkeypatch.setattr(replicator, "SessionLocal", TestSession)
    monkeypatch.setattr(replica, "export_state", lambda db: {"files": files})
    monkeypatch.setattr(replicator, "_call", fake_call)
    monkeypatch.setattr(replicator, "SYNC_EVERY", 0)  # sync parcial só entre arquivos: 1 arquivo, nenhuma
    res = replicator.run_once()
    assert res["sent_files"] == 1 and res["partial_syncs"] == 0
    assert calls == ["/status", "/plan", "/files", "/sync", "/status"]

    seeded.expire_all()
    row = seeded.get(ReplicaStatus, 1)
    assert row.state == "idle" and row.files_done == 1 and row.bytes_done == 10
    assert row.sec_disk_total == 1000 and row.sec_reachable

    r = auth_client.get("/api/dashboard").json()["replica"]
    assert r["online"] and r["state"] == "idle" and r["url"] == "https://bkp-2.example.com"
    assert r["disk_used_bytes"] == 400 and r["disk_total_bytes"] == 1000
    assert r["last_sync_at"].startswith("2026-12-07T10:00:00")

    # secundário fora do ar: o ciclo falha e o painel mostra
    def down(method, endpoint, body, ctype="application/json", **params):
        raise OSError("connection refused")

    monkeypatch.setattr(replicator, "_call", down)
    with pytest.raises(OSError):
        replicator.run_once()
    seeded.expire_all()
    assert seeded.get(ReplicaStatus, 1).sec_reachable is False


def test_dashboard_without_replica(auth_client, monkeypatch):
    monkeypatch.setattr(settings, "replica_url", "")
    assert auth_client.get("/api/dashboard").json()["replica"] is None


def test_replicator_partial_sync_between_files(isolated_paths, monkeypatch):
    from contextlib import nullcontext

    from app import replicator

    data = isolated_paths / "data"
    files = []
    for n in ("a", "b", "c"):
        (data / "store/web01/r1").mkdir(parents=True, exist_ok=True)
        (data / f"store/web01/r1/{n}.gpg").write_bytes(b"x")
        files.append({"path": f"store/web01/r1/{n}.gpg", "size": 1, "sha256": None})
    calls = []

    def fake_call(method, endpoint, body, ctype="application/json", **params):
        calls.append(endpoint)
        if endpoint == "/plan":
            return {"need": [{"path": f["path"], "have": 0} for f in files]}
        if endpoint == "/files":
            return {"have": 1}
        return {}

    monkeypatch.setattr(replicator, "SessionLocal", lambda: nullcontext(None))
    monkeypatch.setattr(replicator, "_status", lambda **kw: None)
    monkeypatch.setattr(replica, "export_state", lambda db: {"files": files})
    monkeypatch.setattr(replicator, "_call", fake_call)
    monkeypatch.setattr(replicator, "SYNC_EVERY", 0)
    assert replicator.run_once()["partial_syncs"] == 2  # depois do 1º e do 2º; o 3º leva a final
    assert calls.count("/sync") == 3


def test_secondary_does_not_demand_2fa_setup(client, monkeypatch):
    from app.api.deps import mfa_setup_pending
    from app.models import SystemUser

    monkeypatch.setattr(settings, "mfa_required_roles", "admin")
    admin = SystemUser(username="a", role=SystemRole.admin, mfa_enabled=False)
    assert mfa_setup_pending(admin)
    monkeypatch.setattr(settings, "replica_role", "secondary")
    assert not mfa_setup_pending(admin)  # conta e 2FA vêm do principal


def test_replica_carries_settings_for_failover(client, seeded, isolated_paths, monkeypatch):
    """FTP, credenciais MikroTik, firmware e Zabbix vão juntos: promover = só trocar o .env."""
    from app.models import DeviceCredential, FirmwareNote, FirmwareSettings, FtpAccount, MonitoringSettings

    ftp = FtpAccount(username="olt", password_hash="hash-ftp")
    cred = DeviceCredential(name="padrao", username="backup", password_enc=encrypt("s3nha"), port=22)
    seeded.add_all([ftp, cred])
    seeded.flush()
    seeded.add_all([
        Client(slug="mk1", name="MK 1", kind="network", vendor="mikrotik", pull_credential_id=cred.id),
        Client(slug="olt1", name="OLT 1", kind="network", ftp_account_id=ftp.id),
        FirmwareSettings(id=1, enabled=True, ftp_username="fw", ftp_password_hash="h",
                         allowed_networks="10.0.0.0/8"),
        FirmwareNote(name="huawei/a.cc", comment="estável"),
        MonitoringSettings(id=1, token_hash="t" * 64, allowed_networks="10.1.0.0/16"),
    ])
    seeded.commit()
    state = replica.export_state(seeded)
    assert state["device_credential"][0]["password_enc"] == "s3nha"  # viaja aberta, recifrada lá

    # secundário com outra FERNET_KEY e uma credencial velha que o principal já apagou
    monkeypatch.setattr(settings, "replica_role", "secondary")
    monkeypatch.setattr(settings, "replica_token", TOKEN)
    for t in ("client", "device_credential", "ftp_account", "firmware_note", "firmware_settings",
              "monitoring_settings"):
        seeded.execute(replica._table(t).delete())
    old = DeviceCredential(name="velha", username="x", password_enc=encrypt("x"), port=22)
    seeded.add(old)
    seeded.flush()
    seeded.add(Client(slug="mk1", name="MK 1", kind="network", vendor="mikrotik", pull_credential_id=old.id))
    seeded.commit()

    assert client.post("/api/replica/v1/sync", json=state, headers=AUTH).status_code == 200
    seeded.expire_all()
    [c] = seeded.query(DeviceCredential).all()
    assert c.name == "padrao" and decrypt(c.password_enc) == "s3nha"
    assert seeded.query(Client).filter_by(slug="mk1").one().pull_credential_id == c.id
    olt = seeded.query(Client).filter_by(slug="olt1").one()
    assert olt.ftp_account_id == seeded.query(FtpAccount).one().id
    assert seeded.get(FirmwareSettings, 1).allowed_networks == "10.0.0.0/8"
    assert seeded.get(FirmwareNote, "huawei/a.cc").comment == "estável"
    assert seeded.get(MonitoringSettings, 1).allowed_networks == "10.1.0.0/16"

    # principal antigo (sem as tabelas novas no estado): nada do que já veio é apagado
    legacy = {k: v for k, v in state.items() if k not in ("ftp_account", "device_credential")}
    assert client.post("/api/replica/v1/sync", json=legacy, headers=AUTH).status_code == 200
    assert seeded.query(DeviceCredential).count() == 1


def test_puller_idle_on_secondary(monkeypatch):
    from app import puller

    monkeypatch.setattr(settings, "replica_role", "secondary")
    monkeypatch.setattr(puller.mikrotik, "claim_due", lambda db: pytest.fail("secundário não coleta"))
    assert puller.run_once(None, None) == 0


def test_secondary_refuses_mass_delete(client, seeded, monkeypatch):
    """Banco do principal restaurado de um dump antigo não apaga os backups novos do secundário."""
    monkeypatch.setattr(settings, "replica_role", "secondary")
    monkeypatch.setattr(settings, "replica_token", TOKEN)
    c = Client(slug="web01", name="Web 01")
    seeded.add(c)
    seeded.flush()
    for i in range(30):
        seeded.add(Backup(client_id=c.id, run_name=f"r{i}", status=BackupStatus.ok,
                          storage_path=f"store/web01/r{i}"))
    seeded.commit()
    state = replica.export_state(seeded)
    old = {**state, "backup": state["backup"][:20], "backup_component": []}  # perdeu 10 de 30
    r = client.post("/api/replica/v1/sync", json=old, headers=AUTH)
    assert r.status_code == 409 and "REPLICA_MAX_DELETE_PCT" in r.json()["detail"]
    assert seeded.query(Backup).count() == 30

    monkeypatch.setattr(settings, "replica_max_delete_pct", 100)  # intencional: libera
    assert client.post("/api/replica/v1/sync", json=old, headers=AUTH).status_code == 200
    seeded.expire_all()
    assert seeded.query(Backup).count() == 20
