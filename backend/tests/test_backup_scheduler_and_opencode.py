from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db import Base
from app.models import AuditLog, Sale, Shift, Tenant
from app.services import backup_scheduler, opencode_service


def test_should_run_backup_daily_and_weekly():
    sunday_03 = datetime(2026, 12, 27, 3, 0, tzinfo=timezone(timedelta(hours=4)))
    monday_03 = datetime(2026, 12, 28, 3, 0, tzinfo=timezone(timedelta(hours=4)))
    sunday_04 = datetime(2026, 12, 27, 4, 0, tzinfo=timezone(timedelta(hours=4)))

    assert sunday_03.weekday() == 6
    assert monday_03.weekday() == 0

    cfg_weekly = {
        "backup_enabled": True,
        "backup_hour": 3,
        "backup_frequency": "weekly",
        "backup_weekday": 6,
    }
    assert backup_scheduler._should_run_backup(cfg_weekly, sunday_03)[0] is True
    assert backup_scheduler._should_run_backup(cfg_weekly, monday_03)[0] is False
    assert backup_scheduler._should_run_backup(cfg_weekly, sunday_04)[0] is False

    cfg_disabled = {**cfg_weekly, "backup_enabled": False}
    assert backup_scheduler._should_run_backup(cfg_disabled, sunday_03)[0] is False

    cfg_daily = {"backup_enabled": True, "backup_hour": 3, "backup_frequency": "daily"}
    assert backup_scheduler._should_run_backup(cfg_daily, monday_03)[0] is True


def test_stream_tenant_backup_excludes_large_html_and_old_audit_logs(tmp_path: Path):
    db_path = tmp_path / "backup_test.sqlite"
    test_engine = create_engine(f"sqlite:///{db_path}", future=True)
    Base.metadata.create_all(bind=test_engine)
    TestSession = sessionmaker(bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False)

    tenant_id = "test-backup-stream-tenant"
    old_ts = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=90)
    recent_ts = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=2)

    with TestSession() as db:
        tenant = Tenant(
            id=tenant_id,
            name="Test Backup",
            slug="test-backup-stream",
            domain="test-backup.local",
            status="active",
        )
        db.add(tenant)
        db.flush()

        db.add(
            Sale(
                id="sale-stream-1",
                tenant_id=tenant_id,
                items_json='[{"name":"Item","qty":1,"price":5}]',
                total=5.0,
                payment_method="CASH",
                cashier="Test",
                status="COMPLETED",
                receipt_html="<html>" + ("x" * 2048) + "</html>",
            )
        )
        db.add(
            Shift(
                id="shift-stream-1",
                tenant_id=tenant_id,
                opened_by="Test",
                z_report_html="<html>" + ("z" * 1024) + "</html>",
            )
        )
        db.add(
            AuditLog(
                id="audit-old-1",
                tenant_id=tenant_id,
                user="tester",
                action="old_action",
                details="old",
                created_at=old_ts,
            )
        )
        db.add(
            AuditLog(
                id="audit-new-1",
                tenant_id=tenant_id,
                user="tester",
                action="recent_action",
                details="new",
                created_at=recent_ts,
            )
        )
        db.commit()

        gz_path = tmp_path / "out.json.gz"
        raw_size, gz_size = backup_scheduler._stream_tenant_backup_to_gzip(db, tenant, gz_path)
        assert raw_size > 0
        assert gz_size > 0

        with gzip.open(gz_path, "rt", encoding="utf-8") as f:
            payload = json.load(f)

        assert payload["_backup_version"] == "2.1"
        assert payload["_tenant_id"] == tenant_id
        assert len(payload["sales"]) == 1
        assert "receipt_html" not in payload["sales"][0]
        assert payload["sales"][0]["receipt_html_length"] == len("<html>" + ("x" * 2048) + "</html>")
        assert len(payload["shifts"]) == 1
        assert "z_report_html" not in payload["shifts"][0]
        assert payload["shifts"][0]["z_report_html_length"] == len("<html>" + ("z" * 1024) + "</html>")
        log_ids = [r["id"] for r in payload["logs"]]
        assert "audit-new-1" in log_ids
        assert "audit-old-1" not in log_ids


def test_opencode_stops_immediately_on_401():
    call_count = 0

    def fake_read_json(url, payload, timeout_seconds):
        nonlocal call_count
        call_count += 1
        raise HTTPError(url, 401, "Unauthorized", {}, None)

    with patch.object(settings, "openrouter_api_key", "invalid-key"), \
         patch.object(settings, "openrouter_allowed_models", "model-a,model-b,model-c"), \
         patch.object(opencode_service, "_read_json", side_effect=fake_read_json):
        with pytest.raises(HTTPError) as exc_info:
            opencode_service.generate_text(model="model-a", prompt="hello")
        assert exc_info.value.code == 401
        assert call_count == 1
