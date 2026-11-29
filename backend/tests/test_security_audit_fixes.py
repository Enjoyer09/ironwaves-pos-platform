"""Security audit regression tests for critical/high findings."""
import asyncio
import importlib
import json
import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_local.db")
os.environ.setdefault("JWT_SECRET", "test-super-secret-key")
os.environ.setdefault("SUPERADMIN_PASSWORD", "TestPass123!")

from app.models import AuditLog, Base, Customer, MenuItem, Setting, Shift, Tenant  # noqa: E402
from app.schemas import SaleCreateIn, SaleItemIn  # noqa: E402


def _make_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return engine, Session()


def _fake_request(body: bytes = b"{}", headers: dict | None = None):
    async def _body():
        return body

    return SimpleNamespace(
        headers=headers or {},
        client=SimpleNamespace(host="127.0.0.1"),
        body=_body,
    )


def _seed_tenant(db, tenant_id: str = "tenant-sec-1") -> Tenant:
    tenant = Tenant(
        id=tenant_id,
        name="SecTest",
        slug=f"sectest-{tenant_id}",
        domain=f"{tenant_id}.ironwaves.store",
        status="active",
    )
    db.add(tenant)
    db.commit()
    return tenant


class SecurityAuditFixesTest(unittest.TestCase):
    def test_otp_verify_rejects_hardcoded_1234_and_9999(self):
        operations = importlib.import_module("app.routers.operations")
        _, db = _make_db()
        tenant = _seed_tenant(db, "tenant-otp-1")
        operations._OTP_VERIFY_ATTEMPTS.clear()

        for bad_code in ("1234", "9999"):
            payload = operations.VerifyOtpIn(phone="+994501112233", code=bad_code)
            with self.assertRaises(HTTPException) as ctx:
                operations.verify_customer_otp(
                    payload=payload,
                    request=_fake_request(),
                    db=db,
                    tenant=tenant,
                )
            self.assertEqual(ctx.exception.status_code, 400)

    def test_otp_verify_rate_limits_after_5_failed_attempts(self):
        operations = importlib.import_module("app.routers.operations")
        _, db = _make_db()
        tenant = _seed_tenant(db, "tenant-otp-rl")
        operations._OTP_VERIFY_ATTEMPTS.clear()

        for _ in range(5):
            payload = operations.VerifyOtpIn(phone="+994509998877", code="0000")
            with self.assertRaises(HTTPException) as ctx:
                operations.verify_customer_otp(
                    payload=payload,
                    request=_fake_request(),
                    db=db,
                    tenant=tenant,
                )
            self.assertEqual(ctx.exception.status_code, 400)

        # 6th attempt must be rate-limited (429) even with valid code
        valid_code = operations._get_totp_for_phone("+994509998877").now()
        payload = operations.VerifyOtpIn(phone="+994509998877", code=valid_code)
        with self.assertRaises(HTTPException) as ctx:
            operations.verify_customer_otp(
                payload=payload,
                request=_fake_request(),
                db=db,
                tenant=tenant,
            )
        self.assertEqual(ctx.exception.status_code, 429)

    def test_enroll_and_otp_verify_ignore_client_join_discount_percent(self):
        operations = importlib.import_module("app.routers.operations")
        _, db = _make_db()
        tenant = _seed_tenant(db, "tenant-disc-1")
        operations._OTP_VERIFY_ATTEMPTS.clear()
        db.add(
            Setting(
                tenant_id=tenant.id,
                key="customer_app_settings",
                value=json.dumps({"enabled": True, "join_discount_percent": 5}),
            )
        )
        db.commit()

        enroll_res = operations.enroll_customer_app(
            payload={
                "consent_accepted": True,
                "email": "attacker@example.com",
                "join_discount_percent": 100,
                "join_customer_type": "vip",
            },
            request=_fake_request(),
            db=db,
            tenant=tenant,
        )
        c1 = db.query(Customer).filter(Customer.card_id == enroll_res["card_id"]).first()
        self.assertEqual(Decimal(str(c1.discount_percent)), Decimal("5"))

        phone = "+994504445566"
        valid_code = operations._get_totp_for_phone(phone).now()
        otp_res = operations.verify_customer_otp(
            payload=operations.VerifyOtpIn(
                phone=phone,
                code=valid_code,
                join_discount_percent=100,
            ),
            request=_fake_request(),
            db=db,
            tenant=tenant,
        )
        c2 = db.query(Customer).filter(Customer.card_id == otp_res["card_id"]).first()
        self.assertEqual(Decimal(str(c2.discount_percent)), Decimal("5"))

    def test_create_sale_rejects_negative_price_and_enforces_catalog_price(self):
        with self.assertRaises(ValidationError):
            SaleItemIn(item_name="Espresso", price=Decimal("-1.00"), qty=1)

        pos = importlib.import_module("app.routers.pos")
        _, db = _make_db()
        tenant = _seed_tenant(db, "tenant-pos-1")
        db.add(Shift(tenant_id=tenant.id, status="open", opening_cash=Decimal("0")))
        db.add(
            MenuItem(
                tenant_id=tenant.id,
                item_name="Espresso",
                category="Qəhvə",
                price=Decimal("4.50"),
                is_coffee=True,
                is_active=True,
            )
        )
        db.commit()

        payload = SaleCreateIn(
            cart_items=[SaleItemIn(item_name="Espresso", price=Decimal("0.01"), qty=2)],
            payment_method="cash",
        )
        user = SimpleNamespace(username="cashier1", role="cashier")
        res = pos.create_sale(payload=payload, db=db, tenant=tenant, user=user)
        self.assertEqual(Decimal(str(res["total"])), Decimal("9.00"))

    def test_bolt_and_wolt_webhooks_reject_when_secret_missing(self):
        integrations = importlib.import_module("app.routers.integrations")
        _, db = _make_db()
        tenant = _seed_tenant(db, "tenant-wh-1")
        db.add(
            Setting(
                tenant_id=tenant.id,
                key="delivery_integrations",
                value=json.dumps({"bolt_food_enabled": True, "wolt_enabled": True}),
            )
        )
        db.commit()

        req = _fake_request(body=json.dumps({"order_id": "ORD-1", "items": []}).encode())
        with self.assertRaises(HTTPException) as bolt_ctx:
            asyncio.run(integrations.bolt_webhook(tenant.id, req, db))
        self.assertEqual(bolt_ctx.exception.status_code, 401)

        with self.assertRaises(HTTPException) as wolt_ctx:
            asyncio.run(integrations.wolt_webhook(tenant.id, req, db))
        self.assertEqual(wolt_ctx.exception.status_code, 401)

    def test_create_log_event_uses_authenticated_user(self):
        operations = importlib.import_module("app.routers.operations")
        _, db = _make_db()
        tenant = _seed_tenant(db, "tenant-log-1")
        user = SimpleNamespace(username="real_cashier", role="cashier")
        res = operations.create_log_event(
            payload=operations.LogEventIn(user="spoofed_admin", action="TEST_EVT", details={"k": "v"}),
            db=db,
            tenant=tenant,
            user=user,
        )
        self.assertTrue(res["success"])
        row = db.query(AuditLog).filter(AuditLog.tenant_id == tenant.id).first()
        self.assertEqual(row.user, "real_cashier")


if __name__ == "__main__":
    unittest.main()
