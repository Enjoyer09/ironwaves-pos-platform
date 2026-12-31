"""
Per-tenant avtomatik backup scheduler.

Hər tenant öz backup saatını seçə bilər (default: 03:00 Bakı).
Backup hədəfi: webhook URL və/və ya lokal disk.
Scheduler hər saat yoxlama edir, vaxtı gələn tenant-ları backup edir.
"""

import gc
import gzip
import hashlib
import hmac
import json
import logging
import os
import tempfile
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import base64
from cryptography.fernet import Fernet
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db import SessionLocal
from app.models import (
    AgentInsight,
    AuditLog,
    BusinessProfile,
    CentralBackupLog,
    Check,
    Customer,
    CustomerConsent,
    DonerBatch,
    FeedbackCoupon,
    FeedbackEntry,
    FinanceAccount,
    FinanceEntry,
    FinanceLedgerEntry,
    FinanceReconciliation,
    FinanceTransaction,
    FloorPlan,
    Guest,
    HappyHour,
    InventoryItem,
    ItemStatusLog,
    KitchenOrder,
    LoyaltyLedgerEntry,
    MenuItem,
    Notification,
    OrderItem,
    OrderRound,
    Payment,
    Recipe,
    Reservation,
    RewardClaim,
    Sale,
    Setting,
    Shift,
    ShiftHandover,
    StaffNotification,
    Table,
    TableSession,
    Tenant,
    User,
    WasteLog,
)
from app.json_utils import safe_json_list

logger = logging.getLogger("ironwaves.backup_scheduler")

# Bakı vaxt zonası: UTC+4
BAKU_UTC_OFFSET = timezone(timedelta(hours=4))
DEFAULT_BACKUP_HOUR = 3  # Default: gecə saat 03:00
DEFAULT_BACKUP_WEEKDAY = 6  # Default: Bazar günü (Python weekday: 0=B.e., 6=Bazar)
DEFAULT_BACKUP_AUDIT_LOG_DAYS = 30  # Default: son 30 günün audit logları (0 = hamısı)
SCHEDULER_CHECK_INTERVAL = 3600  # Hər saat yoxla (saniyə)
STREAM_BATCH_SIZE = 500  # yield_per batch ölçüsü (RAM-ı aşağı saxlayır)
BACKUP_DIR = Path("/app/backups")  # Server-dəki backup qovluğu
MAX_LOCAL_BACKUPS = 7  # Hər tenant üçün max saxlanacaq backup sayı


# ──────────────────────────────────────────
# Serialization helpers (mirror of operations.py)
# ──────────────────────────────────────────

