import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

import config
from api import auth_middleware
from api.server import app
from core.rc_manifest import sha256
from core.rc_publish import STATES, publish_state
from utils import auth, task_queue


@pytest.fixture
def api_session(tmp_path, monkeypatch):
    password = "synthetic-local-password"
    secret = "synthetic-local-hs256-key-for-api-tests"
    monkeypatch.setenv("ADMIN_DEFAULT_PASSWORD", password)
    monkeypatch.setenv("JWT_SECRET_KEY", secret)
    manager = auth.AuthManager(
        secret_key=secret, user_store=auth.UserStore(tmp_path / "users.json"),
    )
    monkeypatch.setattr(auth, "_auth_manager", manager)
    monkeypatch.setattr(auth_middleware, "rate_limiter", auth_middleware.RateLimiter())
    for role in (auth.Role.VIEWER, auth.Role.OPERATOR, auth.Role.API):
        manager.user_store.create_user(role.value, f"{role.value}@example.test", password, role)

    with TestClient(app) as client:
        headers = {}
        for role in auth.Role:
            response = client.post("/auth/login", json={"username": role.value, "password": password})
            assert response.status_code == 200
            headers[role.value] = {"Authorization": f"Bearer {response.json()['access_token']}"}
        yield client, headers


def make_workbook(path, containers):
    workbook = Workbook()
    workbook.active.append(["Số Container"])
    for container in containers:
        workbook.active.append([container])
    workbook.save(path)
    workbook.close()


