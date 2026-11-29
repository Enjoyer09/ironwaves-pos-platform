from __future__ import annotations
from app.services.inventory_batches import stock_consumption_qty
from app.services.recipe_links import ingredient_for_recipe, menu_link
from app.services.inventory_lock import lock_inventory

import json
import csv
import io
import random
import pyotp
import base64
import hashlib
import re
import secrets
import threading
import time
from typing import Any
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None
from urllib import request as urllib_request
from urllib.error import HTTPError, URLError

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, func, text
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user, get_tenant
from app.json_utils import safe_json_list
from app.models import (
    AgentInsight,
    AuditLog,
    BusinessProfile,
    CampaignActivation,
    Check,
    Customer,
    CustomerConsent,
    DonerBatch,
    EpointPayment,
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
    PushDelivery,
    PushEngagement,
    PushSchedule,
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
    TenantBranch,
    User,
    WasteLog,
)
from app.services.finance_service import (
    create_finance_transaction_record as _create_finance_transaction_record,
    post_deposit_apply_to_bill as _post_deposit_apply_to_bill,
    post_deposit_hold as _post_deposit_hold,
    post_deposit_refund as _post_deposit_refund,
    post_finance_transaction_with_legacy_mirror as _post_finance_transaction,
    post_sale_cogs as _post_sale_cogs,
    post_sale_payment as _post_sale_payment,
    shift_cash_breakdown_from_ledger as _shift_cash_breakdown_from_ledger,
)
from app.services.input_sanitize_service import (
    clean_card_id as _clean_card_id,
    clean_customer_type as _clean_customer_type,
    clean_public_text as _clean_public_text,
    clean_secret_token as _clean_secret_token,
    clean_staff_pin_length as _clean_staff_pin_length,
    clean_theme_mode as _clean_theme_mode,
    clean_ui_mode as _clean_ui_mode,
    json_load as _json_load,
)
from app.services.legacy_import_service import (
    build_restore_handler_registry as _build_restore_handler_registry,
    restore_business_profile_rows as _restore_business_profile_rows,
    restore_generic_model_rows as _restore_generic_model_rows,
    restore_kitchen_order_rows as _restore_kitchen_order_rows,
    restore_legacy_finance_rows as _restore_legacy_finance_rows,
    restore_sales_rows as _restore_sales_rows,
    restore_settings_rows as _restore_settings_rows,
    restore_user_rows as _restore_user_rows,
    verify_restore_dependencies as _verify_restore_dependencies,
    verify_restored_tables as _verify_restored_tables,
)
# P1.1 — 2x günlərin normalizasiyası accrual mühərriki ilə **eyni** funksiyadan
# gəlməlidir, yoxsa panel "2x gün yoxdur" göstərib kassa 2x verə bilər.
from app.services.loyalty_accrual import (
    DEFAULT_EARN_BASIS,
    EARN_BASIS_CHOICES,
    MAX_TIER_MULTIPLIER,
    resolve_double_days as _resolve_double_days,
)
from app.core.config import settings as app_settings
# F3/F6 — epoint.az ödəniş xidməti: yaratmaq / status / callback imzası.
from app.services import epoint_service
# P1.4 — push: saf normalizer/göndərici + DB tərəfi (konfiqurasiya, jurnal).
from app.services.push_dispatch import (
    _void_sale_statuses,
    client_app_id_for_tenant,
    count_broadcasts_today,
    last_broadcast_at,
    load_push_settings,
    resolve_audience_for_tenant,
    resolve_tenant_push_config,
    send_bulk_push,
    send_event_push,
)
# Seqment mühərriki: ön baxış və broadcast **eyni** funksiyadan keçir (P0.4).
from app.services.push_audience import (
    AUDIENCE_SEGMENTS,
    DEFAULT_DORMANT_DAYS,
    DEFAULT_NEW_DAYS,
    MAX_AUDIENCE_DAYS,
    SEGMENT_LABELS,
    normalize_audience_spec,
)
from app.services.push_service import (
    MAX_BROADCAST_DAILY_LIMIT,
    MAX_BROADCAST_RECIPIENTS,
    MAX_PUSH_BODY,
    MAX_PUSH_TITLE,
    PUSH_KINDS,
    PUSH_SECRET_SENTINEL,
    normalize_push_settings,
    push_settings_response,
    register_native_token,
    sanitize_push_text,
)
# P4.3 — sükut saatları (saf) və planlanmış göndərmə cədvəli.
from app.services.push_schedule import quiet_block_message, quiet_window_state
# P4.4 — göndərmə → istifadə hunisi (saf hesablama).
from app.services.push_attribution import (
    PUSH_ENGAGEMENT_KINDS,
    build_funnel,
    summarize,
)
from app.services.push_schedules import (
    CANCELED,
    PENDING,
    SCHEDULE_STATUSES,
    create_schedule,
    parse_scheduled_at,
    validate_schedule_window,
)
from app.security import hash_password, hash_token, verify_password
import logging

logger = logging.getLogger("app.routers.operations")

router = APIRouter(prefix="/api/v1/ops", tags=["operations"])

MAX_IMAGE_URL_LENGTH = 2048
MAX_EMBEDDED_IMAGE_CHARS = 350_000


def _normalize_image_url(value: str | None) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        return ""
    if normalized.startswith("data:"):
        if not normalized.startswith("data:image/") or len(normalized) > MAX_EMBEDDED_IMAGE_CHARS:
            raise HTTPException(status_code=400, detail=f"Embedded image too large (max {MAX_EMBEDDED_IMAGE_CHARS} chars)")
        return normalized
    if len(normalized) > MAX_IMAGE_URL_LENGTH:
        raise HTTPException(status_code=400, detail=f"Image URL too long (max {MAX_IMAGE_URL_LENGTH} chars)")
    return normalized


def _public_image_url(value: str | None) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        return ""
    if normalized.startswith("data:image/"):
        if len(normalized) > MAX_EMBEDDED_IMAGE_CHARS:
            return ""
        return normalized
    if normalized.startswith("data:"):
        return ""
    if len(normalized) > MAX_IMAGE_URL_LENGTH:
        return ""
    return normalized


def _normalize_screenshot_items(items) -> list[dict]:
    rows = []
    for item in list(items or []):
        row = dict(item or {})
        row["image_url"] = _normalize_image_url(row.get("image_url"))
        rows.append(row)
    return rows


def _utcnow() -> datetime:
    # Keep stored timestamps UTC-naive (existing DB model expectation) without deprecated utcnow().
    return datetime.now(timezone.utc).replace(tzinfo=None)


DEFAULT_FINANCE_POLICY = {
    "large_transfer_threshold_azn": 500,
    "investor_repayment_requires_approval": True,
    "cash_adjustment_requires_approval": True,
    "reversal_requires_approval": True,
    "reconciliation_adjustment_requires_approval": True,
    "reconciliation_variance_alert_azn": 0.01,
    "negative_balance_alert_azn": 0,
    "legacy_wallet_sync_enabled": False,
    "approver_roles": ["manager", "admin", "finance_admin", "super_admin"],
}

DEFAULT_BEVERAGE_SERVICE_SETTINGS = {
    "coffee_selection_mode": "size_and_service",
    "remove_paper_packaging_for_table": True,
    "discount_scope": "all_items",
    "summer_promo_enabled": False,
}

DEFAULT_Z_REPORT_RECEIPT_SETTINGS = {
    "show_operator": True,
    "show_date_range": True,
    "show_sales_summary": True,
    "show_profit_summary": True,
    "show_wage": True,
    "show_shift_cash": True,
    "show_cash_movements": True,
    "show_other_income": True,
    "show_other_expense": True,
    "show_deposit_summary": True,
    "show_cashier_breakdown": True,
    "show_item_breakdown": True,
    "show_counts": True,
}

DEFAULT_FEEDBACK_SETTINGS = {
    "enabled": True,
    "promo_enabled": True,
    "coupon_percent": 5,
    "portal_url": "",
    "google_review_url": "",
    "receipt_button_text_az": "Rəy bildirin",
    "receipt_button_text_ru": "Оставить отзыв",
    "receipt_button_text_en": "Leave feedback",
    "receipt_qr_prompt_az": "Rəyiniz bizim üçün çox önəmlidir, lütfən QR skan edib rəyinizi bildirin.",
    "receipt_qr_prompt_ru": "Ваше мнение очень важно для нас. Пожалуйста, отсканируйте QR и оставьте отзыв.",
    "receipt_qr_prompt_en": "Your feedback matters to us. Please scan the QR code and share your review.",
    "thank_you_text_az": "Rəyiniz komanda tərəfindən nəzərdən keçiriləcək.",
    "thank_you_text_ru": "Ваш отзыв будет рассмотрен нашей командой.",
    "thank_you_text_en": "Your feedback will be reviewed by our team.",
    "bg_gradient": "linear-gradient(155deg, #8ec5ff 0%, #a48bff 28%, #ef8cf9 57%, #ffb58f 100%)",
    "primary_color": "#facc15",
    "accent_color": "#22d3ee",
    "emoji_icon": "☕",
    "preset_tags": [
        "❤️ Xidmət əla idi",
        "☕ Dad mükəmməl idi",
        "✨ Məkan çox təmiz idi",
        "👤 Personal peşəkar idi",
        "🏷️ Qiymət/dəyər çox yaxşı idi",
        "👍 Mütləq tövsiyə edərəm"
    ],
    "min_stars_for_google_review": 4,
    "required_comment_threshold": 3,
    "custom_heading_az": "Rəy və məmnuniyyət sorğusu",
    "custom_heading_ru": "Опрос о качестве обслуживания",
    "custom_heading_en": "Customer Satisfaction Survey",
    "custom_subheading_az": "Xidmət keyfiyyətini yaxşılaşdırmaq üçün 30 saniyə ayırın.",
    "custom_subheading_ru": "Пожалуйста, уделите 30 секунд для улучшения качества услуг.",
    "custom_subheading_en": "Please take 30 seconds to help us improve our service."
}

DEFAULT_LANDING_SETTINGS = {
    "nav_product_az": "Məhsul",
    "nav_product_ru": "Продукт",
    "nav_product_en": "Product",
    "nav_how_az": "Necə işləyir",
    "nav_how_ru": "Как работает",
    "nav_how_en": "How it works",
    "nav_modules_az": "Modullar",
    "nav_modules_ru": "Модули",
    "nav_modules_en": "Modules",
    "nav_contact_az": "Əlaqə",
    "nav_contact_ru": "Контакт",
    "nav_contact_en": "Contact",
    "hero_title_az": "Restoranınızı bir platformadan idarə edin",
    "hero_title_ru": "Управляйте рестораном с одной платформы",
    "hero_title_en": "Run your restaurant from one platform",
    "hero_body_az": "POS, Masalar, Mətbəx, Maliyyə, Dashboard, Analitika, CRM, QR Menu və Audit bir sistemdə.",
    "hero_body_ru": "POS, Столы, Кухня, Финансы, Dashboard, Аналитика, CRM, QR Menu и Audit в одной системе.",
    "hero_body_en": "POS, Tables, Kitchen, Finance, Dashboard, Analytics, CRM, QR Menu and Audit in one system.",
    "primary_cta_az": "Demoya keç",
    "primary_cta_ru": "Перейти к демо",
    "primary_cta_en": "Go to demo",
    "secondary_cta_az": "Ətraflı bax",
    "secondary_cta_ru": "Подробнее",
    "secondary_cta_en": "Learn more",
    "contact_email": "abbas@laptopmarket.az",
    "contact_phone": "+99455 299-92-82",
    "contact_whatsapp": "+99455 299-92-82",
    "hero_image_url": "/landing/pos-screen.png",
    "modules_title_az": "Bütün əsas modullar eyni platformada",
    "modules_title_ru": "Все ключевые модули в одной платформе",
    "modules_title_en": "All core modules in one platform",
    "footer_text_az": "ironWaves POS bir Laptop Market məhsuludur. www.laptopmarket.az",
    "footer_text_ru": "ironWaves POS — продукт Laptop Market. www.laptopmarket.az",
    "footer_text_en": "ironWaves POS is a Laptop Market product. www.laptopmarket.az",
    "screenshot_items": [
        {
            "image_url": "/landing/pos-screen.png",
            "title_az": "POS Ekranı",
            "title_ru": "Экран POS",
            "title_en": "POS Screen",
            "desc_az": "Sürətli sifariş və ödəniş axını",
            "desc_ru": "Быстрый поток заказов и оплат",
            "desc_en": "Fast order and payment flow",
        },
        {
            "image_url": "/landing/finance-screen.png",
            "title_az": "Maliyyə Ekranı",
            "title_ru": "Экран финансов",
            "title_en": "Finance Screen",
            "desc_az": "Kassa, depozit və investor borcu nəzarəti",
            "desc_ru": "Контроль кассы, депозитов и долга инвестору",
            "desc_en": "Cash, deposits and investor liability control",
        },
        {
            "image_url": "/landing/golden-card.png",
            "title_az": "Golden Card",
            "title_ru": "Golden Card",
            "title_en": "Golden Card",
            "desc_az": "Loyallıq kartı və bonus ssenariləri",
            "desc_ru": "Сценарии лояльности и бонусных карт",
            "desc_en": "Loyalty card and bonus scenarios",
        },
        {
            "image_url": "/landing/elite-card.png",
            "title_az": "Elite Card",
            "title_ru": "Elite Card",
            "title_en": "Elite Card",
            "desc_az": "VIP müştəri segmenti və üstünlüklər",
            "desc_ru": "VIP-сегмент клиентов и привилегии",
            "desc_en": "VIP customer segment and privileges",
        },
    ],
}


def _normalize_landing_settings(value: dict | None) -> dict:
    raw = value if isinstance(value, dict) else {}
    screenshots = raw.get("screenshot_items")
    if not isinstance(screenshots, list):
        screenshots = DEFAULT_LANDING_SETTINGS["screenshot_items"]
    cleaned_screenshots = []
    for item in screenshots[:8]:
        if not isinstance(item, dict):
            continue
        image_url = _normalize_image_url(item.get("image_url"))
        if not image_url:
            continue
        cleaned_screenshots.append(
            {
                "image_url": image_url,
                "title_az": str(item.get("title_az") or "").strip(),
                "title_ru": str(item.get("title_ru") or "").strip(),
                "title_en": str(item.get("title_en") or "").strip(),
                "desc_az": str(item.get("desc_az") or "").strip(),
                "desc_ru": str(item.get("desc_ru") or "").strip(),
                "desc_en": str(item.get("desc_en") or "").strip(),
            }
        )
    if not cleaned_screenshots:
        cleaned_screenshots = DEFAULT_LANDING_SETTINGS["screenshot_items"]
    return {
        **DEFAULT_LANDING_SETTINGS,
        **raw,
        "hero_image_url": _normalize_image_url(raw.get("hero_image_url")),
        "screenshot_items": cleaned_screenshots,
    }

POS_RIGHT_WIDGET_KEYS = ["customer", "discount", "orderType", "table", "cartItems", "cartSummary", "payments"]
POS_LEFT_WIDGET_KEYS = ["menuHeader", "search", "categories", "productGrid"]
POS_REQUIRED_RIGHT_WIDGETS = ["cartItems", "cartSummary", "payments"]
POS_REQUIRED_LEFT_WIDGETS = ["productGrid"]


def _ensure_known_widget_order(raw, fallback, allowed):
    preferred = raw if isinstance(raw, list) else []
    merged = [str(v or "").strip() for v in [*preferred, *(fallback or []), *allowed] if str(v or "").strip()]
    seen = set()
    ordered = []
    for key in merged:
        if key not in allowed or key in seen:
            continue
        seen.add(key)
        ordered.append(key)
    return ordered


class DatabaseRestorePreviewIn(BaseModel):
    json_data: str


class DatabaseRestoreIn(BaseModel):
    json_data: str
    selected_tables: list[str] | None = None


class DatabaseVerifyAdminPasswordIn(BaseModel):
    password: str


def _restaurant_now() -> datetime:
    if ZoneInfo:
        return datetime.now(ZoneInfo("Asia/Baku")).replace(tzinfo=None)
    return datetime.utcnow() + timedelta(hours=4)


DEFAULT_YIELD_SETTINGS = {
    "enabled": False,
    "variance_tolerance_percent": 5,
    "profiles": {
        "beef": {"raw_to_ready_ratio": 1.4, "loss_min_percent": 30, "loss_max_percent": 40},
        "chicken": {"raw_to_ready_ratio": 1.33, "loss_min_percent": 25, "loss_max_percent": 35},
    },
    "tracked_items": [],
}


def _ensure_manager(user: User):
    if str(user.role or "").lower() not in {"admin", "manager", "super_admin"}:
        raise HTTPException(status_code=403, detail="Manager access required")


def _ensure_admin(user: User):
    if str(user.role or "").lower() not in {"admin", "super_admin"}:
        raise HTTPException(status_code=403, detail="Admin access required")


def _can_view_sensitive_settings(user: User) -> bool:
    return str(user.role or "").lower() in {"admin", "super_admin"}


def _validate_shift_handover_cash(db: Session, tenant_id: str, user: User, shift: Shift, declared_cash: Decimal) -> Decimal:
    declared = Decimal(str(declared_cash)).quantize(Decimal("0.01"))
    if declared < 0:
        raise HTTPException(status_code=400, detail="Declared cash cannot be negative")
    expected = _shift_cash_breakdown_from_ledger(db, tenant_id, shift, lock_for_update=True)["expected_cash"].quantize(Decimal("0.01"))
    variance = declared - expected
    if abs(variance) > Decimal("0.01"):
        db.add(
            AuditLog(
                tenant_id=tenant_id,
                user=user.username,
                action="SHIFT_HANDOVER_DECLARED_CASH_REJECTED",
                details=json.dumps({"declared_cash": str(declared), "expected_cash": str(expected), "variance": str(variance)}, ensure_ascii=False),
            )
        )
        raise HTTPException(status_code=400, detail=f"Declared cash does not match expected cash ({expected} ₼)")
    return declared


def _campaign_days(raw: str | None) -> list[int]:
    """HappyHour.days_of_week_json → sadə gün siyahısı (1=Bazar ertəsi … 7=Bazar).

    Yalnız vitrin (customer app "Günün təklifi") oxuyur; korlanmış JSON səssizcə
    boş siyahı qaytarır — satışa təsiri yoxdur (pos.py eyni yanaşmanı işlədir).
    """
    try:
        parsed = json.loads(raw or "[]")
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [d for d in parsed if isinstance(d, int) and 1 <= d <= 7]


def _setting_value(db: Session, tenant_id: str, key: str, default):
    row = db.query(Setting).filter(Setting.tenant_id == tenant_id, Setting.key == key).first()
    if not row or row.value is None:
        return default
    if isinstance(default, (dict, list)):
        return _json_load(row.value, default)
    if isinstance(default, bool):
        return str(row.value).lower() in {"1", "true", "yes"}
    if isinstance(default, int):
        try:
            return int(row.value)
        except Exception:
            return default
    return row.value


def _cash_adjustment_requires_manual_approval(db: Session, tenant_id: str, amount: Decimal) -> bool:
    policy = _setting_value(db, tenant_id, "finance_policy", DEFAULT_FINANCE_POLICY)
    if not isinstance(policy, dict):
        policy = DEFAULT_FINANCE_POLICY
    if not bool(policy.get("cash_adjustment_requires_approval", True)):
        return False
    threshold = Decimal(str(policy.get("large_transfer_threshold_azn", 500) or 500))
    return abs(amount) >= threshold


def _settings_value_map(db: Session, tenant_id: str) -> dict[str, str | None]:
    rows = db.query(Setting.key, Setting.value).filter(Setting.tenant_id == tenant_id).all()
    return {str(key): value for key, value in rows}


def _setting_value_from_map(values: dict[str, str | None], key: str, default):
    raw = values.get(key)
    if raw is None:
        return default
    if isinstance(default, (dict, list)):
        return _json_load(raw, default)
    if isinstance(default, bool):
        return str(raw).lower() in {"1", "true", "yes"}
    if isinstance(default, int):
        try:
            return int(raw)
        except Exception:
            return default
    return raw


def _set_setting_value(db: Session, tenant_id: str, key: str, value):
    row = db.query(Setting).filter(Setting.tenant_id == tenant_id, Setting.key == key).first()
    serialized = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
    if row:
        row.value = serialized
    else:
        db.add(Setting(tenant_id=tenant_id, key=key, value=serialized))


def _normalize_payment_method(value: str | None) -> str:
    return str(value or "").strip().lower()


def _summarize_items(items: list[dict]) -> str:
    cleaned = [f"{int(item.get('qty') or 0)}x {str(item.get('item_name') or '').strip()}".strip() for item in items]
    return ", ".join([item for item in cleaned if item])[:180]


def _order_fingerprint(items: list[dict]) -> str:
    normalized = [
        {
            "n": str(item.get("item_name") or "").strip().lower(),
            "q": int(item.get("qty") or 0),
            "p": str(item.get("price") or "0"),
        }
        for item in items
    ]
    normalized.sort(key=lambda item: item["n"])
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True)


DATABASE_TABLE_ALIASES = {
    "menu_items": ["menu"],
    "menu": ["menu_items"],
    "finance": ["expenses"],
    "inventory": ["ingredients"],
    "ingredients": ["inventory"],
    "recipes": ["recipe"],
    "logs": ["system_logs"],
}

DATABASE_CANONICAL_RESTORE_TABLES = {
    "menu": "menu_items",
    "ingredients": "inventory",
    "recipe": "recipes",
    "system_logs": "logs",
    "expenses": "finance",
}

DATABASE_SUPPORTED_TABLES = [
    "users",
    "menu_items",
    "menu",
    "sales",
    "finance",
    "tables",
    "kitchen_orders",
    "inventory",
    "ingredients",
    "customers",
    "customer_consents",
    "recipes",
    "happy_hours",
    "shift_handovers",
    "settings",
    "notifications",
    "business_profile",
    "logs",
]

DATABASE_RESTORE_TABLES = [
    table
    for table in DATABASE_SUPPORTED_TABLES
    if DATABASE_CANONICAL_RESTORE_TABLES.get(table, table) == table
]

_restore_guard_lock = threading.Lock()
_restore_active_tenants: set[str] = set()
_restore_status_lock = threading.Lock()
_restore_status_by_tenant: dict[str, dict] = {}


def _acquire_restore_slot(tenant_id: str) -> bool:
    tenant_key = str(tenant_id or "").strip()
    if not tenant_key:
        return False
    with _restore_guard_lock:
        if tenant_key in _restore_active_tenants:
            return False
        _restore_active_tenants.add(tenant_key)
        return True


def _release_restore_slot(tenant_id: str) -> None:
    tenant_key = str(tenant_id or "").strip()
    if not tenant_key:
        return
    with _restore_guard_lock:
        _restore_active_tenants.discard(tenant_key)


def _set_restore_status(tenant_id: str, payload: dict) -> None:
    tenant_key = str(tenant_id or "").strip()
    if not tenant_key:
        return
    state = {"tenant_id": tenant_key, "updated_at": datetime.utcnow().isoformat()}
    state.update(payload or {})
    with _restore_status_lock:
        _restore_status_by_tenant[tenant_key] = state


def _get_restore_status(tenant_id: str) -> dict | None:
    tenant_key = str(tenant_id or "").strip()
    if not tenant_key:
        return None
    with _restore_status_lock:
        row = _restore_status_by_tenant.get(tenant_key)
        return dict(row) if isinstance(row, dict) else None


def _append_restore_audit(
    db: Session,
    *,
    tenant_id: str,
    username: str,
    action: str,
    restore_run_id: str,
    details: dict,
) -> None:
    payload = {"restore_run_id": restore_run_id}
    payload.update(details or {})
    db.add(
        AuditLog(
            tenant_id=tenant_id,
            user=username,
            action=action,
            details=json.dumps(payload, ensure_ascii=False),
            created_at=datetime.utcnow(),
        )
    )


def _sanitize_nonstandard_json(raw: str) -> str:
    return (
        str(raw or "")
        .replace("-Infinity", "null")
        .replace("Infinity", "null")
        .replace("NaN", "null")
    )


def _serialize_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _serialize_model_row(row, fields: list[str] | None = None) -> dict:
    keys = fields or [column.name for column in row.__table__.columns]
    return {key: _serialize_value(getattr(row, key, None)) for key in keys}


def _parse_dt(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def _parse_decimal(value, default: str = "0.00") -> Decimal:
    try:
        return Decimal(str(value if value is not None else default))
    except Exception:
        return Decimal(default)


def _resolve_restore_rows(payload: dict, table: str) -> tuple[list, str] | tuple[None, None]:
    rows = payload.get(table)
    if isinstance(rows, list):
        return rows, table
    for alias in DATABASE_TABLE_ALIASES.get(table, []):
        alias_rows = payload.get(alias)
        if isinstance(alias_rows, list):
            return alias_rows, alias
    return None, None


def _canonical_restore_table(table: str) -> str:
    return DATABASE_CANONICAL_RESTORE_TABLES.get(str(table or "").strip(), str(table or "").strip())


def _normalize_restore_tables(selected_tables: list[str] | None) -> tuple[set[str], list[str]]:
    raw_tables = selected_tables or DATABASE_SUPPORTED_TABLES
    selected: set[str] = set()
    unsupported: list[str] = []
    for raw_table in raw_tables:
        table = str(raw_table or "").strip()
        if not table:
            continue
        canonical = _canonical_restore_table(table)
        if table not in DATABASE_SUPPORTED_TABLES and canonical not in DATABASE_SUPPORTED_TABLES:
            unsupported.append(table)
            continue
        selected.add(canonical)
    return selected, sorted(set(unsupported))


def _extract_settings_rows(payload: dict, tenant_id: str) -> list[dict]:
    rows = payload.get("settings")
    if not isinstance(rows, list) or not rows:
        return []
    extracted: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if "key" in row and "value" in row:
            extracted.append(
                {
                    "tenant_id": tenant_id,
                    "key": str(row.get("key") or "").strip(),
                    "value": json.dumps(row.get("value"), ensure_ascii=False)
                    if isinstance(row.get("value"), (dict, list))
                    else str(row.get("value") or ""),
                }
            )
            continue

        reserved = {"id", "tenant_id", "created_at", "updated_at"}
        for key, value in row.items():
            if key in reserved:
                continue
            extracted.append(
                {
                    "tenant_id": tenant_id,
                    "key": str(key).strip(),
                    "value": json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value if value is not None else ""),
                }
            )
    deduped: dict[str, dict] = {}
    for row in extracted:
        if row["key"]:
            deduped[row["key"]] = row
    return list(deduped.values())


def _export_settings_bundle(db: Session, tenant_id: str) -> list[dict]:
    rows = db.query(Setting).filter(Setting.tenant_id == tenant_id).all()
    bundle: dict[str, object] = {"tenant_id": tenant_id}
    for row in rows:
        key = str(row.key or "").strip()
        if not key:
            continue
        try:
            bundle[key] = json.loads(row.value or "")
        except Exception:
            bundle[key] = row.value
    return [bundle]


def _notify_front_of_house(
    db: Session,
    tenant_id: str,
    title: str,
    message: str,
    meta: dict | None = None,
    preferred_username: str | None = None,
    fallback_roles: set[str] | None = None,
):
    allowed_roles = fallback_roles or {"staff", "manager", "admin", "super_admin"}
    active_users = db.query(User).filter(User.tenant_id == tenant_id, User.is_active == True).all()
    usernames: list[str] = []
    if preferred_username:
        preferred = next((row.username for row in active_users if row.username == preferred_username), None)
        if preferred:
            usernames = [preferred]
    if not usernames:
        usernames = [
            row.username
            for row in active_users
            if str(row.role or "").lower() in allowed_roles
        ]
    for username in usernames:
        db.add(
            StaffNotification(
                tenant_id=tenant_id,
                username=username,
                title=title,
                message=message,
                meta_json=json.dumps(meta or {}, ensure_ascii=False) if meta else None,
                is_read=False,
            )
        )


def _normalize_inventory_key(value: str | None) -> str:
    return str(value or "").strip().lower()


def _yield_settings(
    db: Session,
    tenant_id: str,
    settings_map: dict[str, str | None] | None = None,
) -> dict:
    if settings_map is None:
        raw = _setting_value(db, tenant_id, "yield_management_settings", DEFAULT_YIELD_SETTINGS)
    else:
        raw = _setting_value_from_map(settings_map, "yield_management_settings", DEFAULT_YIELD_SETTINGS)
    if not isinstance(raw, dict):
        return DEFAULT_YIELD_SETTINGS
    merged = {
        **DEFAULT_YIELD_SETTINGS,
        **raw,
        "profiles": {**DEFAULT_YIELD_SETTINGS["profiles"], **dict(raw.get("profiles") or {})},
    }
    merged["tracked_items"] = list(raw.get("tracked_items") or [])
    return merged


def _find_yield_rule(db: Session, tenant_id: str, inventory: InventoryItem) -> dict | None:
    settings = _yield_settings(db, tenant_id)
    if not settings.get("enabled"):
        return None
    inventory_name = _normalize_inventory_key(inventory.name)
    for row in settings.get("tracked_items") or []:
        if not isinstance(row, dict):
            continue
        if not bool(row.get("enabled", True)):
            continue
        if _normalize_inventory_key(row.get("inventory_name")) != inventory_name:
            continue
        meat_type = str(row.get("meat_type") or "beef").strip().lower()
        profile = dict((settings.get("profiles") or {}).get(meat_type) or {})
        ratio = Decimal(str(row.get("raw_to_ready_ratio") or profile.get("raw_to_ready_ratio") or "1"))
        return {
            "inventory_name": inventory.name,
            "meat_type": meat_type,
            "raw_to_ready_ratio": ratio,
            "loss_min_percent": Decimal(str(profile.get("loss_min_percent") or 0)),
            "loss_max_percent": Decimal(str(profile.get("loss_max_percent") or 0)),
        }
    return None


def _apply_yield_to_qty(base_qty: Decimal, yield_rule: dict | None) -> tuple[Decimal, Decimal]:
    if not yield_rule:
        return base_qty.quantize(Decimal("0.0001")), base_qty.quantize(Decimal("0.0001"))
    ratio = Decimal(str(yield_rule.get("raw_to_ready_ratio") or 1))
    return base_qty.quantize(Decimal("0.0001")), (base_qty * ratio).quantize(Decimal("0.0001"))


def _record_doner_batch_consumption(
    db: Session,
    tenant_id: str,
    inventory_name: str,
    meat_type: str,
    sold_ready_qty: Decimal,
    deducted_raw_qty: Decimal,
):
    batch = (
        db.query(DonerBatch)
        .filter(
            DonerBatch.tenant_id == tenant_id,
            func.lower(DonerBatch.inventory_name) == inventory_name.lower(),
            DonerBatch.status == "OPEN",
        )
        .order_by(DonerBatch.opened_at.desc())
        .first()
    )
    if not batch:
        return
    batch.sold_ready_weight_kg = (Decimal(str(batch.sold_ready_weight_kg or 0)) + sold_ready_qty).quantize(Decimal("0.001"))
    batch.deducted_raw_weight_kg = (Decimal(str(batch.deducted_raw_weight_kg or 0)) + deducted_raw_qty).quantize(Decimal("0.001"))


def _collect_stock_ops(db: Session, tenant_id: str, items: list[dict]) -> tuple[list[tuple[InventoryItem, Decimal]], Decimal]:
    lock_inventory(db, tenant_id)
    stock_ops: list[tuple[InventoryItem, Decimal]] = []
    cogs_total = Decimal("0.0000")
    line_cogs_totals: dict[int, Decimal] = {}
    line_cogs_unresolved: dict[int, bool] = {}
    beverage_settings = _setting_value(db, tenant_id, "beverage_service_settings", DEFAULT_BEVERAGE_SERVICE_SETTINGS)
    remove_packaging_for_table = bool(beverage_settings.get("remove_paper_packaging_for_table", True))
    for index, item in enumerate(items):
        line_cogs_totals[index] = Decimal("0.0000")
        line_cogs_unresolved[index] = False
        item_cup_mode = str(item.get("cup_mode") or "paper").strip().lower()
        skip_packaging = remove_packaging_for_table and item_cup_mode == "glass"
        recipes = (
            db.query(Recipe)
            .filter(Recipe.tenant_id == tenant_id, menu_link(tenant_id, item.get("item_name") or ""))
            .all()
        )
        if not recipes:
            line_cogs_unresolved[index] = True
        for recipe in recipes:
            if skip_packaging and any(token in str(recipe.ingredient_name or "").lower() for token in ["stəkan", "stakan", "qapaq", "kapak", "cup", "lid"]):
                continue
            inventory = ingredient_for_recipe(db, tenant_id, recipe)
            if not inventory:
                line_cogs_unresolved[index] = True
                continue
            base_qty_required = (Decimal(str(recipe.quantity_required or 0)) * Decimal(str(item.get("qty") or 0))).quantize(Decimal("0.0001"))
            yield_rule = _find_yield_rule(db, tenant_id, inventory)
            sold_ready_qty, qty_required = _apply_yield_to_qty(base_qty_required, yield_rule)
            qty_required = stock_consumption_qty(qty_required)
            if Decimal(str(inventory.stock_qty or 0)) < qty_required:
                # BahaY: Don't block - stock might be miscounted or not yet entered.
                # Allow negative stock, log a warning instead of raising.
                import logging
                logging.getLogger("ironwaves.stock").warning(
                    f"Negative stock allowed: {inventory.name} has {inventory.stock_qty}, needs {qty_required} (tenant={tenant_id})"
                )
            stock_ops.append((inventory, qty_required))
            line_cogs = (qty_required * Decimal(str(inventory.unit_cost or 0))).quantize(Decimal("0.0001"))
            cogs_total += line_cogs
            line_cogs_totals[index] += line_cogs
            if yield_rule:
                _record_doner_batch_consumption(
                    db,
                    tenant_id,
                    inventory.name,
                    str(yield_rule.get("meat_type") or "beef"),
                    sold_ready_qty.quantize(Decimal("0.001")),
                    qty_required.quantize(Decimal("0.001")),
                )
    for index, item in enumerate(items):
        item["_cogs_snapshot"] = str(line_cogs_totals.get(index, Decimal("0.0000")).quantize(Decimal("0.0001")))
        item["_cogs_estimation_unresolved"] = bool(line_cogs_unresolved.get(index, False))
    return stock_ops, cogs_total.quantize(Decimal("0.0001"))


def _merge_table_items(existing: list[dict], incoming: list[dict]) -> list[dict]:
    merged = list(existing)
    for item in incoming:
        idx = next(
            (
                i
                for i, row in enumerate(merged)
                if (
                    row.get("id") == item.get("id")
                    or (
                        row.get("item_name") == item.get("item_name")
                        and str(row.get("seat_label") or "") == str(item.get("seat_label") or "")
                    )
                )
            ),
            -1,
        )
        if idx >= 0:
            merged[idx]["qty"] = int(merged[idx].get("qty", 0)) + int(item.get("qty", 0))
        else:
            merged.append(item)
    return merged


def _merge_same_seat_duplicates(items: list[dict]) -> list[dict]:
    merged: list[dict] = []
    for item in items:
        item_name = str(item.get("item_name") or "").strip()
        seat_label = str(item.get("seat_label") or "").strip()
        idx = next(
            (
                i
                for i, row in enumerate(merged)
                if str(row.get("item_name") or "").strip() == item_name
                and str(row.get("seat_label") or "").strip() == seat_label
            ),
            -1,
        )
        if idx >= 0:
            merged[idx]["qty"] = int(merged[idx].get("qty") or 0) + int(item.get("qty") or 0)
        else:
            merged.append(dict(item))
    return merged


class BusinessProfileIn(BaseModel):
    company_name: str
    phone: str | None = None
    address: str | None = None
    website: str | None = None
    logo_url: str | None = None
    receipt_footer: str | None = None
    voen: str | None = None
    tax_regime: str | None = "simplified"
    vat_rate: Decimal | float | None = 18
    nka_registration_no: str | None = None
    fiscal_enabled: bool | None = False


class DonerBatchOpenIn(BaseModel):
    inventory_name: str
    meat_type: str
    raw_weight_kg: Decimal
    raw_to_ready_ratio: Decimal | None = None
    notes: str | None = None


class DonerBatchCloseIn(BaseModel):
    actual_remaining_raw_weight_kg: Decimal
    notes: str | None = None
    voen: str | None = None


class TableCreateIn(BaseModel):
    label: str
    floor_plan_id: str | None = None


class TableOpenIn(BaseModel):
    guest_count: int
    deposit_guest_count: int = 0
    deposit_seat_labels: list[str] | None = None


class TableItemsIn(BaseModel):
    cart_items: list[dict]
    cup_mode: str | None = "paper"


class TablePayIn(BaseModel):
    payment_method: str
    split_cash: Decimal | None = None
    split_card: Decimal | None = None
    discount_percent: Decimal = Field(default=Decimal("0"), ge=0, le=100)
    cup_mode: str | None = "paper"
    pay_scope: str | None = "full"
    seat_label: str | None = None


class TableSeatReassignIn(BaseModel):
    from_seat: str
    to_seat: str
    item_name: str | None = None
    mode: str | None = "item"


class TableTargetIn(BaseModel):
    target_table_id: str


class TableRevisionIn(BaseModel):
    items: list[dict]
    reason: str | None = None
    override_password: str | None = None


class KitchenCompleteIn(BaseModel):
    ready_items: list[str] | None = None


class HappyHourCreateIn(BaseModel):
    name: str
    start_time: str
    end_time: str
    discount_percent: int
    days_of_week: list[int]
    categories: str = "ALL"
    is_active: bool = True


DEFAULT_SESSION_SETTINGS = {
    "idle_logout_minutes": 0,
    "virtual_keyboard_enabled": True,
    "staff_pin_length": 4,
    "theme_mode": "dark",
    "ui_mode": "old",
    "tables_ui_mode": "classic",
    "login_background_url": "",
    "device_authorization_enabled": False,
}


def _request_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    client_host = request.client.host if request.client else ""
    return forwarded or client_host or "ip_unknown"


class LogEventIn(BaseModel):
    user: str
    action: str
    details: dict | str | None = None


class EmailSettingsIn(BaseModel):
    enabled: bool = False
    provider: str = "none"
    resend_api_key: str = ""
    sender_email: str = ""
    recipient_emails: list[str] = []
    webhook_url: str = ""
    timeout_sec: int = 15


class DeliveryIntegrationsIn(BaseModel):
    bolt_food_enabled: bool = False
    bolt_food_provider_id: str = ""
    bolt_food_secret_key: str = ""
    wolt_enabled: bool = False
    wolt_venue_id: str = ""
    wolt_client_secret: str = ""


class SendEmailIn(BaseModel):
    subject: str
    html: str
    recipients: list[str] | None = None


# --- P1.4 — push bildiriş idarəsi ------------------------------------------------
# `onesignal_rest_api_key` üçün `PUSH_SECRET_SENTINEL` ("__keep__") göndərilə bilər:
# panel maskalanmış açarı əlində saxlamaq məcburiyyətində qalmır. Sahə heç
# göndərilməsə də açar qalır (PATCH merge top-level açar səviyyəsindədir), amma
# forma boş sətir göndərəndə açarın silinməsi real risk idi.
class PushSettingsIn(BaseModel):
    enabled: bool | None = None
    event_push_enabled: bool | None = None
    broadcast_enabled: bool | None = None
    onesignal_rest_api_key: str | None = None
    #: Açarı **silmək** üçün açıq bayraq. Boş sətir silmir — GET cavabı açarı
    #: maskalayıb boş qaytarır, yəni sadə round-trip PATCH onu udardı.
    clear_onesignal_rest_api_key: bool = False
    broadcast_daily_limit: int | None = None
    #: P4.3 — iki kütləvi bildiriş arasında minimum fasilə (dəqiqə). `0` = söndürülüb.
    broadcast_cooldown_minutes: int | None = None
    #: P4.3 — sükut saatları. Açarlar `push_settings` blobunda saxlanılır.
    quiet_enabled: bool | None = None
    quiet_start: str | None = None
    quiet_end: str | None = None
    #: `customer_app_settings.onesignal_app_id` ilə eyni sahə — panel push blokunda
    #: bir yerdə redaktə edə bilsin deyə burada da qəbul olunur və müvafiq bloba yazılır.
    onesignal_app_id: str | None = None


class PushScheduleIn(BaseModel):
    """P4.3 — planlanmış kütləvi bildiriş. `scheduled_at` ISO 8601 (ofset olarsa UTC-yə çevrilir)."""

    title: str = ""
    body: str
    url: str | None = None
    scheduled_at: str
    audience: PushAudienceIn | None = None
    #: P4.2 — hansı kampaniya üçün elan (atribusiya). Göndərməni dəyişmir.
    campaign_id: str | None = None


class PushAudienceIn(BaseModel):
    segment: str = "all"
    value: str = ""
    days: int | None = None
    min_stars: int | None = None


class PushBroadcastIn(BaseModel):
    title: str = ""
    body: str
    url: str | None = None
    audience: PushAudienceIn | None = None
    #: P4.2 — bildiriş kampaniyaya (happy hour) bağlanırsa onun id-si. Boş = ümumi
    #: kütləvi bildiriş. Yalnız jurnalda atribusiya üçündür, göndərməni dəyişmir.
    campaign_id: str | None = None


class PushTestIn(BaseModel):
    title: str = ""
    body: str = ""
    #: Ya konkret müştəri kartı, ya da abunəlik id-si (panel öz cihazının id-sini yaza bilər).
    card_id: str | None = None
    token: str | None = None


class RewardClaimIn(BaseModel):
    reward_id: str | None = None


class CustomerPreOrderItemIn(BaseModel):
    id: str | None = None
    name: str
    quantity: int = 1
    price: Decimal = Decimal("0")
    variant_name: str | None = None
    selected_modifiers: list[dict] | None = None
    notes: str | None = None


class CustomerPreOrderIn(BaseModel):
    items: list[CustomerPreOrderItemIn]
    notes: str | None = None
    # Starbucks-style store selection: the branch the customer picked for pickup.
    # Optional — older clients send no store and orders fall back to the tenant default.
    store_id: str | None = None
    store_name: str | None = None


class CustomerBirthdayIn(BaseModel):
    birth_date: str  # YYYY-MM-DD


class CustomerNameIn(BaseModel):
    name: str


class ShiftHandoverCreateIn(BaseModel):
    received_by: str
    declared_cash: Decimal


class ShiftHandoverAcceptPayload(BaseModel):
    actual_cash: Decimal


def _customer_prefs(customer: Customer) -> dict:
    """Kanal razılıqları — sessiya payload-ı və prefs endpointi eyni formanı işlədir."""
    return {
        "push": bool(customer.push_opt_in),
        "email": bool(customer.email_opt_in),
        "sms": bool(customer.sms_opt_in),
    }

def _resolve_customer_session(db: Session, tenant_id: str, card_id: str, token: str) -> Customer:
    safe_card = str(card_id or "").strip()
    safe_token = str(token or "").strip()
    if not safe_card or not safe_token:
        raise HTTPException(status_code=401, detail="Customer session is invalid")
    row = (
        db.query(Customer)
        .filter(Customer.tenant_id == tenant_id, func.lower(Customer.card_id) == safe_card.lower())
        .first()
    )
    if not row or not row.secret_token:
        raise HTTPException(status_code=401, detail="Customer session is invalid")
    # Timing-safe comparison (secrets.compare_digest). compare_digest raises
    # TypeError on non-ASCII strings — every mismatch (incl. non-ASCII input or
    # stored token) must become a 401, never a 500.
    try:
        token_ok = secrets.compare_digest(
            str(row.secret_token).encode("ascii"),
            safe_token.encode("ascii"),
        )
    except (UnicodeEncodeError, AttributeError):
        token_ok = False
    if not token_ok:
        raise HTTPException(status_code=401, detail="Customer session is invalid")
    return row


def _clean_customer_name(raw: str | None) -> str:
    """Adı təmizləyir və validasiya edir (P0-3 onboarding).

    Boş, 2-60 simvol xaricində və HTML/skript işarələri olan adlar rədd edilir.
    """
    clean = str(raw or "").strip()
    if not clean:
        raise HTTPException(status_code=400, detail="Ad boş ola bilməz")
    if len(clean) < 2 or len(clean) > 60:
        raise HTTPException(status_code=400, detail="Ad 2-60 simvol aralığında olmalıdır")
    if re.search(r"[<>&]", clean):
        raise HTTPException(status_code=400, detail="Ad HTML işarələri ehtiva edə bilməz")
    return clean


def _parse_birth_date(raw: str | None) -> date | None:
    """Doğum tarixini YYYY-MM-DD formatında parse edir (P1-2/P0-3).

    Boş verilərsə None qaytarır (opsional sahə); yanlış format, gələcək tarix
    və ya yaş 6-120 xaricindədirsə 400 verir.
    """
    if raw is None or not str(raw).strip():
        return None
    raw_str = str(raw).strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", raw_str):
        raise HTTPException(status_code=400, detail="Doğum tarixi YYYY-MM-DD formatında olmalıdır")
    try:
        parsed = datetime.strptime(raw_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Doğum tarixi düzgün deyil")
    today = _restaurant_now().date()
    if parsed >= today:
        raise HTTPException(status_code=400, detail="Doğum tarixi keçmişdə olmalıdır")
    age = (today - parsed).days // 365
    if age < 6 or age > 120:
        raise HTTPException(status_code=400, detail="Yaş 6-120 aralığında olmalıdır")
    return parsed


def _ensure_customer_consent(db: Session, tenant_id: str, card_id: str, source: str, request: Request) -> CustomerConsent:
    """Müştəri üçün CustomerConsent sətri yaradır (idempotent).

    Mövcud consent varsa toxunmur — telefon OTP yolu (P0-3 compliance) üçün
    həm yeni, həm köhnə müştərilərdə razılıq qeydi saxlanır.
    """
    existing = (
        db.query(CustomerConsent)
        .filter(CustomerConsent.tenant_id == tenant_id, CustomerConsent.card_id == card_id)
        .first()
    )
    if existing:
        return existing
    consent = CustomerConsent(
        tenant_id=tenant_id,
        card_id=card_id,
        consent_type="customer_app",
        accepted=True,
        source=source,
        ip_address=_request_ip(request),
        user_agent=str(request.headers.get("user-agent") or "")[:255],
        accepted_at=datetime.utcnow(),
    )
    db.add(consent)
    return consent


@router.get("/settings")
def get_app_settings(
    response: Response,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    settings_map = _settings_value_map(db, tenant.id)
    getv = lambda key, default: _setting_value_from_map(settings_map, key, default)

    inventory_settings = getv("inventory_settings", {"default_critical_threshold": 5, "unit_options": ["kq", "qram", "litr", "ml", "ədəd", "metr"]})
    staff_benefits = getv(
        "staff_benefits",
        {"daily_limit_azn": 6, "allowed_scope": "all", "included_categories": [], "included_items": [], "item_unit_cap_azn": 6, "coffee_unit_cap_azn": 6, "other_unit_cap_azn": 2},
    )
    role_modules = getv(
        "role_modules",
        {
            "staff": ["pos", "tables", "kds", "zreport"],
            "manager": ["pos", "tables", "kds", "zreport", "finance", "inventory", "combos", "analytics", "logs", "crm", "customerapp", "ai", "menu", "recipes"],
            "kitchen": ["kds"],
        },
    )
    print_settings = getv(
        "print_settings",
        {
            "use_qz": False,
            "printer_name": "",
            "kitchen_printer_name": "",
            "auto_print_kitchen_ticket": True,
            "auto_print_receipt": True,
            "paper_width": "58mm",
            "print_engine": "pixel_html",
        },
    )
    session_settings = {**DEFAULT_SESSION_SETTINGS, **getv("session_settings", DEFAULT_SESSION_SETTINGS)}
    session_settings["staff_pin_length"] = _clean_staff_pin_length(session_settings.get("staff_pin_length"))
    session_settings["theme_mode"] = _clean_theme_mode(session_settings.get("theme_mode"))
    session_settings["ui_mode"] = _clean_ui_mode(session_settings.get("ui_mode"))
    qr_settings = getv("qr_settings", {"base_url": f"https://{tenant.domain}"})
    qr_menu_settings = getv(
        "qr_menu_settings",
        {
            "enabled": True,
            "hero_title": "QR Menu",
            "hero_subtitle": "Telefonunuzdan menyuya baxın",
            "show_prices": True,
            "show_images": True,
            "show_descriptions": True,
            "poster_title": "Menyuya baxmaq üçün skan et",
            "poster_subtitle": "Telefon kameranızı QR üzərinə yönəldin",
            "background_color": "#efe2c1",
            "surface_color": "#fff7e8",
            "text_color": "#2b1708",
            "hero_image_url": "",
            "poster_image_url": "",
            "poster_background_color": "#d59b2d",
            "logo_shape": "rounded",
        },
    )
    # P0.1 — GET həmişə tam normalize olunmuş blob qaytarır: köhnə tenant-larda
    # olmayan açarlar (tiers, birthday_*, earn_rate_per_azn, onesignal_app_id)
    # burada doldurulur, yoxsa panel onları formaya yükləyə bilmir.
    customer_app_settings = _normalize_customer_app_settings(getv("customer_app_settings", {}), strict=False)
    pos_layout = getv(
        "pos_layout",
        {
            "preset": "classic",
            "density": "comfortable",
            "product_columns": 3,
            "show_cart_tabs": True,
            "accent_color": "#facc15",
            "hidden_widgets": [],
            "widget_order": ["customer", "discount", "orderType", "table", "cartItems", "cartSummary", "payments"],
            "left_hidden_widgets": [],
            "left_widget_order": ["menuHeader", "search", "categories", "productGrid"],
            "widget_sizes": {},
            "left_widget_sizes": {},
            "panel_ratio": "50:50",
            "widget_options": {},
            "device_layouts": {
                "desktop": {},
                "tablet": {
                    "preset": "touch",
                    "density": "large",
                    "product_columns": 2,
                    "left_hidden_widgets": [],
                    "left_widget_order": ["search", "categories", "productGrid"],
                    "widget_sizes": {},
                    "left_widget_sizes": {},
                },
            },
            "role_overrides": {
                "staff": {},
                "manager": {},
            },
        },
    )
    email_settings = getv(
        "email_settings",
        {"enabled": False, "provider": "none", "resend_api_key": "", "sender_email": "", "recipient_emails": [], "webhook_url": "", "timeout_sec": 15},
    )
    omnitech_settings = getv(
        "omnitech_settings",
        {"enabled": False, "api_base_url": "", "api_key": "", "merchant_id": "", "terminal_id": "", "fiscal_device_id": ""},
    )
    delivery_integrations = getv(
        "delivery_integrations",
        {
            "bolt_food_enabled": False,
            "bolt_food_provider_id": "",
            "bolt_food_secret_key": "",
            "wolt_enabled": False,
            "wolt_venue_id": "",
            "wolt_client_secret": "",
        },
    )
    if not _can_view_sensitive_settings(user):
        email_settings = {
            "enabled": bool(email_settings.get("enabled")),
            "provider": str(email_settings.get("provider") or "none"),
            "resend_api_key": "",
            "sender_email": "",
            "recipient_emails": [],
            "webhook_url": "",
            "timeout_sec": int(email_settings.get("timeout_sec") or 15),
        }
        omnitech_settings = {
            "enabled": bool(omnitech_settings.get("enabled")),
            "api_base_url": str(omnitech_settings.get("api_base_url") or ""),
            "api_key": "",
            "merchant_id": str(omnitech_settings.get("merchant_id") or ""),
            "terminal_id": str(omnitech_settings.get("terminal_id") or ""),
            "fiscal_device_id": str(omnitech_settings.get("fiscal_device_id") or ""),
        }
        delivery_integrations = {
            "bolt_food_enabled": bool(delivery_integrations.get("bolt_food_enabled")),
            "bolt_food_provider_id": str(delivery_integrations.get("bolt_food_provider_id") or ""),
            "bolt_food_secret_key": "",
            "wolt_enabled": bool(delivery_integrations.get("wolt_enabled")),
            "wolt_venue_id": str(delivery_integrations.get("wolt_venue_id") or ""),
            "wolt_client_secret": "",
        }
        gemini_api_key = ""
    else:
        gemini_api_key = getv("gemini_api_key", "")
    ai_config = getv(
        "ai_config",
        {"provider": "unknown", "model": "auto", "autodetected": True, "ollama_freeapi_enabled": False, "updated_at": ""},
    )
    # P1.4 — push ayarları ayrı `push_settings` açarındadır (REST açarı
    # `customer_app_settings`-də saxlanıla bilməz: o blob müştəri sessiyasında hər
    # telefona qaytarılır). Maska `email_settings` ilə eyni qaydadadır; `_set`
    # bayraqları hər rolda gəlir ki, manager "açar yoxdur" deyə səhv qərar verməsin.
    push_settings = push_settings_response(
        getv("push_settings", {}), reveal=_can_view_sensitive_settings(user)
    )
    response.headers["Cache-Control"] = "private, max-age=30, stale-while-revalidate=300"
    return {
        "tenant_id": tenant.id,
        "is_super_tenant": tenant.slug == app_settings.platform_tenant_slug,
        "service_fee_percent": getv("service_fee_percent", 0),
        "table_service_settings": getv("table_service_settings", {"deposit_per_guest_azn": 0, "reservation_lock_hours": 2}),
        "beverage_service_settings": getv("beverage_service_settings", DEFAULT_BEVERAGE_SERVICE_SETTINGS),
        "z_report_receipt_settings": getv("z_report_receipt_settings", DEFAULT_Z_REPORT_RECEIPT_SETTINGS),
        "yield_management_settings": _yield_settings(db, tenant.id, settings_map=settings_map),
        "ui_visibility": {"staff_show_tables": True, "manager_show_tables": True, "staff_show_kitchen": True},
        "time_settings": {"shift_start_time": "08:00", "shift_end_time": "23:00", "utc_offset": 4, "timezone": "Asia/Baku"},
        "session_settings": session_settings,
        "email_settings": email_settings,
        "bank_commission": getv("bank_commission", {"min_amount": 0.10, "percent": 1.5, "card_sale_percent": 2, "card_transfer_percent": 0.5}),
        "finance_policy": getv("finance_policy", DEFAULT_FINANCE_POLICY),
        "inventory_settings": inventory_settings,
        "staff_benefits": staff_benefits,
        "print_settings": print_settings,
        "feedback_settings": getv("feedback_settings", DEFAULT_FEEDBACK_SETTINGS),
        "qr_settings": qr_settings,
        "qr_menu_settings": qr_menu_settings,
        "customer_app_settings": customer_app_settings,
        "push_settings": push_settings,
        "pos_layout": pos_layout,
        "landing_settings": getv(
            "landing_settings",
            {
                "hero_title_az": "Azərbaycan bazarı üçün müasir POS və idarəetmə sistemi",
                "hero_title_ru": "Премиальная POS-платформа для ресторанов, coffee shop и retail",
                "hero_title_en": "A premium POS platform for restaurants, coffee shops, and retail concepts",
                "hero_body_az": "Kassa, masa, mətbəx, anbar, maliyyə, CRM və loyallıq axınlarını bir mərkəzdə birləşdirən yerli və çevik idarəetmə platforması.",
                "hero_body_ru": "Современная система управления, объединяющая продажи, столы, кухню, финансы, CRM и loyalty в одном продукте.",
                "hero_body_en": "A modern operations system that connects sales, tables, kitchen, finance, CRM, and loyalty inside one product.",
                "primary_cta_az": "Canlı Demoya Bax",
                "primary_cta_ru": "Открыть Live Demo",
                "primary_cta_en": "Open Live Demo",
                "secondary_cta_az": "Platformanı Aç",
                "secondary_cta_ru": "Открыть Платформу",
                "secondary_cta_en": "Open Platform",
                "contact_email": "hello@ironwaves.store",
                "contact_phone": "",
                "contact_whatsapp": "",
            },
        ),
        "omnitech_settings": omnitech_settings,
        "role_modules": role_modules,
        "gemini_api_key": gemini_api_key,
        "ai_config": ai_config,
        "delivery_integrations": delivery_integrations,
    }


@router.patch("/settings/role-modules")
def update_role_modules(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    _set_setting_value(db, tenant.id, "role_modules", payload)
    db.commit()
    return {"success": True}


@router.patch("/settings/yield-management")
def update_yield_management_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    current = _yield_settings(db, tenant.id)
    profiles = dict(current.get("profiles") or {})
    payload_profiles = dict(payload.get("profiles") or {})
    for key, value in payload_profiles.items():
        if not isinstance(value, dict):
            continue
        safe_key = str(key or "").strip().lower()
        if not safe_key:
            continue
        profiles[safe_key] = {
            "raw_to_ready_ratio": max(1, float(value.get("raw_to_ready_ratio") or profiles.get(safe_key, {}).get("raw_to_ready_ratio") or 1)),
            "loss_min_percent": max(0, float(value.get("loss_min_percent") or profiles.get(safe_key, {}).get("loss_min_percent") or 0)),
            "loss_max_percent": max(0, float(value.get("loss_max_percent") or profiles.get(safe_key, {}).get("loss_max_percent") or 0)),
        }
    tracked_items = []
    for row in payload.get("tracked_items") or current.get("tracked_items") or []:
        if not isinstance(row, dict):
            continue
        inventory_name = str(row.get("inventory_name") or "").strip()
        if not inventory_name:
            continue
        tracked_items.append(
            {
                "inventory_name": inventory_name,
                "meat_type": str(row.get("meat_type") or "beef").strip().lower() or "beef",
                "raw_to_ready_ratio": max(1, float(row.get("raw_to_ready_ratio") or 1)),
                "enabled": bool(row.get("enabled", True)),
            }
        )
    cleaned = {
        "enabled": bool(payload.get("enabled", current.get("enabled", False))),
        "variance_tolerance_percent": max(0, float(payload.get("variance_tolerance_percent") or current.get("variance_tolerance_percent") or 5)),
        "profiles": profiles,
        "tracked_items": tracked_items,
    }
    _set_setting_value(db, tenant.id, "yield_management_settings", cleaned)
    db.commit()
    return {"success": True, "yield_management_settings": cleaned}


@router.patch("/settings/pos-layout-draft")
def update_pos_layout_draft_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    def _clean_layout(source: dict, fallback: dict | None = None):
        base = fallback or {}
        preset_value = str(source.get("preset", base.get("preset", "classic")) or "classic").strip().lower()
        density_value = str(source.get("density", base.get("density", "comfortable")) or "comfortable").strip().lower()
        try:
            product_columns_value = int(source.get("product_columns", base.get("product_columns", 3)) or 3)
        except Exception:
            product_columns_value = 3
        widget_order = _ensure_known_widget_order(
            source.get("widget_order"),
            base.get("widget_order") or POS_RIGHT_WIDGET_KEYS,
            POS_RIGHT_WIDGET_KEYS,
        )
        left_widget_order = _ensure_known_widget_order(
            source.get("left_widget_order"),
            base.get("left_widget_order") or POS_LEFT_WIDGET_KEYS,
            POS_LEFT_WIDGET_KEYS,
        )
        cleaned = {
            "preset": preset_value if preset_value in {"classic", "fast", "touch", "tables"} else "classic",
            "density": density_value if density_value in {"compact", "comfortable", "large"} else "comfortable",
            "product_columns": product_columns_value if product_columns_value in {2, 3, 4} else 3,
            "show_cart_tabs": bool(source.get("show_cart_tabs", base.get("show_cart_tabs", True))),
            "accent_color": str(source.get("accent_color") or base.get("accent_color") or "").strip() or "#facc15",
            "hidden_widgets": [
                key
                for key in [str(v or "").strip() for v in (source.get("hidden_widgets") or base.get("hidden_widgets") or []) if str(v or "").strip()]
                if key in POS_RIGHT_WIDGET_KEYS and key not in POS_REQUIRED_RIGHT_WIDGETS
            ],
            "widget_order": widget_order,
            "left_hidden_widgets": [
                key
                for key in [str(v or "").strip() for v in (source.get("left_hidden_widgets") or base.get("left_hidden_widgets") or []) if str(v or "").strip()]
                if key in POS_LEFT_WIDGET_KEYS and key not in POS_REQUIRED_LEFT_WIDGETS
            ],
            "left_widget_order": left_widget_order,
            "widget_sizes": {
                str(k): (str(v).strip().lower() if str(v).strip().lower() in {"compact", "comfortable", "expanded"} else "comfortable")
                for k, v in dict(source.get("widget_sizes") or base.get("widget_sizes") or {}).items()
                if str(k or "").strip()
            },
            "left_widget_sizes": {
                str(k): (str(v).strip().lower() if str(v).strip().lower() in {"compact", "comfortable", "expanded"} else "comfortable")
                for k, v in dict(source.get("left_widget_sizes") or base.get("left_widget_sizes") or {}).items()
                if str(k or "").strip()
            },
            "panel_ratio": source.get("panel_ratio", base.get("panel_ratio", "50:50")) if source.get("panel_ratio", base.get("panel_ratio", "50:50")) in {"50:50", "55:45", "60:40", "65:35", "70:30"} else "50:50",
            "widget_options": dict(source.get("widget_options") or base.get("widget_options") or {}),
        }
        role_overrides = source.get("role_overrides") or {}
        cleaned["role_overrides"] = {
            "staff": _clean_layout(role_overrides.get("staff") or {}, cleaned) if role_overrides.get("staff") else {},
            "manager": _clean_layout(role_overrides.get("manager") or {}, cleaned) if role_overrides.get("manager") else {},
        }
        device_layouts = source.get("device_layouts") or {}
        cleaned["device_layouts"] = {
            "desktop": _clean_layout(device_layouts.get("desktop") or {}, cleaned) if device_layouts.get("desktop") else {},
            "tablet": _clean_layout(device_layouts.get("tablet") or {}, cleaned) if device_layouts.get("tablet") else {},
        }
        return cleaned
    cleaned = _clean_layout(payload)
    _set_setting_value(db, tenant.id, "pos_layout_draft", cleaned)
    db.commit()
    return {"success": True}


@router.post("/settings/pos-layout/publish")
def publish_pos_layout(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    draft = _setting_value(db, tenant.id, "pos_layout_draft", None)
    if draft:
      _set_setting_value(db, tenant.id, "pos_layout", draft)
      db.commit()
    return {"success": True}


@router.post("/settings/pos-layout-draft/reset")
def reset_pos_layout_draft(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    live = _setting_value(db, tenant.id, "pos_layout", None)
    if live:
      _set_setting_value(db, tenant.id, "pos_layout_draft", live)
      db.commit()
    return {"success": True}


@router.get("/database/backup")
def export_database_backup(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    payload = {
        "_backup_timestamp": datetime.utcnow().isoformat(),
        "_tenant_id": tenant.id,
        "users": [
            _serialize_model_row(row, ["id", "tenant_id", "username", "email", "role", "is_active", "created_at"])
            for row in db.query(User).filter(User.tenant_id == tenant.id).all()
        ],
        "menu_items": [
            _serialize_model_row(row, ["id", "tenant_id", "item_name", "category", "price", "is_coffee", "image_url", "description", "is_active"])
            for row in db.query(MenuItem).filter(MenuItem.tenant_id == tenant.id).all()
        ],
        "sales": [
            {
                **_serialize_model_row(row, ["id", "tenant_id", "cashier", "customer_card_id", "payment_method", "order_type", "offline_request_id", "receipt_code", "receipt_token", "reward_claim_code", "total", "discount_amount", "cogs", "status", "created_at"]),
                "items": safe_json_list(row.items_json),
            }
            for row in db.query(Sale).filter(Sale.tenant_id == tenant.id).all()
        ],
        "finance": [
            _serialize_model_row(row, ["id", "tenant_id", "type", "category", "source", "amount", "description", "created_by", "created_at"])
            for row in db.query(FinanceEntry).filter(FinanceEntry.tenant_id == tenant.id).all()
        ],
        "tables": [
            _serialize_model_row(row, [column.name for column in Table.__table__.columns])
            for row in db.query(Table).filter(Table.tenant_id == tenant.id).all()
        ],
        "kitchen_orders": [
            {
                **_serialize_model_row(row, ["id", "tenant_id", "sale_id", "table_label", "order_type", "status", "priority", "created_at", "completed_at"]),
                "items": safe_json_list(row.items_json),
            }
            for row in db.query(KitchenOrder).filter(KitchenOrder.tenant_id == tenant.id).all()
        ],
        "inventory": [
            _serialize_model_row(row, ["id", "tenant_id", "name", "unit", "category", "stock_qty", "unit_cost", "cost_basis_unit_cost", "expiry_required", "legacy_negative_allowed", "min_limit"])
            for row in db.query(InventoryItem).filter(InventoryItem.tenant_id == tenant.id).all()
        ],
        "customers": [
            _serialize_model_row(row, ["id", "tenant_id", "card_id", "type", "stars", "secret_token", "discount_percent", "created_at"])
            for row in db.query(Customer).filter(Customer.tenant_id == tenant.id).all()
        ],
        "customer_consents": [
            _serialize_model_row(row, ["id", "tenant_id", "card_id", "consent_type", "accepted", "source", "accepted_at", "revoked_at"])
            for row in db.query(CustomerConsent).filter(CustomerConsent.tenant_id == tenant.id).all()
        ],
        "recipes": [
            _serialize_model_row(row, ["id", "tenant_id", "menu_item_name", "ingredient_name", "inventory_item_id", "menu_item_id", "quantity_required"])
            for row in db.query(Recipe).filter(Recipe.tenant_id == tenant.id).all()
        ],
        "happy_hours": [
            _serialize_model_row(row, ["id", "tenant_id", "name", "start_time", "end_time", "discount_percent", "days_of_week_json", "categories", "is_active", "created_at"])
            for row in db.query(HappyHour).filter(HappyHour.tenant_id == tenant.id).all()
        ],
        "shift_handovers": [
            _serialize_model_row(row, ["id", "tenant_id", "handed_by", "received_by", "declared_cash", "actual_cash", "difference", "status", "created_at", "accepted_at"])
            for row in db.query(ShiftHandover).filter(ShiftHandover.tenant_id == tenant.id).all()
        ],
        "settings": _export_settings_bundle(db, tenant.id),
        "notifications": [
            _serialize_model_row(row, ["id", "tenant_id", "card_id", "message", "is_read", "created_at"])
            for row in db.query(Notification).filter(Notification.tenant_id == tenant.id).all()
        ],
        "business_profile": [
            _serialize_model_row(row, ["id", "tenant_id", "company_name", "phone", "address", "website", "logo_url", "receipt_footer"])
            for row in db.query(BusinessProfile).filter(BusinessProfile.tenant_id == tenant.id).all()
        ],
        "logs": [
            _serialize_model_row(row, ["id", "tenant_id", "user", "action", "details", "created_at"])
            for row in db.query(AuditLog).filter(AuditLog.tenant_id == tenant.id).all()
        ],
        "shifts": [
            {**_serialize_model_row(row, [c.name for c in Shift.__table__.columns if c.name not in ("z_report_html",)]),
             "z_report_html_length": len(row.z_report_html or "")}
            for row in db.query(Shift).filter(Shift.tenant_id == tenant.id).all()
        ],
        "floor_plans": [
            _serialize_model_row(row, [c.name for c in FloorPlan.__table__.columns])
            for row in db.query(FloorPlan).filter(FloorPlan.tenant_id == tenant.id).all()
        ],
        "guests": [
            _serialize_model_row(row, [c.name for c in Guest.__table__.columns])
            for row in db.query(Guest).filter(Guest.tenant_id == tenant.id).all()
        ],
        "reservations": [
            _serialize_model_row(row, [c.name for c in Reservation.__table__.columns])
            for row in db.query(Reservation).filter(Reservation.tenant_id == tenant.id).all()
        ],
        "table_sessions": [
            _serialize_model_row(row, [c.name for c in TableSession.__table__.columns])
            for row in db.query(TableSession).filter(TableSession.tenant_id == tenant.id).all()
        ],
        "checks": [
            _serialize_model_row(row, [c.name for c in Check.__table__.columns])
            for row in db.query(Check).filter(Check.tenant_id == tenant.id).all()
        ],
        "order_rounds": [
            _serialize_model_row(row, [c.name for c in OrderRound.__table__.columns])
            for row in db.query(OrderRound).filter(OrderRound.tenant_id == tenant.id).all()
        ],
        "order_items": [
            {**_serialize_model_row(row, [c.name for c in OrderItem.__table__.columns if c.name != "modifier_json"]),
             "modifiers": safe_json_list(row.modifier_json)}
            for row in db.query(OrderItem).filter(OrderItem.tenant_id == tenant.id).all()
        ],
        "item_status_logs": [
            _serialize_model_row(row, [c.name for c in ItemStatusLog.__table__.columns])
            for row in db.query(ItemStatusLog).filter(ItemStatusLog.tenant_id == tenant.id).all()
        ],
        "payments": [
            _serialize_model_row(row, [c.name for c in Payment.__table__.columns])
            for row in db.query(Payment).filter(Payment.tenant_id == tenant.id).all()
        ],
        "finance_accounts": [
            _serialize_model_row(row, [c.name for c in FinanceAccount.__table__.columns])
            for row in db.query(FinanceAccount).filter(FinanceAccount.tenant_id == tenant.id).all()
        ],
        "finance_transactions": [
            _serialize_model_row(row, [c.name for c in FinanceTransaction.__table__.columns])
            for row in db.query(FinanceTransaction).filter(FinanceTransaction.tenant_id == tenant.id).all()
        ],
        "finance_ledger_entries": [
            _serialize_model_row(row, [c.name for c in FinanceLedgerEntry.__table__.columns])
            for row in db.query(FinanceLedgerEntry).filter(FinanceLedgerEntry.tenant_id == tenant.id).all()
        ],
        "finance_reconciliations": [
            _serialize_model_row(row, [c.name for c in FinanceReconciliation.__table__.columns])
            for row in db.query(FinanceReconciliation).filter(FinanceReconciliation.tenant_id == tenant.id).all()
        ],
        "reward_claims": [
            _serialize_model_row(row, [c.name for c in RewardClaim.__table__.columns])
            for row in db.query(RewardClaim).filter(RewardClaim.tenant_id == tenant.id).all()
        ],
        "feedback_entries": [
            _serialize_model_row(row, [c.name for c in FeedbackEntry.__table__.columns])
            for row in db.query(FeedbackEntry).filter(FeedbackEntry.tenant_id == tenant.id).all()
        ],
        "feedback_coupons": [
            _serialize_model_row(row, [c.name for c in FeedbackCoupon.__table__.columns])
            for row in db.query(FeedbackCoupon).filter(FeedbackCoupon.tenant_id == tenant.id).all()
        ],
        "loyalty_ledger": [
            _serialize_model_row(row, [c.name for c in LoyaltyLedgerEntry.__table__.columns])
            for row in db.query(LoyaltyLedgerEntry).filter(LoyaltyLedgerEntry.tenant_id == tenant.id).all()
        ],
        "staff_notifications": [
            _serialize_model_row(row, [c.name for c in StaffNotification.__table__.columns])
            for row in db.query(StaffNotification).filter(StaffNotification.tenant_id == tenant.id).all()
        ],
        "doner_batches": [
            _serialize_model_row(row, [c.name for c in DonerBatch.__table__.columns])
            for row in db.query(DonerBatch).filter(DonerBatch.tenant_id == tenant.id).all()
        ],
        "waste_logs": [
            _serialize_model_row(row, [c.name for c in WasteLog.__table__.columns])
            for row in db.query(WasteLog).filter(WasteLog.tenant_id == tenant.id).all()
        ],
        "agent_insights": [
            _serialize_model_row(row, [c.name for c in AgentInsight.__table__.columns])
            for row in db.query(AgentInsight).filter(AgentInsight.tenant_id == tenant.id).all()
        ],
    }
    from app.models import InventoryBatch, InventoryBatchMovement, InventoryValuation, InventoryMovement
    for key, model in (("inventory_batches", InventoryBatch), ("inventory_batch_movements", InventoryBatchMovement),
                       ("inventory_valuations", InventoryValuation), ("inventory_movements", InventoryMovement)):
        payload[key] = [_serialize_model_row(row) for row in db.query(model).filter(model.tenant_id == tenant.id).all()]
    payload["_inventory_lifecycle_version"] = 1
    return payload


class BackupSettingsIn(BaseModel):
    backup_enabled: bool = False
    backup_webhook_url: str = ""
    backup_webhook_secret: str = ""
    backup_hour: int = 3
    backup_target: str = "webhook"  # webhook | disk | both
    backup_local_path: str = ""


@router.get("/database/backup-settings")
def get_backup_settings(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Tenant-ın avtomatik backup parametrlərini oxuyur."""
    _ensure_admin(user)
    if tenant.slug != app_settings.platform_tenant_slug:
        raise HTTPException(status_code=403, detail="Yalnız Super Admin bu bölməyə daxil ola bilər")
    values = _settings_value_map(db, tenant.id)
    
    try:
        hour = int(values.get("backup_hour") or 3)
        if not (0 <= hour <= 23):
            hour = 3
    except (ValueError, TypeError):
        hour = 3

    return {
        "backup_enabled": str(values.get("backup_enabled") or "").lower() in ("true", "1", "yes"),
        "backup_webhook_url": values.get("backup_webhook_url") or "",
        "backup_webhook_secret": "***" if values.get("backup_webhook_secret") else "",
        "backup_hour": hour,
        "backup_target": values.get("backup_target") or "webhook",
        "backup_local_path": values.get("backup_local_path") or "",
        "last_backup_status": values.get("last_backup_status") or None,
        "last_backup_at": values.get("last_backup_at") or None,
    }


@router.put("/database/backup-settings")
def update_backup_settings(
    payload: BackupSettingsIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Tenant-ın avtomatik backup parametrlərini yeniləyir."""
    _ensure_admin(user)
    if tenant.slug != app_settings.platform_tenant_slug:
        raise HTTPException(status_code=403, detail="Yalnız Super Admin bu bölməyə daxil ola bilər")
    url = str(payload.backup_webhook_url or "").strip()
    if url and not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Webhook URL http:// və ya https:// ilə başlamalıdır")

    if payload.backup_hour < 0 or payload.backup_hour > 23:
        raise HTTPException(status_code=400, detail="Backup saatı 0-23 arasında olmalıdır")
        
    if payload.backup_target not in ("webhook", "disk", "both"):
        raise HTTPException(status_code=400, detail="Backup hədəfi 'webhook', 'disk' və ya 'both' olmalıdır")

    _set_setting_value(db, tenant.id, "backup_enabled", str(payload.backup_enabled).lower())
    _set_setting_value(db, tenant.id, "backup_webhook_url", url)
    _set_setting_value(db, tenant.id, "backup_hour", str(payload.backup_hour))
    _set_setting_value(db, tenant.id, "backup_target", payload.backup_target)
    _set_setting_value(db, tenant.id, "backup_local_path", str(payload.backup_local_path or "").strip())

    # Secret yalnız dəyişdirildikdə yenilənir (*** göndərilsə köhnə qalır)
    secret = str(payload.backup_webhook_secret or "").strip()
    if secret and secret != "***":
        _set_setting_value(db, tenant.id, "backup_webhook_secret", secret)

    db.commit()
    return {"ok": True, "message": "Backup parametrləri yeniləndi"}


@router.post("/database/backup-test-webhook")
def test_backup_webhook(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Tenant-ın webhook URL-unə test mesajı göndərir."""
    _ensure_admin(user)
    if tenant.slug != app_settings.platform_tenant_slug:
        raise HTTPException(status_code=403, detail="Yalnız Super Admin bu bölməyə daxil ola bilər")
    values = _settings_value_map(db, tenant.id)
    url = str(values.get("backup_webhook_url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Webhook URL təyin olunmayıb")

    secret = str(values.get("backup_webhook_secret") or "").strip() or None
    test_payload = json.dumps({
        "_test": True,
        "_tenant_id": tenant.id,
        "_tenant_slug": tenant.slug,
        "_timestamp": datetime.utcnow().isoformat(),
        "_message": "Bu test mesajıdır. Backup webhook düzgün işləyir.",
    }, ensure_ascii=False).encode("utf-8")

    import hashlib
    import hmac as hmac_mod
    import urllib.request
    import urllib.error
    import gzip
    import urllib.parse

    parsed_url = urllib.parse.urlparse(url)
    query_params = urllib.parse.parse_qs(parsed_url.query)
    query_params['tenant'] = [tenant.slug]
    query_params['filename'] = [f"test_backup_{tenant.slug}_{int(datetime.utcnow().timestamp())}.json.gz"]
    query_params['test'] = ["true"]
    new_query = urllib.parse.urlencode(query_params, doseq=True)
    url = urllib.parse.urlunparse((
        parsed_url.scheme,
        parsed_url.netloc,
        parsed_url.path,
        parsed_url.params,
        new_query,
        parsed_url.fragment
    ))

    compressed = gzip.compress(test_payload, compresslevel=6)
    headers = {
        "Content-Type": "application/octet-stream",
        "X-Backup-Tenant": tenant.slug,
        "X-Backup-Test": "true",
    }
    if secret:
        sig = hmac_mod.new(secret.encode("utf-8"), test_payload, hashlib.sha256).hexdigest()
        headers["X-Backup-Signature"] = f"sha256={sig}"

    req = urllib.request.Request(url, data=compressed, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.getcode()
            return {"ok": 200 <= status < 300, "status_code": status, "message": f"HTTP {status}"}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status_code": e.code, "message": str(e.reason)[:200]}
    except urllib.error.URLError as e:
        return {"ok": False, "status_code": 0, "message": f"Bağlantı xətası: {str(e.reason)[:200]}"}
    except Exception as e:
        return {"ok": False, "status_code": 0, "message": str(e)[:200]}


@router.get("/database/central-backup-tenants")
def get_central_backup_tenants(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Bütün tenant-ların siyahısını və mərkəzi backup-da aktiv olub-olmadıqlarını qaytarır."""
    _ensure_admin(user)
    if tenant.slug != app_settings.platform_tenant_slug:
        raise HTTPException(status_code=403, detail="Yalnız Super Admin bu bölməyə daxil ola bilər")
    
    # Get central backup selection
    values = _settings_value_map(db, tenant.id)
    enabled_ids_str = values.get("central_backup_tenant_ids") or "[]"
    try:
        enabled_ids = json.loads(enabled_ids_str)
        if not isinstance(enabled_ids, list):
            enabled_ids = []
    except Exception:
        enabled_ids = []

    all_tenants = db.query(Tenant).filter(Tenant.status == "active").all()
    
    result = []
    for t in all_tenants:
        result.append({
            "id": t.id,
            "name": t.name,
            "slug": t.slug,
            "domain": t.domain,
            "central_backup_enabled": t.id in enabled_ids or t.slug == app_settings.platform_tenant_slug
        })
    return result


class CentralBackupTenantsUpdate(BaseModel):
    tenant_ids: list[str]


@router.put("/database/central-backup-tenants")
def update_central_backup_tenants(
    payload: CentralBackupTenantsUpdate,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Mərkəzi backup olunacaq tenant-ların siyahısını yeniləyir."""
    _ensure_admin(user)
    if tenant.slug != app_settings.platform_tenant_slug:
        raise HTTPException(status_code=403, detail="Yalnız Super Admin bu bölməyə daxil ola bilər")
    
    clean_ids = [str(tid).strip() for tid in payload.tenant_ids if str(tid).strip()]
    _set_setting_value(db, tenant.id, "central_backup_tenant_ids", json.dumps(clean_ids))
    db.commit()
    return {"ok": True, "message": "Tenant siyahısı yeniləndi"}


@router.get("/database/central-backup-logs")
def get_central_backup_logs(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Ən son 100 mərkəzi backup loqunu qaytarır."""
    _ensure_admin(user)
    if tenant.slug != app_settings.platform_tenant_slug:
        raise HTTPException(status_code=403, detail="Yalnız Super Admin bu bölməyə daxil ola bilər")
    
    from app.models import CentralBackupLog
    
    logs = db.query(CentralBackupLog).order_by(CentralBackupLog.created_at.desc()).limit(100).all()
    return [
        {
            "id": l.id,
            "tenant_id": l.tenant_id,
            "tenant_slug": l.tenant_slug,
            "status": l.status,
            "detail": l.detail,
            "backup_size_bytes": l.backup_size_bytes,
            "created_at": l.created_at.isoformat()
        }
        for l in logs
    ]


@router.post("/database/run-central-backup-now")
def run_central_backup_now(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Mərkəzi backup prosesini dərhal əllə başladır."""
    _ensure_admin(user)
    if tenant.slug != app_settings.platform_tenant_slug:
        raise HTTPException(status_code=403, detail="Yalnız Super Admin bu bölməni işə sala bilər")
    
    from app.services.backup_scheduler import (
        _get_tenant_backup_settings,
        _get_central_backup_tenant_ids,
        _process_central_backup_for_tenant,
        _set_setting_value,
        BAKU_UTC_OFFSET
    )
    from app.db import SessionLocal
    
    cfg = _get_tenant_backup_settings(db, tenant.id)
    enabled_ids = _get_central_backup_tenant_ids(db, tenant.id)
    
    active_tenants = db.query(Tenant).filter(Tenant.status == "active").all()
    
    tenants_to_process = []
    for t in active_tenants:
        if t.slug == app_settings.platform_tenant_slug or t.id in enabled_ids:
            tenants_to_process.append(t)
            
    if not tenants_to_process:
        raise HTTPException(status_code=400, detail="Yedəklənəcək heç bir restoran seçilməyib")
        
    success_count = 0
    failed_count = 0
    details = []
    
    for t in tenants_to_process:
        try:
            with SessionLocal() as tenant_db:
                ok = _process_central_backup_for_tenant(tenant_db, t, cfg)
                if ok:
                    success_count += 1
                    details.append(f"{t.slug}: OK")
                else:
                    failed_count += 1
                    details.append(f"{t.slug}: XƏTA")
        except Exception as e:
            failed_count += 1
            details.append(f"{t.slug}: KRİTİK XƏTA ({str(e)[:100]})")
            
    status_str = "success" if failed_count == 0 else "failed"
    timestamp_str = datetime.now(tz=BAKU_UTC_OFFSET).isoformat()
    
    _set_setting_value(db, tenant.id, "last_backup_status", f"Əllə başladıldı ({status_str})")
    _set_setting_value(db, tenant.id, "last_backup_at", timestamp_str)
    db.commit()
    
    return {
        "ok": failed_count == 0,
        "message": f"Mərkəzi backup tamamlandı. Uğurlu: {success_count}, Xətalı: {failed_count}",
        "details": details
    }


@router.post("/database/verify-admin-password")
def database_verify_admin_password(
    payload: DatabaseVerifyAdminPasswordIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    raw = str(payload.password or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Password required")

    if not user.password_hash:
        return {"success": False}
    return {"success": bool(verify_password(raw, user.password_hash))}


@router.post("/import-legacy-customers")
def import_legacy_customers(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Import customers from legacy iRonWaves POS backup."""
    _ensure_admin(user)
    customers = payload.get("customers", [])
    if not isinstance(customers, list):
        raise HTTPException(status_code=400, detail="customers must be a list")
    if len(customers) > 5000:
        raise HTTPException(status_code=400, detail="Maximum 5000 customers per import")

    imported = 0
    skipped = 0
    for row in customers:
        card_id = str(row.get("card_id", "")).strip()
        secret_token = str(row.get("secret_token", "")).strip()
        if not card_id or not secret_token:
            skipped += 1
            continue
        # Check if already exists
        existing = db.query(Customer).filter(
            Customer.tenant_id == tenant.id,
            Customer.card_id == card_id,
        ).first()
        if existing:
            skipped += 1
            continue
        # Create
        from decimal import Decimal as PyDecimal
        db.add(Customer(
            tenant_id=tenant.id,
            card_id=card_id,
            secret_token=secret_token,
            type=str(row.get("type", "Normal")).strip() or "Normal",
            stars=int(row.get("stars", 0)),
            discount_percent=PyDecimal(str(row.get("discount_percent", 0))),
            created_at=datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).replace(tzinfo=None) if row.get("created_at") else datetime.utcnow(),
        ))
        imported += 1

    if imported > 0:
        db.add(AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="LEGACY_CUSTOMERS_IMPORTED",
            details=json.dumps({"imported": imported, "skipped": skipped, "total": len(customers)}, ensure_ascii=False),
        ))
        db.commit()

    return {"imported": imported, "skipped": skipped, "total": len(customers)}


@router.post("/database/restore-preview")
def database_restore_preview(
    payload: DatabaseRestorePreviewIn,
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    try:
        data = json.loads(_sanitize_nonstandard_json(payload.json_data))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Backup JSON düzgün oxunmadı: {exc}")
    available_tables: list[str] = []
    row_counts: dict[str, int] = {}
    warnings: list[str] = []
    if data.get("_tenant_id") and str(data.get("_tenant_id")) != str(tenant.id):
        warnings.append("Backup fərqli tenant üçün yaradılıb.")
    for table in DATABASE_RESTORE_TABLES:
        rows, source = _resolve_restore_rows(data, table)
        if rows is None:
            continue
        available_tables.append(table)
        row_counts[table] = len(rows)
        if source != table:
            warnings.append(f"'{table}' bölməsi '{source}' aliasından bərpa olunacaq.")
    known_aliases = {alias for aliases in DATABASE_TABLE_ALIASES.values() for alias in aliases}
    known_aliases.update(DATABASE_CANONICAL_RESTORE_TABLES.keys())
    unsupported = [
        key
        for key, value in data.items()
        if isinstance(value, list) and key not in DATABASE_SUPPORTED_TABLES and key not in known_aliases and not key.startswith("_")
    ]
    for key in unsupported:
        warnings.append(f"'{key}' hazırda server bərpasında dəstəklənmir və ötürüləcək.")
    return {
        "available_tables": available_tables,
        "row_counts": row_counts,
        "warnings": warnings,
    }


@router.get("/database/restore-status")
def database_restore_status(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    status = _get_restore_status(tenant.id)
    if status:
        return status
    latest = (
        db.query(AuditLog)
        .filter(
            AuditLog.tenant_id == tenant.id,
            AuditLog.action.in_(["DATABASE_RESTORE_COMPLETED", "DATABASE_RESTORE_FAILED"]),
        )
        .order_by(AuditLog.created_at.desc())
        .first()
    )
    if not latest:
        return {"active": False}
    details = {}
    try:
        details = json.loads(str(latest.details or "{}"))
    except Exception:
        details = {}
    is_success = latest.action == "DATABASE_RESTORE_COMPLETED"
    return {
        "active": False,
        "success": is_success,
        "restore_run_id": details.get("restore_run_id"),
        "phase": "completed" if is_success else "failed",
        "message": "Son bərpa tamamlandı" if is_success else "Son bərpa xətası var",
        "duration_ms": int(details.get("duration_ms") or 0),
        "restored_rows": int(details.get("restored_rows") or 0),
        "rejected_rows": int(details.get("rejected_rows") or 0),
        "warnings_count": int(details.get("warnings_count") or 0),
        "updated_at": latest.created_at.isoformat() if latest.created_at else None,
    }


@router.post("/database/restore")
def database_restore(
    payload: DatabaseRestoreIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    try:
        data = json.loads(_sanitize_nonstandard_json(payload.json_data))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Backup JSON düzgün oxunmadı: {exc}")
    if not _acquire_restore_slot(tenant.id):
        raise HTTPException(status_code=409, detail="Bu tenant üçün hazırda bərpa prosesi artıq gedir. Zəhmət olmasa tamamlanmasını gözləyin.")
    restore_run_id = secrets.token_hex(8)
    started_at = time.perf_counter()
    selected, unsupported_selected = _normalize_restore_tables(payload.selected_tables)
    total_tables = len([table for table in DATABASE_RESTORE_TABLES if table in selected])
    _set_restore_status(
        tenant.id,
        {
            "active": True,
            "success": None,
            "restore_run_id": restore_run_id,
            "phase": "started",
            "message": "Bərpa prosesi başladı",
            "processed_tables": 0,
            "total_tables": total_tables,
            "current_table": None,
            "warnings_count": 0,
            "started_at": datetime.utcnow().isoformat(),
        },
    )
    try:
        expected_counts: dict[str, int] = {}
        processed_tables = 0
        report = {
            "success": True,
            "restore_run_id": restore_run_id,
            "restored_tables": [],
            "restored_rows": 0,
            "skipped_tables": [],
            "rejected_rows": 0,
            "rejected_samples": [],
            "warnings": [],
            "verification": {},
            "dependency_verification": {},
            "duration_ms": 0,
        }
        if data.get("_tenant_id") and str(data.get("_tenant_id")) != str(tenant.id):
            report["warnings"].append("Backup fərqli tenant üçün yaradılıb; məlumatlar cari tenant-a bərpa olundu.")
        for table in unsupported_selected:
            report["warnings"].append(f"'{table}' hazırda server bərpasında dəstəklənmir və ötürüldü.")

        def reject(table: str, reason: str, row_index: int, row: dict):
            report["rejected_rows"] += 1
            if len(report["rejected_samples"]) < 30:
                report["rejected_samples"].append({"table": table, "reason": reason, "row_index": row_index, "row": row})

        def normalize_user_role(raw_role: str | None) -> str:
            role = str(raw_role or "staff").strip().lower()
            role_map = {
                "cashier": "staff",
                "waiter": "staff",
                "server": "staff",
                "owner": "admin",
            }
            normalized = role_map.get(role, role or "staff")
            is_platform_tenant = str(tenant.slug or "").strip().lower() == str(app_settings.platform_tenant_slug or "").strip().lower()
            caller_is_super_admin = str(user.role or "").strip().lower() == "super_admin"
            allowed_roles = {"staff", "manager", "admin", "kitchen", "finance_admin"}
            if is_platform_tenant and caller_is_super_admin:
                allowed_roles.add("super_admin")
            if normalized == "super_admin" and "super_admin" not in allowed_roles:
                return "admin"
            return normalized if normalized in allowed_roles else "staff"

        def normalize_restored_password(value) -> str:
            raw = str(value or "").strip()
            if not raw:
                return ""
            if raw.startswith("$2a$") or raw.startswith("$2b$") or raw.startswith("$2y$"):
                return raw
            return hash_password(raw)

        table_map = {
            "menu_items": MenuItem,
            "menu": MenuItem,
            "tables": Table,
            "inventory": InventoryItem,
            "ingredients": InventoryItem,
            "customers": Customer,
            "customer_consents": CustomerConsent,
            "recipes": Recipe,
            "happy_hours": HappyHour,
            "shift_handovers": ShiftHandover,
            "notifications": Notification,
            "logs": AuditLog,
        }
        restore_handlers = _build_restore_handler_registry(
            generic_table_map=table_map,
            restore_users="users",
            restore_settings="settings",
            restore_business_profile="business_profile",
            restore_sales="sales",
            restore_finance="finance",
            restore_kitchen_orders="kitchen_orders",
        )

        for table in DATABASE_RESTORE_TABLES:
            if table not in selected:
                continue
            rows, source = _resolve_restore_rows(data, table)
            _set_restore_status(
                tenant.id,
                {
                    "active": True,
                    "success": None,
                    "restore_run_id": restore_run_id,
                    "phase": "restoring",
                    "message": f"'{table}' cədvəli bərpa olunur",
                    "processed_tables": processed_tables,
                    "total_tables": total_tables,
                    "current_table": table,
                    "warnings_count": len(report["warnings"]),
                },
            )
            handler = restore_handlers.get(table)
            if rows is None and handler not in {"settings", "business_profile", "sales", "finance", "kitchen_orders"}:
                report["skipped_tables"].append(table)
                processed_tables += 1
                continue
            if source and source != table:
                report["warnings"].append(f"'{table}' cədvəli '{source}' bölməsindən bərpa olundu.")

            if handler == "users" and rows is not None:
                restored_count, missing_password_warning = _restore_user_rows(
                    db,
                    tenant_id=tenant.id,
                    rows=rows,
                    default_username=user.username,
                    normalize_role=normalize_user_role,
                    normalize_password_hash=normalize_restored_password,
                    hash_password=hash_password,
                    parse_dt=_parse_dt,
                    reject_row=lambda message, idx, raw: reject("users", message, idx, raw),
                )
                if missing_password_warning and not any("İstifadəçi şifrələri backup-a daxil edilmir" in warning for warning in report["warnings"]):
                    report["warnings"].append("İstifadəçi şifrələri backup-a daxil edilmir; bərpa olunan istifadəçilər üçün şifrə yenilənməlidir.")
                report["restored_tables"].append("users")
                report["restored_rows"] += restored_count
                expected_counts["users"] = restored_count
                processed_tables += 1
                continue

            if isinstance(handler, tuple) and handler[0] == "generic" and rows is not None:
                restored_count = _restore_generic_model_rows(
                    db,
                    model=handler[1],
                    tenant_id=tenant.id,
                    rows=rows,
                    parse_dt=_parse_dt,
                    parse_decimal=_parse_decimal,
                    reject_row=lambda message, idx, raw: reject(table, message, idx, raw),
                )
                report["restored_tables"].append(table)
                report["restored_rows"] += restored_count
                expected_counts[table] = restored_count
                processed_tables += 1
                continue

            if handler == "settings":
                settings_rows = _extract_settings_rows(data, tenant.id)
                restored_count = _restore_settings_rows(db, tenant_id=tenant.id, rows=settings_rows)
                report["restored_tables"].append(table)
                report["restored_rows"] += restored_count
                expected_counts[table] = restored_count
                processed_tables += 1
                continue

            if handler == "business_profile":
                profile_rows = data.get("business_profile")
                if not isinstance(profile_rows, list) or not profile_rows:
                    report["skipped_tables"].append(table)
                    processed_tables += 1
                    continue
                restored_count = _restore_business_profile_rows(
                    db,
                    tenant_id=tenant.id,
                    rows=profile_rows,
                    reject_row=lambda message, idx, raw: reject(table, message, idx, raw),
                )
                report["restored_tables"].append(table)
                report["restored_rows"] += restored_count
                expected_counts[table] = restored_count
                processed_tables += 1
                continue

            if handler == "sales":
                sale_rows = rows
                if not isinstance(sale_rows, list):
                    report["skipped_tables"].append(table)
                    processed_tables += 1
                    continue
                restored_count = _restore_sales_rows(
                    db,
                    tenant_id=tenant.id,
                    rows=sale_rows,
                    default_cashier=user.username,
                    parse_dt=_parse_dt,
                    parse_decimal=_parse_decimal,
                    reject_row=lambda message, idx, raw: reject(table, message, idx, raw),
                )
                report["restored_tables"].append(table)
                report["restored_rows"] += restored_count
                expected_counts[table] = restored_count
                processed_tables += 1
                continue

            if handler == "finance":
                finance_rows = rows
                if not isinstance(finance_rows, list):
                    report["skipped_tables"].append(table)
                    processed_tables += 1
                    continue
                db.query(FinanceEntry).filter(FinanceEntry.tenant_id == tenant.id).delete(synchronize_session=False)
                restored_count = _restore_legacy_finance_rows(
                    db,
                    tenant_id=tenant.id,
                    rows=finance_rows,
                    default_username=user.username,
                    parse_dt=_parse_dt,
                    parse_decimal=_parse_decimal,
                    reject_row=lambda message, idx, raw: reject(table, message, idx, raw),
                )
                report["restored_tables"].append(table)
                report["restored_rows"] += restored_count
                expected_counts[table] = restored_count
                processed_tables += 1
                continue

            if handler == "kitchen_orders":
                kitchen_rows = rows
                if not isinstance(kitchen_rows, list):
                    report["skipped_tables"].append(table)
                    processed_tables += 1
                    continue
                restored_count = _restore_kitchen_order_rows(
                    db,
                    tenant_id=tenant.id,
                    rows=kitchen_rows,
                    parse_dt=_parse_dt,
                    reject_row=lambda message, idx, raw: reject(table, message, idx, raw),
                )
                report["restored_tables"].append(table)
                report["restored_rows"] += restored_count
                expected_counts[table] = restored_count
                processed_tables += 1
                continue

        verification_models = {
            "users": User,
            "menu_items": MenuItem,
            "menu": MenuItem,
            "tables": Table,
            "inventory": InventoryItem,
            "ingredients": InventoryItem,
            "customers": Customer,
            "customer_consents": CustomerConsent,
            "recipes": Recipe,
            "happy_hours": HappyHour,
            "shift_handovers": ShiftHandover,
            "notifications": Notification,
            "logs": AuditLog,
            "settings": Setting,
            "business_profile": BusinessProfile,
            "sales": Sale,
            "finance": FinanceEntry,
            "kitchen_orders": KitchenOrder,
        }
        validation_specs = {
            "users": {
                "required_fields": ["username", "password_hash", "role"],
            },
            "menu_items": {
                "required_fields": ["item_name", "category"],
                "nonnegative_fields": ["price"],
            },
            "menu": {
                "required_fields": ["item_name", "category"],
                "nonnegative_fields": ["price"],
            },
            "tables": {
                "required_fields": ["label", "status"],
                "nonnegative_fields": ["capacity", "guest_count", "deposit_amount", "total"],
                "json_fields": {"items_json": "list"},
            },
            "inventory": {
                "required_fields": ["name", "unit"],
                "nonnegative_fields": ["unit_cost", "min_limit"],
            },
            "customers": {
                "required_fields": ["card_id", "secret_token", "type"],
                "nonnegative_fields": ["stars", "discount_percent"],
            },
            "recipes": {
                "required_fields": ["menu_item_name", "ingredient_name"],
                "nonnegative_fields": ["quantity_required"],
            },
            "settings": {
                "required_fields": ["key"],
            },
            "business_profile": {
                "required_fields": ["company_name"],
            },
            "sales": {
                "required_fields": ["cashier", "payment_method", "status"],
                "nonnegative_fields": ["total", "discount_amount", "cogs"],
                "json_fields": {"items_json": "list"},
            },
            "finance": {
                "required_fields": ["type", "category", "source", "created_by"],
                "nonnegative_fields": ["amount"],
                "allowed_values": {
                    "type": {"in", "out"},
                    "source": {"cash", "card", "safe", "debt", "deposit", "investor", "legacy_investor_expense"},
                },
            },
            "kitchen_orders": {
                "required_fields": ["status", "priority"],
                "json_fields": {"items_json": "list"},
                "allowed_values": {
                    "status": {"NEW", "SENT", "PREPARING", "READY", "DONE", "COMPLETED", "CANCELLED", "VOID_REQUESTED"},
                    "priority": {"LOW", "NORMAL", "HIGH", "URGENT"},
                },
            },
        }
        verification, verification_warnings, verification_success = _verify_restored_tables(
            db,
            tenant_id=tenant.id,
            expected_counts=expected_counts,
            verification_models=verification_models,
            validation_specs=validation_specs,
        )
        report["verification"] = verification
        if not verification_success:
            report["success"] = False
        report["warnings"].extend(verification_warnings)
        dependency_verification, dependency_warnings, dependency_success = _verify_restore_dependencies(
            db,
            tenant_id=tenant.id,
            verification_models=verification_models,
            restored_tables=set(report["restored_tables"]),
        )
        report["dependency_verification"] = dependency_verification
        if not dependency_success:
            report["success"] = False
        report["warnings"].extend(dependency_warnings)

        report["duration_ms"] = int((time.perf_counter() - started_at) * 1000)
        _append_restore_audit(
            db,
            tenant_id=tenant.id,
            username=user.username,
            action="DATABASE_RESTORE_COMPLETED",
            restore_run_id=restore_run_id,
            details={
                "duration_ms": report["duration_ms"],
                "restored_tables": report["restored_tables"],
                "restored_rows": report["restored_rows"],
                "rejected_rows": report["rejected_rows"],
                "warnings_count": len(report["warnings"]),
            },
        )
        _set_restore_status(
            tenant.id,
            {
                "active": False,
                "success": bool(report["success"]),
                "restore_run_id": restore_run_id,
                "phase": "completed" if report["success"] else "completed_with_warnings",
                "message": "Bərpa tamamlandı",
                "processed_tables": processed_tables,
                "total_tables": total_tables,
                "current_table": None,
                "warnings_count": len(report["warnings"]),
                "duration_ms": report["duration_ms"],
                "restored_rows": report["restored_rows"],
                "rejected_rows": report["rejected_rows"],
            },
        )
        db.commit()
        return report
    except HTTPException:
        db.rollback()
        try:
            _append_restore_audit(
                db,
                tenant_id=tenant.id,
                username=user.username,
                action="DATABASE_RESTORE_FAILED",
                restore_run_id=restore_run_id,
                details={
                    "duration_ms": int((time.perf_counter() - started_at) * 1000),
                    "reason": "HTTPException",
                },
            )
            db.commit()
        except Exception:
            db.rollback()
        _set_restore_status(
            tenant.id,
            {
                "active": False,
                "success": False,
                "restore_run_id": restore_run_id,
                "phase": "failed",
                "message": "Bərpa dayandırıldı",
            },
        )
        raise
    except Exception as exc:
        db.rollback()
        try:
            _append_restore_audit(
                db,
                tenant_id=tenant.id,
                username=user.username,
                action="DATABASE_RESTORE_FAILED",
                restore_run_id=restore_run_id,
                details={
                    "duration_ms": int((time.perf_counter() - started_at) * 1000),
                    "reason": str(exc),
                },
            )
            db.commit()
        except Exception:
            db.rollback()
        _set_restore_status(
            tenant.id,
            {
                "active": False,
                "success": False,
                "restore_run_id": restore_run_id,
                "phase": "failed",
                "message": f"Bərpa xətası: {exc}",
            },
        )
        raise HTTPException(status_code=500, detail=f"Database restore failed: {exc}")
    finally:
        _release_restore_slot(tenant.id)


@router.patch("/settings/gemini-key")
def update_gemini_key(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    _set_setting_value(db, tenant.id, "gemini_api_key", str(payload.get("api_key") or ""))
    ai_cfg_raw = payload.get("ai_config") if isinstance(payload, dict) else None
    ai_cfg = ai_cfg_raw if isinstance(ai_cfg_raw, dict) else {}
    _set_setting_value(
        db,
        tenant.id,
        "ai_config",
        {
            "provider": str(ai_cfg.get("provider") or "unknown"),
            "model": str(ai_cfg.get("model") or "auto"),
            "autodetected": bool(ai_cfg.get("autodetected", True)),
            "ollama_freeapi_enabled": bool(ai_cfg.get("ollama_freeapi_enabled", False)),
            "updated_at": _utcnow().isoformat(),
        },
    )
    db.commit()
    return {"success": True}


@router.patch("/settings/qr-settings")
def update_qr_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    base_url = str(payload.get("base_url") or "").strip()
    _set_setting_value(db, tenant.id, "qr_settings", {"base_url": base_url})
    db.commit()
    return {"success": True}


@router.patch("/settings/qr-menu")
def update_qr_menu_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    current = _setting_value(
        db,
        tenant.id,
        "qr_menu_settings",
        {
            "enabled": True,
            "hero_title": "QR Menu",
            "hero_subtitle": "Telefonunuzdan menyuya baxın",
            "show_prices": True,
            "show_images": True,
            "show_descriptions": True,
            "poster_title": "Menyuya baxmaq üçün skan et",
            "poster_subtitle": "Telefon kameranızı QR üzərinə yönəldin",
            "background_color": "#0f0f0f",
            "surface_color": "#1a1a1a",
            "text_color": "#ffffff",
            "primary_color": "#facc15",
            "accent_color": "#facc15",
            "hero_image_url": "",
            "poster_image_url": "",
            "poster_background_color": "#facc15",
            "logo_shape": "rounded",
            "font_family": "",
            "custom_font_url": "",
            "theme_preset": "dark",
            "layout_preset": "classic",
        },
    )
    cleaned = {
        "enabled": bool(payload.get("enabled", current.get("enabled", True))),
        "hero_title": str(payload.get("hero_title") or current.get("hero_title") or "QR Menu").strip() or "QR Menu",
        "hero_subtitle": str(payload.get("hero_subtitle") or current.get("hero_subtitle") or "Telefonunuzdan menyuya baxın").strip() or "Telefonunuzdan menyuya baxın",
        "show_prices": bool(payload.get("show_prices", current.get("show_prices", True))),
        "show_images": bool(payload.get("show_images", current.get("show_images", True))),
        "show_descriptions": bool(payload.get("show_descriptions", current.get("show_descriptions", True))),
        "poster_title": str(payload.get("poster_title") or current.get("poster_title") or "Menyuya baxmaq üçün skan et").strip() or "Menyuya baxmaq üçün skan et",
        "poster_subtitle": str(payload.get("poster_subtitle") or current.get("poster_subtitle") or "Telefon kameranızı QR üzərinə yönəldin").strip() or "Telefon kameranızı QR üzərinə yönəldin",
        "background_color": str(payload.get("background_color") or current.get("background_color") or "#0f0f0f").strip() or "#0f0f0f",
        "surface_color": str(payload.get("surface_color") or current.get("surface_color") or "#1a1a1a").strip() or "#1a1a1a",
        "text_color": str(payload.get("text_color") or current.get("text_color") or "#ffffff").strip() or "#ffffff",
        "primary_color": str(payload.get("primary_color") or current.get("primary_color") or "#facc15").strip() or "#facc15",
        "accent_color": str(payload.get("accent_color") or current.get("accent_color") or "#facc15").strip() or "#facc15",
        "hero_image_url": _normalize_image_url(payload.get("hero_image_url") if "hero_image_url" in payload else current.get("hero_image_url") or ""),
        "poster_image_url": _normalize_image_url(payload.get("poster_image_url") if "poster_image_url" in payload else current.get("poster_image_url") or ""),
        "poster_background_color": str(payload.get("poster_background_color") or current.get("poster_background_color") or "#facc15").strip() or "#facc15",
        "logo_shape": str(payload.get("logo_shape") or current.get("logo_shape") or "rounded").strip() or "rounded",
        "font_family": str(payload.get("font_family") if "font_family" in payload else current.get("font_family") or "").strip(),
        "custom_font_url": str(payload.get("custom_font_url") if "custom_font_url" in payload else current.get("custom_font_url") or "").strip(),
        "theme_preset": str(payload.get("theme_preset") or current.get("theme_preset") or "dark").strip() or "dark",
        "layout_preset": str(payload.get("layout_preset") or current.get("layout_preset") or "classic").strip() or "classic",
    }
    _set_setting_value(db, tenant.id, "qr_menu_settings", cleaned)
    db.commit()
    return {"success": True}


@router.patch("/settings/feedback")
def update_feedback_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    current = _setting_value(db, tenant.id, "feedback_settings", DEFAULT_FEEDBACK_SETTINGS)
    if not isinstance(current, dict):
        current = {}
    merged = {**DEFAULT_FEEDBACK_SETTINGS, **current, **(payload or {})}

    cleaned = {
        "enabled": bool(merged.get("enabled", True)),
        "promo_enabled": bool(merged.get("promo_enabled", True)),
        "coupon_percent": max(1, min(100, int(merged.get("coupon_percent", 5) or 5))),
        "portal_url": str(merged.get("portal_url") or "").strip(),
        "google_review_url": str(merged.get("google_review_url") or "").strip(),
        "receipt_button_text_az": str(merged.get("receipt_button_text_az") or "Rəy bildirin").strip() or "Rəy bildirin",
        "receipt_button_text_ru": str(merged.get("receipt_button_text_ru") or "Оставить отзыв").strip() or "Оставить отзыв",
        "receipt_button_text_en": str(merged.get("receipt_button_text_en") or "Leave feedback").strip() or "Leave feedback",
        "receipt_qr_prompt_az": str(merged.get("receipt_qr_prompt_az") or DEFAULT_FEEDBACK_SETTINGS["receipt_qr_prompt_az"]).strip() or DEFAULT_FEEDBACK_SETTINGS["receipt_qr_prompt_az"],
        "receipt_qr_prompt_ru": str(merged.get("receipt_qr_prompt_ru") or DEFAULT_FEEDBACK_SETTINGS["receipt_qr_prompt_ru"]).strip() or DEFAULT_FEEDBACK_SETTINGS["receipt_qr_prompt_ru"],
        "receipt_qr_prompt_en": str(merged.get("receipt_qr_prompt_en") or DEFAULT_FEEDBACK_SETTINGS["receipt_qr_prompt_en"]).strip() or DEFAULT_FEEDBACK_SETTINGS["receipt_qr_prompt_en"],
        "thank_you_text_az": str(merged.get("thank_you_text_az") or DEFAULT_FEEDBACK_SETTINGS["thank_you_text_az"]).strip() or DEFAULT_FEEDBACK_SETTINGS["thank_you_text_az"],
        "thank_you_text_ru": str(merged.get("thank_you_text_ru") or DEFAULT_FEEDBACK_SETTINGS["thank_you_text_ru"]).strip() or DEFAULT_FEEDBACK_SETTINGS["thank_you_text_ru"],
        "thank_you_text_en": str(merged.get("thank_you_text_en") or DEFAULT_FEEDBACK_SETTINGS["thank_you_text_en"]).strip() or DEFAULT_FEEDBACK_SETTINGS["thank_you_text_en"],
        "bg_gradient": str(merged.get("bg_gradient") or DEFAULT_FEEDBACK_SETTINGS["bg_gradient"]).strip(),
        "primary_color": str(merged.get("primary_color") or DEFAULT_FEEDBACK_SETTINGS["primary_color"]).strip(),
        "accent_color": str(merged.get("accent_color") or DEFAULT_FEEDBACK_SETTINGS["accent_color"]).strip(),
        "emoji_icon": str(merged.get("emoji_icon") or DEFAULT_FEEDBACK_SETTINGS["emoji_icon"]).strip(),
        "preset_tags": [str(x).strip() for x in (merged.get("preset_tags") or DEFAULT_FEEDBACK_SETTINGS["preset_tags"]) if str(x).strip()],
        "min_stars_for_google_review": max(1, min(5, int(merged.get("min_stars_for_google_review", 4)))),
        "required_comment_threshold": max(1, min(5, int(merged.get("required_comment_threshold", 3)))),
        "custom_heading_az": str(merged.get("custom_heading_az") or DEFAULT_FEEDBACK_SETTINGS["custom_heading_az"]).strip(),
        "custom_heading_ru": str(merged.get("custom_heading_ru") or DEFAULT_FEEDBACK_SETTINGS["custom_heading_ru"]).strip(),
        "custom_heading_en": str(merged.get("custom_heading_en") or DEFAULT_FEEDBACK_SETTINGS["custom_heading_en"]).strip(),
        "custom_subheading_az": str(merged.get("custom_subheading_az") or DEFAULT_FEEDBACK_SETTINGS["custom_subheading_az"]).strip(),
        "custom_subheading_ru": str(merged.get("custom_subheading_ru") or DEFAULT_FEEDBACK_SETTINGS["custom_subheading_ru"]).strip(),
        "custom_subheading_en": str(merged.get("custom_subheading_en") or DEFAULT_FEEDBACK_SETTINGS["custom_subheading_en"]).strip(),
    }
    _set_setting_value(db, tenant.id, "feedback_settings", cleaned)
    db.commit()
    return {"success": True, "feedback_settings": cleaned}


@router.patch("/settings/bank-commission")
def update_bank_commission(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    current = _setting_value(db, tenant.id, "bank_commission", {"min_amount": 0.10, "percent": 1.5, "card_sale_percent": 2, "card_transfer_percent": 0.5})
    merged = {
        **current,
        **payload,
    }
    _set_setting_value(db, tenant.id, "bank_commission", merged)
    db.commit()
    return {"success": True}


@router.patch("/settings/finance-policy")
def update_finance_policy(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    current = _setting_value(db, tenant.id, "finance_policy", DEFAULT_FINANCE_POLICY)
    if not isinstance(current, dict):
        current = {}
    roles = payload.get("approver_roles", current.get("approver_roles", DEFAULT_FINANCE_POLICY["approver_roles"]))
    if isinstance(roles, str):
        roles = [part.strip() for part in roles.split(",") if part.strip()]
    if not isinstance(roles, list) or not roles:
        roles = DEFAULT_FINANCE_POLICY["approver_roles"]
    cleaned = {
        **DEFAULT_FINANCE_POLICY,
        **current,
        "large_transfer_threshold_azn": max(0, float(payload.get("large_transfer_threshold_azn", current.get("large_transfer_threshold_azn", 500)) or 0)),
        "investor_repayment_requires_approval": bool(payload.get("investor_repayment_requires_approval", current.get("investor_repayment_requires_approval", True))),
        "cash_adjustment_requires_approval": bool(payload.get("cash_adjustment_requires_approval", current.get("cash_adjustment_requires_approval", True))),
        "reversal_requires_approval": bool(payload.get("reversal_requires_approval", current.get("reversal_requires_approval", True))),
        "reconciliation_adjustment_requires_approval": bool(payload.get("reconciliation_adjustment_requires_approval", current.get("reconciliation_adjustment_requires_approval", True))),
        "legacy_wallet_sync_enabled": bool(payload.get("legacy_wallet_sync_enabled", current.get("legacy_wallet_sync_enabled", False))),
        "reconciliation_variance_alert_azn": max(0, float(payload.get("reconciliation_variance_alert_azn", current.get("reconciliation_variance_alert_azn", 0.01)) or 0)),
        "negative_balance_alert_azn": max(0, float(payload.get("negative_balance_alert_azn", current.get("negative_balance_alert_azn", 0)) or 0)),
        "approver_roles": [str(role).strip().lower() for role in roles if str(role).strip()],
    }
    _set_setting_value(db, tenant.id, "finance_policy", cleaned)
    db.commit()
    return {"success": True, "finance_policy": cleaned}


@router.get("/settings/landing/studio")
def get_landing_studio_settings(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    published = _normalize_landing_settings(_setting_value(db, tenant.id, "landing_settings", DEFAULT_LANDING_SETTINGS))
    draft = _normalize_landing_settings(_setting_value(db, tenant.id, "landing_settings_draft", published))
    return {
        "published": published,
        "draft": draft,
    }


@router.patch("/settings/landing")
def update_landing_settings(
    payload: dict,
    mode: str = Query("published"),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    key = "landing_settings_draft" if str(mode).lower() == "draft" else "landing_settings"
    current = _setting_value(db, tenant.id, key, DEFAULT_LANDING_SETTINGS)
    merged = _normalize_landing_settings({**current, **payload})
    _set_setting_value(db, tenant.id, key, merged)
    db.commit()
    return {"success": True}


@router.post("/settings/landing/publish")
def publish_landing_settings(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    draft = _normalize_landing_settings(_setting_value(db, tenant.id, "landing_settings_draft", DEFAULT_LANDING_SETTINGS))
    _set_setting_value(db, tenant.id, "landing_settings", draft)
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="LANDING_SETTINGS_PUBLISHED",
            details=json.dumps({"published_at": datetime.utcnow().isoformat()}, ensure_ascii=False),
        )
    )
    db.commit()
    return {"success": True}


@router.get("/public/landing-settings")
def get_public_landing_settings(db: Session = Depends(get_db)):
    platform_tenant = (
        db.query(Tenant)
        .filter(Tenant.slug == app_settings.platform_tenant_slug)
        .first()
    )
    if not platform_tenant:
        return DEFAULT_LANDING_SETTINGS
    value = _setting_value(db, platform_tenant.id, "landing_settings", DEFAULT_LANDING_SETTINGS)
    return _normalize_landing_settings(value)


# --- Customer App settings ------------------------------------------------------
# P0.1: Bu endpoint əvvəllər gələn payload-dan sıfırdan yeni dict qururdu, yəni
# panelin göndərmədiyi hər açar (tiers, birthday_enabled, onesignal_app_id) hər
# save-də silinirdi. Artıq mövcud dəyər oxunur, payload onun üzərinə merge olunur
# və nəticə normalizasiya edilir — `settings/landing` endpointi ilə eyni model.

DEFAULT_CUSTOMER_APP_SETTINGS: dict = {
    "enabled": True,
    "program_mode": "points",
    "layout_preset": "rewards",
    "registration_mode": "full",
    "consent_text": "Mən loyallıq proqramına qoşulmağa və şəxsi reward hesabımın yaradılmasına razıyam.",
    "join_customer_type": "golden",
    "join_discount_percent": 5.0,
    "app_name": "Loyalty Club",
    "hero_title": "Xoş gəldiniz",
    "hero_subtitle": "Bonuslarınızı, kampaniyaları və reward-ları bir yerdə izləyin.",
    "hero_image_url": "",
    "background_image_url": "",
    "background_color": "#0b1220",
    "points_label": "Ulduz",
    "reward_name": "Reward",
    "reward_threshold": 10,
    "reward_description": "10 ulduza 1 pulsuz içki",
    "reward_card_style": "rounded",
    "cashback_percent": 5.0,
    "primary_color": "#facc15",
    "accent_color": "#22d3ee",
    "show_qr_card": True,
    "show_wallet": True,
    "ai_barista_enabled": False,
    "ai_falci_enabled": False,
    "show_campaigns": True,
    "show_history": True,
    "show_notifications": True,
    "campaigns_require_online": False,
    "campaign_activation_minutes": 15,
    "birthday_enabled": False,
    # P0.2 — `birthday_bonus_points` kanonikdir; `birthday_bonus_stars` yalnız köhnə
    # oxucular (scheduler-in əvvəlki versiyası) üçün saxlanılan güzgüdür, eyni dəyər.
    "birthday_bonus_stars": 10,
    "earn_rate_per_azn": 2.0,
    "min_purchase_for_earn": 0.0,
    "birthday_bonus_points": 10,
    "first_purchase_bonus": 5,
    "double_points_days": [],
    # P1.1 — qazanma keçidləri. Hamısı **sönülü/köhnə davranış** ilə başlayır,
    # çünki yuxarıdaki `earn_rate_per_azn=2.0` / `first_purchase_bonus=5` və
    # `DEFAULT_TIERS`-dəki `gold.multiplier=1.5` artıq mövcud tenant-ların
    # blobunda oturur — qapısız qoşulsa hər tenant xəbərsiz dəyişərdi.
    "earn_basis": DEFAULT_EARN_BASIS,
    "first_purchase_bonus_enabled": False,
    "tier_multiplier_enabled": False,
    "onesignal_app_id": "",
}

# `tiers` defaultu DEFAULT_TIERS-dən gəlir (bu fayl daha aşağıda təyin edir), ona
# görə yuxarıdaki literal-a qoyulmur — normalizer içində çağırış vaxtı oxunur.
# `rewards` (P1.3) də literal-da deyil: defaultu boş siyahıdır və `d[...]` axtarışları
# skalyar qalsın deyə siyahı açarları allow-list-ə əl ilə əlavə olunur.
CUSTOMER_APP_SETTING_KEYS: frozenset = frozenset({*DEFAULT_CUSTOMER_APP_SETTINGS, "tiers", "rewards"})

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")


def _norm_hex_color(value, fallback: str) -> str:
    """Rəng dəyərləri müştəri tətbiqində inline style-a düşür — yalnız hex qəbul edirik."""
    candidate = str(value or "").strip()
    return candidate if _HEX_COLOR_RE.match(candidate) else fallback


def _norm_choice(value, allowed: set[str], fallback: str) -> str:
    candidate = str(value or "").strip().lower()
    return candidate if candidate in allowed else fallback


def _norm_text(value, fallback: str, limit: int = 500) -> str:
    candidate = str(value or "").strip()
    return candidate[:limit] if candidate else fallback


def _norm_int(value, fallback: int, minimum: int = 0, maximum: int | None = None) -> int:
    """0 qanuni dəyərdir (bonus söndürmək üçün) — ona görə `x or default` işlədilmir."""
    if value is None or (isinstance(value, str) and not value.strip()) or isinstance(value, bool):
        parsed = int(fallback)
    else:
        try:
            parsed = int(float(value))
        except (TypeError, ValueError):
            parsed = int(fallback)
    if parsed < minimum:
        parsed = max(minimum, int(fallback)) if minimum > 0 else minimum
    return min(parsed, maximum) if maximum is not None else parsed


def _norm_float(value, fallback: float, minimum: float = 0.0, maximum: float | None = None) -> float:
    if value is None or (isinstance(value, str) and not value.strip()) or isinstance(value, bool):
        parsed = float(fallback)
    else:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            parsed = float(fallback)
    if parsed != parsed or parsed in (float("inf"), float("-inf")):  # NaN / inf
        parsed = float(fallback)
    if parsed < minimum:
        parsed = max(minimum, float(fallback)) if minimum > 0 else minimum
    return round(min(parsed, maximum) if maximum is not None else parsed, 4)


def _default_customer_app_tiers() -> list[dict]:
    """Dərin kopya — `label` dict-i paylaşılsa, çağıran tərəf modul defaultunu dəyişə bilər."""
    return [{**t, "label": dict(t["label"])} for t in DEFAULT_TIERS]


def _norm_customer_app_tiers(value) -> list[dict]:
    """Tier nərdivanı — indi yazıla bilir (əvvəl PATCH-də tamamilə itirdi)."""
    rows = value if isinstance(value, list) else None
    if not rows:
        return _default_customer_app_tiers()
    cleaned: list[dict] = []
    for row in rows[:MAX_CUSTOMER_APP_TIERS]:
        if not isinstance(row, dict):
            continue
        key = re.sub(r"[^a-z0-9_]", "", str(row.get("key") or "").strip().lower())[:32]
        if not key:
            continue
        raw_label = row.get("label")
        if isinstance(raw_label, dict):
            label = {
                "az": _norm_text(raw_label.get("az"), key, 60),
                "ru": _norm_text(raw_label.get("ru"), _norm_text(raw_label.get("az"), key, 60), 60),
                "en": _norm_text(raw_label.get("en"), _norm_text(raw_label.get("az"), key, 60), 60),
            }
        else:
            single = _norm_text(raw_label, key, 60)
            label = {"az": single, "ru": single, "en": single}
        cleaned.append(
            {
                "key": key,
                "label": label,
                "threshold": _norm_int(row.get("threshold"), 0, minimum=0, maximum=1_000_000),
                "color": _norm_hex_color(row.get("color"), FALLBACK_TIER_COLOR),
                # Hədd `loyalty_accrual.MAX_TIER_MULTIPLIER`-dən gəlir, sərt `10.0` deyil:
                # normalizer, `_compute_tier` və accrual eyni həddi işlətməlidir, yoxsa
                # ayar 25-i saxlayır, panel 25 göstərir, kassa 10 sayır.
                "multiplier": _norm_float(row.get("multiplier"), 1.0, minimum=0.0, maximum=MAX_TIER_MULTIPLIER),
                "discount_percent": _norm_float(row.get("discount_percent"), 0.0, minimum=0.0, maximum=100.0),
            }
        )
    if not cleaned:
        return _default_customer_app_tiers()
    cleaned.sort(key=lambda t: t["threshold"])
    # Ən aşağı pillə həmişə 0-dan başlamalıdır, yoxsa yeni müştəri tier-siz qalır.
    cleaned[0]["threshold"] = 0
    return cleaned


def _tier_threshold(row) -> int:
    """Bir tier sətrinin həddi — **yazma və oxuma üçün eyni qayda**.

    Niyə ayrı funksiya: hədd beş yerdə oxunur (`_norm_customer_app_tiers`,
    `_compute_tier`-in sıralaması, müqayisəsi, `current_threshold`,
    `next_threshold`) və hər biri öz variantını yazanda nərdivan iki rejimdə
    fərqli sıralanırdı. JS güzgüsü: `crm.ts::computeTier`-dəki `threshold()`
    köməkçisi və `loyalty.ts::findTierMultiplier` — ikisi də
    `Math.max(0, Math.trunc(Number(x)))` edir.
    """
    return _norm_int((row or {}).get("threshold"), 0, minimum=0, maximum=1_000_000)


# --- P1.3 — hədiyyə kataloqu ----------------------------------------------------
# Əvvəl "hədiyyə" tək bir ad + hədd idi (`reward_name` + `reward_threshold`), yəni
# tenant yalnız BİR hədiyyə təyin edə bilirdi və müştəri tətbiqi sintetik bir sətir
# (`id: "default-reward"`) alırdı. Kataloq bunu sıraya çevirir.
#
# Nərdivandan (`tiers`) qəsdən İKİ fərqi var:
#   1. **Boş massiv defaultla əvəz olunmur.** Nərdivan üçün "pillə yoxdur" mənasız
#      haldır (müştəri tier-siz qalır), hədiyyə üçün tam qanunidir: kataloq boş
#      olanda köhnə tək hədiyyə işləyir. Yəni panel `rewards: []` göndərə **bilər**,
#      `tiers: []` göndərə **bilmir** (o, nərdivanı defaulta sıfırlayır).
#   2. **Təkrar `id` səssizcə atılır** (ilk sətir qalır). Nərdivanda təkrar açar
#      yalnız görüntü problemidir; burada claim `id` ilə tapılır — iki sətir eyni
#      id ilə qalsa müştəri 5 xallıq hədiyyəyə basıb 50 xal ödəyə bilər.
MAX_CUSTOMER_APP_REWARDS: int = 20
MAX_REWARD_POINTS_COST: int = 1_000_000
MAX_REWARD_STOCK_LIMIT: int = 1_000_000

# Kataloq boş olanda müştəri tətbiqinə göndərilən köhnə sintetik sətrin id-si.
# `pos.py` və `crm.ts` bu sabiti tanıyır — dəyişsə köhnə claim-lər bağlantısız qalar.
LEGACY_REWARD_ID: str = "default-reward"

# Tier açarından fərqli olaraq defis qəbul edilir, çünki köhnə id `default-reward`-dur.
_REWARD_ID_RE = re.compile(r"[^a-z0-9_-]")


def _norm_reward_id(value) -> str:
    return _REWARD_ID_RE.sub("", str(value or "").strip().lower())[:32]


def _norm_i18n_text(value, fallback: str, limit: int) -> dict:
    """`{az, ru, en}` mətn — tier `label` qaydasının eynisi: ru/en boşdursa az-a düşür."""
    if isinstance(value, dict):
        az = _norm_text(value.get("az"), fallback, limit)
        return {
            "az": az,
            "ru": _norm_text(value.get("ru"), az, limit),
            "en": _norm_text(value.get("en"), az, limit),
        }
    single = _norm_text(value, fallback, limit)
    return {"az": single, "ru": single, "en": single}


def _norm_customer_app_rewards(value) -> list[dict]:
    """Hədiyyə kataloqu. Boş/xarab giriş → `[]` (kataloq yoxdur), default DEYİL."""
    rows = value if isinstance(value, list) else None
    if not rows:
        return []
    cleaned: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if len(cleaned) >= MAX_CUSTOMER_APP_REWARDS:
            break
        if not isinstance(row, dict):
            continue
        rid = _norm_reward_id(row.get("id"))
        if not rid or rid in seen:
            continue
        seen.add(rid)
        cleaned.append(
            {
                "id": rid,
                "title": _norm_i18n_text(row.get("title"), rid, 60),
                # Açıqlama boş qala bilər (fallback ""), ad qala bilməz (fallback id).
                "description": _norm_i18n_text(row.get("description"), "", 240),
                # `0`/mənfi → default 10 (1-ə DEYİL): `normalizeRewardThreshold` ilə
                # eyni qayda — 1 xallıq hədiyyə səhvən qoyulsa hər şey pulsuz olardı.
                "points_cost": _norm_int(
                    row.get("points_cost"),
                    DEFAULT_CUSTOMER_APP_SETTINGS["reward_threshold"],
                    1,
                    MAX_REWARD_POINTS_COST,
                ),
                # Menyu bağlantısı: boş sətir = "istənilən məhsul" (köhnə davranış).
                "menu_item_id": str(row.get("menu_item_id") or "").strip()[:64],
                # Açar yoxdursa aktiv sayılır; `None` açıq şəkildə "deaktiv"dir.
                "active": bool(row.get("active", True)),
                "stock_limit": _norm_int(row.get("stock_limit"), 0, 0, MAX_REWARD_STOCK_LIMIT),
            }
        )
    # Ucuzdan bahaya — müştəri tətbiqindəki nərdivan bu sıra ilə oxunur.
    cleaned.sort(key=lambda r: r["points_cost"])
    return cleaned


def _reward_catalog(app_settings: dict | None) -> list[dict]:
    """Effektiv hədiyyə kataloqu — **oxu yolunun tək mənbəyi**.

    Kataloq boş olanda köhnə tək hədiyyə (`reward_name` / `reward_threshold` /
    `reward_description`) bir sətir kimi qaytarılır, id-si `LEGACY_REWARD_ID`.
    Belə olanda müştəri tətbiqi və claim endpointi eyni kodu işlədir — əvvəl
    sintetik sətir `wallet` blokunun içində əl ilə yığılırdı və claim endpointi
    ayarları yenidən oxuyurdu, yəni iki yerdə iki fərqli qayda vardı.

    JS güzgüsü: `src/api/crm.ts::resolveRewardCatalog`.
    """
    settings = app_settings if isinstance(app_settings, dict) else {}
    rows = _norm_customer_app_rewards(settings.get("rewards"))
    if rows:
        return rows
    d = DEFAULT_CUSTOMER_APP_SETTINGS
    name = _norm_text(settings.get("reward_name"), d["reward_name"], 60)
    desc = _norm_text(settings.get("reward_description"), d["reward_description"], 240)
    return [
        {
            "id": LEGACY_REWARD_ID,
            "title": {"az": name, "ru": name, "en": name},
            "description": {"az": desc, "ru": desc, "en": desc},
            "points_cost": _norm_int(settings.get("reward_threshold"), d["reward_threshold"], 1, 1000),
            "menu_item_id": "",
            "active": True,
            "stock_limit": 0,
        }
    ]


def _reward_stock_used(db: Session, tenant_id: str, rows: list[dict]) -> dict[str, int]:
    """Stoku məhdud sətirlər üçün istifadə olunmuş say (PENDING + REDEEMED claim).

    Niyə stok qalığı ayar blobunda saxlanılmır: qalıq **dəyişən vəziyyətdir**, blob
    isə konfiqurasiyadır. Blobda saylayıcı olsaydı iki paralel claim eyni qalığı
    oxuyub ikisi də keçərdi (ayar PATCH-i satış tranzaksiyası ilə kilidlənmir).
    Claim sətirləri isə onsuz da tranzaksiyanın bir hissəsidir — tier-in
    saxlanılmaması ilə eyni prinsip (`_compute_tier` da oxu vaxtı hesablanır).

    Yalnız `stock_limit > 0` olan sətirlər sayılır: limitsiz sətir üçün sayğac
    lazım deyil, köhnə claim-lərin `reward_id`-si isə NULL-dur (kataloqsuz dövr)
    və onların limiti həmişə 0-dır.
    """
    limited = [str(r.get("id") or "") for r in rows if int(r.get("stock_limit") or 0) > 0]
    if not limited:
        return {}
    counts = (
        db.query(RewardClaim.reward_id, func.count(RewardClaim.id))
        .filter(
            RewardClaim.tenant_id == tenant_id,
            RewardClaim.reward_id.in_(limited),
            RewardClaim.status.in_(("PENDING", "REDEEMED")),
        )
        .group_by(RewardClaim.reward_id)
        .all()
    )
    return {str(rid): int(cnt or 0) for rid, cnt in counts}


def _reward_catalog_payload(
    rows: list[dict],
    *,
    spendable: int,
    stock_used: dict[str, int] | None = None,
    menu_names: dict[str, str] | None = None,
    lang: str = "az",
) -> list[dict]:
    """Kataloq → `wallet.rewards`. Yalnız aktiv sətirlər çıxır.

    `available_count` qaydası köhnə düsturun ümumiləşdirilmiş halıdır:
    köhnə `stars // threshold - pending_count` ↔ yeni `spendable // points_cost`,
    çünki `spendable` artıq PENDING claim-lərin `points_cost` cəmi çıxılmış
    balansdır. Bütün sətirlər eyni qiymətdə olanda iki düstur eynidir.
    """
    used = stock_used or {}
    names = menu_names or {}
    safe_spendable = max(0, int(spendable))
    payload: list[dict] = []
    for row in rows:
        if not bool(row.get("active", True)):
            continue
        cost = max(1, int(row.get("points_cost") or 1))
        by_points = safe_spendable // cost
        limit = int(row.get("stock_limit") or 0)
        remaining = max(0, limit - int(used.get(str(row.get("id")), 0))) if limit > 0 else None
        count = by_points if remaining is None else min(by_points, remaining)
        title = row.get("title") if isinstance(row.get("title"), dict) else {}
        desc = row.get("description") if isinstance(row.get("description"), dict) else {}
        menu_item_id = str(row.get("menu_item_id") or "")
        payload.append(
            {
                "id": str(row.get("id") or ""),
                # `title`/`description` sətir kimi qalır (köhnə app bunu belə oxuyur),
                # `*_i18n` isə tərcüməni verir — tətbiq öz dilini özü seçir.
                "title": str(title.get(lang) or title.get("az") or ""),
                "description": str(desc.get(lang) or desc.get("az") or ""),
                "title_i18n": {k: str(title.get(k) or "") for k in ("az", "ru", "en")},
                "description_i18n": {k: str(desc.get(k) or "") for k in ("az", "ru", "en")},
                # `threshold` köhnə adıdır, `points_cost` yeni — dəyər eynidir.
                "threshold": cost,
                "points_cost": cost,
                "menu_item_id": menu_item_id,
                "menu_item_name": str(names.get(menu_item_id, "")) if menu_item_id else "",
                "stock_limit": limit,
                "stock_remaining": remaining,
                "available_count": int(count),
                "locked": int(count) <= 0,
            }
        )
    return payload


def _has_meaningful_value(raw: dict, key: str) -> bool:
    """Açar var və mənalı dəyər daşıyır? (None / boş sətir / bool "yoxdur" sayılır)"""
    if key not in raw:
        return False
    v = raw.get(key)
    if v is None or isinstance(v, bool):
        return False
    if isinstance(v, str) and not v.strip():
        return False
    return True


def _canonical_birthday_bonus(raw: dict) -> int:
    """P0.2 — ad günü bonusunun KANONİK açarı `birthday_bonus_points`-dur.

    Köhnə tenant-larda yalnız `birthday_bonus_stars` yazılıb. Points göndərilməyibsə
    stars dəyəri points-ə köçürülür (lazy migrasiya — Alembic-lə JSON data migrasiyası
    yerinə, canlı DB üçün daha təhlükəsiz). Nəticə hər iki açara yazılır ki, deploy
    sırasından asılı olmayaraq köhnə oxucular da eyni rəqəmi görsün.
    """
    d = DEFAULT_CUSTOMER_APP_SETTINGS
    default = d["birthday_bonus_points"]
    if _has_meaningful_value(raw, "birthday_bonus_points"):
        return _norm_int(raw.get("birthday_bonus_points"), default, 0, 1000)
    if _has_meaningful_value(raw, "birthday_bonus_stars"):
        return _norm_int(raw.get("birthday_bonus_stars"), default, 0, 1000)
    return int(default)


def _normalize_customer_app_settings(value: dict | None, *, strict: bool = True) -> dict:
    """Merge nəticəsini validasiya edir. Allow-list-dən kənar açar nəticəyə düşmür.

    `strict=True` (PATCH) — həddi aşan şəkil üçün 400 qaytarır ki, admin səhvi görsün.
    `strict=False` (GET) — köhnə/xarab data oxunuşu 400-ə çevirməsin, sadəcə boşaldılsın.
    """
    raw = value if isinstance(value, dict) else {}
    d = DEFAULT_CUSTOMER_APP_SETTINGS
    norm_image = _normalize_image_url if strict else _public_image_url
    birthday_bonus = _canonical_birthday_bonus(raw)
    # P1.1 — accrual mühərriki ilə tək mənbə (köhnə `0` = Bazar da xilas olur).
    days = sorted(_resolve_double_days(raw))
    return {
        "enabled": bool(raw.get("enabled", d["enabled"])),
        "program_mode": _norm_choice(raw.get("program_mode"), {"points", "cashback"}, d["program_mode"]),
        "layout_preset": _norm_choice(raw.get("layout_preset"), {"rewards", "cashback", "playful"}, d["layout_preset"]),
        "registration_mode": _norm_choice(raw.get("registration_mode"), {"simple", "lightweight", "full"}, d["registration_mode"]),
        "consent_text": _norm_text(raw.get("consent_text"), d["consent_text"], 1000),
        "join_customer_type": _norm_text(raw.get("join_customer_type"), d["join_customer_type"], 32),
        "join_discount_percent": _norm_float(raw.get("join_discount_percent"), d["join_discount_percent"], 0.0, 100.0),
        "app_name": _norm_text(raw.get("app_name"), d["app_name"], 60),
        "hero_title": _norm_text(raw.get("hero_title"), d["hero_title"], 120),
        "hero_subtitle": _norm_text(raw.get("hero_subtitle"), d["hero_subtitle"], 240),
        "hero_image_url": norm_image(raw.get("hero_image_url") or ""),
        "background_image_url": norm_image(raw.get("background_image_url") or ""),
        "background_color": _norm_hex_color(raw.get("background_color"), d["background_color"]),
        "points_label": _norm_text(raw.get("points_label"), d["points_label"], 32),
        "reward_name": _norm_text(raw.get("reward_name"), d["reward_name"], 60),
        "reward_threshold": _norm_int(raw.get("reward_threshold"), d["reward_threshold"], 1, 1000),
        "reward_description": _norm_text(raw.get("reward_description"), d["reward_description"], 240),
        "reward_card_style": _norm_choice(raw.get("reward_card_style"), {"rounded", "soft-square", "glass"}, d["reward_card_style"]),
        "cashback_percent": _norm_float(raw.get("cashback_percent"), d["cashback_percent"], 0.0, 100.0),
        "primary_color": _norm_hex_color(raw.get("primary_color"), d["primary_color"]),
        "accent_color": _norm_hex_color(raw.get("accent_color"), d["accent_color"]),
        "show_qr_card": bool(raw.get("show_qr_card", d["show_qr_card"])),
        "show_wallet": bool(raw.get("show_wallet", d["show_wallet"])),
        "ai_barista_enabled": bool(raw.get("ai_barista_enabled", d["ai_barista_enabled"])),
        "ai_falci_enabled": bool(raw.get("ai_falci_enabled", d["ai_falci_enabled"])),
        "show_campaigns": bool(raw.get("show_campaigns", d["show_campaigns"])),
        "show_history": bool(raw.get("show_history", d["show_history"])),
        "show_notifications": bool(raw.get("show_notifications", d["show_notifications"])),
        "campaigns_require_online": bool(raw.get("campaigns_require_online", d["campaigns_require_online"])),
        "campaign_activation_minutes": _norm_int(raw.get("campaign_activation_minutes"), d["campaign_activation_minutes"], 1, 1440),
        "birthday_enabled": bool(raw.get("birthday_enabled", d["birthday_enabled"])),
        # P0.2 — iki açar bir dəyəri güzgüləyir; kanonik olan `birthday_bonus_points`.
        "birthday_bonus_stars": birthday_bonus,
        "earn_rate_per_azn": _norm_float(raw.get("earn_rate_per_azn"), d["earn_rate_per_azn"], 0.0, 1000.0),
        "min_purchase_for_earn": _norm_float(raw.get("min_purchase_for_earn"), d["min_purchase_for_earn"], 0.0, 100000.0),
        "birthday_bonus_points": birthday_bonus,
        "first_purchase_bonus": _norm_int(raw.get("first_purchase_bonus"), d["first_purchase_bonus"], 0, 1000),
        "double_points_days": days,
        # P1.1 — keçidlər (bax: `app/services/loyalty_accrual.py`).
        "earn_basis": _norm_choice(raw.get("earn_basis"), set(EARN_BASIS_CHOICES), d["earn_basis"]),
        "first_purchase_bonus_enabled": bool(raw.get("first_purchase_bonus_enabled", d["first_purchase_bonus_enabled"])),
        "tier_multiplier_enabled": bool(raw.get("tier_multiplier_enabled", d["tier_multiplier_enabled"])),
        "onesignal_app_id": _norm_text(raw.get("onesignal_app_id"), d["onesignal_app_id"], 64),
        "tiers": _norm_customer_app_tiers(raw.get("tiers")),
        # P1.3 — hədiyyə kataloqu. Boş siyahı qanuni haldır (köhnə tək hədiyyə işləyir).
        "rewards": _norm_customer_app_rewards(raw.get("rewards")),
    }


@router.patch("/settings/customer-app")
def update_customer_app_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload obyekt olmalıdır")

    # Allow-list: naməlum açar qəbul edilmir, amma göndərilməyən açar da silinmir.
    incoming = {k: v for k, v in payload.items() if k in CUSTOMER_APP_SETTING_KEYS}
    rejected = sorted(set(payload) - CUSTOMER_APP_SETTING_KEYS)

    current = _setting_value(db, tenant.id, "customer_app_settings", {})
    if not isinstance(current, dict):
        current = {}
    merged = _normalize_customer_app_settings({**current, **incoming})

    changed = sorted(k for k in CUSTOMER_APP_SETTING_KEYS if current.get(k) != merged.get(k))
    _set_setting_value(db, tenant.id, "customer_app_settings", merged)
    if changed:
        db.add(
            AuditLog(
                tenant_id=tenant.id,
                user=user.username,
                action="CUSTOMER_APP_SETTINGS_UPDATED",
                details=json.dumps({"changed": changed, "rejected": rejected}, ensure_ascii=False)[:2000],
            )
        )
    db.commit()
    return {
        "success": True,
        "changed": changed,
        "rejected": rejected,
        "customer_app_settings": merged,
    }


@router.patch("/settings/pos-layout")
def update_pos_layout_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    def _clean_layout(source: dict, fallback: dict | None = None):
        base = fallback or {}
        preset_value = str(source.get("preset", base.get("preset", "classic")) or "classic").strip().lower()
        density_value = str(source.get("density", base.get("density", "comfortable")) or "comfortable").strip().lower()
        try:
            product_columns_value = int(source.get("product_columns", base.get("product_columns", 3)) or 3)
        except Exception:
            product_columns_value = 3
        widget_order = _ensure_known_widget_order(
            source.get("widget_order"),
            base.get("widget_order") or POS_RIGHT_WIDGET_KEYS,
            POS_RIGHT_WIDGET_KEYS,
        )
        left_widget_order = _ensure_known_widget_order(
            source.get("left_widget_order"),
            base.get("left_widget_order") or POS_LEFT_WIDGET_KEYS,
            POS_LEFT_WIDGET_KEYS,
        )
        cleaned = {
            "preset": preset_value if preset_value in {"classic", "fast", "touch", "tables"} else "classic",
            "density": density_value if density_value in {"compact", "comfortable", "large"} else "comfortable",
            "product_columns": product_columns_value if product_columns_value in {2, 3, 4} else 3,
            "show_cart_tabs": bool(source.get("show_cart_tabs", base.get("show_cart_tabs", True))),
            "accent_color": str(source.get("accent_color") or base.get("accent_color") or "").strip() or "#facc15",
            "hidden_widgets": [
                key
                for key in [str(v or "").strip() for v in (source.get("hidden_widgets") or base.get("hidden_widgets") or []) if str(v or "").strip()]
                if key in POS_RIGHT_WIDGET_KEYS and key not in POS_REQUIRED_RIGHT_WIDGETS
            ],
            "widget_order": widget_order,
            "left_hidden_widgets": [
                key
                for key in [str(v or "").strip() for v in (source.get("left_hidden_widgets") or base.get("left_hidden_widgets") or []) if str(v or "").strip()]
                if key in POS_LEFT_WIDGET_KEYS and key not in POS_REQUIRED_LEFT_WIDGETS
            ],
            "left_widget_order": left_widget_order,
            "widget_sizes": {
                str(k): (str(v).strip().lower() if str(v).strip().lower() in {"compact", "comfortable", "expanded"} else "comfortable")
                for k, v in dict(source.get("widget_sizes") or base.get("widget_sizes") or {}).items()
                if str(k or "").strip()
            },
            "left_widget_sizes": {
                str(k): (str(v).strip().lower() if str(v).strip().lower() in {"compact", "comfortable", "expanded"} else "comfortable")
                for k, v in dict(source.get("left_widget_sizes") or base.get("left_widget_sizes") or {}).items()
                if str(k or "").strip()
            },
            "role_overrides": {},
            "device_layouts": {},
        }
        role_overrides = source.get("role_overrides") or {}
        cleaned["role_overrides"] = {
            "staff": _clean_layout(role_overrides.get("staff") or {}, cleaned) if role_overrides.get("staff") else {},
            "manager": _clean_layout(role_overrides.get("manager") or {}, cleaned) if role_overrides.get("manager") else {},
        }
        device_layouts = source.get("device_layouts") or {}
        cleaned["device_layouts"] = {
            "desktop": _clean_layout(device_layouts.get("desktop") or {}, cleaned) if device_layouts.get("desktop") else {},
            "tablet": _clean_layout(device_layouts.get("tablet") or {}, cleaned) if device_layouts.get("tablet") else {},
        }
        return cleaned

    cleaned = _clean_layout(payload)
    _set_setting_value(db, tenant.id, "pos_layout", cleaned)
    db.commit()
    return {"success": True}


@router.patch("/settings/email-settings")
def update_email_settings(
    payload: EmailSettingsIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    cleaned = {
        "enabled": bool(payload.enabled),
        "provider": str(payload.provider or "none").strip().lower(),
        "resend_api_key": str(payload.resend_api_key or "").strip(),
        "sender_email": str(payload.sender_email or "").strip(),
        "recipient_emails": [str(v or "").strip() for v in (payload.recipient_emails or []) if str(v or "").strip()],
        "webhook_url": str(payload.webhook_url or "").strip(),
        "timeout_sec": max(5, int(payload.timeout_sec or 15)),
    }
    _set_setting_value(db, tenant.id, "email_settings", cleaned)
    db.commit()
    return {"success": True}


# --- P1.4c — push bildiriş endpointləri ------------------------------------------
# Rol bölgüsü: **oxuma** (status, ön baxış, tarixçə) manager-ə açıqdır — kampaniyanı
# adətən o planlayır; **yazma** (ayar, test, broadcast) yalnız admin-dir, çünki
# göndərilmiş bildiriş geri alınmır.

#: Tarixçə səhifəsi. Panel "daha çox" istəyəndə `limit` göndərir.
PUSH_HISTORY_LIMIT = 50
MAX_PUSH_HISTORY_LIMIT = 200


def _push_config_public(config) -> dict:
    """Panelə göstərilən konfiqurasiya vəziyyəti — **REST açarı YOX**, yalnız bayraq."""
    return {
        "ok": bool(config.ok),
        "source": config.source,
        "reason": config.reason,
        "app_id_set": bool(config.app_id),
        "rest_key_set": bool(config.rest_api_key),
    }


def _tenant_minute_of_day(db: Session, tenant_id: str) -> int:
    """Tenant-ın vaxt qurşağında günün dəqiqəsi (0..1439).

    `push_scheduler.tenant_minute_of_day` ilə **eyni** funksiyadır və ona deleqasiya
    olunur: iki nüsxə saxlasaq endpoint "sükut deyil" deyib göndərər, scheduler isə
    planı təxirə salardı — admin eyni saatda iki fərqli cavab alardı.
    """
    from app.services.push_scheduler import tenant_minute_of_day

    return tenant_minute_of_day(db, tenant_id)


def _push_tiers(db: Session, tenant_id: str) -> list[dict]:
    """Seqment üçün normalizasiya olunmuş tier nərdivanı (`tier` seqmenti onu işlədir)."""
    blob = _setting_value(db, tenant_id, "customer_app_settings", {})
    return _norm_customer_app_tiers((blob or {}).get("tiers") if isinstance(blob, dict) else None)


def _push_broadcast_state(db: Session, tenant_id: str, push_settings: dict) -> dict:
    """Gündəlik hədd VƏ fasilə vəziyyəti. `daily_limit=0` **bloklanıb** (limitsiz deyil).

    P4.3 — `cooldown_minutes` "nə qədər tez-tez" sualına cavab verir: gündəlik hədd
    beş bildirişi 10 dəqiqə içində göndərməyə icazə verir, bu isə spamdır.
    `last_broadcast_at`/`next_allowed_at` panelə **nə vaxt** göndərə biləcəyini
    deyir; `cooldown_remaining_minutes` düymənin yanındaki geri sayımdır.
    """
    limit = int(push_settings.get("broadcast_daily_limit") or 0)
    used = count_broadcasts_today(db, tenant_id)
    cooldown = int(push_settings.get("broadcast_cooldown_minutes") or 0)
    last_at = last_broadcast_at(db, tenant_id)
    remaining = 0
    next_allowed_at = None
    if cooldown > 0 and last_at is not None:
        next_allowed = last_at + timedelta(minutes=cooldown)
        if next_allowed > _utcnow():
            remaining = int((next_allowed - _utcnow()).total_seconds() // 60) + 1
            next_allowed_at = next_allowed.isoformat()
    quiet = quiet_window_state(push_settings, _tenant_minute_of_day(db, tenant_id))
    return {
        "enabled": bool(push_settings.get("broadcast_enabled")),
        "daily_limit": limit,
        "used_today": used,
        "remaining": max(0, limit - used),
        "max_daily_limit": MAX_BROADCAST_DAILY_LIMIT,
        "cooldown_minutes": cooldown,
        "cooldown_remaining_minutes": remaining,
        "next_allowed_at": next_allowed_at,
        # P4.3 — sükut saatı vəziyyəti. `inside=True` olanda **dərhal** göndərmə
        # 400 ilə bloklanır (planlama isə icazəlidir və scheduler vaxtı sürüşdürür).
        "quiet": quiet,
    }


@router.patch("/settings/push-settings")
def update_push_settings(
    payload: PushSettingsIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Push ayarları. `None` = "göndərilməyib" → mövcud dəyər qalır.

    REST açarı üçün `PUSH_SECRET_SENTINEL` dəstəklənir, yəni panel maskalanmış
    açarı geri göndərmək məcburiyyətində deyil. `update_email_settings`-dəki
    "boş sətir açarı silir" tələsi burada **qəsdən** təkrarlanmır.
    """
    _ensure_admin(user)
    current = normalize_push_settings(_setting_value(db, tenant.id, "push_settings", {}))
    incoming = {
        key: value
        for key, value in (
            ("enabled", payload.enabled),
            ("event_push_enabled", payload.event_push_enabled),
            ("broadcast_enabled", payload.broadcast_enabled),
            ("onesignal_rest_api_key", payload.onesignal_rest_api_key),
            ("broadcast_daily_limit", payload.broadcast_daily_limit),
            ("broadcast_cooldown_minutes", payload.broadcast_cooldown_minutes),
            ("quiet_enabled", payload.quiet_enabled),
            ("quiet_start", payload.quiet_start),
            ("quiet_end", payload.quiet_end),
        )
        if value is not None
    }
    # Boş açar "sil" demir: GET cavabı sirri maskalayır, yəni panelin sadə
    # round-trip PATCH-i açarı udardı (`update_email_settings`-dəki tələ). Silmək
    # üçün açıq bayraq var; `PUSH_SECRET_SENTINEL` isə "olduğu kimi saxla" deyir.
    if "onesignal_rest_api_key" in incoming and not str(incoming["onesignal_rest_api_key"]).strip():
        incoming.pop("onesignal_rest_api_key", None)
    if payload.clear_onesignal_rest_api_key:
        incoming["onesignal_rest_api_key"] = ""
    merged = normalize_push_settings({**current, **incoming}, current=current)
    changed = sorted(k for k in merged if current.get(k) != merged.get(k))
    _set_setting_value(db, tenant.id, "push_settings", merged)

    # App id **`customer_app_settings`-də qalır**: brauzer SDK-sının init parametridir
    # (publikdir) və müştəri sessiyası onu oradan oxuyur. İki yerdə saxlamaq iki
    # mənbə yaradar, göndərici ilə SDK yenə ayrı app-a baxa bilər.
    app_id_changed = False
    if payload.onesignal_app_id is not None:
        app_blob = _setting_value(db, tenant.id, "customer_app_settings", {})
        if not isinstance(app_blob, dict):
            app_blob = {}
        # Yalnız bu açar yazılır. Bütün blobu `_normalize_customer_app_settings`-dən
        # keçirmək iki pis nəticədən birini verərdi: `strict=True` ilə push ayarının
        # saxlanması **başqa** sahənin (məs. böyük şəkil) səhvinə görə 400 olardı,
        # `strict=False` ilə o sahə səssizcə boşalardı. Normalizasiya sahə ilə
        # eynidir (`_norm_text(..., 64)` — bax `_normalize_customer_app_settings`).
        app_id = _norm_text(payload.onesignal_app_id, "", 64)
        app_id_changed = str(app_blob.get("onesignal_app_id") or "").strip() != app_id
        if app_id_changed:
            _set_setting_value(db, tenant.id, "customer_app_settings", {**app_blob, "onesignal_app_id": app_id})

    if changed or app_id_changed:
        # Jurnala **açar adları** yazılır, dəyər yox.
        db.add(
            AuditLog(
                tenant_id=tenant.id,
                user=user.username,
                action="PUSH_SETTINGS_UPDATED",
                details=json.dumps(
                    {"changed": changed, "app_id_changed": app_id_changed}, ensure_ascii=False
                )[:2000],
            )
        )
    db.commit()

    config, _ = resolve_tenant_push_config(db, tenant.id)
    return {
        "success": True,
        "changed": changed,
        "app_id_changed": app_id_changed,
        # `_ensure_admin` onsuz da `_can_view_sensitive_settings` ilə eyni dəstdir.
        "push_settings": push_settings_response(merged, reveal=True),
        "onesignal_app_id": client_app_id_for_tenant(db, tenant.id),
        "config": _push_config_public(config),
    }


def _push_audience_spec(payload: PushAudienceIn | None) -> dict:
    """`PushAudienceIn` → normalizerin dict-i. `None` = default (`all`)."""
    if payload is None:
        return normalize_audience_spec(None)
    return normalize_audience_spec(
        {
            "segment": payload.segment,
            "value": payload.value,
            "days": payload.days,
            "min_stars": payload.min_stars,
        }
    )


@router.get("/push/status")
def get_push_status(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Panelin push blokunun bütün vəziyyəti bir sorğuda."""
    _ensure_manager(user)
    config, push_settings = resolve_tenant_push_config(db, tenant.id)
    tiers = _push_tiers(db, tenant.id)
    # Abunəçi sayı ön baxışla **eyni** funksiyadan gəlir; ayrı sayğac panelə iki
    # fərqli rəqəm göstərər ("1 240 abunəçi" / "412 alıcı") və heç biri izah olunmaz.
    audience = resolve_audience_for_tenant(db, tenant.id, {"segment": "all"}, tiers=tiers)
    return {
        "config": _push_config_public(config),
        "settings": push_settings_response(push_settings, reveal=_can_view_sensitive_settings(user)),
        "onesignal_app_id": client_app_id_for_tenant(db, tenant.id),
        "subscribers": audience.as_dict(),
        "broadcast": _push_broadcast_state(db, tenant.id, push_settings),
        "segments": [
            {
                "key": key,
                "label": SEGMENT_LABELS.get(key, key),
                "needs_days": key in ("new", "dormant"),
                "needs_value": key == "tier",
                "needs_min_stars": key == "has_balance",
                "default_days": DEFAULT_NEW_DAYS if key == "new" else DEFAULT_DORMANT_DAYS,
            }
            for key in AUDIENCE_SEGMENTS
        ],
        "tiers": [{"key": t["key"], "label": t["label"], "threshold": t["threshold"]} for t in tiers],
        # Panel maskalanmış açarı geri göndərmək əvəzinə bu sentineli göndərir.
        # Sətri frontend-də ayrıca sabit kimi yazmaq iki mənbə yaradardı.
        "secret_sentinel": PUSH_SECRET_SENTINEL,
        "limits": {
            "title": MAX_PUSH_TITLE,
            "body": MAX_PUSH_BODY,
            "max_recipients": MAX_BROADCAST_RECIPIENTS,
            "max_days": MAX_AUDIENCE_DAYS,
        },
    }


@router.post("/push/preview")
def preview_push_audience(
    payload: PushAudienceIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Seqmentin ön baxışı — göndərmə ilə **eyni** funksiyadan keçir (P0.4).

    Heç nə göndərilmir, jurnal yazılmır. Cavabda token siyahısı yoxdur
    (`PushAudience.as_dict`), yalnız saylar və izah mətni.
    """
    _ensure_manager(user)
    tiers = _push_tiers(db, tenant.id)
    spec = _push_audience_spec(payload)
    audience = resolve_audience_for_tenant(db, tenant.id, spec, tiers=tiers)
    config, push_settings = resolve_tenant_push_config(db, tenant.id)
    return {
        "audience": audience.as_dict(),
        "spec": spec,
        "config": _push_config_public(config),
        "broadcast": _push_broadcast_state(db, tenant.id, push_settings),
    }


@router.post("/push/test")
def send_push_test(
    payload: PushTestIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Tək abunəliyə test bildirişi (`kind="test"`).

    `broadcast_enabled` tələb olunmur — test məhz o açarı yandırmadan
    konfiqurasiyanı yoxlamaq üçündür. Master açar (`enabled`) isə hörmət olunur:
    söndürülü tenant-da heç nə getməməlidir.
    """
    _ensure_admin(user)
    token = str(payload.token or "").strip()
    card_id = str(payload.card_id or "").strip()
    if not token and card_id:
        customer = (
            db.query(Customer)
            .filter(Customer.tenant_id == tenant.id, Customer.card_id == card_id)
            .first()
        )
        if not customer:
            raise HTTPException(status_code=404, detail="Müştəri tapılmadı")
        token = str(customer.push_token or "").strip()
        if not token:
            raise HTTPException(status_code=400, detail="Bu müştəridə bildiriş abunəliyi yoxdur")
    if not token:
        raise HTTPException(status_code=400, detail="Test üçün kart nömrəsi və ya abunəlik id-si lazımdır")

    title, body = sanitize_push_text(
        payload.title or "Test bildirişi",
        payload.body or "Bu, admin panelindən göndərilən test bildirişidir.",
    )
    result, config = send_bulk_push(
        db,
        tenant.id,
        tokens=[token],
        title=title,
        body=body,
        kind="test",
        segment="test",
        segment_value=(card_id or None),
        created_by=user.username,
    )
    db.commit()
    return {
        "success": bool(result.ok),
        "result": result.as_log_dict(),
        "config": _push_config_public(config),
    }


@router.post("/push/broadcast")
def send_push_broadcast(
    payload: PushBroadcastIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Seqmentə kütləvi bildiriş.

    Şərtlər **göndərmədən əvvəl** yoxlanır və səbəb 400/429 ilə qaytarılır: söndürülü
    açar ucbatından yaranan `skipped` sətri panelə "getdi" kimi görünərdi.
    """
    _ensure_admin(user)
    push_settings = load_push_settings(db, tenant.id)
    if not bool(push_settings.get("enabled", True)):
        raise HTTPException(status_code=400, detail="Push bildirişləri söndürülüb (Ayarlar → Bildirişlər).")
    if not bool(push_settings.get("broadcast_enabled", False)):
        raise HTTPException(status_code=400, detail="Kütləvi bildiriş söndürülüb (Ayarlar → Bildirişlər).")

    state = _push_broadcast_state(db, tenant.id, push_settings)
    if state["daily_limit"] <= 0:
        raise HTTPException(
            status_code=400,
            detail="Gündəlik broadcast həddi 0-dır — göndərmə bloklanıb. Ayarlarda həddi artırın.",
        )
    if state["remaining"] <= 0:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Gündəlik hədd doldu ({state['used_today']}/{state['daily_limit']}). "
                "Sayğac tenant-ın gecə yarısında sıfırlanır."
            ),
        )

    # P4.3 — sükut saatı. **Dərhal** göndərmə bloklanır (400, səbəb + növbəti
    # icazəli vaxt), çünki admin indi basır və müştəriləri gecə oyatmaq onun
    # qərarı deyil. Planlama isə icazəlidir: `/push/schedule` bu qapıdan keçmir,
    # scheduler vaxtı sükut bitən ana sürüşdürür.
    #
    # Vəziyyət `_push_broadcast_state`-dən götürülür — orada artıq hesablanıb.
    # Yenidən hesablasaq panelə göstərilən "sükut yoxdur" ilə qapının qərarı
    # nəzəri olaraq ayrıla bilərdi (iki ayrı oxunuş, iki ayrı dəqiqə).
    # Vəziyyət `_push_broadcast_state`-dən götürülür — orada artıq hesablanıb.
    # Yenidən hesablasaq panelə göstərilən "sükut yoxdur" ilə qapının qərarı
    # nəzəri olaraq ayrıla bilərdi (iki ayrı oxunuş, iki ayrı dəqiqə).
    # `.get` qoruyucusu yalnız köhnə/mock vəziyyət üçündür; production həmişə doldurur.
    quiet = state.get("quiet") or quiet_window_state(
        push_settings, _tenant_minute_of_day(db, tenant.id)
    )
    if quiet["inside"]:
        raise HTTPException(status_code=400, detail=quiet_block_message(quiet))

    # P4.3 — fasilə. Gündəlik hədd "neçə dəfə", bu isə "nə qədər tez-tez".
    # `.get` qoruyucusu köhnə/mock vəziyyət üçündür; production həmişə doldurur.
    cooldown_left = int(state.get("cooldown_remaining_minutes") or 0)
    if cooldown_left > 0:
        raise HTTPException(
            status_code=429,
            detail=(
                f"İki kütləvi bildiriş arasında fasilə gözlənilir "
                f"({state.get('cooldown_minutes') or 0} dəqiqə). Yenidən cəhd: "
                f"{cooldown_left} dəqiqə sonra."
            ),
        )

    config, _ = resolve_tenant_push_config(db, tenant.id)
    if not config.ok:
        raise HTTPException(status_code=400, detail=config.reason or "Push konfiqurasiyası tamamlanmayıb.")

    title, body = sanitize_push_text(payload.title, payload.body)
    if not body:
        raise HTTPException(status_code=400, detail="Bildiriş mətni boşdur.")
    # OneSignal yalnız https keçidi qəbul edir; digərini səssiz atmaq admini
    # "keçid işləmir" deyə saatlarla axtarmağa məcbur edərdi.
    url = str(payload.url or "").strip()
    if url and not url.startswith("https://"):
        raise HTTPException(status_code=400, detail="Keçid ünvanı https:// ilə başlamalıdır.")

    tiers = _push_tiers(db, tenant.id)
    spec = _push_audience_spec(payload.audience)
    audience = resolve_audience_for_tenant(db, tenant.id, spec, tiers=tiers)

    # P4.2 — kampaniya bağlantısı. Yoxlanılır ki, panel səhv id (başqa tenant-ın
    # kampaniyası, silinmiş sətir) ilə tarixçəni korlamasın: yanlış atribusiya
    # sonradan "bu kampaniya işlədi" hesabatını yalana çevirərdi.
    campaign_id = str(payload.campaign_id or "").strip() or None
    campaign_name: str | None = None
    if campaign_id:
        campaign = (
            db.query(HappyHour)
            .filter(HappyHour.id == campaign_id, HappyHour.tenant_id == tenant.id)
            .first()
        )
        if not campaign:
            raise HTTPException(status_code=404, detail="Kampaniya tapılmadı")
        campaign_name = campaign.name

    if not audience.tokens:
        # Boş göndərmə jurnalda "failed" sətri yaratmasın — bu, seqmentin nəticəsidir,
        # provayderin xətası deyil. Səbəb hər pillənin sayı ilə qaytarılır.
        raise HTTPException(
            status_code=400,
            detail=(
                f"Seçilmiş seqmentdə çatdırıla bilən abunəçi yoxdur (uyğun müştəri: "
                f"{audience.matched}, abunəliyi olan: {audience.with_token}, çatdırılmayan "
                f"cihaz tokeni: {audience.undeliverable})."
            ),
        )

    result, config = send_bulk_push(
        db,
        tenant.id,
        tokens=audience.tokens,
        title=title,
        body=body,
        kind="broadcast",
        segment=spec["segment"],
        segment_value=audience.label,
        campaign_id=campaign_id,
        created_by=user.username,
        url=(url or None),
    )
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="PUSH_BROADCAST_SENT",
            details=json.dumps(
                {
                    "segment": spec,
                    "recipients": audience.recipients,
                    "matched": audience.matched,
                    "status": result.status,
                    "accepted": result.accepted,
                    "failed": result.failed,
                    "title": title,
                    "campaign_id": campaign_id,
                    "campaign_name": campaign_name,
                },
                ensure_ascii=False,
            )[:2000],
        )
    )
    db.commit()
    return {
        "success": bool(result.ok),
        "result": result.as_log_dict(),
        "audience": audience.as_dict(),
        "config": _push_config_public(config),
        "broadcast": _push_broadcast_state(db, tenant.id, push_settings),
        "campaign_id": campaign_id,
        "campaign_name": campaign_name,
    }


@router.get("/push/history")
def get_push_history(
    limit: int = Query(PUSH_HISTORY_LIMIT, ge=1, le=MAX_PUSH_HISTORY_LIMIT),
    kind: str | None = Query(None),
    campaign_id: str | None = Query(None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Göndərmə tarixçəsi (`push_deliveries`), yeni sətir əvvəldə.

    `details` qaytarılmır: içindəki `provider_ids` panelə heç nə demir və sətri
    lüzumsuz ağırlaşdırır. `error` isə qalır — "niyə çatmadı" sualının cavabıdır.
    `campaign_id` verilərsə yalnız o kampaniyanın bildirişləri qaytarılır (P4.2).
    """
    _ensure_manager(user)
    query = db.query(PushDelivery).filter(PushDelivery.tenant_id == tenant.id)
    clean_kind = str(kind or "").strip().lower()
    if clean_kind in PUSH_KINDS:
        query = query.filter(PushDelivery.kind == clean_kind)
    clean_campaign = str(campaign_id or "").strip()
    if clean_campaign:
        query = query.filter(PushDelivery.campaign_id == clean_campaign)
    rows = query.order_by(PushDelivery.created_at.desc()).limit(int(limit)).all()
    return {
        "items": [
            {
                "id": row.id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "kind": row.kind,
                "event": row.event,
                "title": row.title,
                "body": row.body,
                "segment": row.segment,
                "segment_value": row.segment_value,
                "card_id": row.card_id,
                "campaign_id": row.campaign_id,
                "status": row.status,
                "config_source": row.config_source,
                "recipients": int(row.recipients or 0),
                "accepted": int(row.accepted or 0),
                "failed": int(row.failed or 0),
                "error": row.error,
                "created_by": row.created_by,
            }
            for row in rows
        ],
        "count": len(rows),
        "kinds": list(PUSH_KINDS),
    }


@router.get("/push/campaign-stats")
def get_push_campaign_stats(
    days: int = Query(90, ge=1, le=3650),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """P4.2 — kampaniya üzrə göndərmə xülasəsi (panel siyahısı üçün).

    Niyə ayrı endpoint: panelin tarixçə səhifəsi `limit` ilə kəsilir (50/200), ona
    görə oradan say çıxarmaq səssizcə yanlış rəqəm verərdi — "3 bildiriş" yazıb
    əslində 12 göndərmiş olardıq. Say `GROUP BY` ilə serverdə hesablanır.

    Yalnız `campaign_id`-si olan sətirlər sayılır; ümumi kütləvi bildirişlər
    heç bir kampaniyaya yazılmır.
    """
    _ensure_manager(user)
    since = _utcnow() - timedelta(days=int(days))
    rows = (
        db.query(
            PushDelivery.campaign_id,
            func.count(PushDelivery.id),
            func.sum(PushDelivery.recipients),
            func.sum(PushDelivery.accepted),
            func.sum(PushDelivery.failed),
            func.max(PushDelivery.created_at),
        )
        .filter(
            PushDelivery.tenant_id == tenant.id,
            PushDelivery.campaign_id.isnot(None),
            PushDelivery.created_at >= since,
        )
        .group_by(PushDelivery.campaign_id)
        .all()
    )
    stats: dict[str, dict] = {}
    for campaign_id, sends, recipients, accepted, failed, last_at in rows:
        key = str(campaign_id or "")
        if not key:
            continue
        stats[key] = {
            "campaign_id": key,
            "sends": int(sends or 0),
            "recipients": int(recipients or 0),
            "accepted": int(accepted or 0),
            "failed": int(failed or 0),
            # Son göndərmənin **statusu** panelə "çatdı / çatmadı" konteksti verir;
            # yalnız tarix göstərmək "göndərdik" təəssüratı yaradardı.
            "last_sent_at": last_at.isoformat() if last_at else None,
        }
    return {"days": int(days), "stats": stats}


# --- P4.4 — ölçmə və atribusiya ------------------------------------------------
# **Dürüstlük qeydi (P0.4).** Repoda bildirişin açılması (open/click) haqqında
# HEÇ BİR siqnal yoxdur: OneSignal payload-ına korrelyasiya id qoyulmur
# (`build_onesignal_payload` yalnız `app_id`/`contents`/`headings`/`url` yazır),
# webhook qəbuledicisi yoxdur, tətbiqdə `pushNotificationActionPerformed` sadəcə
# `console.log` edir. Ona görə huni **"göndərildi → provayder qəbul etdi → kassa
# kampaniya endirimini tətbiq etdi"** kimi qurulur və son pillə
# `redemption_rate` adlanır (`conversion_rate` DEYİL).
#
# Son pillə atribusiya deyil: `Sale.campaign_id` kassada endirim *tətbiq
# olunanda* yazılır. Müştəri bildirişi görüb gəldi, yoxsa onsuz da gələcəkdi —
# satış sətrindən bilinmir. Ona görə cavabda `attribution="redemption"` və
# `open_tracking=False` sahələri var; panel bunları sözü ilə göstərir.
#
# Pəncərə məntiqi: `Sale.campaign_id` yalnız kampaniya endirimi tətbiq olunanda
# yazılır. Kampaniya **cədvəli** yoxdur — `HappyHour`-da yalnız günün saatı
# (`start_time`/`end_time`) və həftənin günləri var, başlama/bitmə TARİXİ yoxdur.
# Ona görə ölçmə pəncərəsi `days` parametri ilə verilir və bu, panelə açıq yazılır:
# "son N gün" — kampaniyanın "keçdiyi dövr" deyil.


@router.get("/push/funnel")
def get_push_funnel(
    days: int = Query(90, ge=1, le=3650),
    campaign_id: str | None = Query(None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """P4.4 — kampaniya üzrə göndərmə → istifadə hunisi.

    İki aqreqat birləşdirilir: göndərmə (`push_deliveries`, kampaniyaya bağlı
    sətirlər) və istifadə (`sales`, həmin kampaniyanın endirimini tətbiq edən
    çeklər). Saylar serverdə `GROUP BY` ilə hesablanır — panelin tarixçə siyahısı
    `limit` ilə kəsilir və oradan say çıxarmaq səssizcə yanlış rəqəm verərdi.

    Ləğv edilmiş çeklər (VOID/CANCELLED) **çıxılır**: qaytarılmış satışı
    "kampaniya işlədi" kimi saymaq saxta nəticə olardı.
    """
    _ensure_manager(user)
    since = _utcnow() - timedelta(days=int(days))
    void_statuses = [str(s).upper() for s in _void_sale_statuses()]

    delivery_query = (
        db.query(
            PushDelivery.campaign_id,
            func.count(PushDelivery.id),
            func.sum(PushDelivery.recipients),
            func.sum(PushDelivery.accepted),
            func.sum(PushDelivery.failed),
        )
        .filter(
            PushDelivery.tenant_id == tenant.id,
            PushDelivery.campaign_id.isnot(None),
            PushDelivery.created_at >= since,
        )
        .group_by(PushDelivery.campaign_id)
    )
    if campaign_id:
        delivery_query = delivery_query.filter(PushDelivery.campaign_id == campaign_id)

    sends_by_campaign: dict[str, dict] = {}
    for row_campaign_id, sends, recipients, accepted, failed in delivery_query.all():
        key = str(row_campaign_id or "")
        if not key:
            continue
        sends_by_campaign[key] = {
            "sends": int(sends or 0),
            "recipients": int(recipients or 0),
            "accepted": int(accepted or 0),
            "failed": int(failed or 0),
        }

    # İstifadə: kampaniya endirimini tətbiq edən, ləğv olunmayan satışlar.
    # `func.count(func.distinct(...))` ilə təkrarsız müştəri sayı da çıxır —
    # bir müştəri iki dəfə alıbsa bu, "iki müştəri" deyil.
    sale_query = (
        db.query(
            Sale.campaign_id,
            func.count(Sale.id),
            func.count(func.distinct(Sale.customer_card_id)),
            func.sum(Sale.total),
            func.sum(Sale.discount_amount),
        )
        .filter(
            Sale.tenant_id == tenant.id,
            Sale.campaign_id.isnot(None),
            Sale.created_at >= since,
        )
        .group_by(Sale.campaign_id)
    )
    if void_statuses:
        sale_query = sale_query.filter(func.upper(Sale.status).notin_(void_statuses))
    if campaign_id:
        sale_query = sale_query.filter(Sale.campaign_id == campaign_id)

    usage_by_campaign: dict[str, dict] = {}
    for row_campaign_id, orders, customers, revenue, discount in sale_query.all():
        key = str(row_campaign_id or "")
        if not key:
            continue
        usage_by_campaign[key] = {
            "orders": int(orders or 0),
            # `None` → 0: kassada `customer_card_id` həmişə doldurulmur
            # (qonaq çeki), ona görə təkrarsız say 0 ola bilər. Bu, "müştəri
            # yoxdur" demək deyil — panel `orders`-i əsas götürür.
            "customers": int(customers or 0),
            "revenue": float(revenue or 0),
            "discount": float(discount or 0),
        }

    # P4.5 — tətbiqdən gələn toxunma hadisələri. `push_engagement` `delivery_id`
    # ilə bağlıdır (kampaniya deyil), ona görə əvvəlcə kampaniyaya bağlı
    # göndərmələrin id-ləri lazımdır. `provider_id`-yə görə yox, öz id-mizlə
    # işləyirik: payload-a qoyduğumuz korrelyasiya id-si elə budur.
    engagement_by_campaign: dict[str, dict] = {}
    delivery_to_campaign: dict[str, str] = {}
    if sends_by_campaign:
        for delivery_row in (
            db.query(PushDelivery.id, PushDelivery.campaign_id)
            .filter(
                PushDelivery.tenant_id == tenant.id,
                PushDelivery.campaign_id.isnot(None),
                PushDelivery.created_at >= since,
            )
            .all()
        ):
            delivery_to_campaign[str(delivery_row.id)] = str(delivery_row.campaign_id or "")

        if delivery_to_campaign:
            # Toxunma **sayı** və **təkrarsız abunəlik sayı** ayrı-ayrı lazımdır:
            # "40 açılma, 12 adam" ilə "40 açılma, 40 adam" fərqli hekayədir.
            opened_rows = (
                db.query(
                    PushEngagement.delivery_id,
                    func.count(PushEngagement.id),
                    func.count(func.distinct(PushEngagement.subscription_id)),
                )
                .filter(
                    PushEngagement.tenant_id == tenant.id,
                    PushEngagement.kind == "opened",
                    PushEngagement.created_at >= since,
                    PushEngagement.delivery_id.in_(list(delivery_to_campaign)),
                )
                .group_by(PushEngagement.delivery_id)
                .all()
            )
            for row_delivery_id, opened, openers in opened_rows:
                key = delivery_to_campaign.get(str(row_delivery_id), "")
                if not key:
                    continue
                bucket = engagement_by_campaign.setdefault(
                    key, {"opened": 0, "openers": 0, "open_tracking": False}
                )
                bucket["opened"] += int(opened or 0)
                # Abunəliklər kampaniyalar arası təkrarsız burada sayılmır —
                # eyni adam iki bildirişi açıbsa bu, iki açan adamdır. Cəmdə
                # `openers` göstərilmir (bax `summarize`).
                bucket["openers"] += int(openers or 0)
                bucket["open_tracking"] = True

    # Birləşmə **hər üç tərəfin** açarı üzərində gedir: göndərilib istifadə
    # olunmayan kampaniya da, (köhnə sətirlərdən) istifadə olunub göndərilməyən
    # kampaniya da görünməlidir. Yalnız bir tərəfi gəzsək yarısı itərdi.
    keys = sorted(set(sends_by_campaign) | set(usage_by_campaign) | set(engagement_by_campaign))
    funnels: list[dict] = []
    for key in keys:
        merged = {
            **sends_by_campaign.get(key, {}),
            **usage_by_campaign.get(key, {}),
            **engagement_by_campaign.get(key, {}),
        }
        funnel = build_funnel(**merged)
        funnel["campaign_id"] = key
        funnels.append(funnel)

    # Panel siyahıda kampaniya ADINI göstərir — ayrı sorğu ilə (id-lər azdır).
    names: dict[str, str] = {}
    if keys:
        for campaign in (
            db.query(HappyHour.id, HappyHour.name)
            .filter(HappyHour.tenant_id == tenant.id, HappyHour.id.in_(keys))
            .all()
        ):
            names[str(campaign.id)] = str(campaign.name or "")
    for funnel in funnels:
        funnel["campaign_name"] = names.get(funnel["campaign_id"], "")

    # Ən çox istifadə olunan əvvəldə — panelin ilk gördüyü rəqəm işlək olmalıdır.
    funnels.sort(key=lambda f: (-int(f["orders"]), -int(f["recipients"])))
    return {
        "days": int(days),
        "since": since.isoformat(),
        "funnels": funnels,
        "summary": summarize(funnels),
    }


# --- P4.3 — planlanmış kütləvi bildiriş ------------------------------------------
# Rol bölgüsü broadcast ilə eynidir: **oxuma** manager-ə, **yazma** admine.
# Planlama göndərmədən fərqli olaraq **sükut saatı ilə bloklanmır**: niyyət
# "sükut bitəndə göndər"dir və scheduler vaxtı avtomatik sürüşdürür. Əks davranış
# admini gecə 02:00-da paneldə gözləməyə məcbur edərdi.


@router.get("/push/schedule")
def list_push_schedules(
    limit: int = Query(50, ge=1, le=200),
    status: str | None = Query(None),
    campaign_id: str | None = Query(None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Planlanmış bildirişlər, ən yaxın vaxt əvvəldə (gözləyənlər üçün).

    Sıra qəsdəndir: panel "növbəti nə göndəriləcək" sualına cavab verir. Terminal
    statuslar (`sent`/`canceled`/`failed`) eyni sorğuda gəlir, amma panel onları
    ayrı blokda göstərir, yoxsa "sabah 09:00" planı keçmiş sətirlər arasında itərdi.
    """
    _ensure_manager(user)
    query = db.query(PushSchedule).filter(PushSchedule.tenant_id == tenant.id)
    clean_status = str(status or "").strip().lower()
    if clean_status in SCHEDULE_STATUSES:
        query = query.filter(PushSchedule.status == clean_status)
    clean_campaign = str(campaign_id or "").strip()
    if clean_campaign:
        query = query.filter(PushSchedule.campaign_id == clean_campaign)
    rows = query.order_by(PushSchedule.scheduled_at.asc()).limit(int(limit)).all()
    return {
        "items": [_push_schedule_public(row) for row in rows],
        "count": len(rows),
        "statuses": list(SCHEDULE_STATUSES),
    }


def _push_schedule_public(row: PushSchedule) -> dict:
    """Plan sətrinin panelə gedən şəkli. `spec_json` **obyekt** kimi açılır.

    Xarab JSON `spec_from_json`-dan keçir — panel həmişə eyni sxemi alır və
    "seqment oxunmadı" halı üçün ayrı kod yazmaq lazım gəlmir.
    """
    from app.services.push_schedules import spec_from_json

    return {
        "id": row.id,
        "title": row.title,
        "body": row.body,
        "url": row.url,
        "audience": spec_from_json(row.spec_json),
        "campaign_id": row.campaign_id,
        "status": row.status,
        "scheduled_at": row.scheduled_at.isoformat() if row.scheduled_at else None,
        "executed_at": row.executed_at.isoformat() if row.executed_at else None,
        "error": row.error,
        "delivery_id": row.delivery_id,
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.post("/push/schedule")
def create_push_schedule(
    payload: PushScheduleIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Planlanmış bildiriş yaradır (göndərmir).

    Şərtlər: mətn boş olmamalı, keçid `https://` olmalı, vaxt 1 dəqiqə–365 gün
    aralığında olmalı. Konfiqurasiya (`config.ok`) **indi yoxlanılmır** — plan
    3 gün sonraya ola bilər və konfiqurasiya o vaxta qədər düzəldilə bilər; onsuz
    da yoxlama var, çünki göndərmə anında `send_bulk_push` konfiqurasiyasız
    göndərmir və plan `failed` yazılır (səbəb `error`-da görünür).
    """
    _ensure_admin(user)

    now = _utcnow()
    scheduled_at = parse_scheduled_at(payload.scheduled_at)
    reason = validate_schedule_window(scheduled_at, now)
    if reason:
        raise HTTPException(status_code=400, detail=reason)

    title, body = sanitize_push_text(payload.title, payload.body)
    if not body:
        raise HTTPException(status_code=400, detail="Bildiriş mətni boşdur.")
    url = str(payload.url or "").strip()
    if url and not url.startswith("https://"):
        raise HTTPException(status_code=400, detail="Keçid ünvanı https:// ilə başlamalıdır.")

    campaign_id = str(payload.campaign_id or "").strip() or None
    if campaign_id:
        campaign = (
            db.query(HappyHour)
            .filter(HappyHour.id == campaign_id, HappyHour.tenant_id == tenant.id)
            .first()
        )
        if not campaign:
            raise HTTPException(status_code=404, detail="Kampaniya tapılmadı")

    spec = _push_audience_spec(payload.audience)
    row = create_schedule(
        db,
        tenant.id,
        title=title,
        body=body,
        scheduled_at=scheduled_at,
        spec=spec,
        url=(url or None),
        campaign_id=campaign_id,
        created_by=user.username,
    )
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="PUSH_SCHEDULE_CREATED",
            details=json.dumps(
                {
                    "schedule_id": row.id,
                    "scheduled_at": scheduled_at.isoformat(),
                    "segment": spec,
                    "campaign_id": campaign_id,
                    "title": title,
                },
                ensure_ascii=False,
            )[:2000],
        )
    )
    db.commit()
    # Sükut saatı planı **bloklamır**: plan göndərilmə anında scheduler tərəfindən
    # sükut bitən ana sürüşdürülür. Panelə bunu açıq deyirik ki, admin "gecə
    # göndəriləcək" deyə səhv düşünməsin.
    quiet = quiet_window_state(
        load_push_settings(db, tenant.id), _tenant_minute_of_day(db, tenant.id)
    )
    return {
        "success": True,
        "schedule": _push_schedule_public(row),
        "deferred_by_quiet": bool(scheduled_at and quiet["inside"]),
        "quiet": quiet,
    }


@router.delete("/push/schedule/{schedule_id}")
def cancel_push_schedule(
    schedule_id: str,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Gözləyən planı ləğv edir.

    Yalnız `pending` ləğv olunur: göndərilmiş planı "ləğv etmək" mümkün deyil
    (bildiriş telefonlardadır), buna görə 409 qaytarılır — panel bunu "artıq getdi"
    kimi göstərir. Sətri silmirik, çünki bu, auditdir.
    """
    _ensure_admin(user)
    row = (
        db.query(PushSchedule)
        .filter(PushSchedule.id == str(schedule_id or "").strip(), PushSchedule.tenant_id == tenant.id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Plan tapılmadı")
    if row.status != PENDING:
        raise HTTPException(
            status_code=409,
            detail=f"Bu plan artıq '{row.status}' statusundadır — ləğv edilə bilməz.",
        )
    row.status = CANCELED
    row.executed_at = _utcnow()
    row.error = f"{user.username} tərəfindən ləğv edildi"
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="PUSH_SCHEDULE_CANCELED",
            details=json.dumps({"schedule_id": row.id}, ensure_ascii=False)[:2000],
        )
    )
    db.commit()
    return {"success": True, "schedule": _push_schedule_public(row)}


@router.patch("/settings/service-fee")
def update_service_fee_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    _set_setting_value(db, tenant.id, "service_fee_percent", max(0, float(payload.get("service_fee_percent") or 0)))
    db.commit()
    return {"success": True}


@router.patch("/settings/table-service")
def update_table_service_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    current = _setting_value(db, tenant.id, "table_service_settings", {"deposit_per_guest_azn": 0, "reservation_lock_hours": 2})
    merged = {
        **current,
        "deposit_per_guest_azn": max(0, float(payload.get("deposit_per_guest_azn") or current.get("deposit_per_guest_azn") or 0)),
        "reservation_lock_hours": max(0, float(payload.get("reservation_lock_hours") if payload.get("reservation_lock_hours") is not None else current.get("reservation_lock_hours") or 2)),
    }
    _set_setting_value(db, tenant.id, "table_service_settings", merged)
    db.commit()
    return {"success": True}


@router.patch("/settings/beverage-service")
def update_beverage_service_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    cleaned = {
        "coffee_selection_mode": "size_only" if str(payload.get("coffee_selection_mode") or "").strip().lower() == "size_only" else "size_and_service",
        "remove_paper_packaging_for_table": bool(payload.get("remove_paper_packaging_for_table", True)),
        "discount_scope": "coffee_only" if str(payload.get("discount_scope") or "").strip().lower() == "coffee_only" else "all_items",
        "summer_promo_enabled": bool(payload.get("summer_promo_enabled", False)),
    }
    _set_setting_value(db, tenant.id, "beverage_service_settings", cleaned)
    db.commit()
    return {"success": True, "beverage_service_settings": cleaned}


@router.patch("/settings/z-report-receipt")
def update_z_report_receipt_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    cleaned = {
        **DEFAULT_Z_REPORT_RECEIPT_SETTINGS,
        **{key: bool(payload.get(key, DEFAULT_Z_REPORT_RECEIPT_SETTINGS[key])) for key in DEFAULT_Z_REPORT_RECEIPT_SETTINGS.keys()},
    }
    _set_setting_value(db, tenant.id, "z_report_receipt_settings", cleaned)
    db.commit()
    return {"success": True, "z_report_receipt_settings": cleaned}


@router.patch("/settings/print-settings")
def update_print_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    cleaned = {
        "use_qz": bool(payload.get("use_qz", False)),
        "printer_name": str(payload.get("printer_name") or "").strip(),
        "kitchen_printer_name": str(payload.get("kitchen_printer_name") or "").strip(),
        "auto_print_kitchen_ticket": bool(payload.get("auto_print_kitchen_ticket", True)),
        "auto_print_receipt": bool(payload.get("auto_print_receipt", True)),
        "paper_width": "80mm" if str(payload.get("paper_width")) == "80mm" else "58mm",
        "print_engine": "raw_escpos" if str(payload.get("print_engine")) == "raw_escpos" else "pixel_html",
    }
    _set_setting_value(db, tenant.id, "print_settings", cleaned)
    db.commit()
    return {"success": True, "print_settings": cleaned}


@router.patch("/settings/session")
def update_session_settings(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """PATCH semantikası: yalnız göndərilən sahələr dəyişir.

    Qeyd (P0.5): burada əvvəl "payload üzərindən qur + bir neçə sahə üçün
    current-a fallback" var idi. Nəticədə göndərilməyən `idle_logout_minutes`
    /`virtual_keyboard_enabled`/`staff_pin_length` sessizcə default-a qayıdırdı
    (avtomatik çıxışın sönməsi riski). İndi hər sahə üçün qayda eynidir:
    açar payload-da yoxdursa (və ya dəyəri `None`-dursa) mövcud dəyər saxlanılır,
    mövcud dəyər yoxdursa DEFAULT_SESSION_SETTINGS-dən götürülür.
    """
    _ensure_admin(user)
    current = _setting_value(db, tenant.id, "session_settings", DEFAULT_SESSION_SETTINGS) or {}
    if not isinstance(current, dict):
        current = {}

    def merge_value(key: str):
        """Omitted/None → current, onu da yoxdursa default. Sahəyə xas təmizləmə sonradan."""
        if key in payload and payload[key] is not None:
            return payload[key]
        if key in current and current[key] is not None:
            return current[key]
        return DEFAULT_SESSION_SETTINGS[key]

    def merged_int(key: str) -> int:
        """Tam ədədə çevir; alınmırsa (zibil dəyər) 0 deyil, mövcud dəyərə qayıt —
        garbage-in avtomatik çıxışı söndürməsin."""
        raw = merge_value(key)
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            try:
                return max(0, int(current.get(key) or 0))
            except (TypeError, ValueError):
                return max(0, int(DEFAULT_SESSION_SETTINGS[key]))

    def merged_pin() -> int:
        """PIN uzunluğu yalnız açıq şəkildə 4/6 göndərildikdə dəyişir.
        Zibil dəyər sessizcə default 4-ə qayıtmır — mövcud dəyər saxlanılır."""
        raw = merge_value("staff_pin_length")
        try:
            pin = int(raw)
        except (TypeError, ValueError):
            pin = None
        if pin in (4, 6):
            return pin
        try:
            current_pin = int(current.get("staff_pin_length"))
        except (TypeError, ValueError):
            current_pin = None
        return current_pin if current_pin in (4, 6) else int(DEFAULT_SESSION_SETTINGS["staff_pin_length"])

    tables_ui = re.fullmatch(
        r"(classic|modern)",
        str(merge_value("tables_ui_mode") or current.get("tables_ui_mode") or "").strip().lower(),
    )
    cleaned = {
        "idle_logout_minutes": merged_int("idle_logout_minutes"),
        "virtual_keyboard_enabled": bool(merge_value("virtual_keyboard_enabled")),
        "staff_pin_length": merged_pin(),
        "theme_mode": _clean_theme_mode(merge_value("theme_mode")),
        "ui_mode": _clean_ui_mode(merge_value("ui_mode")),
        "tables_ui_mode": tables_ui.group(1) if tables_ui else "classic",
        "login_background_url": _normalize_image_url(merge_value("login_background_url")),
        "device_authorization_enabled": bool(merge_value("device_authorization_enabled")),
    }
    _set_setting_value(db, tenant.id, "session_settings", cleaned)
    db.commit()
    return {"success": True, "session_settings": cleaned}


@router.get("/terminals")
def list_terminals(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    terminals = _setting_value(db, tenant.id, "authorized_terminals", []) or []
    if not isinstance(terminals, list):
        terminals = []
    return {"terminals": terminals}


@router.post("/terminals/authorize")
def authorize_terminal(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    terminals = _setting_value(db, tenant.id, "authorized_terminals", []) or []
    if not isinstance(terminals, list):
        terminals = []
    
    new_term = {
        "id": str(payload.get("id") or f"term_{int(datetime.utcnow().timestamp())}"),
        "tenant_id": tenant.id,
        "device_name": str(payload.get("device_name") or "POS Terminal").strip()[:100],
        "device_hash": str(payload.get("device_hash") or "").strip(),
        "device_token": str(payload.get("device_token") or "").strip(),
        "authorized_by": user.username,
        "authorized_at": str(payload.get("authorized_at") or datetime.utcnow().isoformat()),
        "last_seen_at": str(payload.get("last_seen_at") or datetime.utcnow().isoformat()),
        "is_active": True,
    }
    terminals.append(new_term)
    _set_setting_value(db, tenant.id, "authorized_terminals", terminals)
    db.commit()
    return {"terminal": new_term}


class TerminalVerifyIn(BaseModel):
    device_token: str
    device_hash: str = ""


@router.post("/terminals/verify")
def verify_terminal(
    payload: TerminalVerifyIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    token = str(payload.device_token or "").strip()
    if not token:
        return {"authorized": False}
    terminals = _setting_value(db, tenant.id, "authorized_terminals", []) or []
    if not isinstance(terminals, list):
        terminals = []
    
    matched = None
    for term in terminals:
        if term.get("device_token") == token and term.get("is_active", True):
            matched = term
            term["last_seen_at"] = datetime.utcnow().isoformat()
            break
    
    if matched:
        _set_setting_value(db, tenant.id, "authorized_terminals", terminals)
        db.commit()
        return {"authorized": True, "terminal": matched}
    return {"authorized": False}


@router.delete("/terminals/{terminal_id}")
def delete_terminal(
    terminal_id: str,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    terminals = _setting_value(db, tenant.id, "authorized_terminals", []) or []
    if not isinstance(terminals, list):
        terminals = []
    
    updated = [t for t in terminals if str(t.get("id")) != str(terminal_id)]
    _set_setting_value(db, tenant.id, "authorized_terminals", updated)
    db.commit()
    return {"success": True}


@router.patch("/settings/staff-benefits")
def update_staff_benefits(
    payload: dict,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    cleaned = {
        "daily_limit_azn": max(0, float(payload.get("daily_limit_azn") or 0)),
        "allowed_scope": str(payload.get("allowed_scope") or "all"),
        "included_categories": [str(v or "").strip() for v in (payload.get("included_categories") or []) if str(v or "").strip()],
        "included_items": [str(v or "").strip() for v in (payload.get("included_items") or []) if str(v or "").strip()],
        "item_unit_cap_azn": max(0, float(payload.get("item_unit_cap_azn") or 0)),
        "coffee_unit_cap_azn": max(0, float(payload.get("coffee_unit_cap_azn") or 0)),
        "other_unit_cap_azn": max(0, float(payload.get("other_unit_cap_azn") or 0)),
    }
    _set_setting_value(db, tenant.id, "staff_benefits", cleaned)
    db.commit()
    return {"success": True}


@router.patch("/settings/delivery-integrations")
def update_delivery_integrations_settings(
    payload: DeliveryIntegrationsIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    settings_map = _settings_value_map(db, tenant.id)
    getv = lambda key, default: _setting_value_from_map(settings_map, key, default)
    existing = getv(
        "delivery_integrations",
        {
            "bolt_food_enabled": False,
            "bolt_food_provider_id": "",
            "bolt_food_secret_key": "",
            "wolt_enabled": False,
            "wolt_venue_id": "",
            "wolt_client_secret": "",
        },
    )

    bolt_secret = payload.bolt_food_secret_key.strip()
    if bolt_secret == "***":
        bolt_secret = existing.get("bolt_food_secret_key", "")

    wolt_secret = payload.wolt_client_secret.strip()
    if wolt_secret == "***":
        wolt_secret = existing.get("wolt_client_secret", "")

    cleaned = {
        "bolt_food_enabled": bool(payload.bolt_food_enabled),
        "bolt_food_provider_id": str(payload.bolt_food_provider_id or "").strip(),
        "bolt_food_secret_key": bolt_secret,
        "wolt_enabled": bool(payload.wolt_enabled),
        "wolt_venue_id": str(payload.wolt_venue_id or "").strip(),
        "wolt_client_secret": wolt_secret,
    }
    _set_setting_value(db, tenant.id, "delivery_integrations", cleaned)
    db.commit()
    return {"success": True}


@router.get("/yield/batches/active")
def list_active_doner_batches(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    rows = (
        db.query(DonerBatch)
        .filter(DonerBatch.tenant_id == tenant.id, DonerBatch.status == "OPEN")
        .order_by(DonerBatch.opened_at.desc())
        .all()
    )
    return [
        {
            "id": row.id,
            "inventory_name": row.inventory_name,
            "meat_type": row.meat_type,
            "opened_by": row.opened_by,
            "opened_at": row.opened_at.isoformat() if row.opened_at else None,
            "raw_weight_kg": str(row.raw_weight_kg or 0),
            "raw_to_ready_ratio": str(row.raw_to_ready_ratio or 1),
            "expected_ready_weight_kg": str(row.expected_ready_weight_kg or 0),
            "sold_ready_weight_kg": str(row.sold_ready_weight_kg or 0),
            "deducted_raw_weight_kg": str(row.deducted_raw_weight_kg or 0),
            "notes": row.notes,
        }
        for row in rows
    ]


@router.post("/yield/batches/open")
def open_doner_batch(
    payload: DonerBatchOpenIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_manager(user)
    inventory_name = str(payload.inventory_name or "").strip()
    if not inventory_name:
        raise HTTPException(status_code=400, detail="Inventory name is required")
    if Decimal(str(payload.raw_weight_kg or 0)) <= 0:
        raise HTTPException(status_code=400, detail="Raw weight must be > 0")
    settings = _yield_settings(db, tenant.id)
    profile = dict((settings.get("profiles") or {}).get(str(payload.meat_type or "beef").strip().lower()) or {})
    ratio = Decimal(str(payload.raw_to_ready_ratio or profile.get("raw_to_ready_ratio") or 1)).quantize(Decimal("0.0001"))
    raw_weight = Decimal(str(payload.raw_weight_kg)).quantize(Decimal("0.001"))
    expected_ready_weight = (raw_weight / ratio).quantize(Decimal("0.001")) if ratio > 0 else Decimal("0.000")
    row = DonerBatch(
        tenant_id=tenant.id,
        inventory_name=inventory_name,
        meat_type=str(payload.meat_type or "beef").strip().lower() or "beef",
        opened_by=user.username,
        raw_weight_kg=raw_weight,
        raw_to_ready_ratio=ratio,
        expected_ready_weight_kg=expected_ready_weight,
        sold_ready_weight_kg=Decimal("0.000"),
        deducted_raw_weight_kg=Decimal("0.000"),
        notes=str(payload.notes or "").strip() or None,
        status="OPEN",
    )
    db.add(row)
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="DONER_BATCH_OPENED",
            details=json.dumps(
                {
                    "inventory_name": inventory_name,
                    "meat_type": row.meat_type,
                    "raw_weight_kg": str(raw_weight),
                    "raw_to_ready_ratio": str(ratio),
                    "expected_ready_weight_kg": str(expected_ready_weight),
                },
                ensure_ascii=False,
            ),
        )
    )
    db.commit()
    db.refresh(row)
    return {
        "success": True,
        "id": row.id,
        "expected_ready_weight_kg": str(expected_ready_weight),
    }


@router.post("/yield/batches/{batch_id}/close")
def close_doner_batch(
    batch_id: str,
    payload: DonerBatchCloseIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_manager(user)
    row = db.query(DonerBatch).filter(DonerBatch.id == batch_id, DonerBatch.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Batch not found")
    if str(row.status or "").upper() == "CLOSED":
        raise HTTPException(status_code=400, detail="Batch already closed")
    actual_remaining = Decimal(str(payload.actual_remaining_raw_weight_kg or 0)).quantize(Decimal("0.001"))
    if actual_remaining < 0:
        raise HTTPException(status_code=400, detail="Remaining raw weight cannot be negative")

    expected_raw_consumption = Decimal(str(row.deducted_raw_weight_kg or 0)).quantize(Decimal("0.001"))
    actual_raw_consumption = max(Decimal("0.000"), Decimal(str(row.raw_weight_kg or 0)) - actual_remaining).quantize(Decimal("0.001"))
    variance_percent = (
        Decimal("0.00")
        if expected_raw_consumption <= 0
        else ((actual_raw_consumption - expected_raw_consumption) / expected_raw_consumption * Decimal("100")).quantize(Decimal("0.01"))
    )
    tolerance = Decimal(str(_yield_settings(db, tenant.id).get("variance_tolerance_percent") or 5)).quantize(Decimal("0.01"))
    flagged = variance_percent.copy_abs() > tolerance
    reason = "israf/oğurluq" if flagged else "normal"

    row.actual_remaining_raw_weight_kg = actual_remaining
    row.variance_percent = variance_percent
    row.status = "CLOSED"
    row.closed_at = datetime.utcnow()
    row.notes = str(payload.notes or row.notes or "").strip() or None

    db.add(
        WasteLog(
            tenant_id=tenant.id,
            batch_id=row.id,
            inventory_name=row.inventory_name,
            meat_type=row.meat_type,
            expected_raw_consumption_kg=expected_raw_consumption,
            actual_raw_consumption_kg=actual_raw_consumption,
            variance_percent=variance_percent,
            tolerance_percent=tolerance,
            flagged=flagged,
            reason=reason,
            notes=row.notes,
            created_by=user.username,
        )
    )
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="DONER_BATCH_CLOSED",
            details=json.dumps(
                {
                    "batch_id": row.id,
                    "inventory_name": row.inventory_name,
                    "expected_raw_consumption_kg": str(expected_raw_consumption),
                    "actual_raw_consumption_kg": str(actual_raw_consumption),
                    "variance_percent": str(variance_percent),
                    "tolerance_percent": str(tolerance),
                    "flagged": flagged,
                    "reason": reason,
                },
                ensure_ascii=False,
            ),
        )
    )
    db.commit()
    return {
        "success": True,
        "flagged": flagged,
        "reason": reason,
        "variance_percent": str(variance_percent),
        "expected_raw_consumption_kg": str(expected_raw_consumption),
        "actual_raw_consumption_kg": str(actual_raw_consumption),
    }


@router.get("/yield/waste-logs")
def list_yield_waste_logs(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    rows = (
        db.query(WasteLog)
        .filter(WasteLog.tenant_id == tenant.id)
        .order_by(WasteLog.created_at.desc())
        .limit(100)
        .all()
    )
    return [
        {
            "id": row.id,
            "batch_id": row.batch_id,
            "inventory_name": row.inventory_name,
            "meat_type": row.meat_type,
            "expected_raw_consumption_kg": str(row.expected_raw_consumption_kg or 0),
            "actual_raw_consumption_kg": str(row.actual_raw_consumption_kg or 0),
            "variance_percent": str(row.variance_percent or 0),
            "tolerance_percent": str(row.tolerance_percent or 0),
            "flagged": bool(row.flagged),
            "reason": row.reason,
            "notes": row.notes,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@router.post("/emails/send")
def send_email(
    payload: SendEmailIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    cfg = _setting_value(
        db,
        tenant.id,
        "email_settings",
        {"enabled": False, "provider": "none", "resend_api_key": "", "sender_email": "", "recipient_emails": [], "webhook_url": "", "timeout_sec": 15},
    )
    if not cfg.get("enabled") or cfg.get("provider") == "none":
        raise HTTPException(status_code=400, detail="Email provider disabled")

    recipients = payload.recipients or cfg.get("recipient_emails") or []
    recipients = [str(v or "").strip() for v in recipients if str(v or "").strip()]
    if not recipients:
        raise HTTPException(status_code=400, detail="Recipient email list is empty")

    timeout_sec = max(5, int(cfg.get("timeout_sec") or 15))
    provider = str(cfg.get("provider") or "none").strip().lower()

    try:
        if provider == "webhook":
            webhook_url = str(cfg.get("webhook_url") or "").strip()
            if not webhook_url:
                raise HTTPException(status_code=400, detail="Webhook URL is empty")
            req = urllib_request.Request(
                webhook_url,
                data=json.dumps(
                    {
                        "to": recipients,
                        "from": cfg.get("sender_email") or "",
                        "subject": payload.subject,
                        "html": payload.html,
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib_request.urlopen(req, timeout=timeout_sec) as response:
                status_code = int(getattr(response, "status", 200))
                if status_code >= 400:
                    raise HTTPException(status_code=500, detail=f"Webhook failed: {status_code}")
            return {"success": True, "message": "Webhook sent"}

        resend_api_key = str(cfg.get("resend_api_key") or "").strip()
        sender_email = str(cfg.get("sender_email") or "").strip()
        if not resend_api_key or not sender_email:
            raise HTTPException(status_code=400, detail="Resend config incomplete")
        req = urllib_request.Request(
            "https://api.resend.com/emails",
            data=json.dumps(
                {
                    "from": sender_email,
                    "to": recipients,
                    "subject": payload.subject,
                    "html": payload.html,
                }
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {resend_api_key}",
            },
            method="POST",
        )
        with urllib_request.urlopen(req, timeout=timeout_sec) as response:
            status_code = int(getattr(response, "status", 200))
            body = response.read().decode("utf-8") if hasattr(response, "read") else ""
            if status_code >= 400:
                raise HTTPException(status_code=500, detail=f"Resend failed: {status_code} {body}")
        return {"success": True, "message": "Resend sent"}
    except HTTPError as exc:
        detail = exc.read().decode("utf-8") if hasattr(exc, "read") else str(exc)
        raise HTTPException(status_code=500, detail=f"Email send failed: {detail}")
    except URLError as exc:
        raise HTTPException(status_code=500, detail=f"Email send failed: {exc.reason}")


@router.get("/business-profile")
def get_business_profile(
    response: Response,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    row = db.query(BusinessProfile).filter(BusinessProfile.tenant_id == tenant.id).first()
    response.headers["Cache-Control"] = "private, max-age=30, stale-while-revalidate=300"
    if not row:
        return {
            "tenant_id": tenant.id,
            "company_name": tenant.name,
            "voen": "",
            "phone": "",
            "address": "",
            "website": f"https://{tenant.domain}",
            "logo_url": "",
            "receipt_footer": "Bizi secdiyiniz ucun tesekkur edirik!",
            "tax_regime": "simplified",
            "vat_rate": 18,
            "nka_registration_no": "",
            "fiscal_enabled": False,
        }
    return {
        "tenant_id": tenant.id,
        "company_name": row.company_name,
        "voen": row.voen or "",
        "phone": row.phone or "",
        "address": row.address or "",
        "website": row.website or "",
        "logo_url": row.logo_url or "",
        "receipt_footer": row.receipt_footer or "",
        "tax_regime": getattr(row, "tax_regime", "simplified") or "simplified",
        "vat_rate": float(getattr(row, "vat_rate", 18) if getattr(row, "vat_rate", None) is not None else 18),
        "nka_registration_no": getattr(row, "nka_registration_no", "") or "",
        "fiscal_enabled": bool(getattr(row, "fiscal_enabled", False)),
    }


@router.get("/public-branding")
def get_public_branding(
    response: Response,
    tenant_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    resolved_tenant = tenant
    requested_tenant_id = str(tenant_id or "").strip()
    if requested_tenant_id:
        requested_tenant = (
            db.query(Tenant)
            .filter(Tenant.id == requested_tenant_id, Tenant.status == "active")
            .first()
        )
        if requested_tenant:
            resolved_tenant = requested_tenant

    row = db.query(BusinessProfile).filter(BusinessProfile.tenant_id == resolved_tenant.id).first()
    feedback_settings = _setting_value(db, resolved_tenant.id, "feedback_settings", DEFAULT_FEEDBACK_SETTINGS)
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
    if not isinstance(feedback_settings, dict):
        feedback_settings = DEFAULT_FEEDBACK_SETTINGS
    google_review_url = str(feedback_settings.get("google_review_url") or "").strip()
    
    qr_menu_settings = _setting_value(db, resolved_tenant.id, "qr_menu_settings", {})
    customer_app_settings = _setting_value(db, resolved_tenant.id, "customer_app_settings", {})
    session_settings = _setting_value(db, resolved_tenant.id, "session_settings", DEFAULT_SESSION_SETTINGS) or {}
    
    hero_image = ""
    if isinstance(qr_menu_settings, dict):
        hero_image = qr_menu_settings.get("hero_image_url") or ""
        
    bg_image = ""
    if isinstance(customer_app_settings, dict):
        bg_image = customer_app_settings.get("background_image_url") or ""

    login_bg = ""
    device_auth = False
    staff_pin_len = 4
    if isinstance(session_settings, dict):
        login_bg = session_settings.get("login_background_url") or ""
        device_auth = bool(session_settings.get("device_authorization_enabled", False))
        staff_pin_len = 4 if int(session_settings.get("staff_pin_length") or 4) == 4 else 6

    if not row:
      return {
          "tenant_id": resolved_tenant.id,
          "company_name": resolved_tenant.name,
          "website": f"https://{resolved_tenant.domain}",
          "logo_url": "",
          "receipt_footer": "Bizi secdiyiniz ucun tesekkur edirik!",
          "google_review_url": google_review_url,
          "hero_image_url": _public_image_url(hero_image),
          "background_image_url": _public_image_url(bg_image),
          "login_background_url": _public_image_url(login_bg),
          "device_authorization_enabled": device_auth,
          "staff_pin_length": staff_pin_len,
      }
    return {
        "tenant_id": resolved_tenant.id,
        "company_name": row.company_name,
        "website": row.website or f"https://{resolved_tenant.domain}",
        "logo_url": _public_image_url(row.logo_url),
        "receipt_footer": row.receipt_footer or "",
        "google_review_url": google_review_url,
        "hero_image_url": _public_image_url(hero_image),
        "background_image_url": _public_image_url(bg_image),
        "login_background_url": _public_image_url(login_bg),
        "device_authorization_enabled": device_auth,
        "staff_pin_length": staff_pin_len,
    }


@router.get("/customer-app/bootstrap")
def get_customer_app_bootstrap(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    branding = db.query(BusinessProfile).filter(BusinessProfile.tenant_id == tenant.id).first()
    app_settings = _setting_value(
        db,
        tenant.id,
        "customer_app_settings",
        {
            "enabled": True,
            "app_name": "Loyalty Club",
            "consent_text": "Mən loyallıq proqramına qoşulmağa və şəxsi reward hesabımın yaradılmasına razıyam.",
            "join_customer_type": "golden",
            "join_discount_percent": 5,
            "background_color": "#0b1220",
            "primary_color": "#facc15",
            "accent_color": "#22d3ee",
            "hero_title": "Xoş gəldiniz",
            "hero_subtitle": "QR-ni skan et və reward dünyasına qoşul.",
        },
    )
    return {
        "tenant_id": tenant.id,
        "enabled": bool(app_settings.get("enabled", True)),
        # P1.4 — SDK-nın init edəcəyi app id göndəricinin işlətdiyi mənbə ilə **eyni
        # prioritetlə** həll olunur (tenant → platforma). Əvvəl yalnız blobdaki
        # tenant dəyəri qaytarılırdı: boş olanda brauzer heç bir app-a abunə olmurdu,
        # yəni platforma açarları düz olsa da push getmirdi.
        "onesignal_app_id": client_app_id_for_tenant(db, tenant.id),
        "registration_mode": str(app_settings.get("registration_mode") or "full"),
        # F5.3 — Pass Type ID sertifikatı yoxdursa frontend "Wallet-ə əlavə et"
        # düyməsini gizlədir (saxta imzalı pass iOS tərəfində rədd edilir).
        "wallet_pass_enabled": _wallet_pass_configured(),
        "customer_app_settings": app_settings,
        "branding": {
            "company_name": branding.company_name if branding else tenant.name,
            "website": (branding.website if branding else f"https://{tenant.domain}") or f"https://{tenant.domain}",
            "logo_url": _public_image_url(branding.logo_url if branding else ""),
            "app_name": str(app_settings.get("app_name") or "Loyalty Club"),
            "hero_title": str(app_settings.get("hero_title") or "Xoş gəldiniz"),
            "hero_subtitle": str(app_settings.get("hero_subtitle") or "QR-ni skan et və reward dünyasına qoşul."),
            "background_color": str(app_settings.get("background_color") or "#0b1220"),
            "primary_color": str(app_settings.get("primary_color") or "#facc15"),
            "accent_color": str(app_settings.get("accent_color") or "#22d3ee"),
        },
        "consent_text": str(app_settings.get("consent_text") or "Mən loyallıq proqramına qoşulmağa və şəxsi reward hesabımın yaradılmasına razıyam."),
        "join_customer_type": str(app_settings.get("join_customer_type") or "golden"),
        "join_discount_percent": float(app_settings.get("join_discount_percent") or 5),
    }


@router.get("/public-menu-bootstrap")
def get_public_menu_bootstrap(
    response: Response,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
    branding = db.query(BusinessProfile).filter(BusinessProfile.tenant_id == tenant.id).first()
    qr_menu_settings = _setting_value(
        db,
        tenant.id,
        "qr_menu_settings",
        {
            "enabled": True,
            "hero_title": "QR Menu",
            "hero_subtitle": "Telefonunuzdan menyuya baxın",
            "show_prices": True,
            "show_images": True,
            "show_descriptions": True,
            "poster_title": "Menyuya baxmaq üçün skan et",
            "poster_subtitle": "Telefon kameranızı QR üzərinə yönəldin",
            "background_color": "#0f0f0f",
            "surface_color": "#1a1a1a",
            "text_color": "#ffffff",
            "primary_color": "#facc15",
            "accent_color": "#facc15",
            "hero_image_url": "",
            "poster_image_url": "",
            "poster_background_color": "#facc15",
            "logo_shape": "rounded",
            "font_family": "",
            "custom_font_url": "",
            "theme_preset": "dark",
            "layout_preset": "classic",
        },
    )
    app_settings = _setting_value(
        db,
        tenant.id,
        "customer_app_settings",
        {
            "background_color": "#0b1220",
            "primary_color": "#facc15",
            "accent_color": "#22d3ee",
        },
    )
    # primary_color / accent_color: prefer qr_menu_settings, fallback to customer_app_settings
    resolved_primary = str(qr_menu_settings.get("primary_color") or app_settings.get("primary_color") or "#facc15")
    resolved_accent = str(qr_menu_settings.get("accent_color") or app_settings.get("accent_color") or "#facc15")
    return {
        "tenant_id": tenant.id,
        "enabled": bool(qr_menu_settings.get("enabled", True)),
        "branding": {
            "company_name": branding.company_name if branding else tenant.name,
            "logo_url": _public_image_url(branding.logo_url if branding else ""),
            "hero_title": str(qr_menu_settings.get("hero_title") or "QR Menu"),
            "hero_subtitle": str(qr_menu_settings.get("hero_subtitle") or "Telefonunuzdan menyuya baxın"),
            "poster_title": str(qr_menu_settings.get("poster_title") or "Menyuya baxmaq üçün skan et"),
            "poster_subtitle": str(qr_menu_settings.get("poster_subtitle") or "Telefon kameranızı QR üzərinə yönəldin"),
            "background_color": str(qr_menu_settings.get("background_color") or "#0f0f0f"),
            "surface_color": str(qr_menu_settings.get("surface_color") or "#1a1a1a"),
            "text_color": str(qr_menu_settings.get("text_color") or "#ffffff"),
            "hero_image_url": _public_image_url(qr_menu_settings.get("hero_image_url")),
            "poster_image_url": _public_image_url(qr_menu_settings.get("poster_image_url")),
            "poster_background_color": str(qr_menu_settings.get("poster_background_color") or "#facc15"),
            "logo_shape": str(qr_menu_settings.get("logo_shape") or "rounded"),
            "primary_color": resolved_primary,
            "accent_color": resolved_accent,
            "font_family": str(qr_menu_settings.get("font_family") or ""),
            "custom_font_url": str(qr_menu_settings.get("custom_font_url") or ""),
            "theme_preset": str(qr_menu_settings.get("theme_preset") or "dark"),
            "layout_preset": str(qr_menu_settings.get("layout_preset") or "classic"),
            "splash_type": str(qr_menu_settings.get("splash_type") or "none"),
            "splash_url": str(qr_menu_settings.get("splash_url") or ""),
            "splash_duration_ms": int(qr_menu_settings.get("splash_duration_ms") or 3000),
            "splash_overlay_text": str(qr_menu_settings.get("splash_overlay_text") or ""),
            "splash_bg_color": str(qr_menu_settings.get("splash_bg_color") or "#000000"),
            "phone": str(branding.phone or "") if branding else "",
            "address": str(branding.address or "") if branding else "",
        },
        "show_prices": bool(qr_menu_settings.get("show_prices", True)),
        "show_images": bool(qr_menu_settings.get("show_images", True)),
        "show_descriptions": bool(qr_menu_settings.get("show_descriptions", True)),
    }


class PublicTableServiceIn(BaseModel):
    action: str  # "call_waiter" | "request_bill"
    table_label: str
    payment_method: str | None = None
    note: str | None = None


@router.post("/public-table-service")
def public_table_service(
    payload: PublicTableServiceIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    action = payload.action.strip().lower()
    table = payload.table_label.strip() or "Masa"
    pay_method = (payload.payment_method or "").strip().lower()
    pay_label = "Kart ilə" if pay_method == "card" else "Nağd" if pay_method == "cash" else ""

    if action == "call_waiter":
        title = f"🔔 Ofisiant Çağırışı: {table}"
        msg = f"{table} ofisiant çağırır."
    elif action == "request_bill":
        title = f"🧾 Hesab Tələbi: {table}"
        msg = f"{table} hesab istəyir" + (f" ({pay_label})" if pay_label else "") + "."
    else:
        title = f"Masa Məlumatı: {table}"
        msg = f"{table} bildiriş göndərdi: {payload.note or ''}"

    # Notify all active staff members
    staff_users = db.query(User).filter(
        User.tenant_id == tenant.id,
        User.is_active == True,
    ).all()

    for s_user in staff_users:
        db.add(
            StaffNotification(
                tenant_id=tenant.id,
                username=s_user.username,
                title=title,
                message=msg,
                meta_json=json.dumps(
                    {
                        "action": action,
                        "table_label": table,
                        "payment_method": pay_method,
                        "note": payload.note or "",
                        "created_at": _utcnow().isoformat(),
                    },
                    ensure_ascii=False,
                ),
                is_read=False,
            )
        )
    db.commit()
    return {"success": True, "message": "Bildiriş komandaya çatdırıldı"}


@router.post("/customer-app/enroll")
def enroll_customer_app(
    payload: dict,
    request: Request,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    if app_settings.customer_consent_required and not bool(payload.get("consent_accepted", False)):
        raise HTTPException(status_code=400, detail="Consent must be accepted")

    # HƏDD: eyni IP-dən 10 dəqiqədə 5+ qeydiyyat → 429. slowapi əlavə etməmək üçün
    # mövcud CustomerConsent sətirləri üzərindən sayılır (işçi sayından asılı deyil,
    # bütün proseslərdə eyni DB-dən oxunur). İctimai join QR kodu ilə spam vektoru.
    enroll_ip = _request_ip(request)
    if enroll_ip:
        recent_enrolls = db.query(func.count(CustomerConsent.id)).filter(
            CustomerConsent.tenant_id == tenant.id,
            CustomerConsent.source == "qr_customer_app",
            CustomerConsent.ip_address == enroll_ip,
            CustomerConsent.accepted_at >= datetime.utcnow() - timedelta(minutes=10),
        ).scalar()
        if recent_enrolls and recent_enrolls >= 5:
            raise HTTPException(
                status_code=429,
                detail="Çox sayda qeydiyyat cəhdi. Bir neçə dəqiqə sonra yenidən cəhd edin.",
            )

    tenant_app_settings = _setting_value(db, tenant.id, "customer_app_settings", {"enabled": True})
    if not bool(tenant_app_settings.get("enabled", True)):
        raise HTTPException(status_code=403, detail="Customer app is disabled for this tenant")

    registration_mode = str(payload.get("registration_mode") or tenant_app_settings.get("registration_mode") or "full").strip().lower()
    email = payload.get("email")
    if isinstance(email, str) and email.strip():
        email = email.lower().strip()
    else:
        email = None

    # F5.1 — e-poçt bilmək hesaba girmək üçün kifayət etmirdi (account takeover).
    # Bu qapı əvvəl YALNIZ `full` rejimində işləyirdi; `simple` rejimində təkrar e-poçt
    # yeni kart verirdi ki, sızdırma və hesab çoxaltma yoludur. İndi hər iki rejimdə
    # eyni qayda: token qaytarılmır, giriş yalnız telefon OTP ilədir.
    if email:
        existing_customer = db.query(Customer).filter(Customer.tenant_id == tenant.id, Customer.email == email).first()
        if existing_customer:
            raise HTTPException(
                status_code=409,
                detail="Bu e-poçt artıq qeydiyyatdan keçib. Giriş üçün telefon nömrənizlə SMS kodundan istifadə edin.",
            )

    card_id = f"QR-{secrets.token_hex(4).upper()}"
    while db.query(Customer).filter(Customer.tenant_id == tenant.id, Customer.card_id == card_id).first():
        card_id = f"QR-{secrets.token_hex(4).upper()}"
    secret_token = secrets.token_urlsafe(18)
    join_type = _clean_customer_type(tenant_app_settings.get("join_customer_type") or "golden")
    raw_join_discount = Decimal(str(tenant_app_settings.get("join_discount_percent") or 0))
    join_discount = max(Decimal("0"), min(Decimal("100"), raw_join_discount))
    clean_name = _clean_customer_name(payload.get("name")) if payload.get("name") and registration_mode != "simple" else None
    parsed_birth = _parse_birth_date(payload.get("birth_date")) if payload.get("birth_date") else None
    customer = Customer(
        tenant_id=tenant.id,
        card_id=card_id,
        type=join_type,
        stars=0,
        discount_percent=join_discount,
        secret_token=secret_token,
        name=clean_name,
        email=email,
        birth_date=parsed_birth,
    )
    db.add(customer)
    db.add(
        CustomerConsent(
            tenant_id=tenant.id,
            card_id=card_id,
            consent_type="customer_app",
            accepted=True,
            source="qr_customer_app",
            ip_address=_request_ip(request),
            user_agent=str(request.headers.get("user-agent") or "")[:255],
            accepted_at=datetime.utcnow(),
        )
    )
    db.add(
        Notification(
            tenant_id=tenant.id,
            card_id=card_id,
            message="Loyalty club hesabınız yaradıldı. QR kartınızı kassada göstərə bilərsiniz.",
            is_read=False,
        )
    )
    db.commit()
    return {"success": True, "card_id": card_id, "token": secret_token}


class SavePushTokenIn(BaseModel):
    card_id: str
    push_token: str
    token: str


@router.post("/crm/push-token")
def save_push_token(
    payload: SavePushTokenIn,
    db: Session = Depends(get_db),
    tenant = Depends(get_tenant),
):
    customer = _resolve_customer_session(db, tenant.id, payload.card_id, payload.token)
    config, push_settings = resolve_tenant_push_config(db, tenant.id)
    # F5.4 — native cihaz tokeni OneSignal abunəliyinə çevrilir ki, seqment
    # süzgəci onu atmasın və tətbiq istifadəçiləri də bildiriş alsın.
    # Brauzer tokeni (artıq UUID) olduğu kimi qalır.
    if bool(push_settings.get("enabled", True)):
        customer.push_token = register_native_token(config, payload.push_token)
    else:
        customer.push_token = payload.push_token
    db.commit()
    return {"success": True}


class DeleteAccountIn(BaseModel):
    card_id: str
    token: str


@router.post("/customer-app/delete-account")
def delete_customer_account(
    payload: DeleteAccountIn,
    db: Session = Depends(get_db),
    tenant = Depends(get_tenant),
):
    """F5.5 — App Store 5.1.1: tətbiq daxilində hesab silmə.

    Şəxsi məlumatlar (ad, e-poçt, telefon, doğum tarixi, push token) və razılıq
    qeydləri silinir. Sifariş/satış/loyallıq tarixçəsi biznes qeydi kimi
    `card_id` ilə qalır — artıq heç bir şəxsi məlumatla bağlanmır.
    """
    customer = _resolve_customer_session(db, tenant.id, payload.card_id, payload.token)
    card_id = customer.card_id
    db.query(CustomerConsent).filter(
        CustomerConsent.tenant_id == tenant.id, CustomerConsent.card_id == card_id
    ).delete(synchronize_session=False)
    db.query(Notification).filter(
        Notification.tenant_id == tenant.id, Notification.card_id == card_id
    ).delete(synchronize_session=False)
    db.delete(customer)
    db.commit()
    return {"success": True}


# ---------------------------------------------------------------------------
# F3/F6 — epoint.az onlayn ödəniş (test rejimi)
# Açarlar (EPOINT_PUBLIC_KEY/EPOINT_PRIVATE_KEY) gələnə qədər 503 qaytarılır.
# ---------------------------------------------------------------------------


def _epoint_order_total(order: KitchenOrder) -> Decimal:
    """Sifarişin məbləği serverdə items_json-dan hesablanır — client-dan götürülmür."""
    total = Decimal("0")
    try:
        rows = json.loads(order.items_json or "[]")
    except ValueError:
        return total
    for row in rows if isinstance(rows, list) else []:
        try:
            total += Decimal(str(row.get("price") or 0)) * max(1, int(row.get("qty") or 1))
        except Exception:
            continue
    return total


class PaymentCreateIn(BaseModel):
    card_id: str
    token: str
    order_id: str
    language: str | None = None


class PaymentStatusIn(BaseModel):
    card_id: str
    token: str
    transaction: str


@router.post("/customer-app/payment/create")
def create_customer_payment(
    payload: PaymentCreateIn,
    db: Session = Depends(get_db),
    tenant = Depends(get_tenant),
):
    """Sifariş üçün epoint ödənişi yaradır → bank səhifəsinə redirect_url."""
    if not epoint_service.epoint_configured():
        raise HTTPException(status_code=503, detail="Onlayn ödəniş hələ konfiqurasiya olunmayıb")
    customer = _resolve_customer_session(db, tenant.id, payload.card_id, payload.token)
    order = (
        db.query(KitchenOrder)
        .filter(
            KitchenOrder.tenant_id == tenant.id,
            KitchenOrder.id == str(payload.order_id or ""),
            KitchenOrder.card_id == customer.card_id,
        )
        .first()
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Sifariş tapılmadı")
    total = _epoint_order_total(order)
    if total <= 0:
        raise HTTPException(status_code=400, detail="Sifarişin məbləği sıfırdır")
    amount = str(total.quantize(Decimal("0.01")))
    try:
        resp = epoint_service.create_payment(
            amount=amount,
            order_id=order.id,
            description="Onlayn sifariş ödənişi",
            language=payload.language,
        )
    except epoint_service.EpointError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    row = EpointPayment(
        tenant_id=tenant.id,
        card_id=customer.card_id,
        order_id=order.id,
        amount=total.quantize(Decimal("0.01")),
        currency="AZN",
        transaction=str(resp.get("transaction") or "") or None,
        status="new",
    )
    db.add(row)
    db.commit()
    return {
        "redirect_url": resp["redirect_url"],
        "transaction": row.transaction,
        "order_id": order.id,
        "amount": amount,
    }


@router.post("/customer-app/payment/status")
def customer_payment_status(
    payload: PaymentStatusIn,
    db: Session = Depends(get_db),
    tenant = Depends(get_tenant),
):
    """epoint-dən status yoxlayır, lokal qeydi yeniləyir (yalnız öz ödənişi)."""
    if not epoint_service.epoint_configured():
        raise HTTPException(status_code=503, detail="Onlayn ödəniş hələ konfiqurasiya olunmayıb")
    customer = _resolve_customer_session(db, tenant.id, payload.card_id, payload.token)
    row = (
        db.query(EpointPayment)
        .filter(
            EpointPayment.tenant_id == tenant.id,
            EpointPayment.card_id == customer.card_id,
            EpointPayment.transaction == str(payload.transaction or ""),
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Ödəniş tapılmadı")
    try:
        resp = epoint_service.get_status(row.transaction or "")
    except epoint_service.EpointError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    row.status = str(resp.get("status") or row.status)
    row.code = str(resp.get("code") or "") or None
    row.rrn = str(resp.get("rrn") or "") or None
    row.message = str(resp.get("message") or "") or None
    db.commit()
    return {
        "status": row.status,
        "code": row.code,
        "rrn": row.rrn,
        "message": row.message,
        "order_id": row.order_id,
        "amount": str(row.amount),
    }


@router.post("/customer-app/payment/callback")
async def epoint_payment_callback(
    data: str = Form(...),
    signature: str = Form(...),
    db: Session = Depends(get_db),
):
    """epoint result_url callback — SHA1 imzası yoxlanır, status yenilənir.

    Auth/tenant asılılığı yoxdur (epoint serverlərindən gəlir); təhlükəsizlik
    imza yoxlamasıdır (timing-safe compare). URL epoint merchant panelində
    `result_url` kimi qeyd olunur.
    """
    if not epoint_service.epoint_configured():
        raise HTTPException(status_code=503, detail="epoint konfiqurasiya olunmayıb")
    private_key = str(app_settings.epoint_private_key or "")
    if not epoint_service.verify_signature(data, signature, private_key):
        raise HTTPException(status_code=403, detail="epoint imzası etibarsız")
    try:
        payload = epoint_service.decode_data(data)
    except epoint_service.EpointError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    tx = str(payload.get("transaction") or "").strip()
    order_ref = str(payload.get("order_id") or "").strip()
    row = None
    if tx:
        row = db.query(EpointPayment).filter(EpointPayment.transaction == tx).first()
    if row is None and order_ref:
        row = (
            db.query(EpointPayment)
            .filter(EpointPayment.order_id == order_ref)
            .order_by(EpointPayment.created_at.desc())
            .first()
        )
    if row is None:
        # İmza düzgündür, amma bizim qeyd yoxdur (məs. panel-də test ödənişi).
        logger.warning({"event": "epoint_callback_unknown", "order_id": order_ref, "transaction": tx})
        return {"status": "received"}
    row.status = str(payload.get("status") or row.status)
    row.code = str(payload.get("code") or "") or None
    row.rrn = str(payload.get("rrn") or "") or None
    row.message = str(payload.get("message") or "") or None
    db.commit()
    return {"status": "success"}


def _get_totp_for_phone(phone: str) -> pyotp.TOTP:
    normalized = "".join(filter(str.isdigit, phone))
    key_material = f"{normalized}:{app_settings.jwt_secret}"
    hasher = hashlib.sha256(key_material.encode())
    b32_secret = base64.b32encode(hasher.digest())[:32].decode().upper()
    return pyotp.TOTP(b32_secret, digits=4, interval=300)


class SendOtpIn(BaseModel):
    phone: str


class VerifyOtpIn(BaseModel):
    phone: str
    code: str
    join_customer_type: str | None = "golden"
    join_discount_percent: float | None = 0.0
    name: str | None = None
    birth_date: str | None = None


@router.post("/customer-app/otp/send")
def send_customer_otp(
    payload: SendOtpIn,
    db: Session = Depends(get_db),
    tenant = Depends(get_tenant),
):
    phone = payload.phone.strip()
    if not phone or len(phone) < 7:
        raise HTTPException(status_code=400, detail="Telefon nömrəsi düzgün deyil")
    
    totp = _get_totp_for_phone(phone)
    code = totp.now()
    
    print(f"\n[OTP SMS GATEWAY] Sending code {code} to {phone}\n")
    logger.info(f"[OTP SMS GATEWAY] Sending code {code} to {phone}")

    # Twilio Integration
    if app_settings.twilio_account_sid and app_settings.twilio_auth_token and app_settings.twilio_from_number:
        try:
            import requests
            url = f"https://api.twilio.com/2010-04-01/Accounts/{app_settings.twilio_account_sid}/Messages.json"
            auth = (app_settings.twilio_account_sid, app_settings.twilio_auth_token)
            # Twilio numbers require international format with +
            to_number = phone if phone.startswith("+") else f"+{phone}"
            data = {
                "From": app_settings.twilio_from_number,
                "To": to_number,
                "Body": f"iRonWaves POS giris kodu: {code}"
            }
            res = requests.post(url, auth=auth, data=data, timeout=8)
            if res.status_code >= 400:
                print(f"[Twilio Error] Status {res.status_code}: {res.text}")
                logger.error(f"Twilio API error: {res.text}")
            else:
                print(f"[Twilio Success] SMS sent to {to_number}")
                logger.info(f"Twilio SMS sent successfully to {to_number}")
        except Exception as sms_err:
            print(f"[Twilio Exception] Failed to dispatch SMS: {sms_err}")
            logger.error(f"Twilio SMS exception: {sms_err}")
    
    return {"success": True, "message": "Təsdiq kodu göndərildi"}


_OTP_VERIFY_ATTEMPTS: dict[tuple[str, str], list[datetime]] = {}
_OTP_VERIFY_MAX_ATTEMPTS = 5
_OTP_VERIFY_WINDOW = timedelta(minutes=5)


def _check_otp_rate_limit(tenant_id: str, normalized_phone: str) -> None:
    key = (str(tenant_id), str(normalized_phone))
    now = datetime.utcnow()
    cutoff = now - _OTP_VERIFY_WINDOW
    attempts = [ts for ts in _OTP_VERIFY_ATTEMPTS.get(key, []) if ts > cutoff]
    if attempts:
        _OTP_VERIFY_ATTEMPTS[key] = attempts
    else:
        _OTP_VERIFY_ATTEMPTS.pop(key, None)
    if len(attempts) >= _OTP_VERIFY_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Çox sayda yanlış OTP cəhdi. 5 dəqiqə sonra yenidən cəhd edin.",
        )


def _record_otp_failure(tenant_id: str, normalized_phone: str) -> None:
    key = (str(tenant_id), str(normalized_phone))
    now = datetime.utcnow()
    cutoff = now - _OTP_VERIFY_WINDOW
    attempts = [ts for ts in _OTP_VERIFY_ATTEMPTS.get(key, []) if ts > cutoff]
    attempts.append(now)
    _OTP_VERIFY_ATTEMPTS[key] = attempts


def _clear_otp_failures(tenant_id: str, normalized_phone: str) -> None:
    _OTP_VERIFY_ATTEMPTS.pop((str(tenant_id), str(normalized_phone)), None)


@router.post("/customer-app/otp/verify")
def verify_customer_otp(
    payload: VerifyOtpIn,
    request: Request,
    db: Session = Depends(get_db),
    tenant = Depends(get_tenant),
):
    phone = payload.phone.strip()
    code = payload.code.strip()
    normalized_phone = "".join(filter(str.isdigit, phone))
    if not normalized_phone or len(normalized_phone) < 7:
        raise HTTPException(status_code=400, detail="Telefon nömrəsi düzgün deyil")

    _check_otp_rate_limit(tenant.id, normalized_phone)

    totp = _get_totp_for_phone(phone)
    if not totp.verify(code):
        _record_otp_failure(tenant.id, normalized_phone)
        raise HTTPException(status_code=400, detail="Təsdiq kodu yanlışdır və ya vaxtı keçib")
    _clear_otp_failures(tenant.id, normalized_phone)
    
    customer = (
        db.query(Customer)
        .filter(Customer.tenant_id == tenant.id)
        .filter(
            (Customer.phone == phone) | 
            (Customer.phone == normalized_phone) |
            (Customer.phone.endswith(normalized_phone[-9:] if len(normalized_phone) >= 9 else normalized_phone))
        )
        .first()
    )
    
    # P0-3 onboarding: istifadəçi ad + doğum tarixini verify mərhələsində göndərir
    clean_name = _clean_customer_name(payload.name) if payload.name else None
    parsed_birth = _parse_birth_date(payload.birth_date) if payload.birth_date else None

    if customer:
        if not customer.phone:
            customer.phone = phone
        if clean_name:
            customer.name = clean_name
        if parsed_birth:
            customer.birth_date = parsed_birth
        # Compliance: telefonla qeydiyyatda razılıq qeydi saxlanır (idempotent)
        _ensure_customer_consent(db, tenant.id, customer.card_id, "phone_otp", request)
        db.commit()
        return {
            "success": True,
            "is_new": False,
            "card_id": customer.card_id,
            "token": customer.secret_token
        }
    else:
        card_id = f"QR-{secrets.token_hex(4).upper()}"
        while db.query(Customer).filter(Customer.tenant_id == tenant.id, Customer.card_id == card_id).first():
            card_id = f"QR-{secrets.token_hex(4).upper()}"
        secret_token = secrets.token_urlsafe(18)
        
        tenant_app_settings = _setting_value(db, tenant.id, "customer_app_settings", {"enabled": True})
        join_type = _clean_customer_type(tenant_app_settings.get("join_customer_type") or "golden")
        raw_discount = Decimal(str(tenant_app_settings.get("join_discount_percent") or 0))
        discount = max(Decimal("0"), min(Decimal("100"), raw_discount))
        
        new_cust = Customer(
            tenant_id=tenant.id,
            card_id=card_id,
            type=join_type,
            stars=0,
            discount_percent=discount,
            secret_token=secret_token,
            phone=phone,
            name=clean_name,
            birth_date=parsed_birth,
        )
        db.add(new_cust)
        # Compliance: OTP yolu ilə qoşulmada razılıq qeydi saxlanır
        _ensure_customer_consent(db, tenant.id, card_id, "phone_otp", request)
        db.add(
            Notification(
                tenant_id=tenant.id,
                card_id=card_id,
                message="Loyalty club hesabınız telefon nömrəsi ilə yaradıldı.",
                is_read=False,
            )
        )
        db.commit()
        return {
            "success": True,
            "is_new": True,
            "card_id": card_id,
            "token": secret_token
        }


DEFAULT_TIERS: list[dict] = [
    {"key": "bronze", "label": {"az": "Bürünc", "ru": "Бронза", "en": "Bronze"}, "threshold": 0, "color": "#cd7f32", "multiplier": 1, "discount_percent": 0.0},
    {"key": "silver", "label": {"az": "Gümüş", "ru": "Серебро", "en": "Silver"}, "threshold": 100, "color": "#c0c0c0", "multiplier": 1, "discount_percent": 0.0},
    {"key": "gold", "label": {"az": "Qızıl", "ru": "Золото", "en": "Gold"}, "threshold": 300, "color": "#d8b156", "multiplier": 1.5, "discount_percent": 0.0},
]

# P1.2 — tier tapılmayanda işlənən rəng. Frontend güzgüsü:
# `src/lib/loyalty.ts::FALLBACK_TIER_COLOR` (o da ən aşağı pillənin rəngidir).
FALLBACK_TIER_COLOR: str = DEFAULT_TIERS[0]["color"]

# P1.2 — nərdivanın maksimum sətir sayı. Frontend güzgüsü:
# `src/lib/loyalty.ts::MAX_LOYALTY_TIERS`. Panel bu həddə çatanda "əlavə et"
# düyməsini söndürür, backend isə artığını sadəcə kəsir — hədd iki tərəfdə
# fərqlənsə panel saxlaya bildiyini düşünüb səssizcə sətir itirər.
MAX_CUSTOMER_APP_TIERS: int = 12


def _compute_tier(lifetime_stars: int, tiers: list[dict] | None) -> dict:
    """Derive the current tier and progress to the next from lifetime stars.

    P1.2d — hədd **hər yerdə eyni** oxunur (`_tier_threshold`). Əvvəl funksiya
    üç fərqli qayda işlədirdi: sıralama `max(0, int(...))`, müqayisə xam
    `int(...)`, `next_threshold` isə yenə xam. Nəticələr:

    * sıralama mənfi həddi 0 sayır, müqayisə isə mənfi qəbul edir → normalizədən
      keçməmiş blobda seçilən pillə `crm.ts::computeTier`-dən fərqlənirdi;
    * `progress_pct` mənfi çıxa bilirdi (`int(-5 / 100 * 100)`) və customer app
      tərəqqi zolağını mənfi enlə render edirdi;
    * `int("300.5")` / `int([])` **exception** atırdı — bu funksiya customer
      app-ın oxuma yolundadır, yəni bir zibil sətir 500 verə bilərdi.

    `_norm_int` heç vaxt atmır və `_norm_customer_app_tiers`-in `threshold`
    qaydası ilə eynidir, ona görə oxuma yazma ilə eyni dili danışır.
    """
    sorted_tiers = sorted(
        [t for t in (tiers or []) if isinstance(t, dict) and t.get("key")],
        key=_tier_threshold,
    )
    if not sorted_tiers:
        sorted_tiers = DEFAULT_TIERS
    # P1.2d — mənfi ulduz sayı 0 sayılır, `loyalty_accrual._floor_int` kimi.
    # Orada `if value <= 0: return 0` var, burada müqayisə xam dəyərlə gedirdi:
    # bərabər hədli nərdivanda (iki sətir 0-da) tətbiq birinci sətri, kassa isə
    # sonuncunu seçirdi — yəni müştəri ×1 görüb ×3 qazanırdı. Mənfi balans
    # normal axında olmamalıdır, amma idxal/legacy data ilə gəlir.
    stars = max(0, int(_norm_int(lifetime_stars, 0, minimum=0)))
    current = sorted_tiers[0]
    next_tier: dict | None = None
    for t in sorted_tiers:
        if stars >= _tier_threshold(t):
            current = t
        elif next_tier is None:
            next_tier = t
            break
    current_threshold = _tier_threshold(current)
    progress_pct = 100
    if next_tier:
        span = _tier_threshold(next_tier) - current_threshold
        # `int(...)` KƏSİR (yuvarlaqlaşdırmır) — JS güzgüsü `Math.trunc` işlədir,
        # `Math.round` 59.9-u 60 edib "növbəti pilləyə çatdım" illüziyası yaradırdı.
        # Aşağı 0 həddi render təhlükəsizliyi üçündür: mənfi en CSS-də sıçrayır.
        progress_pct = 0 if span <= 0 else max(0, min(100, int((stars - current_threshold) / span * 100)))
    return {
        "key": str(current.get("key") or "bronze"),
        "label": current.get("label") or DEFAULT_TIERS[0]["label"],
        "color": str(current.get("color") or FALLBACK_TIER_COLOR),
        # P1.2d — `float(x or 1)` YOX. `multiplier: 0` qanuni dəyərdir ("bu pillə
        # qazanmır") və `or` onu səssizcə 1-ə çevirirdi: tətbiq "×1" göstərirdi,
        # kassa isə 0 sayırdı, çünki `loyalty_accrual.find_tier_multiplier` xam
        # dəyəri götürür. Hədd də accrual-ın həddi ilə eynidir, yoxsa köhnə blobdaki
        # `25` burada 25 görünüb kassada 10 işlənərdi. Üstəlik `float("abc")`
        # ValueError atırdı — `_norm_float` heç vaxt atmır.
        "multiplier": _norm_float(current.get("multiplier"), 1.0, minimum=0.0, maximum=MAX_TIER_MULTIPLIER),
        "current_threshold": current_threshold,
        "next_threshold": _tier_threshold(next_tier) if next_tier else None,
        "progress_pct": progress_pct,
    }


def _customer_stores(db: Session, tenant: Tenant, branding: BusinessProfile | None) -> list[dict]:
    """Stores list for the customer app: tenant_branches rows (active),
    falling back to the tenant/branding itself when no branches exist
    (e.g. migration backfill not yet run)."""
    branch_rows = (
        db.query(TenantBranch)
        .filter(TenantBranch.tenant_id == tenant.id, TenantBranch.is_active == True)  # noqa: E712
        .order_by(TenantBranch.is_default.desc(), TenantBranch.sort_order, TenantBranch.name)
        .all()
    )
    if branch_rows:
        return [
            {
                "id": b.id,
                "name": b.name,
                "address": b.address or "",
                "phone": b.phone or "",
                "latitude": b.latitude,
                "longitude": b.longitude,
                "is_default": b.is_default,
            }
            for b in branch_rows
        ]
    return [
        {
            "id": tenant.id,
            "name": (branding.company_name if branding else tenant.name) or tenant.name,
            "address": (branding.address if branding else "") or "",
            "phone": (branding.phone if branding else "") or "",
            "is_default": True,
        }
    ]


@router.get("/customer-app/session")
def get_customer_app_session(
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    customer = _resolve_customer_session(db, tenant.id, id, t)
    branding = db.query(BusinessProfile).filter(BusinessProfile.tenant_id == tenant.id).first()
    sales = (
        db.query(Sale)
        .filter(Sale.tenant_id == tenant.id, Sale.customer_card_id == customer.card_id)
        .order_by(Sale.created_at.desc())
        .limit(20)
        .all()
    )
    notifications = (
        db.query(Notification)
        .filter(Notification.tenant_id == tenant.id, Notification.card_id == customer.card_id)
        .order_by(Notification.created_at.desc())
        .limit(20)
        .all()
    )
    active_campaigns = (
        db.query(HappyHour)
        .filter(HappyHour.tenant_id == tenant.id, HappyHour.is_active == True)
        .order_by(HappyHour.created_at.desc())
        .limit(12)
        .all()
    )
    app_settings = _setting_value(
        db,
        tenant.id,
        "customer_app_settings",
        {
            "enabled": True,
            "program_mode": "points",
            "layout_preset": "rewards",
            "consent_text": "Mən loyallıq proqramına qoşulmağa və şəxsi reward hesabımın yaradılmasına razıyam.",
            "app_name": "Loyalty Club",
            "hero_title": "Xoş gəldiniz",
            "hero_subtitle": "Bonuslarınızı, kampaniyaları və reward-ları bir yerdə izləyin.",
            "hero_image_url": "",
            "background_image_url": "",
            "background_color": "#0b1220",
            "points_label": "Ulduz",
            "reward_name": "Reward",
            "reward_threshold": 10,
            "reward_description": "10 ulduza 1 pulsuz içki",
            "reward_card_style": "rounded",
            "cashback_percent": 5,
            "primary_color": "#facc15",
            "accent_color": "#22d3ee",
            "show_qr_card": True,
            "show_wallet": True,
            "ai_barista_enabled": False,
            "ai_falci_enabled": False,
            "show_campaigns": True,
            "show_history": True,
            "show_notifications": True,
            "birthday_enabled": False,
            "birthday_bonus_stars": 5,
        },
    )
    if not bool(app_settings.get("enabled", True)):
        raise HTTPException(status_code=403, detail="Customer app is disabled for this tenant")
    pending_claims = (
        db.query(RewardClaim)
        .filter(RewardClaim.tenant_id == tenant.id, RewardClaim.card_id == customer.card_id, RewardClaim.status == "PENDING")
        .order_by(RewardClaim.created_at.desc())
        .all()
    )
    # Starbucks-style "activated rewards" list: recent claims across ALL statuses
    # (PENDING = active ticket, REDEEMED = used) so the customer app can show
    # a status-aware rewards history. Limited to the latest few.
    recent_claims = (
        db.query(RewardClaim)
        .filter(RewardClaim.tenant_id == tenant.id, RewardClaim.card_id == customer.card_id)
        .order_by(RewardClaim.created_at.desc())
        .limit(8)
        .all()
    )
    now = datetime.utcnow()
    active_campaign_rows = (
        db.query(CampaignActivation, HappyHour)
        .join(HappyHour, HappyHour.id == CampaignActivation.campaign_id)
        .filter(
            CampaignActivation.tenant_id == tenant.id,
            CampaignActivation.card_id == customer.card_id,
            CampaignActivation.status == "ACTIVE",
            CampaignActivation.expires_at > now,
        )
        .all()
    )

    stars = int(customer.stars or 0)
    # P0.3 — `pos.py::_reward_threshold` ilə eyni hədlər. Köhnə `int(x or 10)`
    # "8.5" kimi legacy dəyərdə ValueError → 500 verirdi.
    next_reward_at = _norm_int(app_settings.get("reward_threshold"), 10, 1, 1000)
    program_mode = str(app_settings.get("program_mode") or "points").strip().lower()
    cashback_percent = Decimal(str(app_settings.get("cashback_percent") or 0))
    cashback_earned = Decimal("0.00")
    if program_mode == "cashback":
        ledger_rows = (
            db.query(LoyaltyLedgerEntry)
            .filter(LoyaltyLedgerEntry.tenant_id == tenant.id, LoyaltyLedgerEntry.card_id == customer.card_id, LoyaltyLedgerEntry.unit == "cashback")
            .all()
        )
        cashback_earned = sum((Decimal(str(row.amount or 0)) for row in ledger_rows), Decimal("0.00"))
        if cashback_earned == Decimal("0.00"):
            for row in sales:
                cashback_earned += (Decimal(str(row.total or 0)) * (cashback_percent / Decimal("100"))).quantize(Decimal("0.01"))
    redeemed_reserved = Decimal(str(sum(int(row.points_cost or 0) for row in pending_claims)))
    balance_value = Decimal(str(stars))
    if program_mode == "cashback":
        balance_value = max(Decimal("0.00"), cashback_earned - redeemed_reserved)
    progress_current = int(balance_value % Decimal(str(next_reward_at))) if program_mode == "cashback" else stars % next_reward_at
    progress_remaining = 0 if progress_current == 0 and balance_value > 0 else next_reward_at - progress_current

    # P1.3 — kataloq. `spendable` = PENDING claim-lərin dəyəri çıxılmış balans;
    # cashback rejimində `balance_value` onsuz da xalisdir, ona görə iki dəfə
    # çıxılmır. Köhnə düstur (`stars // threshold - pending_count`) bunun bütün
    # sətirlərin qiyməti bərabər olan xüsusi halıdır.
    reward_catalog = _reward_catalog(app_settings)
    spendable = int(balance_value) if program_mode == "cashback" else int(max(Decimal("0"), balance_value - redeemed_reserved))
    menu_names: dict[str, str] = {}
    # Kataloq sətirləri + verilmiş claim-lər: sətir sonradan silinsə də claim öz
    # `menu_item_id`-sini saxlayır, ona görə adı ayrıca axtarılmalıdır.
    linked_ids = sorted(
        {str(r.get("menu_item_id") or "") for r in reward_catalog}
        | {str(row.menu_item_id or "") for row in recent_claims}
        | {str(row.menu_item_id or "") for row in pending_claims}
    )
    linked_ids = [i for i in linked_ids if i]
    if linked_ids:
        menu_names = {
            str(row.id): str(row.item_name or "")
            for row in db.query(MenuItem).filter(MenuItem.tenant_id == tenant.id, MenuItem.id.in_(linked_ids)).all()
        }
    reward_rows = _reward_catalog_payload(
        reward_catalog,
        spendable=spendable,
        stock_used=_reward_stock_used(db, tenant.id, reward_catalog),
        menu_names=menu_names,
    )
    # `available_rewards` köhnə mənasını saxlayır: ƏN UCUZ hədiyyədən neçə dəfə
    # götürmək olar. Kataloqsuz halda bu, hərfi mənada köhnə düsturun nəticəsidir.
    # Sətirlərin cəmi götürülmür — eyni xal bir dəfə xərclənir, cəm şişik rəqəm verər.
    available_rewards = max((int(r["available_count"]) for r in reward_rows), default=0)
    unlocked_rewards = sum(1 for r in reward_rows if int(r["available_count"]) > 0)

    return {
        "tenant_id": tenant.id,
        # P1.4 — `bootstrap` ilə eyni həll (tenant → platforma), yoxsa müştəri
        # sessiyası bir app-a, bootstrap başqasına abunə edərdi.
        "onesignal_app_id": client_app_id_for_tenant(db, tenant.id),
        "branding": {
            "company_name": branding.company_name if branding else tenant.name,
            "website": (branding.website if branding else f"https://{tenant.domain}") or f"https://{tenant.domain}",
            "logo_url": _public_image_url(branding.logo_url if branding else ""),
            "receipt_footer": (branding.receipt_footer if branding else "") or "",
            "app_name": str(app_settings.get("app_name") or "Loyalty Club"),
            "hero_title": str(app_settings.get("hero_title") or "Xoş gəldiniz"),
            "hero_subtitle": str(app_settings.get("hero_subtitle") or ""),
            "hero_image_url": _public_image_url(app_settings.get("hero_image_url")),
            "background_image_url": _public_image_url(app_settings.get("background_image_url")),
            "background_color": str(app_settings.get("background_color") or "#0b1220"),
            "primary_color": str(app_settings.get("primary_color") or "#facc15"),
            "accent_color": str(app_settings.get("accent_color") or "#22d3ee"),
            "reward_card_style": str(app_settings.get("reward_card_style") or "rounded"),
            "show_qr_card": bool(app_settings.get("show_qr_card", True)),
            "show_wallet": bool(app_settings.get("show_wallet", True)),
            "ai_barista_enabled": bool(app_settings.get("ai_barista_enabled", False)),
            "ai_falci_enabled": bool(app_settings.get("ai_falci_enabled", False)),
            "address": (branding.address if branding else "") or "",
            "phone": (branding.phone if branding else "") or "",
        },
        "stores": _customer_stores(db, tenant, branding),
        # F5.3 — Pass Type ID sertifikatı yoxdursa frontend Wallet düyməsini gizlədir.
        "wallet_pass_enabled": _wallet_pass_configured(),
        "customer": {
            "card_id": customer.card_id,
            "type": customer.type,
            "name": customer.name or "",
            "stars": stars,
            "lifetime_stars": int(customer.lifetime_stars or 0),
            "tier": _compute_tier(int(customer.lifetime_stars or 0), app_settings.get("tiers") or DEFAULT_TIERS),
            "discount_percent": str(customer.discount_percent or 0),
            "birth_date": customer.birth_date.isoformat() if customer.birth_date else None,
            "created_at": customer.created_at.isoformat() if customer.created_at else None,
            # P4.1 — kanal razılığı. Panel (Profil) bu üç bayraqla işləyir.
            "push_prefs": _customer_prefs(customer),
        },
        "wallet": {
            "points_label": str(app_settings.get("points_label") or ("Cashback" if program_mode == "cashback" else "Ulduz")),
            "stars_balance": float(balance_value) if program_mode == "cashback" else stars,
            "available_rewards": available_rewards,
            "unlocked_rewards": unlocked_rewards,
            "next_reward_at": next_reward_at,
            "progress_current": progress_current,
            "progress_remaining": progress_remaining,
            "reward_label": str(app_settings.get("reward_description") or "10 ulduza 1 pulsuz içki"),
            "reward_name": str(app_settings.get("reward_name") or "Reward"),
            "program_mode": program_mode,
            "cashback_percent": float(cashback_percent),
            # P0.6 — tətbiq "doğum günündə hədiyyə var" mətnini yalnız ayar
            # həqiqətən açıq olanda göstərməlidir; əvvəl bunu bilmirdi və hər
            # tenant-da vəd edirdi.
            "birthday_enabled": bool(app_settings.get("birthday_enabled")),
            # P1.3 — kataloq. Kataloq boş olanda tək köhnə hədiyyə sətri gəlir
            # (`id: "default-reward"`), yəni köhnə tətbiq üçün forma dəyişmir.
            "rewards": reward_rows,
            # Kassanın avtomatik pulsuz içki həddi hələ də `reward_threshold`-dur
            # (`pos.py`), kataloq sətirləri isə claim ilə işləyir — tətbiq bu iki
            # mexanizmi ayırd edə bilsin deyə açıq bayraq göndərilir.
            "catalog_enabled": bool(_norm_customer_app_rewards(app_settings.get("rewards"))),
        },
        "campaigns": [
            {
                "id": row.id,
                "name": row.name,
                "discount_percent": row.discount_percent,
                "start_time": row.start_time,
                "end_time": row.end_time,
                "categories": row.categories,
                # P2.1 — vitrin bu günün təklifini gün filteri ilə seçsin deyə.
                "days_of_week": _campaign_days(row.days_of_week_json),
            }
            for row in active_campaigns
        ] if bool(app_settings.get("show_campaigns", True)) else [],
        "notifications": [
            {
                "id": row.id,
                "message": row.message,
                "is_read": bool(row.is_read),
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in notifications
        ] if bool(app_settings.get("show_notifications", True)) else [],
        "history": [
            {
                "id": row.id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "total": str(row.total),
                "payment_method": row.payment_method,
                "order_type": row.order_type,
                "discount_amount": str(row.discount_amount or 0),
                "status": row.status,
                "items": _json_load(row.items_json, []),
            }
            for row in sales
        ] if bool(app_settings.get("show_history", True)) else [],
        "pending_claims": [
            {
                "id": row.id,
                "claim_code": row.claim_code,
                "reward_name": row.reward_name,
                "reward_description": row.reward_description or "",
                "points_cost": row.points_cost,
                "reward_id": row.reward_id or "",
                "menu_item_id": row.menu_item_id or "",
                "menu_item_name": menu_names.get(str(row.menu_item_id or ""), ""),
                "status": row.status,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in pending_claims
        ],
        "claims": [
            {
                "id": row.id,
                "claim_code": row.claim_code,
                "reward_name": row.reward_name,
                "reward_description": row.reward_description or "",
                "points_cost": row.points_cost,
                "reward_id": row.reward_id or "",
                "menu_item_id": row.menu_item_id or "",
                "menu_item_name": menu_names.get(str(row.menu_item_id or ""), ""),
                "status": row.status,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "redeemed_at": row.redeemed_at.isoformat() if row.redeemed_at else None,
            }
            for row in recent_claims
        ],
        "campaign_activations": [
            {
                "campaign_id": activation.campaign_id,
                "name": campaign_row.name,
                "discount_percent": campaign_row.discount_percent,
                "expires_at": activation.expires_at.isoformat() if activation.expires_at else None,
            }
            for activation, campaign_row in active_campaign_rows
        ],
        "customer_app_settings": app_settings,
    }


@router.post("/customer-app/profile/birthday")
def update_customer_birthday(
    payload: CustomerBirthdayIn,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    """
    Müştərinin doğum tarixini təyin/redaktə edir (P1-2).

    Validasiya: YYYY-MM-DD formatı, keçmiş tarix, yaş 6-120.
    `birth_date` nullable-dır — köhnə müştərilər təsirlənmir.
    """
    customer = _resolve_customer_session(db, tenant.id, id, t)
    parsed = _parse_birth_date(payload.birth_date)
    customer.birth_date = parsed
    db.commit()
    return {"success": True, "birth_date": parsed.isoformat() if parsed else None}


@router.post("/customer-app/profile/name")
def update_customer_name(
    payload: CustomerNameIn,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    """
    Müştərinin adını təyin/redaktə edir (P0-3 onboarding).

    Validasiya: strip, 2-60 simvol, HTML/skript işarələri rədd olunur.
    `name` nullable-dır — köhnə müştərilər təsirlənmir.
    """
    customer = _resolve_customer_session(db, tenant.id, id, t)
    clean = _clean_customer_name(payload.name)
    customer.name = clean
    db.commit()
    return {"success": True, "name": clean}


@router.post("/customer-app/campaigns/{campaign_id}/activate")
def activate_customer_campaign(
    campaign_id: str,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    """P1-4: müştəri kampaniyanı (happy hour) backend-də aktivləşdirir.

    Aktivasiya pəncərəsi `customer_app_settings.campaign_activation_minutes`
    (default 15 dəq) qədərdir. Mövcud ACTIVE sətir `expires_at`-i yeniləyir
    (yenidən aktivləşdirmə); USED sətir 409 qaytarır (tək istifadə).
    """
    customer = _resolve_customer_session(db, tenant.id, id, t)
    campaign = (
        db.query(HappyHour)
        .filter(HappyHour.id == campaign_id, HappyHour.tenant_id == tenant.id, HappyHour.is_active == True)
        .first()
    )
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    app_settings = _setting_value(
        db,
        tenant.id,
        "customer_app_settings",
        {"campaign_activation_minutes": 15},
    )
    minutes = max(1, int(app_settings.get("campaign_activation_minutes") or 15))
    expires_at = datetime.utcnow() + timedelta(minutes=minutes)

    existing = (
        db.query(CampaignActivation)
        .filter(
            CampaignActivation.tenant_id == tenant.id,
            CampaignActivation.campaign_id == campaign.id,
            CampaignActivation.card_id == customer.card_id,
        )
        .first()
    )
    if existing and existing.status == "USED":
        raise HTTPException(status_code=409, detail="Campaign activation already used")
    if existing:
        existing.status = "ACTIVE"
        existing.expires_at = expires_at
    else:
        db.add(
            CampaignActivation(
                tenant_id=tenant.id,
                campaign_id=campaign.id,
                card_id=customer.card_id,
                status="ACTIVE",
                expires_at=expires_at,
            )
        )
    db.commit()
    return {"success": True, "expires_at": expires_at.isoformat()}


@router.post("/customer-app/rewards/claim")
def claim_customer_reward(
    payload: RewardClaimIn,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    customer = _resolve_customer_session(db, tenant.id, id, t)
    app_settings = _setting_value(
        db,
        tenant.id,
        "customer_app_settings",
        {"reward_threshold": 10, "reward_name": "Reward", "reward_description": "10 ulduza 1 pulsuz içki"},
    )
    # P1.3 — hədiyyə kataloqdan gəlir. Kataloq boşdursa `_reward_catalog` köhnə tək
    # hədiyyəni bir sətir kimi qaytarır, yəni bu kod yolu hər iki halda eynidir.
    catalog = _reward_catalog(app_settings)
    active_rows = [r for r in catalog if bool(r.get("active", True))]
    if not active_rows:
        raise HTTPException(status_code=400, detail="Aktiv hədiyyə yoxdur")

    requested = _norm_reward_id(getattr(payload, "reward_id", None))
    row = next((r for r in active_rows if r["id"] == requested), None)
    if row is None:
        # Köhnə tətbiq (və köhnə keş) həmişə `default-reward` göndərir. Kataloq
        # aktivləşəndə onu 400-lə cəzalandırmaq yerinə ən ucuz aktiv sətrə düşürük —
        # `active_rows` qiymətə görə sıralıdır. Naməlum (uydurma) id isə rədd olunur.
        if requested and requested != LEGACY_REWARD_ID:
            raise HTTPException(status_code=404, detail="Hədiyyə tapılmadı")
        row = active_rows[0]

    cost = max(1, int(row.get("points_cost") or 1))
    stock_limit = int(row.get("stock_limit") or 0)
    used = 0
    if stock_limit > 0:
        used = int(_reward_stock_used(db, tenant.id, [row]).get(row["id"], 0))
        if used >= stock_limit:
            raise HTTPException(status_code=400, detail="Bu hədiyyənin stoku bitdi")

    # Gözləyən claim-lər balansı bloklayır (kassada hələ istifadə edilməmiş kod).
    # Köhnə kod `pending_count * threshold` sayırdı; artıq hər claim öz qiyməti ilə
    # tutulur, yəni fərqli qiymətli kataloq sətirləri düzgün rezerv edilir.
    pending_rows = (
        db.query(RewardClaim)
        .filter(RewardClaim.tenant_id == tenant.id, RewardClaim.card_id == customer.card_id, RewardClaim.status == "PENDING")
        .all()
    )
    reserved = sum(int(r.points_cost or 0) for r in pending_rows)
    # ⚠️ Cashback rejimi: bu yoxlama `customer.stars`-a baxır, cashback balansına yox
    # (oxu yolu isə cashback balansını göstərir). Köhnə davranışdır, P1.3-də
    # dəyişdirilmədi — pul semantikası P1.6-nın işidir. Audit sənədində qeyd olunub.
    spendable = max(0, int(customer.stars or 0) - int(reserved))
    available_rewards = spendable // cost
    if stock_limit > 0:
        available_rewards = min(available_rewards, max(0, stock_limit - used))
    if available_rewards <= 0:
        raise HTTPException(status_code=400, detail="No reward available to claim")

    claim_code = f"RW{secrets.token_hex(3).upper()}"
    while db.query(RewardClaim).filter(RewardClaim.claim_code == claim_code).first():
        claim_code = f"RW{secrets.token_hex(3).upper()}"

    title = row.get("title") if isinstance(row.get("title"), dict) else {}
    desc = row.get("description") if isinstance(row.get("description"), dict) else {}
    menu_item_id = str(row.get("menu_item_id") or "")
    claim = RewardClaim(
        tenant_id=tenant.id,
        card_id=customer.card_id,
        claim_code=claim_code,
        # Kassa interfeysi Azərbaycanca-dır, ona görə claim sətrində `az` variantı
        # saxlanılır. Sətir sonradan silinsə də verilmiş kod öz adını itirmir.
        reward_name=str(title.get("az") or "Reward")[:120],
        reward_description=str(desc.get("az") or "") or None,
        points_cost=cost,
        reward_id=row["id"],
        menu_item_id=menu_item_id or None,
        status="PENDING",
    )
    db.add(claim)
    db.add(
        Notification(
            tenant_id=tenant.id,
            card_id=customer.card_id,
            message=f"Reward claim code hazırdır: {claim_code}",
            is_read=False,
        )
    )
    _notify_customer_push(
        db,
        tenant.id,
        customer.card_id,
        "Reward kodunuz hazırdır! 🎉",
        f"Claim kodunuz: {claim_code} — kassada göstərin və «{claim.reward_name}» hədiyyənizi alın.",
        event="reward_claim",
    )
    db.commit()
    return {
        "success": True,
        "claim_code": claim_code,
        "reward_name": claim.reward_name,
        "points_cost": claim.points_cost,
        "reward_id": claim.reward_id or "",
        "menu_item_id": claim.menu_item_id or "",
        "available_rewards": max(0, available_rewards - 1),
    }


@router.post("/customer-app/pre-order")
def create_customer_pre_order(
    payload: CustomerPreOrderIn,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    customer = _resolve_customer_session(db, tenant.id, id, t)
    if not payload.items:
        raise HTTPException(status_code=400, detail="Order is empty")
    store_id = str(payload.store_id or "").strip()
    if not store_id:
        # F5.2 — filial məcburi: sifariş hansı filiala aid olduğunu itirməməlidir.
        raise HTTPException(status_code=400, detail="Filial seçilməyib")
    # F5.2 — server qiyməti: qiymət client-dan götürülmür, menyudakı sətirdən
    # hesablanır. Menyuda olmayan id sifarişə düşmür.
    menu_by_id = {
        str(row.id): row
        for row in db.query(MenuItem).filter(MenuItem.tenant_id == tenant.id).all()
    }
    items: list[dict] = []
    for item in payload.items:
        menu_row = menu_by_id.get(str(item.id or ""))
        if menu_row is None:
            raise HTTPException(status_code=400, detail=f"Menyu məhsulu tapılmadı: {item.name}")
        extras = Decimal("0")
        for mod in item.selected_modifiers or []:
            try:
                mod_price = Decimal(str((mod or {}).get("price") or 0))
            except Exception:
                mod_price = Decimal("0")
            # Əlavələr mənfi və ya baza qiymətindən böyük ola bilməz (abuz göndərişi).
            extras += max(Decimal("0"), min(mod_price, menu_row.price))
        # ponytail: variant qiyməti serverdə saxlanmır (menyuda variant cədvəli
        # yoxdur) — variant seçiləndə baza qiymət işlənir; variant data backend-ə
        # gələndə buraya delta əlavə olunacaq.
        unit_price = menu_row.price + extras
        items.append(
            {
                "id": str(item.id or ""),
                "item_name": menu_row.item_name,
                "qty": max(1, int(item.quantity or 1)),
                "price": str(unit_price),
                "variant_name": item.variant_name,
                "selected_modifiers": item.selected_modifiers or [],
                "notes": str(item.notes or "").strip(),
            }
        )
    store_label = (str(payload.store_name or "").strip() or "Online Order")
    order = KitchenOrder(
        tenant_id=tenant.id,
        table_label=store_label,
        store_id=store_id,
        order_type="Online",
        status="NEW",
        priority="NORMAL",
        card_id=customer.card_id,
        items_json=json.dumps(items, ensure_ascii=False),
    )
    db.add(order)
    db.add(
        Notification(
            tenant_id=tenant.id,
            card_id=customer.card_id,
            message="Sifarişiniz qəbul edildi! Barista hazırlamağa başlayanda bildiriş alacaqsınız. ☕",
            is_read=False,
        )
    )
    _notify_front_of_house(
        db,
        tenant.id,
        "Yeni Online Sifariş",
        f"Online sifariş qəbul edildi: {_summarize_items(items)}",
        {
            "kitchen_order_id": order.id,
            "table_label": store_label,
            "status": "NEW",
            "items": _summarize_items(items),
        },
        fallback_roles={"staff", "manager", "admin", "super_admin"},
    )
    db.commit()
    return {"success": True, "orderId": order.id, "store_id": payload.store_id, "store_name": store_label}


@router.get("/customer-app/orders")
def get_customer_orders(
    id: str = Query(...),
    t: str = Query(...),
    limit: int = Query(10),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    customer = _resolve_customer_session(db, tenant.id, id, t)
    bounded_limit = max(1, min(int(limit or 10), 50))
    rows = (
        db.query(KitchenOrder)
        .filter(KitchenOrder.tenant_id == tenant.id, KitchenOrder.card_id == customer.card_id)
        .order_by(KitchenOrder.created_at.desc())
        .limit(bounded_limit)
        .all()
    )
    return [
        {
            "id": row.id,
            "status": row.status,
            "order_type": row.order_type,
            "table_label": row.table_label or '',
            "items": _json_load(row.items_json, []),
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        }
        for row in rows
    ]


@router.post("/customer-app/notifications/{notification_id}/read")
def mark_customer_notification_read(
    notification_id: str,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    customer = _resolve_customer_session(db, tenant.id, id, t)
    row = (
        db.query(Notification)
        .filter(Notification.id == notification_id, Notification.tenant_id == tenant.id, Notification.card_id == customer.card_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Notification not found")
    row.is_read = True
    db.commit()
    return {"success": True}

class CustomerPrefsIn(BaseModel):
    push: bool | None = None
    email: bool | None = None
    sms: bool | None = None


class PushEngagementIn(BaseModel):
    """P4.5 — tətbiqdən gələn "bildirişə toxundum" hadisəsi."""

    delivery_id: str
    #: OneSignal abunəlik id-si. Boş ola bilər — o halda müştərinin cari
    #: `push_token`-i işlədilir (tətbiq onu həmişə bilmir).
    subscription_id: str | None = None
    #: "opened" (default). Gələcəkdə "clicked" üçün yer var.
    kind: str | None = None


@router.post("/customer-app/push-engagement")
def record_push_engagement(
    payload: PushEngagementIn,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    """P4.5 — bildirişə toxunma hadisəsini qeyd edir.

    Niyə müştəri sessiyası ilə qorunur (açıq webhook deyil): hadisəni **tətbiq**
    göndərir və onun artıq təsdiqlənmiş sessiyası var. Açıq endpoint olsaydı
    istənilən şəxs istənilən `delivery_id` üçün saxta açılma yarada bilərdi.

    Niyə OneSignal webhook-u deyil: OneSignal-ın web push webhook-ları yalnız
    brauzer üçündür, mobil tətbiq push-una şamil olunmur və səhifənin açıq
    olmasını tələb edir — yəni tətbiq bağlı olanda toxunma heç vaxt qeyd
    olunmazdı, panel isə "0 açılma" görüb yanlış nəticə çıxarardı.

    Təkrar göndərmə **səssizcə udulur** (`uq_push_engagement_event`): mobil
    şəbəkə eyni hadisəni iki dəfə çatdıra bilər və təkrar sətir "daha çox
    açılma" kimi oxunardı. Cavab hər iki halda `success=True`-dir, çünki tətbiq
    üçün bu, uğurlu qeyddir.
    """
    customer = _resolve_customer_session(db, tenant.id, id, t)

    delivery_id = str(payload.delivery_id or "").strip()[:36]
    if not delivery_id:
        raise HTTPException(status_code=400, detail="delivery_id boşdur.")

    kind = str(payload.kind or "opened").strip().lower()[:16] or "opened"
    if kind not in PUSH_ENGAGEMENT_KINDS:
        raise HTTPException(status_code=400, detail="Tanınmayan hadisə növü.")

    subscription_id = str(payload.subscription_id or "").strip()[:80]
    if not subscription_id:
        subscription_id = str(customer.push_token or "").strip()[:80]
    if not subscription_id:
        # Abunəlik yoxdursa hadisəni bağlaya bilmirik. Uydurma id yazmaqdansa
        # bunu açıq deyirik — yoxsa eyni müştərinin bütün açılmaları bir sətirdə
        # birləşib sayı azaldardı.
        raise HTTPException(
            status_code=400, detail="Abunəlik id-si yoxdur — bildiriş abunəliyi tapılmadı."
        )

    # `delivery_id` həmin tenant-ın göndərməsi olmalıdır: başqa tenant-ın id-sini
    # göndərmək onun statistikasını şişirdə bilməz.
    delivery = (
        db.query(PushDelivery)
        .filter(PushDelivery.id == delivery_id, PushDelivery.tenant_id == tenant.id)
        .first()
    )
    if not delivery:
        raise HTTPException(status_code=404, detail="Göndərmə tapılmadı")

    existing = (
        db.query(PushEngagement)
        .filter(
            PushEngagement.delivery_id == delivery_id,
            PushEngagement.subscription_id == subscription_id,
            PushEngagement.kind == kind,
        )
        .first()
    )
    if existing:
        return {"success": True, "recorded": False, "reason": "already_recorded"}

    db.add(
        PushEngagement(
            tenant_id=tenant.id,
            delivery_id=delivery_id,
            subscription_id=subscription_id,
            kind=kind,
            card_id=customer.card_id,
        )
    )
    db.commit()
    return {"success": True, "recorded": True}


@router.post("/customer-app/preferences")
def update_customer_preferences(
    payload: CustomerPrefsIn,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    """Müştəri kanal razılığını dəyişir (Profil → Bildirişlər).

    P4.1 — hər kanal ayrıca saxlanılır; göndərici razılığı yoxlayır. `None`
    göndərilən sahə dəyişmir (PATCH semantikası). Hər dəyişiklik AuditLog-a
    yazılır ki, "müştəri mənə bildiriş göndərmə dedi" mübahisəsi sənədlə
    həll olunsun.
    """
    customer = _resolve_customer_session(db, tenant.id, id, t)
    changed: list[str] = []
    if payload.push is not None and bool(payload.push) != bool(customer.push_opt_in):
        customer.push_opt_in = bool(payload.push)
        changed.append(f"push={'on' if customer.push_opt_in else 'off'}")
    if payload.email is not None and bool(payload.email) != bool(customer.email_opt_in):
        customer.email_opt_in = bool(payload.email)
        changed.append(f"email={'on' if customer.email_opt_in else 'off'}")
    if payload.sms is not None and bool(payload.sms) != bool(customer.sms_opt_in):
        customer.sms_opt_in = bool(payload.sms)
        changed.append(f"sms={'on' if customer.sms_opt_in else 'off'}")
    if not changed:
        return {"success": True, "prefs": _customer_prefs(customer)}

    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=customer.card_id,
            action="CUSTOMER_PREFS_UPDATED",
            details=json.dumps({k: v for k, v in (item.split("=") for item in changed)}, ensure_ascii=False)[:2000],
        )
    )
    db.commit()
    return {"success": True, "prefs": _customer_prefs(customer)}


class FortuneAnalyzeIn(BaseModel):
    image_base64: str
    lang: str | None = "az"


class BaristaChatIn(BaseModel):
    messages: list[dict]
    lang: str | None = "az"


@router.post("/customer-app/fortune/analyze")
def analyze_customer_fortune(
    payload: FortuneAnalyzeIn,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    customer = _resolve_customer_session(db, tenant.id, id, t)
    
    image_base64 = payload.image_base64.strip()
    lang = (payload.lang or "az").strip().lower()
    
    from app.services.opencode_service import generate_chat
    
    try:
        if not app_settings.openrouter_api_key:
            raise RuntimeError("OpenRouter API key is not configured")
            
        system_prompt = (
            "Sən iRonWaves kafesinin AI Falçı-sısan. Müştəri sənə bir şəkil göndərir. "
            "Sən şəkildəki ab-havanı (rəng tonları, işıq, mövzu) analiz etməli və Azərbaycan dilində əyləncəli, mistik, lakin pozitiv bir qəhvə falı yazmalısan. "
            "Falın sonunda mütləq müştəriyə müsbət enerji ver və ona uyğun bir qəhvə növü təklif et. Cavabı qısa və oxunaqlı saxla (maksimum 3-4 cümlə)."
            if lang == "az" else
            "You are the AI Fortune Teller of iRonWaves cafe. The customer sends you an image. "
            "Analyze the vibe (colors, lighting, theme) and write a playful, mystic, but positive coffee fortune in English. "
            "At the end, give positive energy and suggest a coffee type. Keep it short (max 3-4 sentences)."
        )
        
        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Mənim falıma bax və gələcəyimlə bağlı proqnoz ver." if lang == "az" else "Read my fortune and give a prediction."
                    },
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": image_base64
                        }
                    }
                ]
            }
        ]
        
        model = "google/gemini-2.0-flash-exp:free"
        response_text = generate_chat(
            model=model,
            messages=messages,
            system=system_prompt,
            temperature=0.7,
            max_tokens=800
        )
        return {"success": True, "fortune": response_text}
        
    except Exception as exc:
        logger.warning(f"AI Fortune generation failed, falling back to local analyzer: {exc}")
        import hashlib
        h = hashlib.md5(image_base64.encode('utf-8')).hexdigest()
        val = int(h, 16) % 3
        
        if val == 0:
            fortune_text = (
                "Fal deyir ki, bu şəkil işıqlı enerji daşıyır. Qarşıdakı günlərdə sənin üçün açıq qapılar və xoş kampaniyalar görünür."
                if lang == "az" else
                "The fortune says this image carries bright energy. Open doors and pleasant offers are ahead for you in the coming days."
            )
        elif val == 1:
            fortune_text = (
                "Fal isti tonlar görür. Bu, yaxın zamanda daha rahatlıq, dadlı seçimlər və özünü mükafatlandırmaq vaxtı deməkdir."
                if lang == "az" else
                "Your fortune sees warm tones. That means comfort, tasty choices, and a good time to reward yourself."
            )
        else:
            fortune_text = (
                "Fal daha dərin və sakit aura görür. Yaxın günlərdə səni sürpriz bonus və gözlənilməz bir reward sevindirə bilər."
                if lang == "az" else
                "Your fortune sees a deeper, calmer aura. An unexpected bonus or reward may cheer you up soon."
            )
            
        return {"success": True, "fortune": fortune_text, "fallback": True}


@router.post("/customer-app/barista/chat")
def chat_customer_barista(
    payload: BaristaChatIn,
    id: str = Query(...),
    t: str = Query(...),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    customer = _resolve_customer_session(db, tenant.id, id, t)
    lang = (payload.lang or "az").strip().lower()
    
    # Fetch menu items
    menu_items = (
        db.query(MenuItem)
        .filter(MenuItem.tenant_id == tenant.id, MenuItem.is_active == True)
        .all()
    )
    
    menu_lines = []
    for item in menu_items:
        desc = f" ({item.description})" if item.description else ""
        menu_lines.append(f"- {item.item_name} ({item.category}): {item.price} AZN{desc}")
    menu_items_str = "\n".join(menu_lines)
    
    system_prompt = (
        f"Sən iRonWaves kafesinin mehriban və peşəkar AI Baristasısan. Müştəri ilə söhbət edirsən.\n"
        f"Müştəri məlumatları:\n"
        f"- Ulduz sayı: {customer.stars}\n"
        f"- Kart ID: {customer.card_id}\n"
        f"- Müştəri növü: {customer.type}\n\n"
        f"Aktiv Menyumuz:\n"
        f"{menu_items_str}\n\n"
        f"Müştərinin suallarına Azərbaycan dilində mehriban cavab ver. "
        f"Onun zövqünə, ulduz sayına uyğun olaraq menyudan real içkiləri/təamları tövsiyə et. "
        f"Menyudan kənar olmayan real adları istifadə et. Qısa və səmimi ol (maksimum 2-3 cümlə)."
        if lang == "az" else
        f"You are the friendly AI Barista of iRonWaves cafe. You are talking to a customer.\n"
        f"Customer Details:\n"
        f"- Star balance: {customer.stars}\n"
        f"- Card ID: {customer.card_id}\n"
        f"- Customer Type: {customer.type}\n\n"
        f"Active Menu:\n"
        f"{menu_items_str}\n\n"
        f"Answer the customer's questions in English. Suggest real drinks/dishes from our menu according to their taste and stars. "
        f"Do not invent items outside the menu. Keep it short and friendly (max 2-3 sentences)."
    )
    
    from app.services.opencode_service import generate_chat
    
    try:
        if not app_settings.openrouter_api_key:
            raise RuntimeError("OpenRouter API key is not configured")
            
        model = "google/gemini-2.0-flash-exp:free"
        response_text = generate_chat(
            model=model,
            messages=payload.messages,
            system=system_prompt,
            temperature=0.6,
            max_tokens=1500
        )
        return {"success": True, "message": response_text}
        
    except Exception as exc:
        logger.warning(f"AI Barista generation failed, using local rule-based recommendations: {exc}")
        
        # Local keyword recommendation matching
        last_user_message = ""
        for msg in reversed(payload.messages):
            if msg.get("role") == "user":
                last_user_message = str(msg.get("content") or "").lower()
                break
        
        recommended_items = []
        if "soyuq" in last_user_message or "cold" in last_user_message or "ice" in last_user_message or "buz" in last_user_message:
            recommended_items = [
                item.item_name for item in menu_items 
                if "soyuq" in item.category.lower() or "iced" in item.item_name.lower() or "cold" in item.item_name.lower() or "buz" in item.item_name.lower()
            ]
        elif "isti" in last_user_message or "hot" in last_user_message or "qəhvə" in last_user_message or "coffee" in last_user_message or "espresso" in last_user_message:
            recommended_items = [
                item.item_name for item in menu_items 
                if item.is_coffee or "isti" in item.category.lower() or "espresso" in item.item_name.lower()
            ]
        elif "desert" in last_user_message or "dessert" in last_user_message or "şirniyyat" in last_user_message or "sweet" in last_user_message:
            recommended_items = [
                item.item_name for item in menu_items 
                if "desert" in item.category.lower() or "dessert" in item.category.lower() or "şirniyyat" in item.category.lower()
            ]
            
        if not recommended_items:
            recommended_items = [item.item_name for item in menu_items if item.is_coffee]
        if not recommended_items:
            recommended_items = [item.item_name for item in menu_items]
            
        import random
        selected = random.sample(recommended_items, min(2, len(recommended_items))) if recommended_items else ["Espresso", "Cappuccino"]
        
        if lang == "az":
            msg_text = (
                f"Hal-hazırda ulduz balansınız: {customer.stars}. Menyumuzdan sizə xüsusilə {', '.join(selected)} təklif edirəm. "
                "İstədiyiniz zaman kafemizə gəlib daddıra bilərsiniz!"
            )
        else:
            msg_text = (
                f"Your current star balance is {customer.stars}. I highly recommend trying {', '.join(selected)} from our menu. "
                "Visit us anytime to enjoy!"
            )
            
        return {"success": True, "message": msg_text, "fallback": True}


def hex_to_rgb_str(hex_color: str, default: str) -> str:
    hex_color = str(hex_color or "").strip().lstrip("#")
    if not hex_color or len(hex_color) not in (3, 6):
        return default
    if len(hex_color) == 3:
        hex_color = "".join(c * 2 for c in hex_color)
    try:
        r = int(hex_color[0:2], 16)
        g = int(hex_color[2:4], 16)
        b = int(hex_color[4:6], 16)
        return f"rgb({r}, {g}, {b})"
    except ValueError:
        return default


def _wallet_pass_paths() -> tuple[str, str]:
    import os

    cert_path = app_settings.apple_wallet_cert_path or "keys/passcert.pem"
    key_path = app_settings.apple_wallet_key_path or "keys/passkey.pem"
    return cert_path, key_path


def _wallet_pass_configured() -> bool:
    """F5.3 — Pass Type ID sertifikatı+ açarı varmı? (yoxdursa düymə gizlənir)"""
    import os

    cert_path, key_path = _wallet_pass_paths()
    return os.path.exists(cert_path) and os.path.exists(key_path)


def _load_wallet_pass_signing() -> tuple[str, str, object, object]:
    """(passTypeIdentifier, teamIdentifier, cert, key) — hamısı sertifikatdan.

    Pass Type ID sertifikatında CN = "Pass Type ID: pass.com....", OU = Team ID.
    Dəyərlər kodda saxta şəkildə (TEAMID123 və s.) durmurdu — iOS onları
    sertifikatla yoxlayıb kartı rədd edirdi (F5.3).
    """
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    from cryptography.x509 import load_pem_x509_certificate
    from cryptography.x509.oid import NameOID

    cert_path, key_path = _wallet_pass_paths()
    with open(cert_path, "rb") as f:
        cert = load_pem_x509_certificate(f.read())
    with open(key_path, "rb") as f:
        key = load_pem_private_key(f.read(), password=None)
    cn = next((str(a.value) for a in cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)), "")
    ou = next((str(a.value) for a in cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)), "")
    pass_type_id = cn[len("Pass Type ID:"):].strip() if cn.startswith("Pass Type ID:") else cn.strip()
    if not pass_type_id.startswith("pass.") or not ou:
        raise ValueError("sertifikat Pass Type ID sertifikatı deyil (CN/OU gözlənilməz)")
    return pass_type_id, ou, cert, key


@router.get("/customer-app/wallet-pass")
def get_customer_wallet_pass(
    id: str = Query(...),
    t: str = Query(...),
    lang: str | None = "az",
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    customer = _resolve_customer_session(db, tenant.id, id, t)
    # F5.3 — saxta imzalı (TEAMID123/unsigned-dev-pass) pass heç vaxt göndərilmir:
    # sertifikat yoxdursa 503, frontend düyməni gizlədir (bootstrap wallet_pass_enabled).
    try:
        pass_type_id, team_id, sign_cert, sign_key = _load_wallet_pass_signing()
    except Exception as e:
        logger.warning(f"Wallet pass imzası yoxdur, 503 qaytarılır: {e}")
        raise HTTPException(status_code=503, detail="Apple Wallet kartı konfiqurasiya olunmayıb")
    branding = db.query(BusinessProfile).filter(BusinessProfile.tenant_id == tenant.id).first()
    app_settings_val = _setting_value(
        db,
        tenant.id,
        "customer_app_settings",
        {
            "background_color": "#0b1220",
            "primary_color": "#facc15",
            "reward_description": "10 ulduza 1 pulsuz içki",
        },
    )
    
    pass_data = {
        "formatVersion": 1,
        "passTypeIdentifier": pass_type_id,
        "serialNumber": customer.card_id,
        "teamIdentifier": team_id,
        "barcode": {
            "message": customer.card_id,
            "format": "PKBarcodeFormatQR",
            "messageEncoding": "iso-8859-1"
        },
        "organizationName": branding.company_name if branding else "iRonWaves",
        "description": "iRonWaves Loyalty Card",
        "logoText": branding.company_name if branding else "iRonWaves",
        "foregroundColor": "rgb(255, 255, 255)",
        "backgroundColor": hex_to_rgb_str(app_settings_val.get("background_color"), "rgb(11, 18, 32)"),
        "labelColor": hex_to_rgb_str(app_settings_val.get("primary_color"), "rgb(250, 204, 21)"),
        "storeCard": {
            "primaryFields": [
                {
                    "key": "balance",
                    "label": "Balans" if lang == "az" else "Balance",
                    "value": str(customer.stars) + (" ulduz" if lang == "az" else " stars")
                }
            ],
            "secondaryFields": [
                {
                    "key": "card_id",
                    "label": "Kart ID" if lang == "az" else "Card ID",
                    "value": customer.card_id
                }
            ],
            "backFields": [
                {
                    "key": "info",
                    "label": "Məlumat" if lang == "az" else "Info",
                    "value": app_settings_val.get("reward_description") or "10 ulduza 1 pulsuz içki"
                }
            ]
        }
    }
    
    import zipfile
    import io
    import hashlib
    
    transparent_png_bytes = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")
    pass_json_bytes = json.dumps(pass_data, indent=2).encode("utf-8")
    
    files = {
        "pass.json": pass_json_bytes,
        "icon.png": transparent_png_bytes,
        "icon@2x.png": transparent_png_bytes,
        "logo.png": transparent_png_bytes,
        "logo@2x.png": transparent_png_bytes,
    }
    
    manifest = {}
    for name, data in files.items():
        manifest[name] = hashlib.sha1(data).hexdigest()
    manifest_json_bytes = json.dumps(manifest, indent=2).encode("utf-8")

    # F5.3 — imza məcburi: uğursuz olanda saxta "unsigned-dev-pass" yox, xəta qaytarılır.
    # cryptography >=45: builder.add_certificate/add_signer + sign(encoding, options)
    # (köhnə versiyalarda zəncir fərqlidir — kod heç vaxt real sertifikatla
    # işləmədiyi üçün köhnə API səssizcə səhv imza hazırlayırdı).
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.serialization import Encoding
        from cryptography.hazmat.primitives.serialization import pkcs7 as pkcs7_mod

        signature_bytes = (
            pkcs7_mod.PKCS7SignatureBuilder()
            .set_data(manifest_json_bytes)
            .add_certificate(sign_cert)
            .add_signer(sign_cert, sign_key, hashes.SHA256())
            .sign(Encoding.DER, [pkcs7_mod.PKCS7Options.DetachedSignature])
        )
    except Exception as e:
        logger.warning(f"Failed to sign PKPASS: {e}")
        raise HTTPException(status_code=503, detail="Apple Wallet kartı imzalanmayıb (Pass Type ID sertifikatı)")
        
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        for name, data in files.items():
            zip_file.writestr(name, data)
        zip_file.writestr("manifest.json", manifest_json_bytes)
        zip_file.writestr("signature", signature_bytes)
        
    zip_buffer.seek(0)
    return Response(
        content=zip_buffer.getvalue(),
        media_type="application/vnd.apple.pkpass",
        headers={"Content-Disposition": f"attachment; filename={customer.card_id}.pkpass"}
    )


@router.put("/business-profile")
def put_business_profile(
    payload: BusinessProfileIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_admin(user)
    row = db.query(BusinessProfile).filter(BusinessProfile.tenant_id == tenant.id).first()
    tax_regime = "vat" if (payload.tax_regime or "").lower() == "vat" else "simplified"
    vat_rate = Decimal(str(payload.vat_rate if payload.vat_rate is not None else 18))
    fiscal_enabled = bool(payload.fiscal_enabled)
    voen = payload.voen.strip() if payload.voen else None
    nka_registration_no = payload.nka_registration_no.strip() if payload.nka_registration_no else None

    if not row:
        row = BusinessProfile(
            tenant_id=tenant.id,
            company_name=payload.company_name.strip(),
            phone=payload.phone or None,
            address=payload.address or None,
            website=payload.website or None,
            logo_url=_normalize_image_url(payload.logo_url) or None,
            receipt_footer=payload.receipt_footer or None,
            voen=voen,
            tax_regime=tax_regime,
            vat_rate=vat_rate,
            nka_registration_no=nka_registration_no,
            fiscal_enabled=fiscal_enabled,
        )
        db.add(row)
    else:
        row.company_name = payload.company_name.strip()
        row.phone = payload.phone or None
        row.address = payload.address or None
        row.website = payload.website or None
        row.logo_url = _normalize_image_url(payload.logo_url) or None
        row.receipt_footer = payload.receipt_footer or None
        row.voen = voen
        row.tax_regime = tax_regime
        row.vat_rate = vat_rate
        row.nka_registration_no = nka_registration_no
        row.fiscal_enabled = fiscal_enabled
    db.commit()
    return {"success": True}


@router.get("/tables")
def list_tables(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    rows = db.query(Table).filter(Table.tenant_id == tenant.id).order_by(Table.label.asc()).all()
    kitchen_rows = (
        db.query(KitchenOrder)
        .filter(KitchenOrder.tenant_id == tenant.id, KitchenOrder.status.in_(["NEW", "PREPARING", "READY"]))
        .order_by(KitchenOrder.created_at.desc())
        .all()
    )
    status_by_table: dict[str, str] = {}
    for kitchen_row in kitchen_rows:
        label = str(kitchen_row.table_label or "").strip()
        if not label or label in status_by_table:
            continue
        status_by_table[label] = str(kitchen_row.status or "NEW")
    return [
        {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "label": row.label,
            "floor_plan_id": row.floor_plan_id,
            "pos_x": row.pos_x,
            "pos_y": row.pos_y,
            "is_occupied": bool(row.is_occupied),
            "assigned_to": row.assigned_to,
            "guest_count": int(row.guest_count or 0),
            "deposit_guest_count": int(row.deposit_guest_count or 0),
            "deposit_amount": str(row.deposit_amount or 0),
            "deposit_seat_labels": _json_load(row.deposit_seats_json, []),
            "total": str(row.total),
            "items": _json_load(row.items_json, []),
            "kitchen_status": status_by_table.get(row.label),
        }
        for row in rows
    ]


@router.post("/tables")
def create_table(
    payload: TableCreateIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_manager(user)
    label = str(payload.label or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="Table label is required")
    exists = db.query(Table).filter(Table.tenant_id == tenant.id, func.lower(Table.label) == label.lower()).first()
    if exists:
        raise HTTPException(status_code=409, detail="Table already exists")
    floor_plan_id = payload.floor_plan_id
    if floor_plan_id:
        floor = db.query(FloorPlan).filter(FloorPlan.id == floor_plan_id, FloorPlan.tenant_id == tenant.id).first()
        if not floor:
            raise HTTPException(status_code=404, detail="Floor plan not found")
    else:
        floor = (
            db.query(FloorPlan)
            .filter(FloorPlan.tenant_id == tenant.id)
            .order_by(FloorPlan.is_active.desc(), FloorPlan.created_at.asc())
            .first()
        )
        if not floor:
            floor = FloorPlan(
                tenant_id=tenant.id,
                name="Main Floor",
                width_units=12,
                height_units=8,
                is_active=True,
            )
            db.add(floor)
            db.flush()

    max_cols = max(6, int(floor.width_units or 12))
    slot_width = 3
    slot_height = 3
    existing_count = (
        db.query(Table)
        .filter(Table.tenant_id == tenant.id, Table.floor_plan_id == floor.id)
        .count()
    )
    per_row = max(1, max_cols // slot_width)
    pos_x = (existing_count % per_row) * slot_width
    pos_y = (existing_count // per_row) * slot_height
    row = Table(
        tenant_id=tenant.id,
        floor_plan_id=floor.id,
        label=label,
        shape="rectangle",
        pos_x=pos_x,
        pos_y=pos_y,
        width_units=2,
        height_units=2,
        capacity=4,
        status="AVAILABLE",
        is_occupied=False,
        assigned_to=None,
        guest_count=0,
        deposit_guest_count=0,
        deposit_amount=Decimal("0.00"),
        deposit_seats_json="[]",
        total=Decimal("0.00"),
        items_json="[]",
    )
    db.add(row)
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="TABLE_CREATED",
            details=json.dumps(
                {
                    "table_id": row.id,
                    "label": label,
                    "floor_plan_id": floor.id,
                    "x": pos_x,
                    "y": pos_y,
                },
                ensure_ascii=False,
            ),
        )
    )
    db.commit()
    db.refresh(row)
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "label": row.label,
        "floor_plan_id": row.floor_plan_id,
        "pos_x": row.pos_x,
        "pos_y": row.pos_y,
        "is_occupied": False,
        "assigned_to": None,
        "guest_count": 0,
        "deposit_guest_count": 0,
        "deposit_amount": "0",
        "deposit_seat_labels": [],
        "total": "0",
        "items": [],
    }


@router.post("/tables/{table_id}/open")
def open_table(
    table_id: str,
    payload: TableOpenIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    row = db.query(Table).filter(Table.id == table_id, Table.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Table not found")
    if row.is_occupied and row.assigned_to and row.assigned_to != user.username:
        raise HTTPException(status_code=403, detail=f"Bu masa {row.assigned_to} üçün aktivdir")
    if row.is_occupied and (len(_json_load(row.items_json, [])) > 0 or Decimal(str(row.deposit_amount or 0)) > 0):
        raise HTTPException(status_code=400, detail="Table is already open")
    table_service = _setting_value(db, tenant.id, "table_service_settings", {"deposit_per_guest_azn": 0, "reservation_lock_hours": 2})
    reservation_lock_hours = max(0, float(table_service.get("reservation_lock_hours") or 2))
    now = _restaurant_now()
    lock_until = now + timedelta(hours=reservation_lock_hours)
    locked_reservation = (
        db.query(Reservation)
        .filter(
            Reservation.tenant_id == tenant.id,
            Reservation.assigned_table_id == row.id,
            Reservation.status == "BOOKED",
            Reservation.reservation_at >= now,
            Reservation.reservation_at <= lock_until,
        )
        .order_by(Reservation.reservation_at.asc())
        .first()
    )
    if locked_reservation:
        raise HTTPException(status_code=403, detail=f"Bu masa rezervdədir və {locked_reservation.reservation_at.strftime('%H:%M')} üçün bağlıdır")

    guest_count = max(1, int(payload.guest_count or 0))
    deposit_labels_raw = [str(label or "").strip() for label in (payload.deposit_seat_labels or []) if str(label or "").strip()]
    deposit_labels = [label for label in deposit_labels_raw if label.startswith("Adam-")]
    if not deposit_labels:
        deposit_guest_count = max(0, min(guest_count, int(payload.deposit_guest_count or 0)))
        deposit_labels = [f"Adam-{idx + 1}" for idx in range(deposit_guest_count)]
    else:
        deposit_labels = deposit_labels[:guest_count]
        deposit_guest_count = len(deposit_labels)
    deposit_per_guest = Decimal(str(table_service.get("deposit_per_guest_azn") or 0)).quantize(Decimal("0.01"))
    deposit_amount = (deposit_per_guest * Decimal(deposit_guest_count)).quantize(Decimal("0.01"))

    row.is_occupied = True
    row.assigned_to = user.username
    row.locked_by = user.username
    row.locked_at = datetime.utcnow()
    row.guest_count = guest_count
    row.deposit_guest_count = deposit_guest_count
    row.deposit_amount = deposit_amount
    row.deposit_seats_json = json.dumps(deposit_labels, ensure_ascii=False)
    row.items_json = row.items_json or "[]"
    row.total = Decimal(str(row.total or 0)).quantize(Decimal("0.01"))

    if deposit_amount > 0:
        _post_deposit_hold(
            db,
            tenant_id=tenant.id,
            amount=deposit_amount,
            destination_code="cash",
            created_by=user.username,
            note=f"{row.label} üçün depozit ({deposit_guest_count} nəfər)",
            related_table_id=row.id,
        )
        # Finance v2 (dual mode only). Legacy books every deposit as cash; kept identical here.
        from app.gl import bridge as _gl_bridge, posting_rules as _gl_rules
        from app.gl.engine import business_today as _gl_today

        _gl_bridge.emit(db, tenant.id, lambda: _gl_rules.DepositHeld(f"{row.id}:{secrets.token_hex(8)}", _gl_today(), "cash", deposit_amount.quantize(Decimal("0.01")), table_id=row.id), actor=user.username)
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="TABLE_OPENED",
            details=json.dumps(
                {
                    "table_id": row.id,
                    "table_label": row.label,
                    "guest_count": guest_count,
                    "deposit_guest_count": deposit_guest_count,
                    "deposit_amount": str(deposit_amount),
                    "deposit_seat_labels": deposit_labels,
                },
                ensure_ascii=False,
            ),
        )
    )
    db.commit()
    return {
        "success": True,
        "guest_count": guest_count,
        "deposit_guest_count": deposit_guest_count,
        "deposit_amount": str(deposit_amount),
        "deposit_seat_labels": deposit_labels,
    }


@router.delete("/tables/{table_id}")
def delete_table(
    table_id: str,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_manager(user)
    row = db.query(Table).filter(Table.id == table_id, Table.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Table not found")
    if row.is_occupied:
        raise HTTPException(status_code=400, detail="Occupied table cannot be deleted")
    db.delete(row)
    db.commit()
    return {"success": True}


@router.post("/tables/{table_id}/send-to-kitchen")
def send_to_kitchen(
    table_id: str,
    payload: TableItemsIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    row = db.query(Table).filter(Table.id == table_id, Table.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Table not found")
    if not payload.cart_items:
        raise HTTPException(status_code=400, detail="Cart is empty")
    if row.is_occupied and row.assigned_to and row.assigned_to != user.username:
        raise HTTPException(status_code=403, detail=f"Bu masa {row.assigned_to} üçün aktivdir")

    active_orders = (
        db.query(KitchenOrder)
        .filter(KitchenOrder.tenant_id == tenant.id, KitchenOrder.table_label == row.label, KitchenOrder.status.in_(["NEW", "PREPARING", "READY"]))
        .all()
    )
    now = datetime.utcnow()
    fingerprint = _order_fingerprint(payload.cart_items)
    for active_order in active_orders:
        created_at = active_order.created_at or now
        if (now - created_at).total_seconds() > 45:
            continue
        if _order_fingerprint(_json_load(active_order.items_json, [])) == fingerprint:
            raise HTTPException(status_code=409, detail="Bu sifariş artıq mətbəxə göndərilib")

    existing = _json_load(row.items_json, [])
    # Mark all already-stored items as kitchen_sent so we can later distinguish them
    existing_marked = [dict(item, kitchen_sent=True) for item in existing]
    merged = list(existing_marked)
    # Incoming items are fresh (not yet sent) — they get kitchen_sent=True after this round
    incoming_with_flag = [dict(item, kitchen_sent=True) for item in payload.cart_items]
    for incoming in incoming_with_flag:
        idx = next(
            (
                i
                for i, item in enumerate(merged)
                if (
                    item.get("id") == incoming.get("id")
                    or (
                        item.get("item_name") == incoming.get("item_name")
                        and str(item.get("seat_label") or "") == str(incoming.get("seat_label") or "")
                    )
                )
            ),
            -1,
        )
        if idx >= 0:
            merged[idx]["qty"] = int(merged[idx].get("qty", 0)) + int(incoming.get("qty", 0))
        else:
            merged.append(incoming)

    total = Decimal(str(row.total or 0))
    for incoming in payload.cart_items:
        total += Decimal(str(incoming.get("price") or 0)) * int(incoming.get("qty") or 0)

    row.is_occupied = True
    if not row.assigned_to:
        row.assigned_to = user.username
    row.items_json = json.dumps(merged, ensure_ascii=False)
    row.total = total.quantize(Decimal("0.01"))
    order = KitchenOrder(
        tenant_id=tenant.id,
        sale_id=None,
        table_label=row.label,
        order_type="Dine In",
        status="NEW",
        priority="NORMAL",
        items_json=json.dumps(payload.cart_items, ensure_ascii=False),
    )
    db.add(order)
    _notify_front_of_house(
        db,
        tenant.id,
        "Yeni Masa Sifarişi",
        f"{row.label} üçün sifariş mətbəxə göndərildi: {_summarize_items(payload.cart_items)}",
        {"table_label": row.label, "status": "NEW", "kitchen_order_id": order.id},
    )
    db.commit()
    return {"success": True, "kitchen_order_id": order.id}


@router.patch("/tables/{table_id}/items")
def revise_table_items(
    table_id: str,
    payload: TableRevisionIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    row = db.query(Table).filter(Table.id == table_id, Table.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Table not found")

    old_items = _json_load(row.items_json, [])
    next_items_raw = []
    for item in payload.items:
        qty = int(item.get("qty") or 0)
        if qty <= 0:
            continue
        next_items_raw.append(item)

    # Classify which removed items were already sent to the kitchen
    # kitchen_sent flag is set when send_to_kitchen is called
    removed_draft: list[dict] = []     # Not sent to kitchen — free to remove
    removed_sent: list[dict] = []      # Already sent — requires manager override

    for old in old_items:
        old_name = str(old.get("item_name") or "").strip()
        old_seat = str(old.get("seat_label") or "").strip()
        old_qty = int(old.get("qty") or 0)
        was_sent = bool(old.get("kitchen_sent", False))
        matching = next(
            (
                item
                for item in next_items_raw
                if str(item.get("item_name") or "").strip() == old_name
                and str(item.get("seat_label") or "").strip() == old_seat
            ),
            None,
        )
        next_qty = int(matching.get("qty") or 0) if matching else 0
        removed_qty = old_qty - next_qty
        if removed_qty > 0:
            entry = {
                "id": old.get("id"),
                "item_name": old_name,
                "price": str(old.get("price") or "0"),
                "qty": removed_qty,
                "is_coffee": bool(old.get("is_coffee")),
                "category": str(old.get("category") or ""),
                "seat_label": old_seat,
            }
            if was_sent:
                removed_sent.append(entry)
            else:
                removed_draft.append(entry)

    all_removed = removed_draft + removed_sent
    if not all_removed:
        raise HTTPException(status_code=400, detail="No removable item changes detected")

    # If any kitchen-sent item needs to be removed, manager override is mandatory
    override_user = None
    reason = str(payload.reason or "").strip()
    if removed_sent:
        override_password = str(payload.override_password or "").strip()
        if not override_password:
            raise HTTPException(
                status_code=400,
                detail="Manager/Admin password required to remove kitchen-sent items",
            )
        if len(reason) < 3:
            raise HTTPException(status_code=400, detail="Reason is required for kitchen-sent item removal")
        candidates = (
            db.query(User)
            .filter(User.tenant_id == tenant.id, User.is_active == True)
            .all()
        )
        for candidate in candidates:
            if str(candidate.role or "").lower() not in {"admin", "manager", "super_admin"}:
                continue
            if candidate.password_hash and verify_password(override_password, candidate.password_hash):
                override_user = candidate
                break
        if not override_user:
            raise HTTPException(status_code=403, detail="Manager/Admin override failed")

    now_iso = datetime.utcnow().isoformat()
    override_username = override_user.username if override_user else user.username

    # Build annotated removed list for kitchen notification
    removed_annotated = [
        {
            **item,
            "action": "CANCEL",
            "reason": reason or "Draft silindi",
            "updated_by": override_username,
            "updated_at": now_iso,
        }
        for item in all_removed
    ]

    # Build next_items preserving kitchen_sent flag and seat_label from old_items
    old_map = {}
    for old in old_items:
        key = (str(old.get("item_name") or "").strip(), str(old.get("seat_label") or "").strip())
        old_map[key] = old

    next_items = []
    for item in next_items_raw:
        qty = int(item.get("qty") or 0)
        if qty <= 0:
            continue
        key = (str(item.get("item_name") or "").strip(), str(item.get("seat_label") or "").strip())
        old_ref = old_map.get(key, {})
        next_items.append({
            "id": item.get("id") or old_ref.get("id"),
            "item_name": str(item.get("item_name") or "").strip(),
            "price": str(item.get("price") or old_ref.get("price") or "0"),
            "qty": qty,
            "seat_label": str(item.get("seat_label") or old_ref.get("seat_label") or ""),
            "is_coffee": bool(item.get("is_coffee") or old_ref.get("is_coffee")),
            "category": str(item.get("category") or old_ref.get("category") or ""),
            "kitchen_sent": bool(old_ref.get("kitchen_sent", False)),
        })

    next_total = sum(
        Decimal(str(item.get("price") or 0)) * Decimal(str(item.get("qty") or 0))
        for item in next_items
    )

    row.items_json = json.dumps(next_items, ensure_ascii=False)
    row.total = next_total.quantize(Decimal("0.01"))
    still_open = len(next_items) > 0 or Decimal(str(row.deposit_amount or 0)) > 0 or int(row.guest_count or 0) > 0
    row.is_occupied = still_open
    row.assigned_to = row.assigned_to if still_open else None

    # Notify kitchen only if sent items were removed
    if removed_sent:
        active_order = (
            db.query(KitchenOrder)
            .filter(
                KitchenOrder.tenant_id == tenant.id,
                KitchenOrder.table_label == row.label,
                KitchenOrder.status.in_(["NEW", "PREPARING", "READY"]),
            )
            .order_by(KitchenOrder.created_at.desc())
            .first()
        )
        if active_order:
            active_items = _json_load(active_order.items_json, [])
            cancel_entries = [
                {
                    **item,
                    "action": "CANCEL",
                    "reason": reason,
                    "updated_by": override_username,
                    "updated_at": now_iso,
                }
                for item in removed_sent
            ]
            active_order.items_json = json.dumps([*active_items, *cancel_entries], ensure_ascii=False)
            active_order.priority = "URGENT"

    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="TABLE_ITEM_REVISED",
            details=json.dumps(
                {
                    "table_id": row.id,
                    "table_label": row.label,
                    "reason": reason or "Draft silindi",
                    "removed_draft": removed_draft,
                    "removed_sent": removed_sent,
                    "override_by": override_username,
                },
                ensure_ascii=False,
            ),
        )
    )

    if removed_sent:
        _notify_front_of_house(
            db,
            tenant.id,
            "Masa Sifarişi Dəyişdirildi",
            f"{row.label} üçün sifariş düzəlişi edildi: {reason}",
            {
                "table_label": row.label,
                "status": "REVISION",
                "removed_items": _summarize_items(removed_sent),
                "override_by": override_username,
            },
        )

    db.commit()
    return {
        "success": True,
        "table_total": str(row.total),
        "override_by": override_username,
        "removed_draft_count": len(removed_draft),
        "removed_sent_count": len(removed_sent),
    }


@router.post("/tables/{table_id}/abort")
def abort_table(
    table_id: str,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    """Close a table that was opened by mistake. Only allowed if no items have been sent to the kitchen."""
    row = db.query(Table).filter(Table.id == table_id, Table.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Table not found")
    if not row.is_occupied:
        raise HTTPException(status_code=400, detail="Masa artıq bağlıdır")

    role = str(user.role or "").lower()
    if row.assigned_to and row.assigned_to != user.username and role not in {"admin", "manager", "super_admin"}:
        raise HTTPException(status_code=403, detail=f"Bu masa {row.assigned_to} üçün aktivdir")

    # Check for kitchen-sent items — cannot abort if kitchen already received order
    items = _json_load(row.items_json, [])
    has_sent_items = any(bool(item.get("kitchen_sent", False)) for item in items)
    if has_sent_items:
        raise HTTPException(
            status_code=400,
            detail="Mətbəxə göndərilmiş sifariş var. Masanı ləğv etmək üçün menecer şifrəsi ilə items revision istifadə edin.",
        )

    # No items sent to kitchen: safe to abort
    # Reverse any deposit hold if present
    deposit_amount = Decimal(str(row.deposit_amount or 0))
    if deposit_amount > 0:
        _post_deposit_refund(
            db,
            tenant_id=tenant.id,
            amount=deposit_amount,
            source_code="cash",
            created_by=user.username,
            note=f"{row.label} - masa ləğv edildi (depozit geri qaytarıldı)",
            related_table_id=row.id,
        )
        from app.gl import bridge as _gl_bridge, posting_rules as _gl_rules
        from app.gl.engine import business_today as _gl_today

        _gl_bridge.emit(db, tenant.id, lambda: _gl_rules.DepositRefunded(f"{row.id}:{secrets.token_hex(8)}", _gl_today(), "cash", deposit_amount.quantize(Decimal("0.01"))), actor=user.username)

    row.is_occupied = False
    row.assigned_to = None
    row.locked_by = None
    row.locked_at = None
    row.guest_count = 0
    row.deposit_guest_count = 0
    row.deposit_amount = Decimal("0.00")
    row.deposit_seats_json = "[]"
    row.items_json = "[]"
    row.total = Decimal("0.00")

    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="TABLE_ABORTED",
            details=json.dumps(
                {"table_id": row.id, "table_label": row.label},
                ensure_ascii=False,
            ),
        )
    )
    db.commit()
    return {"success": True, "table_id": table_id}


@router.post("/tables/{table_id}/seats/reassign")
def reassign_table_seat(
    table_id: str,
    payload: TableSeatReassignIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    row = db.query(Table).filter(Table.id == table_id, Table.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Table not found")

    role = str(user.role or "").lower()
    if row.assigned_to and row.assigned_to != user.username and role not in {"admin", "manager", "super_admin"}:
        raise HTTPException(status_code=403, detail="This table belongs to another waiter")

    from_seat = str(payload.from_seat or "").strip()
    to_seat = str(payload.to_seat or "").strip()
    mode = str(payload.mode or "item").strip().lower()
    item_name = str(payload.item_name or "").strip()
    if not from_seat or not to_seat or from_seat == to_seat:
        raise HTTPException(status_code=400, detail="Valid source and target seats are required")
    if mode not in {"item", "seat"}:
        raise HTTPException(status_code=400, detail="Unsupported seat reassignment mode")
    if mode == "item" and not item_name:
        raise HTTPException(status_code=400, detail="Item name is required")

    items = _json_load(row.items_json, [])
    changed = False
    reassigned_count = 0
    next_items: list[dict] = []
    for item in items:
        current_seat = str(item.get("seat_label") or "").strip()
        current_name = str(item.get("item_name") or "").strip()
        should_move = current_seat == from_seat and (mode == "seat" or current_name == item_name)
        if should_move:
            updated = dict(item)
            updated["seat_label"] = to_seat
            next_items.append(updated)
            changed = True
            reassigned_count += int(item.get("qty") or 0)
        else:
            next_items.append(dict(item))

    if not changed:
        raise HTTPException(status_code=400, detail="No matching seat items found")

    next_items = _merge_same_seat_duplicates(next_items)
    row.items_json = json.dumps(next_items, ensure_ascii=False)

    deposit_seats = [str(label or "").strip() for label in _json_load(row.deposit_seats_json, []) if str(label or "").strip()]
    if from_seat in deposit_seats:
        remaining = [label for label in deposit_seats if label != from_seat]
        if to_seat not in remaining:
            remaining.append(to_seat)
        row.deposit_seats_json = json.dumps(sorted(remaining, key=lambda x: int(str(x).split("-")[1] or 0)), ensure_ascii=False)
        row.deposit_guest_count = len(remaining)

    kitchen_rows = (
        db.query(KitchenOrder)
        .filter(
            KitchenOrder.tenant_id == tenant.id,
            KitchenOrder.table_label == row.label,
            KitchenOrder.status.in_(["NEW", "PREPARING", "READY"]),
        )
        .all()
    )
    for kitchen_row in kitchen_rows:
        kitchen_items = _json_load(kitchen_row.items_json, [])
        updated_kitchen_items: list[dict] = []
        for item in kitchen_items:
            current_seat = str(item.get("seat_label") or "").strip()
            current_name = str(item.get("item_name") or "").strip()
            should_move = current_seat == from_seat and (mode == "seat" or current_name == item_name)
            if should_move:
                revised = dict(item)
                revised["seat_label"] = to_seat
                updated_kitchen_items.append(revised)
            else:
                updated_kitchen_items.append(dict(item))
        kitchen_row.items_json = json.dumps(_merge_same_seat_duplicates(updated_kitchen_items), ensure_ascii=False)

    db.add(
        AuditLog(
            tenant_id=tenant.id,
            user=user.username,
            action="TABLE_SEAT_REASSIGNED",
            details=json.dumps(
                {
                    "table_id": row.id,
                    "table_label": row.label,
                    "from_seat": from_seat,
                    "to_seat": to_seat,
                    "mode": mode,
                    "item_name": item_name if mode == "item" else None,
                    "reassigned_count": reassigned_count,
                },
                ensure_ascii=False,
            ),
        )
    )
    db.commit()
    return {"success": True, "reassigned_count": reassigned_count}


@router.post("/tables/{table_id}/pay")
def pay_table(
    table_id: str,
    payload: TablePayIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    lock_inventory(db, tenant.id)
    row = db.query(Table).filter(Table.id == table_id, Table.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Table not found")
    if not row.is_occupied:
        raise HTTPException(status_code=400, detail="Table is not occupied")
    all_items = _json_load(row.items_json, [])
    deposit_amount = Decimal(str(row.deposit_amount or 0)).quantize(Decimal("0.01"))
    deposit_seat_labels = [str(label or "").strip() for label in _json_load(row.deposit_seats_json, []) if str(label or "").strip()]
    service_fee_percent = Decimal(str(_setting_value(db, tenant.id, "service_fee_percent", 0) or 0))
    pay_scope = str(payload.pay_scope or "full").lower()
    seat_label = str(payload.seat_label or "").strip()

    if pay_scope == "seat":
        if not seat_label:
            raise HTTPException(status_code=400, detail="Seat label is required")
        items = [item for item in all_items if str(item.get("seat_label") or "").strip() == seat_label]
        remaining_items = [item for item in all_items if str(item.get("seat_label") or "").strip() != seat_label]
        seat_deposit_amount = (
            Decimal(str(_setting_value(db, tenant.id, "table_service_settings", {"deposit_per_guest_azn": 0}).get("deposit_per_guest_azn") or 0)).quantize(Decimal("0.01"))
            if seat_label in deposit_seat_labels
            else Decimal("0.00")
        )
    else:
        items = all_items
        remaining_items = []
        seat_deposit_amount = deposit_amount

    items_total = sum((Decimal(str(item.get("price") or 0)) * Decimal(str(item.get("qty") or 0)) for item in items), Decimal("0.00")).quantize(Decimal("0.01"))
    if not items and seat_deposit_amount <= 0:
        raise HTTPException(status_code=400, detail="Table is empty")

    from app.routers.pos import _calculate_discounted_items_total

    discount_percent = Decimal(str(payload.discount_percent or 0)).quantize(Decimal("0.01"))
    discount_percent = max(Decimal("0.00"), min(discount_percent, Decimal("100.00")))
    pre_discount_service_fee_amount = (items_total * service_fee_percent / Decimal("100")).quantize(Decimal("0.01"))
    pre_discount_total = max(items_total + pre_discount_service_fee_amount, seat_deposit_amount).quantize(Decimal("0.01"))

    beverage_settings = _setting_value(db, tenant.id, "beverage_service_settings", DEFAULT_BEVERAGE_SERVICE_SETTINGS)
    discounted_items_total, item_promo_discounts = _calculate_discounted_items_total(
        items,
        discount_percent,
        beverage_settings
    )[:2]

    service_fee_amount = (discounted_items_total * service_fee_percent / Decimal("100")).quantize(Decimal("0.01"))
    total = max(discounted_items_total + service_fee_amount, seat_deposit_amount).quantize(Decimal("0.01"))
    discount_amount = max(pre_discount_total - total, Decimal("0.00")).quantize(Decimal("0.01"))
    extra_due = max(total - seat_deposit_amount, Decimal("0.00")).quantize(Decimal("0.01"))
    stock_ops, cogs_total = _collect_stock_ops(db, tenant.id, items)
    receipt_code = secrets.token_hex(5).upper()
    receipt_token = secrets.token_hex(10)
    sale = Sale(
        tenant_id=tenant.id,
        cashier=user.username,
        customer_card_id=None,
        payment_method=payload.payment_method,
        order_type="Dine In",
        receipt_code=receipt_code,
        receipt_token=receipt_token,
        total=total,
        discount_amount=discount_amount,
        cogs=cogs_total,
        items_json=json.dumps([
            {**dict(item), "promo_discount": str(item_promo_discounts[idx].quantize(Decimal("0.01")))}
            if item_promo_discounts[idx] > 0 else dict(item)
            for idx, item in enumerate(items)
        ], ensure_ascii=False),
        status="COMPLETED",
        created_at=datetime.utcnow(),
    )
    db.add(sale)
    db.flush()

    for inventory, qty_required in stock_ops:
        inventory.stock_qty = (Decimal(str(inventory.stock_qty or 0)) - qty_required).quantize(Decimal("0.001"))
        db.add(
            AuditLog(
                tenant_id=tenant.id,
                user=user.username,
                action="INVENTORY_CONSUMED",
                details=json.dumps(
                    {
                        "item_name": inventory.name,
                        "qty_removed": str(qty_required),
                        "unit": inventory.unit,
                        "remaining_qty": str(inventory.stock_qty),
                        "sale_id": sale.id,
                        "source": "table_payment",
                        "table_id": row.id,
                        "table_label": row.label,
                    },
                    ensure_ascii=False,
                ),
            )
        )

    _post_sale_cogs(
        db,
        tenant_id=tenant.id,
        sale_id=sale.id,
        amount=Decimal(str(cogs_total or 0)).quantize(Decimal("0.01")),
        created_by=user.username,
        note=f"Table sale COGS {sale.id}",
        related_table_id=row.id,
    )

    payment_method = _normalize_payment_method(payload.payment_method)
    if payment_method == "split":
        split_cash = Decimal(str(payload.split_cash or 0)).quantize(Decimal("0.01"))
        split_card = Decimal(str(payload.split_card or 0)).quantize(Decimal("0.01"))
        if split_cash < 0 or split_card < 0:
            raise HTTPException(status_code=400, detail="Split amounts cannot be negative")
        if (split_cash + split_card - extra_due).copy_abs() > Decimal("0.01"):
            raise HTTPException(status_code=400, detail="Split amounts must equal additional due")
        if split_cash > 0:
            _post_sale_payment(
                db,
                tenant_id=tenant.id,
                sale_id=sale.id,
                amount=split_cash,
                payment_source="cash",
                created_by=user.username,
                category="Satış (Nağd)",
                note=f"Table payment {sale.id}",
                related_table_id=row.id,
            )
        if split_card > 0:
            _post_sale_payment(
                db,
                tenant_id=tenant.id,
                sale_id=sale.id,
                amount=split_card,
                payment_source="card",
                created_by=user.username,
                category="Satış (Kart)",
                note=f"Table payment {sale.id}",
                related_table_id=row.id,
            )
    else:
        source = "cash" if payment_method in {"nəğd", "cash", "staff"} else "card"
        category = "Satış (Nağd)" if source == "cash" else "Satış (Kart)"
        if extra_due > 0:
            _post_sale_payment(
                db,
                tenant_id=tenant.id,
                sale_id=sale.id,
                amount=extra_due,
                payment_source=source,
                created_by=user.username,
                category=category,
                note=f"Table payment {sale.id}",
                related_table_id=row.id,
            )

    if seat_deposit_amount > 0:
        _post_deposit_apply_to_bill(
            db,
            tenant_id=tenant.id,
            amount=seat_deposit_amount,
            created_by=user.username,
            note=f"Table payment {sale.id}",
            related_table_id=row.id,
            related_order_id=sale.id,
        )

    # Finance v2 (dual mode only): one compound journal for this table payment.
    from app.gl.bridge import emit_sale as _emit_gl_sale
    from app.routers.pos import _bank_commission_config

    _emit_gl_sale(
        db, tenant.id, sale=sale, actor=user.username,
        payments=lambda: [("cash", split_cash), ("card", split_card)] if payment_method == "split" else [(payment_method, extra_due)],
        card_fee_percent=lambda: _bank_commission_config(db, tenant.id)[0], deposit_applied=seat_deposit_amount,
    )

    if pay_scope == "seat":
        remaining_guest_count = max(0, int(row.guest_count or 0) - 1)
        remaining_deposit_labels = [label for label in deposit_seat_labels if label != seat_label]
        remaining_deposit_amount = (deposit_amount - seat_deposit_amount).quantize(Decimal("0.01"))
        remaining_total = sum((Decimal(str(item.get("price") or 0)) * Decimal(str(item.get("qty") or 0)) for item in remaining_items), Decimal("0.00")).quantize(Decimal("0.01"))
        row.guest_count = remaining_guest_count
        row.deposit_guest_count = len(remaining_deposit_labels)
        row.deposit_amount = max(remaining_deposit_amount, Decimal("0.00")).quantize(Decimal("0.01"))
        row.deposit_seats_json = json.dumps(remaining_deposit_labels, ensure_ascii=False)
        row.items_json = json.dumps(remaining_items, ensure_ascii=False)
        row.total = remaining_total
        row.is_occupied = remaining_guest_count > 0 or len(remaining_items) > 0 or row.deposit_amount > 0
        if not row.is_occupied:
            row.assigned_to = None
    else:
        done_time = datetime.utcnow()
        kitchen_rows = (
            db.query(KitchenOrder)
            .filter(KitchenOrder.tenant_id == tenant.id, KitchenOrder.table_label == row.label, KitchenOrder.status.in_(["NEW", "PREPARING", "READY"]))
            .all()
        )
        for kitchen_row in kitchen_rows:
            kitchen_row.status = "DONE"
            kitchen_row.completed_at = done_time

        row.is_occupied = False
        row.assigned_to = None
        row.guest_count = 0
        row.deposit_guest_count = 0
        row.deposit_amount = Decimal("0.00")
        row.deposit_seats_json = "[]"
        row.items_json = "[]"
        row.total = Decimal("0.00")
    db.commit()
    return {
        "success": True,
        "sale_id": sale.id,
        "receipt_code": receipt_code,
        "receipt_token": receipt_token,
        "items_total": str(items_total),
        "discount_percent": str(discount_percent),
        "discount_amount": str(discount_amount),
        "discounted_items_total": str(discounted_items_total),
        "service_fee_amount": str(service_fee_amount),
        "deposit_amount": str(seat_deposit_amount),
        "extra_due": str(extra_due),
        "final_total": str(total),
    }


@router.post("/tables/{table_id}/transfer")
def transfer_table(
    table_id: str,
    payload: TableTargetIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    if str(user.role or "").lower() == "kitchen":
        raise HTTPException(status_code=403, detail="Floor access required")
    source = db.query(Table).filter(Table.id == table_id, Table.tenant_id == tenant.id).first()
    target = db.query(Table).filter(Table.id == payload.target_table_id, Table.tenant_id == tenant.id).first()
    if not source or not target:
        raise HTTPException(status_code=404, detail="Table not found")
    if source.id == target.id:
        raise HTTPException(status_code=400, detail="Choose a different table")
    if not source.is_occupied:
        raise HTTPException(status_code=400, detail="Source table is empty")
    if target.is_occupied:
        raise HTTPException(status_code=400, detail="Target table must be empty for transfer")

    source_items = _json_load(source.items_json, [])
    target.items_json = json.dumps(source_items, ensure_ascii=False)
    target.total = Decimal(str(source.total or 0)).quantize(Decimal("0.01"))
    target.is_occupied = True
    target.assigned_to = source.assigned_to or target.assigned_to
    target.locked_by = source.locked_by or source.assigned_to or target.locked_by
    target.locked_at = datetime.utcnow() if target.locked_by else target.locked_at
    target.active_session_id = source.active_session_id or target.active_session_id
    target.guest_count = int(source.guest_count or 0)
    target.deposit_guest_count = int(source.deposit_guest_count or 0)
    target.deposit_amount = Decimal(str(source.deposit_amount or 0)).quantize(Decimal("0.01"))
    target.deposit_seats_json = source.deposit_seats_json or "[]"

    # Reassign active TableSessions and active OrderItems from source to target
    active_sessions = (
        db.query(TableSession)
        .filter(TableSession.tenant_id == tenant.id, TableSession.table_id == source.id, TableSession.closed_at.is_(None))
        .all()
    )
    for sess in active_sessions:
        sess.table_id = target.id
        target.active_session_id = sess.id

    db.query(OrderItem).filter(
        OrderItem.tenant_id == tenant.id,
        OrderItem.table_id == source.id,
        OrderItem.status.notin_(["CANCELLED", "VOID"])
    ).update({"table_id": target.id}, synchronize_session=False)

    db.query(Reservation).filter(
        Reservation.tenant_id == tenant.id,
        Reservation.assigned_table_id == source.id,
        Reservation.status.in_(["CONFIRMED", "SEATED"])
    ).update({"assigned_table_id": target.id}, synchronize_session=False)

    source.items_json = "[]"
    source.total = Decimal("0.00")
    source.is_occupied = False
    source.assigned_to = None
    source.locked_by = None
    source.locked_at = None
    source.active_session_id = None
    source.guest_count = 0
    source.deposit_guest_count = 0
    source.deposit_amount = Decimal("0.00")
    source.deposit_seats_json = "[]"

    kitchen_rows = (
        db.query(KitchenOrder)
        .filter(KitchenOrder.tenant_id == tenant.id, KitchenOrder.table_label == source.label, KitchenOrder.status.in_(["NEW", "PREPARING", "READY"]))
        .all()
    )
    for kitchen_row in kitchen_rows:
        kitchen_row.table_label = target.label

    _notify_front_of_house(
        db,
        tenant.id,
        "Masa Köçürüldü",
        f"{source.label} sifarişi {target.label} masasına köçürüldü.",
        {"from_table": source.label, "to_table": target.label, "status": "TRANSFERRED"},
    )
    db.commit()
    return {"success": True}


@router.post("/tables/{table_id}/merge")
def merge_tables(
    table_id: str,
    payload: TableTargetIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    if str(user.role or "").lower() == "kitchen":
        raise HTTPException(status_code=403, detail="Floor access required")
    source = db.query(Table).filter(Table.id == table_id, Table.tenant_id == tenant.id).first()
    target = db.query(Table).filter(Table.id == payload.target_table_id, Table.tenant_id == tenant.id).first()
    if not source or not target:
        raise HTTPException(status_code=404, detail="Table not found")
    if source.id == target.id:
        raise HTTPException(status_code=400, detail="Choose a different table")
    if not source.is_occupied:
        raise HTTPException(status_code=400, detail="Source table is empty")

    source_items = _json_load(source.items_json, [])
    target_items = _json_load(target.items_json, [])
    target.items_json = json.dumps(_merge_table_items(target_items, source_items), ensure_ascii=False)
    target.total = (Decimal(str(target.total or 0)) + Decimal(str(source.total or 0))).quantize(Decimal("0.01"))
    target.is_occupied = True
    target.assigned_to = target.assigned_to or source.assigned_to
    target.locked_by = target.locked_by or source.locked_by or source.assigned_to
    target.locked_at = datetime.utcnow() if target.locked_by else target.locked_at
    target.active_session_id = target.active_session_id or source.active_session_id
    target.guest_count = int(target.guest_count or 0) + int(source.guest_count or 0)
    target.deposit_guest_count = int(target.deposit_guest_count or 0) + int(source.deposit_guest_count or 0)
    target.deposit_amount = (Decimal(str(target.deposit_amount or 0)) + Decimal(str(source.deposit_amount or 0))).quantize(Decimal("0.01"))
    target_deposit_labels = [str(label or "").strip() for label in _json_load(target.deposit_seats_json, []) if str(label or "").strip()]
    source_deposit_labels = [str(label or "").strip() for label in _json_load(source.deposit_seats_json, []) if str(label or "").strip()]
    target.deposit_seats_json = json.dumps([*target_deposit_labels, *source_deposit_labels], ensure_ascii=False)

    # Reassign active TableSessions and active OrderItems from source to target
    source_sessions = (
        db.query(TableSession)
        .filter(TableSession.tenant_id == tenant.id, TableSession.table_id == source.id, TableSession.closed_at.is_(None))
        .all()
    )
    for sess in source_sessions:
        sess.table_id = target.id

    db.query(OrderItem).filter(
        OrderItem.tenant_id == tenant.id,
        OrderItem.table_id == source.id,
        OrderItem.status.notin_(["CANCELLED", "VOID"])
    ).update({"table_id": target.id}, synchronize_session=False)

    db.query(Reservation).filter(
        Reservation.tenant_id == tenant.id,
        Reservation.assigned_table_id == source.id,
        Reservation.status.in_(["CONFIRMED", "SEATED"])
    ).update({"assigned_table_id": target.id}, synchronize_session=False)

    source.items_json = "[]"
    source.total = Decimal("0.00")
    source.is_occupied = False
    source.assigned_to = None
    source.locked_by = None
    source.locked_at = None
    source.active_session_id = None
    source.guest_count = 0
    source.deposit_guest_count = 0
    source.deposit_amount = Decimal("0.00")
    source.deposit_seats_json = "[]"

    kitchen_rows = (
        db.query(KitchenOrder)
        .filter(KitchenOrder.tenant_id == tenant.id, KitchenOrder.table_label == source.label, KitchenOrder.status.in_(["NEW", "PREPARING", "READY"]))
        .all()
    )
    for kitchen_row in kitchen_rows:
        kitchen_row.table_label = target.label

    _notify_front_of_house(
        db,
        tenant.id,
        "Masalar Birləşdirildi",
        f"{source.label} sifarişi {target.label} ilə birləşdirildi.",
        {"from_table": source.label, "to_table": target.label, "status": "MERGED"},
    )
    db.commit()
    return {"success": True}


@router.get("/kitchen-orders")
def list_kitchen_orders(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    rows = (
        db.query(KitchenOrder)
        .filter(KitchenOrder.tenant_id == tenant.id, KitchenOrder.status.in_(["NEW", "PREPARING", "READY"]))
        .order_by(KitchenOrder.created_at.desc())
        .all()
    )
    return [
        {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "sale_id": row.sale_id,
            "table_label": row.table_label,
            "order_type": row.order_type,
            "status": row.status,
            "priority": row.priority,
            "items": _json_load(row.items_json, []),
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        }
        for row in rows
    ]


def _notify_customer_push(
    db: Session,
    tenant_id: str,
    card_id: str | None,
    title: str,
    body: str,
    *,
    event: str = "manual",
) -> None:
    """P1.4 — tenant konfiqurasiyası ilə hadisə push-u + `push_deliveries` jurnalı.

    Jurnal sətri çağıranın `db.commit()`-i ilə birlikdə yazılır (hər üç çağırış
    yerində dərhal sonra commit var), ona görə ayrıca tranzaksiya açılmır.
    """
    if not card_id:
        return
    try:
        send_event_push(db, tenant_id, event=event, title=title, body=body, card_id=card_id)
    except Exception as pe:  # pragma: no cover - push heç bir axını dayandırmır
        logger.warning(f"Could not send customer push: {pe}")


@router.post("/kitchen-orders/{order_id}/accept")
def accept_kitchen_order(
    order_id: str,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    row = db.query(KitchenOrder).filter(KitchenOrder.id == order_id, KitchenOrder.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Kitchen order not found")
    if row.status not in {"NEW", "PREPARING"}:
        raise HTTPException(status_code=400, detail="Kitchen order cannot be accepted in current state")
    row.status = "PREPARING"
    _notify_front_of_house(
        db,
        tenant.id,
        "Mətbəx Qəbul Etdi",
        f"{row.table_label or row.order_type or 'Sifariş'} hazırlanmağa başladı.",
        {
            "kitchen_order_id": row.id,
            "table_label": row.table_label or "",
            "status": "PREPARING",
            "items": _summarize_items(_json_load(row.items_json, [])),
        },
    )
    _notify_customer_push(
        db,
        tenant.id,
        row.card_id,
        "Sifarişiniz hazırlanır ☕",
        "Barista sifarişinizi hazırlamağa başladı. Bir neçə dəqiqə gözləyin!",
        event="order_preparing",
    )
    db.commit()
    return {"success": True}


@router.post("/kitchen-orders/{order_id}/complete")
def complete_kitchen_order(
    order_id: str,
    payload: KitchenCompleteIn | None = None,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    row = db.query(KitchenOrder).filter(KitchenOrder.id == order_id, KitchenOrder.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Kitchen order not found")
    if row.status not in {"PREPARING", "READY"}:
        raise HTTPException(status_code=400, detail="Kitchen order cannot be completed in current state")
    row.status = "READY"
    row.completed_at = datetime.utcnow()
    ready_items = [str(item).strip() for item in ((payload.ready_items if payload else None) or []) if str(item).strip()]
    ready_items = ready_items[:12]
    ready_summary = ", ".join(ready_items) if ready_items else _summarize_items(_json_load(row.items_json, []))
    table_owner = None
    if row.table_label:
        table_row = (
            db.query(Table)
            .filter(Table.tenant_id == tenant.id, Table.label == row.table_label)
            .first()
        )
        table_owner = table_row.assigned_to if table_row else None
    _notify_front_of_house(
        db,
        tenant.id,
        "Sifariş Hazırdır",
        f"{row.table_label or row.order_type or 'Sifariş'} hazırdır: {ready_summary}",
        {
            "kitchen_order_id": row.id,
            "table_label": row.table_label or "",
            "status": "READY",
            "items": _summarize_items(_json_load(row.items_json, [])),
            "ready_items": ready_items,
        },
        preferred_username=table_owner,
        fallback_roles={"manager", "admin", "super_admin"},
    )
    _notify_customer_push(
        db,
        tenant.id,
        row.card_id,
        "Sifarişiniz hazırdır! 🎉",
        "Sifarişinizi götürməyə buyurun. Nuş olsun! ☕",
        event="order_ready",
    )
    db.commit()
    return {"success": True}


@router.get("/staff-notifications/unread")
def get_unread_staff_notifications(
    limit: int = 100,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    bounded_limit = max(1, min(int(limit or 100), 300))
    rows = (
        db.query(StaffNotification)
        .filter(StaffNotification.tenant_id == tenant.id, StaffNotification.username == user.username, StaffNotification.is_read == False)
        .order_by(StaffNotification.created_at.desc())
        .limit(bounded_limit)
        .all()
    )
    return [
        {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "username": row.username,
            "title": row.title,
            "message": row.message,
            "meta": _json_load(row.meta_json, {}),
            "read": bool(row.is_read),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@router.post("/staff-notifications/read")
def mark_staff_notifications_read(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    rows = (
        db.query(StaffNotification)
        .filter(StaffNotification.tenant_id == tenant.id, StaffNotification.username == user.username, StaffNotification.is_read == False)
        .all()
    )
    for row in rows:
        row.is_read = True
    db.commit()
    return {"success": True, "count": len(rows)}


@router.post("/staff-notifications/{notification_id}/read")
def mark_single_staff_notification_read(
    notification_id: str,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    row = (
        db.query(StaffNotification)
        .filter(
            StaffNotification.id == notification_id,
            StaffNotification.tenant_id == tenant.id,
            StaffNotification.username == user.username,
        )
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Notification not found")
    row.is_read = True
    db.commit()
    return {"success": True}


@router.post("/shift-handover")
def create_shift_handover(
    payload: ShiftHandoverCreateIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    active = db.query(Shift).filter(Shift.tenant_id == tenant.id, Shift.status == "open").first()
    if not active:
        raise HTTPException(status_code=400, detail="Shift is closed")

    received_by = str(payload.received_by or "").strip()
    if not received_by:
        raise HTTPException(status_code=400, detail="Receiver is required")
    if received_by == user.username:
        raise HTTPException(status_code=400, detail="Cannot hand over shift to yourself")

    receiver = (
        db.query(User)
        .filter(User.tenant_id == tenant.id, func.lower(User.username) == received_by.lower(), User.is_active == True)
        .first()
    )
    if not receiver:
        raise HTTPException(status_code=404, detail="Receiver user not found")
    if str(receiver.role or "").lower() not in {"admin", "manager", "staff"}:
        raise HTTPException(status_code=400, detail="Receiver role is not eligible for shift handover")
    declared_cash = _validate_shift_handover_cash(db, tenant.id, user, active, payload.declared_cash)

    row = ShiftHandover(
        tenant_id=tenant.id,
        handed_by=user.username,
        received_by=receiver.username,
        declared_cash=declared_cash,
        status="PENDING",
    )
    db.add(row)
    db.add(
        StaffNotification(
            tenant_id=tenant.id,
            username=receiver.username,
            title="Smena Təhvil Alındı",
            message=f"{user.username} sizə {Decimal(str(payload.declared_cash)).quantize(Decimal('0.01'))} ₼ ilə smena təhvil verdi. Təsdiq edin.",
            meta_json=json.dumps(
                {
                    "handed_by": user.username,
                    "declared_cash": str(payload.declared_cash),
                },
                ensure_ascii=False,
            ),
            is_read=False,
        )
    )
    db.commit()
    db.refresh(row)
    return {"success": True, "id": row.id, "status": row.status}


@router.post("/shift-handover/{handover_id}/accept")
def accept_shift_handover_op(
    handover_id: str,
    payload: ShiftHandoverAcceptPayload,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    active = db.query(Shift).filter(Shift.tenant_id == tenant.id, Shift.status == "open").first()
    if not active:
        raise HTTPException(status_code=400, detail="Shift is closed")

    row = db.query(ShiftHandover).filter(ShiftHandover.id == handover_id, ShiftHandover.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Handover not found")
    if row.status != "PENDING":
        raise HTTPException(status_code=400, detail="Handover already accepted")
    if row.received_by != user.username:
        raise HTTPException(status_code=403, detail="This handover is not assigned to you")

    actual = Decimal(str(payload.actual_cash)).quantize(Decimal("0.01"))
    if actual < 0:
        raise HTTPException(status_code=400, detail="Actual cash cannot be negative")
    declared = Decimal(str(row.declared_cash))
    difference = actual - declared
    pending_txn_id: str | None = None
    pending_status: str | None = None
    approval_required = False
    if difference != 0:
        if _cash_adjustment_requires_manual_approval(db, tenant.id, difference):
            pending_txn = _create_finance_transaction_record(
                db,
                tenant_id=tenant.id,
                transaction_type="cash_adjustment",
                status="pending_approval",
                amount=abs(difference),
                source_code="adjustment" if difference > 0 else "cash",
                destination_code="cash" if difference > 0 else "adjustment",
                created_by=user.username,
                category="Kassa Artığı" if difference > 0 else "Kassa Kəsiri",
                note=f"Smeni qəbul fərqi ({row.handed_by} -> {user.username}) — approval tələb olunur",
                related_shift_id=active.id,
            )
            approval_required = True
            pending_txn_id = pending_txn.id
            pending_status = pending_txn.status
            db.add(
                AuditLog(
                    tenant_id=tenant.id,
                    user=user.username,
                    action="FINANCE_HANDOVER_ADJUSTMENT_APPROVAL_REQUESTED",
                    details=json.dumps(
                        {
                            "handover_id": row.id,
                            "transaction_id": pending_txn.id,
                            "difference": str(difference.quantize(Decimal("0.01"))),
                            "status": pending_txn.status,
                        },
                        ensure_ascii=False,
                    ),
                )
            )
        else:
            _post_finance_transaction(
                db,
                tenant_id=tenant.id,
                transaction_type="cash_adjustment",
                amount=abs(difference),
                source_code="adjustment" if difference > 0 else "cash",
                destination_code="cash" if difference > 0 else "adjustment",
                created_by=user.username,
                category="Kassa Artığı" if difference > 0 else "Kassa Kəsiri",
                note=f"Smeni qəbul fərqi ({row.handed_by} -> {user.username})",
            )
            from app.gl import bridge as _gl_bridge, posting_rules as _gl_rules
            from app.gl.engine import business_today as _gl_today

            _gl_bridge.emit(db, tenant.id, lambda: _gl_rules.CashCountVariance(active.id, _gl_today(), "handover", row.id, difference.quantize(Decimal("0.01"))), actor=user.username)

    active.opened_by = user.username
    row.status = "ACCEPTED"
    row.actual_cash = actual
    row.difference = difference
    row.accepted_at = _utcnow()
    db.commit()
    return {
        "success": True,
        "handover_id": row.id,
        "declared_cash": str(row.declared_cash),
        "actual_cash": str(actual),
        "difference": str(difference),
        "approval_required": approval_required,
        "pending_transaction_id": pending_txn_id,
        "pending_status": pending_status,
    }


class HappyHourUpdateIn(BaseModel):
    name: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    discount_percent: int | None = None
    days_of_week: list[int] | None = None
    categories: str | None = None
    is_active: bool | None = None

@router.get("/happy-hours")
def list_happy_hours(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_manager(user)
    rows = db.query(HappyHour).filter(HappyHour.tenant_id == tenant.id).all()
    return [{
        "id": r.id, "name": r.name, "start_time": r.start_time, "end_time": r.end_time,
        "discount_percent": r.discount_percent, "categories": r.categories,
        "days_of_week": _json_load(r.days_of_week_json, []), "is_active": r.is_active
    } for r in rows]

@router.get("/happy-hours/active")
def active_happy_hour(
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    now = datetime.utcnow()
    weekday = now.weekday() + 1
    current_time = now.strftime("%H:%M")
    rows = db.query(HappyHour).filter(HappyHour.tenant_id == tenant.id, HappyHour.is_active == True).all()
    for row in rows:
        days = _json_load(row.days_of_week_json, [])
        if weekday in days and row.start_time <= current_time <= row.end_time:
            return {"id": row.id, "name": row.name, "discount_percent": row.discount_percent, "categories": row.categories, "end_time": row.end_time}
    return None


@router.post("/happy-hours")
def create_happy_hour(
    payload: HappyHourCreateIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_manager(user)
    row = HappyHour(
        tenant_id=tenant.id,
        name=payload.name,
        start_time=payload.start_time,
        end_time=payload.end_time,
        discount_percent=payload.discount_percent,
        days_of_week_json=json.dumps(payload.days_of_week),
        categories=payload.categories,
        is_active=payload.is_active,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "name": row.name}


@router.patch("/happy-hours/{happy_hour_id}")
def update_happy_hour(
    happy_hour_id: str,
    payload: HappyHourUpdateIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_manager(user)
    row = db.query(HappyHour).filter(HappyHour.id == happy_hour_id, HappyHour.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Happy hour not found")
    
    if payload.name is not None:
        row.name = payload.name
    if payload.start_time is not None:
        row.start_time = payload.start_time
    if payload.end_time is not None:
        row.end_time = payload.end_time
    if payload.discount_percent is not None:
        row.discount_percent = payload.discount_percent
    if payload.days_of_week is not None:
        row.days_of_week_json = json.dumps(payload.days_of_week)
    if payload.categories is not None:
        row.categories = payload.categories
    if payload.is_active is not None:
        row.is_active = payload.is_active
        
    db.commit()
    return {"success": True}


@router.delete("/happy-hours/{happy_hour_id}")
def delete_happy_hour(
    happy_hour_id: str,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    _ensure_manager(user)
    row = db.query(HappyHour).filter(HappyHour.id == happy_hour_id, HappyHour.tenant_id == tenant.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Happy hour not found")
    db.delete(row)
    db.commit()
    return {"success": True}


@router.get("/logs")
def list_logs(
    limit: int = Query(default=100, ge=1, le=1000),
    action_prefix: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    query = db.query(AuditLog).filter(AuditLog.tenant_id == tenant.id)
    if action_prefix:
        query = query.filter(AuditLog.action.startswith(action_prefix, autoescape=True))
    if from_date:
        query = query.filter(AuditLog.created_at >= datetime.fromisoformat(f"{from_date}T00:00:00"))
    if to_date:
        query = query.filter(AuditLog.created_at <= datetime.fromisoformat(f"{to_date}T23:59:59"))
    rows = query.order_by(AuditLog.created_at.desc()).limit(limit).all()
    return [
        {
            "id": row.id,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "tenant_id": row.tenant_id,
            "user": row.user,
            "action": row.action,
            "details": _json_load(row.details, {"message": row.details} if row.details else {}),
        }
        for row in rows
    ]


@router.get("/logs/super-errors")
def list_super_error_logs(
    limit: int = Query(default=300, ge=1, le=2000),
    from_date: str | None = None,
    to_date: str | None = None,
    tenant_id: str | None = None,
    q: str | None = None,
    include_all: bool = Query(default=False),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    if str(user.role or "").lower() != "super_admin":
        raise HTTPException(status_code=403, detail="Super admin access required")

    del tenant  # platform-wide query for super admins

    query = db.query(AuditLog)
    if tenant_id:
        query = query.filter(AuditLog.tenant_id == str(tenant_id).strip())
    if from_date:
        query = query.filter(AuditLog.created_at >= datetime.fromisoformat(f"{from_date}T00:00:00"))
    if to_date:
        query = query.filter(AuditLog.created_at <= datetime.fromisoformat(f"{to_date}T23:59:59"))

    action_upper = func.upper(AuditLog.action)
    details_lower = func.lower(func.coalesce(AuditLog.details, ""))
    if not include_all:
        query = query.filter(
            (action_upper.like("%ERROR%"))
            | (action_upper.like("%FAIL%"))
            | (action_upper.like("%REJECT%"))
            | action_upper.in_(
                [
                    "UI_ERROR",
                    "RESTORE_FAILED",
                    "DATABASE_RESTORE_FAILED",
                    "TENANT_DELETE_FAILED",
                    "AUTH_LOGIN_FAILED",
                    "FINANCE_POST_FAILED",
                    "KITCHEN_ORDER_FAILED",
                ]
            )
            | details_lower.like("%error%")
            | details_lower.like("%exception%")
            | details_lower.like("%traceback%")
            | details_lower.like("%failed%")
        )

    search = str(q or "").strip().lower()
    if search:
        query = query.filter(
            func.lower(func.coalesce(AuditLog.user, "")).like(f"%{search}%")
            | func.lower(func.coalesce(AuditLog.action, "")).like(f"%{search}%")
            | details_lower.like(f"%{search}%")
            | func.lower(func.coalesce(AuditLog.tenant_id, "")).like(f"%{search}%")
        )

    rows = query.order_by(AuditLog.created_at.desc()).limit(limit).all()
    return [
        {
            "id": row.id,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "tenant_id": row.tenant_id,
            "user": row.user,
            "action": row.action,
            "details": _json_load(row.details, {"message": row.details} if row.details else {}),
        }
        for row in rows
    ]


@router.get("/logs/diagnostics-overview")
def diagnostics_overview(
    minutes: int = Query(default=120, ge=5, le=1440),
    tenant_id: str | None = None,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    if str(user.role or "").lower() != "super_admin":
        raise HTTPException(status_code=403, detail="Super admin access required")
    del tenant

    cutoff = datetime.utcnow() - timedelta(minutes=int(minutes))
    query = db.query(AuditLog).filter(AuditLog.created_at >= cutoff)
    if tenant_id:
        query = query.filter(AuditLog.tenant_id == str(tenant_id).strip())
    rows = query.order_by(AuditLog.created_at.desc()).limit(500).all()

    action_counts: dict[str, int] = {}
    critical_actions = {
        "BACKEND_UNHANDLED_EXCEPTION",
        "UI_ERROR",
        "API_NETWORK_ERROR",
        "API_SERVER_ERROR",
        "RESTORE_FAILED",
        "DATABASE_RESTORE_FAILED",
    }
    latest_critical: list[dict] = []
    for row in rows:
        action = str(row.action or "").upper()
        action_counts[action] = int(action_counts.get(action, 0)) + 1
        if action in critical_actions and len(latest_critical) < 100:
            latest_critical.append(
                {
                    "id": row.id,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                    "tenant_id": row.tenant_id,
                    "user": row.user,
                    "action": row.action,
                    "details": _json_load(row.details, {"message": row.details} if row.details else {}),
                }
            )

    db_health = {"ok": True, "total_conn": None, "active_conn": None, "max_active_query_ms": None, "error": None}
    try:
        stat_row = db.execute(
            text(
                """
                SELECT
                  COUNT(*)::int AS total_conn,
                  COUNT(*) FILTER (WHERE state='active')::int AS active_conn,
                  MAX(EXTRACT(EPOCH FROM (NOW() - query_start)) * 1000)::float AS max_active_query_ms
                FROM pg_stat_activity
                WHERE datname = current_database()
                """
            )
        ).first()
        if stat_row:
            db_health.update(
                {
                    "total_conn": int(stat_row[0] or 0),
                    "active_conn": int(stat_row[1] or 0),
                    "max_active_query_ms": float(stat_row[2] or 0.0),
                }
            )
    except Exception as e:
        db_health.update({"ok": False, "error": str(e)})

    return {
        "window_minutes": int(minutes),
        "tenant_filter": tenant_id or None,
        "generated_at": datetime.utcnow().isoformat(),
        "action_counts": action_counts,
        "latest_critical": latest_critical,
        "db_health": db_health,
    }


@router.post("/logs/event")
def create_log_event(
    payload: LogEventIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user: User = Depends(get_current_user),
):
    details = payload.details if isinstance(payload.details, str) else (payload.details or {})
    db.add(AuditLog(tenant_id=tenant.id, user=user.username, action=payload.action, details=json.dumps(details, ensure_ascii=False) if not isinstance(details, str) else details))
    db.commit()
    return {"success": True}


class LandingPageViewIn(BaseModel):
    referrer: str | None = None
    path: str | None = None


@router.post("/public/landing/pageview")
def log_landing_pageview(
    payload: LandingPageViewIn,
    request: Request,
    db: Session = Depends(get_db)
):
    platform_tenant = db.query(Tenant).filter(Tenant.slug == app_settings.platform_tenant_slug).first()
    if not platform_tenant:
        raise HTTPException(status_code=404, detail="Platform tenant not found")

    ip = _request_ip(request)
    user_agent = request.headers.get("user-agent", "unknown")

    details_dict = {
        "ip": ip,
        "user_agent": user_agent,
        "referrer": payload.referrer or "",
        "path": payload.path or "/"
    }

    log_entry = AuditLog(
        tenant_id=platform_tenant.id,
        user="visitor",
        action="LANDING_PAGEVIEW",
        details=json.dumps(details_dict, ensure_ascii=False)
    )
    db.add(log_entry)
    db.commit()
    return {"success": True}