def _serialize_value(val: Any) -> Any:
    """Təkli dəyəri JSON-uyğun formata çevirir."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, (int, float, bool, str)):
        return val
    return str(val)


def _serialize_row(row, fields: list[str] | None = None) -> dict:
    """SQLAlchemy model sətirini dict-ə çevirir."""
    keys = fields or [c.name for c in row.__table__.columns]
    return {k: _serialize_value(getattr(row, k, None)) for k in keys}


def _all_cols(model, *, exclude: set[str] | None = None) -> list[str]:
    """Model-in bütün sütun adlarını qaytarır, exclude-dakıları çıxarır."""
    ex = exclude or set()
    return [c.name for c in model.__table__.columns if c.name not in ex]


# ──────────────────────────────────────────
# Per-tenant backup builder
# ──────────────────────────────────────────

def _iter_tenant_rows(db: Session, model, tenant_id: str, extra_filter=None):
    """
    Model sətirlərini batch-lərlə stream edir ki, bütün cədvəl RAM-da toplanmasın.
    Hər batch-dən sonra identity map təmizlənir.
    """
    q = db.query(model).filter(model.tenant_id == tenant_id)
    if extra_filter is not None:
        q = q.filter(extra_filter)
    count = 0
    for row in q.yield_per(STREAM_BATCH_SIZE):
        yield row
        db.expunge(row)
        count += 1
        if count % STREAM_BATCH_SIZE == 0:
            db.expire_all()


def _write_json_array_section(gz_file, key: str, items_iter, *, first: bool = False) -> None:
    """JSON obyektinin bir açar-massiv bölməsini birbaşa gzip stream-ə yazır."""
    prefix = "" if first else ","
    gz_file.write(f'{prefix}{json.dumps(key)}:[')
    wrote_any = False
    for item in items_iter:
        if wrote_any:
            gz_file.write(",")
        gz_file.write(json.dumps(item, ensure_ascii=False, default=str))
        wrote_any = True
    gz_file.write("]")


def _audit_log_cutoff() -> datetime | None:
    """audit_logs üçün cutoff tarixi (env: BACKUP_AUDIT_LOG_DAYS, default 30, 0 = hamısı)."""
    raw = os.environ.get("BACKUP_AUDIT_LOG_DAYS", str(DEFAULT_BACKUP_AUDIT_LOG_DAYS)).strip()
    try:
        days = int(raw)
    except ValueError:
        days = DEFAULT_BACKUP_AUDIT_LOG_DAYS
    if days <= 0:
        return None
    return datetime.utcnow() - timedelta(days=days)


def _stream_tenant_backup_to_gzip(db: Session, tenant: Tenant, output_path: Path) -> tuple[int, int]:
    """
    Bir tenant üçün tam JSON backup-ı birbaşa gzip fayla stream edir (OOM-safe).
    Qaytarır: (original_uncompressed_bytes, compressed_bytes).

    Böyük HTML sütunları (Sale.receipt_html, Shift.z_report_html) çıxarılır,
    yalnız uzunluqları saxlanılır.
    """
    tid = tenant.id
    tenant_slug = tenant.slug
    tenant_name = tenant.name
    timestamp = datetime.now(tz=timezone.utc).isoformat()

    # Settings bundle (kiçik cədvəl)
    settings_bundle: dict[str, Any] = {}
    for s in _iter_tenant_rows(db, Setting, tid):
        try:
            settings_bundle[s.key] = json.loads(s.value) if s.value else None
        except (json.JSONDecodeError, TypeError):
            settings_bundle[s.key] = s.value

    audit_cutoff = _audit_log_cutoff()
    audit_filter = AuditLog.created_at >= audit_cutoff if audit_cutoff is not None else None

    sale_cols = [c for c in _all_cols(Sale, exclude={"receipt_html"}) if c != "items_json"]
    ko_cols = [c for c in _all_cols(KitchenOrder) if c != "items_json"]
    shift_cols = _all_cols(Shift, exclude={"z_report_html"})
    oi_cols = [c for c in _all_cols(OrderItem) if c != "modifier_json"]

    table_sections: list[tuple[str, Any]] = [
        ("users", (_serialize_row(r, ["id", "tenant_id", "username", "email", "role", "is_active", "created_at"]) for r in _iter_tenant_rows(db, User, tid))),
        ("menu_items", (_serialize_row(r, _all_cols(MenuItem)) for r in _iter_tenant_rows(db, MenuItem, tid))),
        ("sales", ({**_serialize_row(r, sale_cols), "items": safe_json_list(r.items_json), "receipt_html_length": len(r.receipt_html or "")} for r in _iter_tenant_rows(db, Sale, tid))),
        ("finance", (_serialize_row(r, _all_cols(FinanceEntry)) for r in _iter_tenant_rows(db, FinanceEntry, tid))),
        ("tables", (_serialize_row(r, _all_cols(Table)) for r in _iter_tenant_rows(db, Table, tid))),
        ("kitchen_orders", ({**_serialize_row(r, ko_cols), "items": safe_json_list(r.items_json)} for r in _iter_tenant_rows(db, KitchenOrder, tid))),
        ("inventory", (_serialize_row(r, _all_cols(InventoryItem)) for r in _iter_tenant_rows(db, InventoryItem, tid))),
        ("customers", (_serialize_row(r, _all_cols(Customer)) for r in _iter_tenant_rows(db, Customer, tid))),
        ("customer_consents", (_serialize_row(r, _all_cols(CustomerConsent)) for r in _iter_tenant_rows(db, CustomerConsent, tid))),
        ("recipes", (_serialize_row(r, _all_cols(Recipe)) for r in _iter_tenant_rows(db, Recipe, tid))),
        ("happy_hours", (_serialize_row(r, _all_cols(HappyHour)) for r in _iter_tenant_rows(db, HappyHour, tid))),
        ("shift_handovers", (_serialize_row(r, _all_cols(ShiftHandover)) for r in _iter_tenant_rows(db, ShiftHandover, tid))),
        ("notifications", (_serialize_row(r, _all_cols(Notification)) for r in _iter_tenant_rows(db, Notification, tid))),
        ("business_profile", (_serialize_row(r, _all_cols(BusinessProfile)) for r in _iter_tenant_rows(db, BusinessProfile, tid))),
        ("logs", (_serialize_row(r, _all_cols(AuditLog)) for r in _iter_tenant_rows(db, AuditLog, tid, extra_filter=audit_filter))),
        ("shifts", ({**_serialize_row(r, shift_cols), "z_report_html_length": len(r.z_report_html or "")} for r in _iter_tenant_rows(db, Shift, tid))),
        ("floor_plans", (_serialize_row(r, _all_cols(FloorPlan)) for r in _iter_tenant_rows(db, FloorPlan, tid))),
        ("guests", (_serialize_row(r, _all_cols(Guest)) for r in _iter_tenant_rows(db, Guest, tid))),
        ("reservations", (_serialize_row(r, _all_cols(Reservation)) for r in _iter_tenant_rows(db, Reservation, tid))),
        ("table_sessions", (_serialize_row(r, _all_cols(TableSession)) for r in _iter_tenant_rows(db, TableSession, tid))),
        ("checks", (_serialize_row(r, _all_cols(Check)) for r in _iter_tenant_rows(db, Check, tid))),
        ("order_rounds", (_serialize_row(r, _all_cols(OrderRound)) for r in _iter_tenant_rows(db, OrderRound, tid))),
        ("order_items", ({**_serialize_row(r, oi_cols), "modifiers": safe_json_list(r.modifier_json)} for r in _iter_tenant_rows(db, OrderItem, tid))),
        ("item_status_logs", (_serialize_row(r, _all_cols(ItemStatusLog)) for r in _iter_tenant_rows(db, ItemStatusLog, tid))),
        ("payments", (_serialize_row(r, _all_cols(Payment)) for r in _iter_tenant_rows(db, Payment, tid))),
        ("finance_accounts", (_serialize_row(r, _all_cols(FinanceAccount)) for r in _iter_tenant_rows(db, FinanceAccount, tid))),
        ("finance_transactions", (_serialize_row(r, _all_cols(FinanceTransaction)) for r in _iter_tenant_rows(db, FinanceTransaction, tid))),
        ("finance_ledger_entries", (_serialize_row(r, _all_cols(FinanceLedgerEntry)) for r in _iter_tenant_rows(db, FinanceLedgerEntry, tid))),
        ("finance_reconciliations", (_serialize_row(r, _all_cols(FinanceReconciliation)) for r in _iter_tenant_rows(db, FinanceReconciliation, tid))),
        ("reward_claims", (_serialize_row(r, _all_cols(RewardClaim)) for r in _iter_tenant_rows(db, RewardClaim, tid))),
        ("feedback_entries", (_serialize_row(r, _all_cols(FeedbackEntry)) for r in _iter_tenant_rows(db, FeedbackEntry, tid))),
        ("feedback_coupons", (_serialize_row(r, _all_cols(FeedbackCoupon)) for r in _iter_tenant_rows(db, FeedbackCoupon, tid))),
        ("loyalty_ledger", (_serialize_row(r, _all_cols(LoyaltyLedgerEntry)) for r in _iter_tenant_rows(db, LoyaltyLedgerEntry, tid))),
        ("staff_notifications", (_serialize_row(r, _all_cols(StaffNotification)) for r in _iter_tenant_rows(db, StaffNotification, tid))),
        ("doner_batches", (_serialize_row(r, _all_cols(DonerBatch)) for r in _iter_tenant_rows(db, DonerBatch, tid))),
        ("waste_logs", (_serialize_row(r, _all_cols(WasteLog)) for r in _iter_tenant_rows(db, WasteLog, tid))),
        ("agent_insights", (_serialize_row(r, _all_cols(AgentInsight)) for r in _iter_tenant_rows(db, AgentInsight, tid))),
    ]

    class _CountingUtf8Writer:
        def __init__(self, gz_binary):
            self._gz = gz_binary
            self.byte_count = 0

        def write(self, s: str) -> int:
            b = s.encode("utf-8")
            self._gz.write(b)
            self.byte_count += len(b)
            return len(s)

    with gzip.open(output_path, "wb", compresslevel=6) as gz_raw:
        w = _CountingUtf8Writer(gz_raw)
        w.write("{")
        meta = {
            "_backup_version": "2.1",
            "_backup_timestamp": timestamp,
            "_tenant_id": tid,
            "_tenant_slug": tenant_slug,
            "_tenant_name": tenant_name,
            "settings": settings_bundle,
        }
        first = True
        for k, v in meta.items():
            prefix = "" if first else ","
            w.write(f'{prefix}{json.dumps(k)}:{json.dumps(v, ensure_ascii=False, default=str)}')
            first = False
        for section_key, items_iter in table_sections:
            _write_json_array_section(w, section_key, items_iter, first=False)
        w.write("}")
        original_size = w.byte_count

    db.expire_all()
    gc.collect()
    compressed_size = output_path.stat().st_size
    return original_size, compressed_size


def _build_tenant_backup(db: Session, tenant: Tenant) -> dict:
    """Geri uyğunluq üçün: streaming gzip-dən dict oxuyub qaytarır."""
    with tempfile.TemporaryDirectory(prefix="ironwaves_backup_") as tmpdir:
        gz_path = Path(tmpdir) / "backup.json.gz"
        _stream_tenant_backup_to_gzip(db, tenant, gz_path)
        with gzip.open(gz_path, "rt", encoding="utf-8") as f:
            return json.load(f)


# ──────────────────────────────────────────
# Webhook göndərmə
# ──────────────────────────────────────────

def _sign_payload(payload_bytes: bytes, secret: str) -> str:
    """HMAC-SHA256 imza yaradır."""
    return hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()


def _send_webhook(url: str, payload_bytes: bytes, tenant_slug: str,
                   secret: str | None = None) -> tuple[bool, str]:
    """
    Backup JSON-u tenant-ın webhook URL-unə POST edir.
    Gzip sıxışdırma ilə göndərir.
    """
    compressed = gzip.compress(payload_bytes, compresslevel=6)

    headers = {
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
        "X-Backup-Tenant": tenant_slug,
        "X-Backup-Timestamp": datetime.now(tz=timezone.utc).isoformat(),
        "X-Backup-Size-Original": str(len(payload_bytes)),
        "X-Backup-Size-Compressed": str(len(compressed)),
    }

    if secret:
        sig = _sign_payload(payload_bytes, secret)
        headers["X-Backup-Signature"] = f"sha256={sig}"

    req = urllib.request.Request(
        url,
        data=compressed,
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            status = resp.getcode()
            if 200 <= status < 300:
                return True, f"HTTP {status}"
            return False, f"HTTP {status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {str(e.reason)[:200]}"
    except urllib.error.URLError as e:
        return False, f"Bağlantı xətası: {str(e.reason)[:200]}"
    except Exception as e:
        return False, f"Xəta: {str(e)[:200]}"


# ──────────────────────────────────────────
# Lokal diskə yazma
# ──────────────────────────────────────────

def _save_to_disk(payload_bytes: bytes, tenant_slug: str,
                   local_path: str | None = None) -> tuple[bool, str]:
    """
    Backup JSON-u lokal diskə yazır.
    local_path verilməsə, default BACKUP_DIR istifadə olunur.
    Köhnə backuplar MAX_LOCAL_BACKUPS-dan çox olarsa silinir.
    """
    try:
        base_dir = Path(local_path) if local_path else BACKUP_DIR / tenant_slug
        base_dir.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now(tz=BAKU_UTC_OFFSET).strftime("%Y%m%d_%H%M%S")
        filename = f"{tenant_slug}_backup_{timestamp}.json.gz"
        filepath = base_dir / filename

        # Gzip ilə yaz
        with open(filepath, "wb") as f:
            f.write(gzip.compress(payload_bytes, compresslevel=6))

        file_size = filepath.stat().st_size
        logger.info("Tenant %s: diskə yazıldı → %s (%d bytes)",
                     tenant_slug, filepath, file_size)

        # Köhnə backupları təmizlə
        _cleanup_old_backups(base_dir, tenant_slug)

        return True, f"Diskə yazıldı: {filepath} ({file_size} bytes)"
    except Exception as e:
        return False, f"Diskə yazma xətası: {str(e)[:200]}"


def _cleanup_old_backups(backup_dir: Path, tenant_slug: str):
    """MAX_LOCAL_BACKUPS-dan çox backup varsa köhnələri silir."""
    try:
        files = sorted(
            [f for f in backup_dir.glob(f"{tenant_slug}_backup_*.json.gz")],
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )
        for old_file in files[MAX_LOCAL_BACKUPS:]:
            old_file.unlink()
            logger.info("Köhnə backup silindi: %s", old_file)
    except Exception as e:
        logger.warning("Köhnə backup təmizləmə xətası: %s", str(e)[:100])


# ──────────────────────────────────────────
# Audit log
# ──────────────────────────────────────────

def _log_backup_result(db: Session, tenant_id: str, success: bool,
                        detail: str, backup_size: int = 0):
    """Backup nəticəsini audit_logs-a yazır."""
    import uuid
    log = AuditLog(
        id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        user="system:backup_scheduler",
        action="auto_backup_webhook" if success else "auto_backup_webhook_failed",
        details=json.dumps({
            "success": success,
            "detail": detail,
            "backup_size_bytes": backup_size,
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }, ensure_ascii=False),
        created_at=datetime.utcnow(),
    )
    db.add(log)
    db.commit()


# ──────────────────────────────────────────
# Scheduler loop
# ──────────────────────────────────────────

def _get_tenant_backup_settings(db: Session, tenant_id: str) -> dict:
    """Tenant-ın backup parametrlərini oxuyur."""
    keys = [
        "backup_enabled", "backup_webhook_url", "backup_webhook_secret",
        "backup_hour", "backup_target", "backup_local_path",
        "backup_frequency", "backup_weekday",
    ]
    rows = (
        db.query(Setting)
        .filter(Setting.tenant_id == tenant_id)
        .filter(Setting.key.in_(keys))
        .all()
    )
    result = {}
    for r in rows:
        val = r.value
        if r.key == "backup_enabled":
            val = str(val or "").strip().lower() in ("true", "1", "yes")
        elif r.key == "backup_hour":
            try:
                val = int(val)
                if not (0 <= val <= 23):
                    val = DEFAULT_BACKUP_HOUR
            except (ValueError, TypeError):
                val = DEFAULT_BACKUP_HOUR
        elif r.key == "backup_frequency":
            freq = str(val or "daily").strip().lower()
            val = freq if freq in ("daily", "weekly") else "daily"
        elif r.key == "backup_weekday":
            try:
                day = int(val)
                val = day if 0 <= day <= 6 else DEFAULT_BACKUP_WEEKDAY
            except (ValueError, TypeError):
                val = DEFAULT_BACKUP_WEEKDAY
        result[r.key] = val
    return result


def _should_run_backup(cfg: dict, now_baku: datetime) -> tuple[bool, str]:
    """Backup-ın bu saat/gün işə düşüb-düşməyəcəyini yoxlayır."""
    if not cfg.get("backup_enabled", False):
        return False, "Mərkəzi backup söndürülüb (backup_enabled = False)."

    backup_hour = int(cfg.get("backup_hour", DEFAULT_BACKUP_HOUR))
    if now_baku.hour != backup_hour:
        return False, f"Cari saat ({now_baku.hour:02d}) mərkəzi backup saatına ({backup_hour:02d}) uyğun deyil."

    frequency = str(cfg.get("backup_frequency") or "daily").strip().lower()
    if frequency == "weekly":
        backup_weekday = int(cfg.get("backup_weekday", DEFAULT_BACKUP_WEEKDAY))
        if now_baku.weekday() != backup_weekday:
            return (
                False,
                f"Həftəlik backup: cari gün ({now_baku.weekday()}) təyin olunan günə ({backup_weekday}) uyğun deyil.",
            )

    return True, f"Backup vaxtı gəldi ({now_baku.hour:02d}:00 Bakı, rejim={frequency})."


def _get_central_backup_tenant_ids(db: Session, super_tenant_id: str) -> list[str]:
    """Mərkəzi backup olunacak tenant ID-lərini oxuyur."""
    row = db.query(Setting).filter(Setting.tenant_id == super_tenant_id, Setting.key == "central_backup_tenant_ids").first()
    if not row or not row.value:
        return []
    try:
        val = json.loads(row.value)
        if isinstance(val, list):
            return [str(item) for item in val]
    except Exception:
        pass
    return []


def _set_setting_value(db: Session, tenant_id: str, key: str, value: str):
    """Setting dəyərini yeniləyir və ya yaradır."""
    s = db.query(Setting).filter(Setting.tenant_id == tenant_id, Setting.key == key).first()
    if not s:
        import uuid
        s = Setting(id=str(uuid.uuid4()), tenant_id=tenant_id, key=key)
        db.add(s)
    s.value = value


def _log_central_backup_result(
    db: Session,
    tenant_id: str,
    tenant_slug: str,
    status: str,
    detail: str,
    backup_size_bytes: int = 0
):
    """Mərkəzi backup loqunu central_backup_logs cədvəlinə yazır."""
    import uuid
    log = CentralBackupLog(
        id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        tenant_slug=tenant_slug,
        status=status,
        detail=detail,
        backup_size_bytes=backup_size_bytes,
        created_at=datetime.utcnow()
    )
    db.add(log)
    db.commit()


def _save_central_backup_to_disk(
    final_payload: bytes,
    tenant_slug: str,
    filename: str,
    local_path: str | None = None
) -> tuple[bool, str]:
    """Mərkəzi backup faylını diskə yazır."""
    try:
        base_dir = Path(local_path) if local_path else BACKUP_DIR / tenant_slug
        base_dir.mkdir(parents=True, exist_ok=True)
        filepath = base_dir / filename
        
        with open(filepath, "wb") as f:
            f.write(final_payload)
            
        file_size = filepath.stat().st_size
        
        # Köhnə backupları təmizlə
        _cleanup_old_central_backups(base_dir, tenant_slug)
        
        return True, f"Diskə yazıldı: {filepath} ({file_size} bytes)"
    except Exception as e:
        return False, f"Diskə yazma xətası: {str(e)[:200]}"


def _cleanup_old_central_backups(backup_dir: Path, tenant_slug: str):
    """Mərkəzi backup üçün köhnə backup fayllarını təmizləyir."""
    try:
        files = sorted(
            [f for f in backup_dir.glob(f"{tenant_slug}_backup_*")],
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )
        for old_file in files[MAX_LOCAL_BACKUPS:]:
            old_file.unlink()
            logger.info("Köhnə mərkəzi backup silindi: %s", old_file)
    except Exception as e:
        logger.warning("Köhnə backup təmizləmə xətası: %s", str(e)[:100])


def _send_central_backup_webhook(
    url: str,
    payload_bytes: bytes,
    tenant_slug: str,
    filename: str,
    original_size: int,
    compressed_size: int,
    secret: str | None = None,
    is_encrypted: bool = False
) -> tuple[bool, str]:
    """Mərkəzi backup faylını webhook-a POST edir."""
    import urllib.parse
    parsed_url = urllib.parse.urlparse(url)
    query_params = urllib.parse.parse_qs(parsed_url.query)
    query_params['tenant'] = [tenant_slug]
    query_params['filename'] = [filename]
    new_query = urllib.parse.urlencode(query_params, doseq=True)
    url = urllib.parse.urlunparse((
        parsed_url.scheme,
        parsed_url.netloc,
        parsed_url.path,
        parsed_url.params,
        new_query,
        parsed_url.fragment
    ))

    headers = {
        "Content-Type": "application/octet-stream",
        "X-Backup-Tenant": tenant_slug,
        "X-Backup-Timestamp": datetime.now(tz=timezone.utc).isoformat(),
        "X-Backup-Size-Original": str(original_size),
        "X-Backup-Size-Compressed": str(compressed_size),
        "X-Backup-Encrypted": "true" if is_encrypted else "false",
        "X-Backup-Filename": filename,
    }

    if secret:
        sig = _sign_payload(payload_bytes, secret)
        headers["X-Backup-Signature"] = f"sha256={sig}"

    req = urllib.request.Request(
        url,
        data=payload_bytes,
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            status = resp.getcode()
            if 200 <= status < 300:
                return True, f"HTTP {status}"
            return False, f"HTTP {status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {str(e.reason)[:200]}"
    except urllib.error.URLError as e:
        return False, f"Bağlantı xətası: {str(e.reason)[:200]}"
    except Exception as e:
        return False, f"Xəta: {str(e)[:200]}"


def _process_central_backup_for_tenant(db: Session, tenant: Tenant, cfg: dict) -> bool:
    """
    Bir tenant üçün mərkəzi backup-ı streaming gzip ilə hazırlayır, opsional şifrələyir və hədəflərə ötürür.
    Nəticəni cədvəldə loqlayır.
    """
    tenant_id = tenant.id
    tenant_slug = tenant.slug

    try:
        backup_target = str(cfg.get("backup_target") or "webhook").strip().lower()
        webhook_url = str(cfg.get("backup_webhook_url") or "").strip()
        webhook_secret = str(cfg.get("backup_webhook_secret") or "").strip() or None
        local_path = str(cfg.get("backup_local_path") or "").strip() or None

        has_webhook = backup_target in ("webhook", "both") and webhook_url
        has_disk = backup_target in ("disk", "both")
        if not has_webhook and not has_disk:
            logger.info("Mərkəzi backup: Tenant %s üçün heç bir backup hədəfi seçilməyib.", tenant_slug)
            return True

        logger.info("Mərkəzi backup: Tenant %s üçün streaming backup yaradılır (hədəf: %s)...", tenant_slug, backup_target)

        with tempfile.TemporaryDirectory(prefix="ironwaves_central_backup_") as tmpdir:
            gz_path = Path(tmpdir) / f"{tenant_slug}.json.gz"
            original_size, compressed_size = _stream_tenant_backup_to_gzip(db, tenant, gz_path)
            logger.info(
                "Mərkəzi backup: Tenant %s sıxışdırıldı — raw: %.2f MB, gzip: %.2f MB",
                tenant_slug,
                original_size / (1024 * 1024),
                compressed_size / (1024 * 1024),
            )

            # Şifrələmə yoxlanışı
            encryption_key = os.environ.get("SYSTEM_BACKUP_ENCRYPTION_KEY", "").strip()
            is_encrypted = False
            final_payload = gz_path.read_bytes()

            if encryption_key:
                try:
                    key = base64.urlsafe_b64encode(hashlib.sha256(encryption_key.encode("utf-8")).digest())
                    fernet = Fernet(key)
                    final_payload = fernet.encrypt(final_payload)
                    is_encrypted = True
                except Exception as enc_err:
                    logger.error("Tenant %s şifrələmə xətası: %s", tenant_slug, str(enc_err))
                    _log_central_backup_result(
                        db,
                        tenant_id=tenant_id,
                        tenant_slug=tenant_slug,
                        status="failed",
                        detail=f"Şifrələmə xətası: {str(enc_err)[:200]}"
                    )
                    return False

            results = []
            timestamp = datetime.now(tz=BAKU_UTC_OFFSET).strftime("%Y%m%d_%H%M%S")
            filename = f"{tenant_slug}_backup_{timestamp}.json.gz"
            if is_encrypted:
                filename += ".enc"

            # Diskə yazma
            if has_disk:
                disk_ok, disk_msg = _save_central_backup_to_disk(final_payload, tenant_slug, filename, local_path)
                results.append(f"Disk: {'✅' if disk_ok else '❌'} {disk_msg}")

            # Webhook göndərmə
            if has_webhook:
                webhook_ok, webhook_msg = _send_central_backup_webhook(
                    webhook_url, final_payload, tenant_slug, filename,
                    original_size=original_size,
                    compressed_size=compressed_size,
                    secret=webhook_secret,
                    is_encrypted=is_encrypted
                )
                results.append(f"Webhook: {'✅' if webhook_ok else '❌'} {webhook_msg}")

            payload_size = len(final_payload)
            del final_payload
            gc.collect()

        detail = " | ".join(results)
        success = "❌" not in detail

        _log_central_backup_result(
            db,
            tenant_id=tenant_id,
            tenant_slug=tenant_slug,
            status="success" if success else "failed",
            detail=detail,
            backup_size_bytes=payload_size
        )

        if success:
            logger.info("Mərkəzi backup: Tenant %s tamamlandı ✅ — %s", tenant_slug, detail)
        else:
            logger.warning("Mərkəzi backup: Tenant %s xətalarla tamamlandı ❌ — %s", tenant_slug, detail)

        return success

    except Exception as e:
        logger.error("Mərkəzi backup: Tenant %s xətası: %s", tenant_slug, str(e)[:300])
        try:
            _log_central_backup_result(
                db,
                tenant_id=tenant_id,
                tenant_slug=tenant_slug,
                status="failed",
                detail=f"Xəta: {str(e)[:300]}"
            )
        except Exception:
            pass
        return False


def _scheduler_loop():
    """
    Mərkəzi backup scheduler döngüsü — hər saat başı yoxlayır.
    Super Admin-in təyin etdiyi mərkəzi backup saatında və günündə (daily/weekly) işləyir.
    """
    logger.info("Mərkəzi Backup Scheduler başladı (hər saat yoxlama, default saat: %02d:00 Bakı)",
                DEFAULT_BACKUP_HOUR)

    while True:
        # Növbəti tam saata qədər gözlə
        now_baku = datetime.now(tz=BAKU_UTC_OFFSET)
        next_check = (now_baku + timedelta(hours=1)).replace(minute=0, second=5, microsecond=0)
        wait_seconds = (next_check - now_baku).total_seconds()
        if wait_seconds > 0:
            logger.info("Mərkəzi Backup Scheduler: növbəti yoxlamaya %.0f dəqiqə qalıb (saat %02d:00)",
                         wait_seconds / 60, next_check.hour)
            time.sleep(wait_seconds)

        now_baku = datetime.now(tz=BAKU_UTC_OFFSET)
        logger.info("═══ Mərkəzi Backup yoxlama başladı (Bakı saatı: %02d:00, həftə günü: %d) ═══",
                    now_baku.hour, now_baku.weekday())

        try:
            # 1. Qısa DB sessiyası: yalnız config və tenant siyahısını oxu, dərhal bağla (idle-in-transaction olmasın!)
            with SessionLocal() as db:
                super_tenant = db.query(Tenant).filter(Tenant.slug == settings.platform_tenant_slug).first()
                if not super_tenant:
                    logger.warning("Super Tenant tapılmadı! Platforma settings-də 'platform_tenant_slug' yoxlayın.")
                    continue
                super_tenant_id = super_tenant.id

                cfg = _get_tenant_backup_settings(db, super_tenant_id)
                should_run, reason = _should_run_backup(cfg, now_baku)
                if not should_run:
                    logger.info(reason)
                    continue

                logger.info("Mərkəzi backup başlayır: %s", reason)

                enabled_ids = _get_central_backup_tenant_ids(db, super_tenant_id)
                if not enabled_ids:
                    logger.info("Mərkəzi backup siyahısı boşdur (central_backup_tenant_ids=[]). Heç bir tenant backup edilmir.")
                    continue

                active_tenants = db.query(Tenant).filter(Tenant.status == "active").all()
                tenants_to_process = [
                    (t.id, t.slug)
                    for t in active_tenants
                    if t.id in enabled_ids
                ]

            if not tenants_to_process:
                logger.info("Backup olunacaq aktiv tenant tapılmadı.")
                continue

            logger.info("Mərkəzi backup olunacaq tenantlar: %s", [slug for _, slug in tenants_to_process])

            success_count = 0
            failed_count = 0

            # 2. Hər tenant öz qısa DB sessiyasında işlənir (outer sessiya artıq bağlıdır)
            for tenant_id, tenant_slug in tenants_to_process:
                try:
                    with SessionLocal() as tenant_db:
                        tenant = tenant_db.query(Tenant).filter(Tenant.id == tenant_id).first()
                        if not tenant:
                            continue
                        ok = _process_central_backup_for_tenant(tenant_db, tenant, cfg)
                        if ok:
                            success_count += 1
                        else:
                            failed_count += 1
                except Exception as t_err:
                    logger.error("Tenant %s central backup exception: %s", tenant_slug, str(t_err))
                    failed_count += 1
                    try:
                        with SessionLocal() as log_db:
                            _log_central_backup_result(
                                log_db,
                                tenant_id=tenant_id,
                                tenant_slug=tenant_slug,
                                status="failed",
                                detail=f"Kritik Xəta: {str(t_err)[:300]}"
                            )
                    except Exception:
                        pass

            # 3. Nəticəni qısa sessiya ilə yaz
            status_str = "success" if failed_count == 0 else "failed"
            timestamp_str = datetime.now(tz=BAKU_UTC_OFFSET).isoformat()
            with SessionLocal() as status_db:
                _set_setting_value(status_db, super_tenant_id, "last_backup_status", status_str)
                _set_setting_value(status_db, super_tenant_id, "last_backup_at", timestamp_str)
                status_db.commit()

            logger.info("═══ Mərkəzi backup prosesi tamamlandı: Uğurlu: %d, Xətalı: %d ═══",
                        success_count, failed_count)

        except Exception as e:
            logger.error("Mərkəzi backup scheduler xətası: %s", str(e)[:300])


def start_backup_scheduler():
    """Background thread-də mərkəzi backup scheduler-i başladır."""
    t = threading.Thread(target=_scheduler_loop, daemon=True, name="backup-scheduler")
    t.start()
    logger.info("Mərkəzi Backup Scheduler background thread başladı.")