def publish_report(output, run_id, date, containers):
    folder = output / f"Report_{date}_{run_id[:6]}"
    folder.mkdir()
    (output / STATES / run_id).mkdir(parents=True)
    report = folder / "Report.xlsx"
    make_workbook(report, containers)
    manifest = {
        "run_id": run_id,
        "status": "SUCCESS",
        "business_timestamp": f"{date}T15:00:00",
        "period_start": f"{date}T08:00:00",
        "period_end": f"{date}T15:00:00",
        "time_slot": "15H",
        "counts": {"stock": len(containers)},
        "reports": {report.name: sha256(report)},
    }
    (folder / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    publish_state(output, run_id, folder)
    return report


@pytest.fixture
def publications(tmp_path, monkeypatch):
    output = tmp_path / "output"
    output.mkdir()
    monkeypatch.setattr(config, "OUTPUT_DIR", output)
    prior_id = "a" * 32
    active_id = "b" * 32
    publish_report(output, prior_id, "2026-01-07", ["OLD1"])
    active = publish_report(output, active_id, "2026-01-08", ["COMMON1", "OUT1"])
    make_workbook(active.parent / "Other.xlsx", ["UNLISTED1"])
    return prior_id, active_id, active


def test_unsupported_requests_do_not_access_queue_or_generate_files(api_session, tmp_path, monkeypatch):
    client, headers = api_session
    queue_factory = Mock()
    monkeypatch.setattr(task_queue, "get_task_queue", queue_factory)
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    before = set(tmp_path.iterdir())
    request = {"date": "2026-01-08", "time_slot": "15H", "include_cfs": False}
    assert client.post("/reconcile", json=request).status_code == 401
    assert client.post("/reconcile", headers=headers["viewer"], json=request).status_code == 403
    assert client.post("/reconcile", headers=headers["operator"], json=request).status_code == 503
    assert client.post("/reports/generate", headers=headers["viewer"], json=request).status_code == 403
    assert client.post("/reports/generate", headers=headers["operator"], json=request).status_code == 503
    queue_factory.assert_not_called()
    assert set(tmp_path.iterdir()) == before


def test_legacy_job_actions_require_authentication_and_admin_access(api_session, monkeypatch):
    client, headers = api_session
    task = task_queue.TaskResult(task_id="synthetic-task", status=task_queue.TaskStatus.PENDING)
    queue = Mock()
    queue.get_task_status.return_value = task
    queue.list_tasks.return_value = [task.to_dict()]
    queue.cancel_task.return_value = True
    queue_factory = Mock(return_value=queue)
    monkeypatch.setattr(task_queue, "get_task_queue", queue_factory)
    path = "/tasks/synthetic-task"

    assert client.get(path).status_code == 401
    assert client.get("/tasks").status_code == 401
    assert client.delete(path).status_code == 401
    assert client.delete(path, headers=headers["viewer"]).status_code == 403
    for role in ("viewer", "operator", "api"):
        assert client.get(path, headers=headers[role]).status_code == 404
        assert client.get("/tasks", headers=headers[role]).json() == {"tasks": []}
    for role in ("operator", "api"):
        assert client.delete(path, headers=headers[role]).status_code == 404
    queue_factory.assert_not_called()

    assert client.get(path, headers=headers["admin"]).json() == task.to_dict()
    assert client.get("/tasks", headers=headers["admin"]).json() == {"tasks": [task.to_dict()]}
    assert client.delete(path, headers=headers["admin"]).status_code == 200
    queue.get_task_status.assert_called_once_with(task.task_id)
    queue.list_tasks.assert_called_once_with(limit=20)
    queue.cancel_task.assert_called_once_with(task.task_id)


def test_summary_only_returns_the_exact_current_published_period(api_session, publications):
    client, headers = api_session
    prior_id, active_id, _ = publications
    path = "/reports/summary/2026-01-08"
    assert client.get(path).status_code == 401
    response = client.get(
        path, headers=headers["viewer"], params={"time_slot": "15H", "run_id": active_id},
    )
    assert response.status_code == 200
    assert response.json() == {
        "run_id": active_id,
        "date": "2026-01-08",
        "period_start": "2026-01-08T08:00:00",
        "period_end": "2026-01-08T15:00:00",
        "time_slot": "15H",
        "format": "json",
        "summary": {"stock": 2},
    }
    assert client.get(path, headers=headers["viewer"]).status_code == 404
    assert client.get(path, headers=headers["viewer"], params={"time_slot": "8H"}).status_code == 404
    assert client.get(
        path, headers=headers["viewer"], params={"time_slot": "15H", "run_id": prior_id},
    ).status_code == 404
    assert client.get(
        "/reports/summary/07.01.2026", headers=headers["viewer"], params={"time_slot": "15H"},
    ).status_code == 404
    assert client.get(
        path, headers=headers["viewer"], params={"time_slot": "15H", "format": "excel"},
    ).status_code == 422


def test_file_listing_and_download_follow_publication_and_action_permission(api_session, publications):
    client, headers = api_session
    prior_id, active_id, active = publications
    file_id = f"output/{active_id}/{active.name}"
    path = f"/files/download/{file_id}"
    assert client.get("/files/output").status_code == 401
    assert client.get(path).status_code == 401
    listing = client.get("/files/output?date=08.01.2026", headers=headers["viewer"])
    assert listing.status_code == 200
    assert [file["path"] for file in listing.json()] == [file_id]
    assert client.get("/files/output?date=07.01.2026", headers=headers["viewer"]).json() == []
    assert client.get(path, headers=headers["viewer"]).status_code == 403
    downloaded = client.get(path, headers=headers["operator"])
    assert downloaded.status_code == 200
    assert downloaded.content == active.read_bytes()
    for unpublished_id in (f"output/{prior_id}/Report.xlsx", f"output/{active_id}/Other.xlsx"):
        assert client.get(f"/files/download/{unpublished_id}", headers=headers["operator"]).status_code == 404


def test_compare_loads_listed_input_and_published_workbooks(api_session, publications, tmp_path, monkeypatch):
    client, headers = api_session
    _, active_id, active = publications
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    monkeypatch.setattr(config, "INPUT_DIR", input_dir)
    make_workbook(input_dir / "Input.xlsx", ["COMMON1", "IN1"])

    assert client.get("/files/input").status_code == 401
    listing = client.get("/files/input", headers=headers["viewer"])
    assert listing.status_code == 200
    request = {
        "file1_path": listing.json()[0]["path"],
        "file2_path": f"output/{active_id}/{active.name}",
    }
    assert request["file1_path"] == "input/Input.xlsx"
    assert client.post("/compare", json=request).status_code == 401
    assert client.post("/compare", headers=headers["viewer"], json=request).status_code == 403
    response = client.post("/compare", headers=headers["api"], json=request)
    assert response.status_code == 200
    result = response.json()
    assert (result["only_in_file1"], result["only_in_file2"], result["in_both"]) == (1, 1, 1)
    assert result["details"]["details"] == {
        "matching": ["COMMON1"],
        "only_in_file1": ["IN1"],
        "only_in_file2": ["OUT1"],
    }


def test_changed_report_requires_a_new_publication(api_session, publications):
    client, headers = api_session
    _, active_id, active = publications
    make_workbook(active, ["CORRECTED1"])
    path = f"/files/download/output/{active_id}/{active.name}"
    assert client.get(path, headers=headers["operator"]).status_code == 409
    assert client.get("/files/output", headers=headers["viewer"]).status_code == 409


def test_compare_rejects_unsupported_and_incomplete_input(api_session, tmp_path, monkeypatch):
    client, headers = api_session
    monkeypatch.setattr(config, "INPUT_DIR", tmp_path)
    make_workbook(tmp_path / "Valid.xlsx", ["A1"])
    make_workbook(tmp_path / "~$Draft.xlsx", ["A2"])
    (tmp_path / "Old.xls").write_bytes(b"synthetic legacy workbook")
    (tmp_path / "Incomplete.xlsx").write_bytes(b"PK\x03\x04")

    listing = client.get("/files/input", headers=headers["viewer"]).json()
    assert {file["name"] for file in listing} == {"Valid.xlsx", "Old.xls", "Incomplete.xlsx"}
    for name, status_code in (("~$Draft.xlsx", 404), ("Old.xls", 422), ("Incomplete.xlsx", 422)):
        request = {"file1_path": "input/Valid.xlsx", "file2_path": f"input/{name}"}
        response = client.post("/compare", headers=headers["operator"], json=request)
        assert response.status_code == status_code
