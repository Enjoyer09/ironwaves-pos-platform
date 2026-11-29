from app.services.inventory_batches import stock_consumption_qty
from app.services.recipe_links import load_recipe_inventory
from app.services.inventory_lock import lock_inventory
import json
import logging
import secrets
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session, sessionmaker

from app.db import get_db
from app.deps import get_current_user, get_tenant
from app.json_utils import safe_json_list
from app.models import (
    AuditLog,
    CampaignActivation,
    Customer,
    DonerBatch,
    FinanceAccount,
    FinanceEntry,
    FinanceTransaction,
    HappyHour,
    InventoryItem,
    LoyaltyLedgerEntry,
    MenuItem,
    Recipe,
    RewardClaim,
    Sale,
    Setting,
    Shift,
    Tenant,
)
from app.schemas import SaleCreateIn, SaleCreateOut, SaleReceiptHtmlIn
from app.services.finance_service import commission_percent, mirror_posted_transaction_to_legacy_wallet, post_finance_transaction, post_sale_cogs, post_sale_payment
from app.gl.bridge import emit_sale as emit_gl_sale
# P1.1 — qazanma hesabı buradan gəlir. Router-də inline düstur saxlamırıq ki,
# frontend güzgüsü (`src/lib/loyalty.ts`) və testlər eyni qaydanı işlədə bilsin.
from app.services.loyalty_accrual import compute_points_earned, find_tier_discount, find_tier_multiplier, resolve_first_purchase_bonus
# P1.4 — push konfiqurasiyası per-tenant həll olunur; göndərmə saf modulda,
# DB/jurnal tərəfi `push_dispatch`-də. Bax: `app/services/push_service.py`.
from app.services.push_dispatch import send_event_push
from app.services.push_service import PushConfig, mask_token, resolve_push_config, send_onesignal


router = APIRouter(prefix="/api/v1/pos", tags=["pos"])
logger = logging.getLogger(__name__)


class CampaignValidateIn(BaseModel):
    """P1-4: POS kassada kampaniya QR-inin yoxlanılması."""

    campaign_id: str
    card_id: str


class CampaignValidateOut(BaseModel):
    valid: bool
    discount_percent: int | None = None
    name: str | None = None
    activation_id: str | None = None


def send_push_notification(push_token: str, title: str, body: str, *, config: "PushConfig | None" = None):
    """Bir abunəliyə push göndərir və `PushResult` qaytarır.

    P1.4 dəyişikliyi: `config` verilmirsə **platforma** cütü işlədilir (köhnə
    davranış), verilirsə tenant cütü. Qarışıq cüt (tenant app id + platforma
    açarı) `resolve_push_config`-da qurulmur, ona görə bura da düşə bilmir.

    Bu funksiya **qəsdən** aşağı səviyyəli tikiş kimi qalır: mövcud testlər onu
    `monkeypatch` ilə əvəz edir, `app/services/push_dispatch.py` isə imzasına
    uyğunlaşaraq çağırır.

    FCM (`firebase_admin`) budağı silindi: paket nə `requirements.txt`-dədir, nə
    quraşdırılıb — hər çağırışda `ImportError` udulurdu, yəni ölü kod idi. Native
    cihazlar da OneSignal abunəliyi ilə işləyir (`CustomerApp.tsx`).
    """
    if config is None:
        from app.core.config import settings as app_settings

        config = resolve_push_config(
            tenant_app_id=None,
            tenant_rest_key=None,
            platform_app_id=app_settings.onesignal_app_id,
            platform_rest_key=app_settings.onesignal_rest_api_key,
        )
    result = send_onesignal(config, [push_token], title, body)
    if result.ok:
        logger.info(
            "[PUSH] göndərildi (source=%s, token=%s, provider=%s)",
            config.source,
            mask_token(push_token),
            (result.provider_ids or [""])[0],
        )
    return result


STAFF_SHIFT_SESSIONS_KEY = "staff_shift_sessions"
VOID_SALE_STATUSES = {
    "VOIDED",
    "VOID",
    "CANCELLED",
    "CANCELED",
    "CANCELLED SALE",
    "CANCELED SALE",
    "LƏĞV",
    "LƏĞV EDILDI",
    "LƏĞV EDİLDİ",
    "LAGV",
    "LAGV EDILDI",
}
SALE_PAYMENT_TRANSACTION_TYPES = ["income", "deposit_apply_to_bill"]
SALE_PAYMENT_LEDGER_TRANSACTION_TYPES = ["income", "deposit_apply_to_bill", "reversal"]


DEFAULT_YIELD_SETTINGS = {
    "enabled": False,
    "variance_tolerance_percent": 5,
    "profiles": {
        "beef": {"raw_to_ready_ratio": 1.4, "loss_min_percent": 30, "loss_max_percent": 40},
        "chicken": {"raw_to_ready_ratio": 1.33, "loss_min_percent": 25, "loss_max_percent": 35},
    },
    "tracked_items": [],
}

DEFAULT_BEVERAGE_SERVICE_SETTINGS = {
    "coffee_selection_mode": "size_and_service",
    "remove_paper_packaging_for_table": True,
    "discount_scope": "all_items",
    "summer_promo_enabled": False,
}


def _is_promo_eligible_category(category: str | None) -> bool:
    cat = str(category or "").strip().lower().replace("\u0307", "")
    direct_matches = {
        "cold drinks", "cold drink", "soyuq içkilər", "soyuq ickiler", "soyuq icmeler", "soyuq içki", "soyuq icki",
        "iced coffees", "iced coffee", "iced kofe", "iced qəhvə", "iced qehve",
        "frappes", "frappe", "frappelər", "frappeler",
        "smoothies", "smoothie", "smuzi", "smusi",
        "qəhvə", "qehve", "coffee", "coffees", "qəhvələr", "qehveler", "kofe"
    }
    if cat in direct_matches:
        return True
        
    # Substring fallback checks for custom categories
    if "cold drink" in cat or "soyuq ic" in cat or "soyuq iç" in cat:
        return True
    if "iced coffee" in cat or "iced kofe" in cat or "iced qəh" in cat or "iced qeh" in cat:
        return True
    if "frappe" in cat:
        return True
    if "smoothie" in cat or "smuzi" in cat or "smusi" in cat:
        return True
    if "qəh" in cat or "qeh" in cat or "coffee" in cat or "kofe" in cat:
        return True
        
    return False


def _is_promo_eligible_item(category: str | None, item_name: str | None) -> bool:
    if _is_promo_eligible_category(category):
        return True
    import re
    name = str(item_name or "").strip()
    pattern = re.compile(r"\b(iced|ice|soyuq|cold|frappe|smoothie|smuzi)\b", re.IGNORECASE)
    return bool(pattern.search(name))


def _calculate_discounted_items_total(items, discount_percent, beverage_settings):
    summer_promo_enabled = bool((beverage_settings or {}).get("summer_promo_enabled", False))
    discount_scope = str((beverage_settings or {}).get("discount_scope") or "all_items").strip().lower()
    discount_rate = Decimal(str(discount_percent or 0)) / Decimal("100")

    def get_val(item, key, default=None):
        if hasattr(item, key):
            return getattr(item, key)
        if isinstance(item, dict):
            return item.get(key, default)
        return default

    # First, calculate promo pairing
    eligible_units = []
    if summer_promo_enabled:
        for item_idx, item in enumerate(items):
            item_name = get_val(item, "item_name") or get_val(item, "name")
            if _is_promo_eligible_item(get_val(item, "category"), item_name):
                qty = int(get_val(item, "qty") or get_val(item, "quantity") or 0)
                price = Decimal(str(get_val(item, "price") or 0))
                for q in range(qty):
                    eligible_units.append({
                        "price": price,
                        "item_idx": item_idx,
                        "unit_idx": q
                    })

    promo_discounts = {}  # (item_idx, unit_idx) -> Decimal
    if summer_promo_enabled and len(eligible_units) >= 2:
        eligible_units.sort(key=lambda x: x["price"], reverse=True)
        for i in range(0, len(eligible_units) - 1, 2):
            item2 = eligible_units[i + 1]
            discount_val = (item2["price"] * Decimal("0.5")).quantize(Decimal("0.01"))
            promo_discounts[(item2["item_idx"], item2["unit_idx"])] = discount_val

    # Now calculate total discounted sum
    total_discounted = Decimal("0.00")
    item_promo_discounts = [Decimal("0.00") for _ in range(len(items))]
    coffee_unit_prices = []

    for item_idx, item in enumerate(items):
        price = Decimal(str(get_val(item, "price") or 0))
        qty = int(get_val(item, "qty") or get_val(item, "quantity") or 0)
        category = get_val(item, "category")
        item_name = get_val(item, "item_name") or get_val(item, "name")
        is_coffee = get_val(item, "is_coffee")

        is_coffee_item = (
            is_coffee or
            (isinstance(is_coffee, str) and is_coffee.lower() == "true") or
            _is_coffee_like(item_name, category, is_coffee)
        )
        apply_manual = discount_scope == "all_items" or is_coffee_item
        unit_discount_rate = discount_rate if apply_manual else Decimal("0")

        for q in range(qty):
            std_price = (price * (Decimal("1") - unit_discount_rate)).quantize(Decimal("0.01"))
            promo_discount_val = promo_discounts.get((item_idx, q), Decimal("0.00"))
            promo_price = price - promo_discount_val

            final_price = std_price
            if promo_price < std_price:
                final_price = promo_price
                item_promo_discounts[item_idx] += promo_discount_val

            total_discounted += final_price
            if is_coffee_item:
                coffee_unit_prices.append(final_price)

    return total_discounted, item_promo_discounts, coffee_unit_prices


def _is_void_sale_status(value: str | None) -> bool:
    return str(value or "").strip().upper() in VOID_SALE_STATUSES


def _sale_is_ledger_voided(db: Session, tenant_id: str, sale_id: str) -> bool:
    has_posted_payment = (
        db.query(FinanceTransaction.id)
        .filter(
            FinanceTransaction.tenant_id == tenant_id,
            FinanceTransaction.related_order_id == sale_id,
            FinanceTransaction.status == "posted",
            FinanceTransaction.transaction_type.in_(SALE_PAYMENT_TRANSACTION_TYPES),
        )
        .first()
        is not None
    )
    if has_posted_payment:
        return False
    return (
        db.query(FinanceTransaction.id)
        .filter(
            FinanceTransaction.tenant_id == tenant_id,
            FinanceTransaction.related_order_id == sale_id,
            FinanceTransaction.transaction_type.in_(SALE_PAYMENT_LEDGER_TRANSACTION_TYPES),
        )
        .first()
        is not None
    )


def _sale_payment_split(db: Session, tenant_id: str, sale_id: str) -> tuple[Decimal, Decimal]:
    rows = (
        db.query(FinanceAccount.code, func.coalesce(func.sum(FinanceTransaction.amount), 0))
        .join(FinanceAccount, FinanceAccount.id == FinanceTransaction.destination_account_id)
        .filter(
            FinanceTransaction.tenant_id == tenant_id,
            FinanceTransaction.related_order_id == sale_id,
            FinanceTransaction.status == "posted",
            FinanceTransaction.transaction_type == "income",
            FinanceAccount.code.in_(["cash", "card"]),
        )
        .group_by(FinanceAccount.code)
        .all()
    )
    cash = Decimal("0.00")
    card = Decimal("0.00")
    for code, amount in rows:
        if code == "cash":
            cash = Decimal(str(amount or 0)).quantize(Decimal("0.01"))
        elif code == "card":
            card = Decimal(str(amount or 0)).quantize(Decimal("0.01"))
    return cash, card


def _is_coffee_like(item_name: str | None, category: str | None, is_coffee: bool | None) -> bool:
    if is_coffee:
        return True
    haystack = f"{item_name or ''} {category or ''}".lower()
    return any(token in haystack for token in ["kofe", "qəhvə", "qehve", "coffee"])


def _reward_threshold(app_settings: dict) -> int:
    """
    `customer_app_settings.reward_threshold` — neçə ulduza 1 hədiyyə (P0.3).

    Əvvəl bu rəqəm satış axınında hardcoded `10` idi, halbuki customer-app
    (`operations.py` session + reward claim) ayardan oxuyurdu — nəticədə tenant
    həddi 8 qoysa müştəri tətbiqdə "8" görür, kassada isə 10-luq dövrə ilə
    qazanırdı. İndi hər üç yer eyni açarı, eyni hədlərlə oxuyur.

    Semantika `operations.py::_norm_int(raw, 10, 1, 1000)` güzgüsüdür:
    0 / mənfi / format xətası → default 10 (1 DEYİL — hədd 1 olsa hər qəhvə
    pulsuz olar, yəni səhv oxuma kassanı dağıdar). Satış axınıdır, ona görə
    heç bir hal exception atmamalıdır.
    """
    raw = app_settings.get("reward_threshold")
    if raw is None or isinstance(raw, bool) or (isinstance(raw, str) and not raw.strip()):
        return 10
    try:
        parsed = int(float(raw))
    except (TypeError, ValueError):
        return 10
    if parsed < 1:
        return 10
    return min(parsed, 1000)


def _setting_value(db: Session, tenant_id: str, key: str, default):
    row = db.query(Setting).filter(Setting.tenant_id == tenant_id, Setting.key == key).first()
    if not row or row.value is None:
        return default
    try:
        return json.loads(row.value)
    except Exception:
        return default


def _active_shift(db: Session, tenant_id: str) -> Shift | None:
    return db.query(Shift).filter(Shift.tenant_id == tenant_id, Shift.status == "open").first()


def _staff_shift_session_open(db: Session, tenant_id: str, username: str | None) -> bool:
    if not username:
        return False
    raw = _setting_value(db, tenant_id, STAFF_SHIFT_SESSIONS_KEY, {})
    if not isinstance(raw, dict):
        return False
    key = str(username).strip().lower()
    if not key:
        return False
    return key in {str(k or "").strip().lower() for k in raw.keys()}


def _normalize_inventory_key(value: str | None) -> str:
    return str(value or "").strip().lower()


def _yield_settings(db: Session, tenant_id: str) -> dict:
    raw = _setting_value(db, tenant_id, "yield_management_settings", DEFAULT_YIELD_SETTINGS)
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
    return _find_yield_rule_from_settings(settings, inventory)


def _find_yield_rule_from_settings(settings: dict, inventory: InventoryItem) -> dict | None:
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
        return {"inventory_name": inventory.name, "meat_type": meat_type, "raw_to_ready_ratio": ratio}
    return None


def _record_doner_batch_consumption(
    db: Session,
    tenant_id: str,
    inventory_name: str,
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


def _bank_commission_config(db: Session, tenant_id: str) -> tuple[Decimal, Decimal]:
    config = _setting_value(db, tenant_id, "bank_commission", {"card_sale_percent": 2, "card_transfer_percent": 0.5})
    card_sale_percent = commission_percent(config, "card_sale_percent", 2, "percent")
    card_transfer_percent = commission_percent(config, "card_transfer_percent", "0.5")
    return card_sale_percent, card_transfer_percent


def _calculate_staff_due(items: list, used_today: Decimal, config: dict) -> tuple[Decimal, Decimal, Decimal]:
    daily_limit = Decimal(str(config.get("daily_limit_azn", 6)))
    coffee_cap = Decimal(str(config.get("coffee_unit_cap_azn", config.get("item_unit_cap_azn", 6))))
    other_cap = Decimal(str(config.get("other_unit_cap_azn", 2)))
    allowed_scope = str(config.get("allowed_scope", "all") or "all").lower()
    allowed_categories = {str(v or "").strip().lower() for v in (config.get("included_categories") or []) if str(v or "").strip()}
    allowed_items = {str(v or "").strip().lower() for v in (config.get("included_items") or []) if str(v or "").strip()}

    benefit_used = Decimal("0")
    excess_due = Decimal("0")
    for item in items:
        unit_price = Decimal(str(item.price or 0))
        item_name = str(item.item_name or "").strip().lower()
        category_name = str(item.category or "").strip().lower()
        eligible = (
            allowed_scope == "all"
            or (allowed_scope == "categories" and category_name in allowed_categories)
            or (allowed_scope == "items" and item_name in allowed_items)
        )
        is_coffee = _is_coffee_like(item.item_name, item.category, getattr(item, 'is_coffee', False))
        item_cap = coffee_cap if is_coffee else other_cap
        for _ in range(int(item.qty or 0)):
            if not eligible:
                excess_due += unit_price
            else:
                covered = min(unit_price, item_cap)
                benefit_used += covered
                if unit_price > item_cap:
                    excess_due += unit_price - item_cap
    remaining = max(Decimal("0"), daily_limit - used_today)
    overflow = max(Decimal("0"), benefit_used - remaining)
    final_due = (overflow + excess_due).quantize(Decimal("0.01"))
    # Only the part actually covered by today's remaining limit is a benefit;
    # the overflow is charged to the staff member via final_due.
    benefit_applied = min(benefit_used, remaining)
    return final_due, benefit_applied.quantize(Decimal("0.01")), max(Decimal("0"), remaining - benefit_applied).quantize(Decimal("0.01"))


@router.get("/menu")
def get_menu(
    response: Response,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user=Depends(get_current_user),
):
    response.headers["Cache-Control"] = "private, max-age=30, stale-while-revalidate=300"
    rows = (
        db.query(
            MenuItem.id,
            MenuItem.sort_order,
            MenuItem.item_name,
            MenuItem.category,
            MenuItem.price,
            MenuItem.is_coffee,
            MenuItem.is_active,
        )
        .filter(MenuItem.tenant_id == tenant.id, MenuItem.is_active == True)
        .order_by(MenuItem.sort_order.asc(), MenuItem.category.asc(), MenuItem.item_name.asc())
        .all()
    )
    return [
        {
            "id": row.id,
            "sort_order": int(row.sort_order or 0),
            "item_name": row.item_name,
            "category": row.category,
            "price": str(row.price),
            "is_coffee": row.is_coffee,
            "image_url": "",
            "description": "",
            "is_active": row.is_active,
        }
        for row in rows
    ]


@router.get("/menu/images")
def get_menu_images(
    response: Response,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user=Depends(get_current_user),
):
    response.headers["Cache-Control"] = "private, max-age=300, stale-while-revalidate=3600"
    rows = (
        db.query(MenuItem.id, MenuItem.image_url, MenuItem.description)
        .filter(MenuItem.tenant_id == tenant.id, MenuItem.is_active == True)
        .all()
    )
    return [
        {
            "id": row.id,
            "image_url": row.image_url or "",
            "description": row.description or "",
        }
        for row in rows
    ]


@router.post("/campaigns/validate", response_model=CampaignValidateOut)
def validate_pos_campaign(
    payload: CampaignValidateIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user=Depends(get_current_user),
):
    """P1-4b: kampaniya aktivasiyasını kassada yoxlayır.

    ACTIVE + `expires_at > now` + happy hour vaxt pəncərəsi doğrudursa
    `{ valid: true, discount_percent, name, activation_id }` qaytarır.
    İSTEHLak ETMİR — status ACTIVE->USED yalnız `create_sale`-də satış
    commit-i ilə atomik keçir (satış baş tutmasa müştəri kampaniyanı itirmir).
    Hər hansı şərt pozulursa `{ valid: false }`.
    """
    now = datetime.utcnow()
    campaign_id = str(payload.campaign_id or "").strip()
    card_id = str(payload.card_id or "").strip()
    if not campaign_id or not card_id:
        return CampaignValidateOut(valid=False)

    campaign = (
        db.query(HappyHour)
        .filter(HappyHour.id == campaign_id, HappyHour.tenant_id == tenant.id, HappyHour.is_active == True)
        .first()
    )
    activation = (
        db.query(CampaignActivation)
        .filter(
            CampaignActivation.tenant_id == tenant.id,
            CampaignActivation.campaign_id == campaign_id,
            func.lower(CampaignActivation.card_id) == card_id.lower(),
            CampaignActivation.status == "ACTIVE",
            CampaignActivation.expires_at > now,
        )
        .first()
    )
    if not campaign or not activation:
        return CampaignValidateOut(valid=False)

    # Happy hour time window: weekday (Mon=1..Sun=7) + HH:MM within start/end.
    weekday = now.weekday() + 1
    current_time = now.strftime("%H:%M")
    try:
        days = json.loads(campaign.days_of_week_json or "[]")
    except Exception:
        days = []
    if not (isinstance(days, list) and weekday in days and campaign.start_time <= current_time <= campaign.end_time):
        return CampaignValidateOut(valid=False)

    # No consumption here (P1-4b): the activation is consumed atomically inside
    # create_sale, so a failed/abandoned sale never burns the customer's campaign.
    return CampaignValidateOut(
        valid=True,
        discount_percent=int(campaign.discount_percent or 0),
        name=str(campaign.name or ""),
        activation_id=activation.id,
    )


@router.post("/sale", response_model=SaleCreateOut)
def create_sale(payload: SaleCreateIn, db: Session = Depends(get_db), tenant: Tenant = Depends(get_tenant), user=Depends(get_current_user)):
    lock_inventory(db, tenant.id)
    if not payload.cart_items:
        raise HTTPException(status_code=400, detail="Cart is empty")

    active_shift = _active_shift(db, tenant.id)
    if not active_shift:
        raise HTTPException(status_code=400, detail="Satış üçün əvvəlcə günü açın (Z-Hesabat > Günü Aç)")

    role = str(getattr(user, "role", "") or "").strip().lower()
    if role in {"staff", "manager", "admin"} and not _staff_shift_session_open(db, tenant.id, getattr(user, "username", None)):
        raise HTTPException(status_code=403, detail="Satış üçün əvvəlcə öz növbənizi açın (Z-Hesabat > Günü Aç)")

    if payload.offline_request_id:
        existing = (
            db.query(Sale)
            .filter(
                Sale.tenant_id == tenant.id,
                Sale.offline_request_id == payload.offline_request_id,
            )
            .first()
        )
        if existing:
            return {
                "sale_id": existing.id,
                "receipt_code": existing.receipt_code,
                "receipt_token": existing.receipt_token,
                "total": existing.total,
                "created_at": existing.created_at,
            }

    customer = None
    card_sale_percent, _card_transfer_percent = _bank_commission_config(db, tenant.id)
    current_stars: int | None = None
    customer_type = "Normal"
    customer_discount = Decimal("0")
    if payload.customer_card_id:
        customer = (
            db.query(Customer)
            .filter(Customer.tenant_id == tenant.id, Customer.card_id == str(payload.customer_card_id).strip())
            .first()
        )
        if customer:
            current_stars = int(customer.stars or 0)
            customer_type = str(customer.type or "Normal")
            customer_discount = Decimal(str(customer.discount_percent or 0))

    # P1-4b: campaign consumption happens HERE (atomically with the sale commit),
    # not at scan time. Re-validates ACTIVE + expiry + happy-hour window + card,
    # applies max(manual, customer, campaign, tier) and records an auditable reason.
    campaign_discount = Decimal("0")
    campaign_name = ""
    campaign_consumed = False
    campaign_id_for_sale: str | None = None
    if payload.campaign_id:
        campaign_id_for_sale = str(payload.campaign_id or "").strip()
        campaign = (
            db.query(HappyHour)
            .filter(HappyHour.id == campaign_id_for_sale, HappyHour.tenant_id == tenant.id, HappyHour.is_active == True)
            .first()
        )
        activation_q = db.query(CampaignActivation).filter(
            CampaignActivation.tenant_id == tenant.id,
            CampaignActivation.campaign_id == campaign_id_for_sale,
            CampaignActivation.status == "ACTIVE",
            CampaignActivation.expires_at > datetime.utcnow(),
        )
        if str(payload.activation_id or "").strip():
            activation_q = activation_q.filter(CampaignActivation.id == str(payload.activation_id).strip())
        if customer:
            activation_q = activation_q.filter(func.lower(CampaignActivation.card_id) == str(customer.card_id).lower())
        activation = activation_q.first()

        now_c = datetime.utcnow()
        weekday = now_c.weekday() + 1
        current_time = now_c.strftime("%H:%M")
        try:
            days = json.loads(campaign.days_of_week_json or "[]") if campaign else []
        except Exception:
            days = []
        window_ok = bool(
            campaign
            and isinstance(days, list)
            and weekday in days
            and campaign.start_time <= current_time <= campaign.end_time
        )
        if not campaign or not activation or not window_ok:
            raise HTTPException(
                status_code=400,
                detail="Kampaniya etibarsızdır — istifadə olunub və ya vaxtı keçib",
            )
        campaign_discount = Decimal(str(campaign.discount_percent or 0))
        campaign_name = str(campaign.name or "")
        activation.status = "USED"
        campaign_consumed = True

    manual_discount = Decimal(str(payload.discount_percent or 0))
    if manual_discount > 0 and not (payload.discount_reason or "").strip():
        raise HTTPException(
            status_code=400,
            detail="Maliyyə hesabatlığı üçün endirim səbəbini qeyd edin! (Discount reason is required for manual discount)"
        )
    customer_program = _setting_value(
        db,
        tenant.id,
        "customer_app_settings",
        {"program_mode": "points", "cashback_percent": 5},
    )
    # P1.6 — pillə (tier) endirimi də max() yarışına girir. Nərdivan seçimi
    # `find_tier_multiplier` ilə eynidir (app "Gold 5%" göstərsə, kassa da 5%
    # sayır). Default 0 → tenant pillə faizi yazana qədər davranış dəyişmir.
    tier_discount = (
        find_tier_discount(customer_program, customer.lifetime_stars)
        if customer is not None
        else Decimal("0")
    )
    effective_discount = max(manual_discount, customer_discount, campaign_discount, tier_discount)
    sale_reason = str(payload.discount_reason or "").strip() or None
    if campaign_consumed:
        campaign_reason = f"Kampaniya: {campaign_name}"
        # The frontend auto-fills the same reason at scan time — avoid a
        # duplicated "Kampaniya: X; Kampaniya: X" on the receipt/audit trail.
        if not (sale_reason and campaign_reason in sale_reason):
            sale_reason = f"{sale_reason}; {campaign_reason}" if sale_reason else campaign_reason
    program_mode = str(customer_program.get("program_mode") or "points").strip().lower()
    cashback_percent = Decimal(str(customer_program.get("cashback_percent") or 0))
    # P0.3 — hədiyyə həddi artıq ayardan gəlir (əvvəl hardcoded 10 idi).
    reward_threshold = _reward_threshold(customer_program)
    beverage_settings = _setting_value(db, tenant.id, "beverage_service_settings", DEFAULT_BEVERAGE_SERVICE_SETTINGS)
    menu_price_by_name = {
        str(row.item_name or "").strip().lower(): Decimal(str(row.price))
        for row in db.query(MenuItem.item_name, MenuItem.price)
        .filter(MenuItem.tenant_id == tenant.id, MenuItem.is_active == True)
        .all()
        if str(row.item_name or "").strip()
    }
    for i in payload.cart_items:
        item_key = str(i.item_name or "").strip().lower()
        catalog_price = menu_price_by_name.get(item_key)
        client_price = max(Decimal("0"), Decimal(str(i.price)))
        if catalog_price is not None and client_price < catalog_price:
            i.price = catalog_price
        else:
            i.price = client_price
    subtotal = sum((Decimal(str(i.price)) * i.qty for i in payload.cart_items), Decimal("0"))

    # Calculate promo and standard discounts per unit
    discounted_items_total, item_promo_discounts, coffee_unit_prices = _calculate_discounted_items_total(
        payload.cart_items,
        effective_discount,
        beverage_settings
    )
    discount = (subtotal - discounted_items_total).quantize(Decimal("0.01"))
    total = discounted_items_total.quantize(Decimal("0.01"))
    reward_claim = None
    reward_discount = Decimal("0.00")

    coffee_qty = 0
    for item in payload.cart_items:
        is_coffee_item = _is_coffee_like(item.item_name, item.category, item.is_coffee)
        if is_coffee_item:
            coffee_qty += int(item.qty or 0)

    # P1.1 — qazanılan ulduz artıq "içki sayı" ilə eyni deyil: ayarların dörd
    # sahəsi (baza/dərəcə, minimum, 2x gün, ilk alış bonusu) və tier çarpanı
    # mühərrikdən keçir. Bütün yeni davranışlar sönülü default ilə gəlir
    # (`loyalty_accrual.py`), ona görə keçid açmayan tenant-da nəticə eynidir:
    # `earned_points == coffee_qty`.
    #
    # `eligible_total` qəsdən `total`-un **pulsuz içki güzəştindən əvvəlki**
    # halıdır — güzəşt qazanılan ulduzdan asılıdır, tərsi olsa dairə yaranır.
    # Gün nömrəsi kampaniya yoxlanışı (yuxarıda) ilə eyni mənbədən (UTC,
    # B.E=1…Bazar=7) gəlir; iki fərqli gün qaydası daha pis olardı.
    accrual = None
    earned_points = coffee_qty
    if current_stars is not None:
        is_first_purchase = False
        if customer is not None and resolve_first_purchase_bonus(customer_program) > 0:
            # Ucuz yoxlama (əlavə sorğu yoxdur — bu satış axınıdır): heç vaxt
            # ulduz görməmiş kart ilk alış sayılır. Cashback-dən points-ə keçən
            # tenant-da köhnə kartlar bir dəfə bonus ala bilər; bonus keçidi
            # onsuz da əl ilə açılır və `MAX_FIRST_PURCHASE_BONUS` ilə məhduddur.
            is_first_purchase = int(customer.lifetime_stars or 0) <= 0 and int(customer.stars or 0) <= 0
        accrual = compute_points_earned(
            customer_program,
            drink_qty=coffee_qty,
            eligible_total=total,
            weekday=datetime.utcnow().weekday() + 1,
            is_first_purchase=is_first_purchase,
            tier_multiplier=find_tier_multiplier(
                customer_program,
                int(customer.lifetime_stars or 0) if customer is not None else 0,
            ),
        )
        earned_points = accrual.earned

    free_coffees = 0
    customer_stars_after = 0
    if current_stars is not None:
        free_coffees = int((current_stars + earned_points) // reward_threshold)
        customer_stars_after = (current_stars + earned_points) % reward_threshold if earned_points > 0 else current_stars
        if free_coffees > 0 and coffee_unit_prices:
            coffee_unit_prices.sort()
            free_discount = sum(coffee_unit_prices[:free_coffees], Decimal("0"))
            discount += free_discount
            total = max(Decimal("0"), subtotal - discount).quantize(Decimal("0.01"))

    if payload.reward_claim_code and free_coffees > 0:
        raise HTTPException(
            status_code=400,
            detail="Eyni əməliyyatda həm reward claim, həm də pulsuz qəhvə tətbiq edilə bilməz",
        )

    if payload.reward_claim_code:
        if not customer:
            raise HTTPException(status_code=400, detail="Reward istifadə etmək üçün müştəri kartı seçilməlidir")
        reward_claim = (
            db.query(RewardClaim)
            .filter(
                RewardClaim.tenant_id == tenant.id,
                RewardClaim.card_id == customer.card_id,
                RewardClaim.claim_code == str(payload.reward_claim_code).strip().upper(),
                RewardClaim.status == "PENDING",
            )
            .first()
        )
        if not reward_claim:
            raise HTTPException(status_code=400, detail="Reward code etibarlı deyil")
        # P1.3 — hədiyyə kataloq sətrində konkret məhsula bağlana bilər. Belə olanda
        # endirim səbətin ən ucuz sətrinə deyil, məhz o məhsula tətbiq olunur.
        #
        # Uyğunluq **ada görə** yoxlanılır, çünki `SaleItemIn`-də menyu id-si yoxdur
        # (offline replay-lər də köhnə payload ilə gəlir). Fayldaki digər axtarışlar
        # (`Recipe`, `InventoryItem`) da eyni konvensiyanı işlədir.
        #
        # Bağlı məhsul menyudan silinibsə `required_name` boş qalır və köhnə davranışa
        # (ən ucuz sətir) düşürük — kassir gözləyən kodu heç vaxt "yandırmamalıdır".
        required_name = ""
        required_label = ""
        if reward_claim.menu_item_id:
            linked_item = (
                db.query(MenuItem)
                .filter(MenuItem.tenant_id == tenant.id, MenuItem.id == reward_claim.menu_item_id)
                .first()
            )
            if linked_item:
                required_label = str(linked_item.item_name or "").strip()
                required_name = required_label.lower()
        reward_candidates = []
        for item in payload.cart_items:
            if required_name and str(item.item_name or "").strip().lower() != required_name:
                continue
            apply_manual = discount_scope == "all_items" or _is_coffee_like(item.item_name, item.category, item.is_coffee)
            unit_discount_rate = discount_rate if apply_manual else Decimal("0")
            unit_price = (Decimal(str(item.price)) * (Decimal("1") - unit_discount_rate)).quantize(Decimal("0.01"))
            for _ in range(int(item.qty or 0)):
                reward_candidates.append(unit_price)
        if required_name and not reward_candidates:
            raise HTTPException(
                status_code=400,
                detail=f"Bu hədiyyə «{required_label}» üçündür — səbətdə o məhsul yoxdur",
            )
        if reward_candidates:
            reward_candidates.sort()
            reward_discount = reward_candidates[0]
            discount += reward_discount
            total = max(Decimal("0"), subtotal - discount).quantize(Decimal("0.01"))

    stock_ops: list[tuple[InventoryItem, Decimal]] = []
    cogs_total = Decimal("0.0000")
    line_cogs_totals: dict[int, Decimal] = {}
    line_cogs_unresolved: dict[int, bool] = {}
    yield_settings = _yield_settings(db, tenant.id)
    remove_packaging_for_table = bool((beverage_settings or {}).get("remove_paper_packaging_for_table", True))
    menu_item_names = {
        str(item.item_name or "").strip().lower()
        for item in payload.cart_items
        if str(item.item_name or "").strip()
    }
    recipes_by_item, inventory_by_recipe = load_recipe_inventory(db, tenant.id, menu_item_names)
    for index, item in enumerate(payload.cart_items):
        line_cogs_totals[index] = Decimal("0.0000")
        line_cogs_unresolved[index] = False
        item_cup_mode = str(getattr(item, "cup_mode", None) or "paper").strip().lower()
        skip_packaging = remove_packaging_for_table and item_cup_mode == "glass"
        item_name_key = str(item.item_name or "").strip().lower()
        recipes = recipes_by_item.get(item_name_key, [])
        if not recipes:
            line_cogs_unresolved[index] = True
        for recipe in recipes:
            if skip_packaging and any(token in str(recipe.ingredient_name or "").lower() for token in ["stəkan", "stakan", "qapaq", "kapak", "cup", "lid"]):
                continue
            inventory = inventory_by_recipe.get(recipe.id)
            if not inventory:
                line_cogs_unresolved[index] = True
                continue
            base_qty_required = (Decimal(str(recipe.quantity_required)) * Decimal(str(item.qty or 0))).quantize(Decimal("0.0001"))
            yield_rule = _find_yield_rule_from_settings(yield_settings, inventory)
            sold_ready_qty = base_qty_required.quantize(Decimal("0.0001"))
            qty_required = (
                (base_qty_required * Decimal(str(yield_rule.get("raw_to_ready_ratio") or 1))).quantize(Decimal("0.0001"))
                if yield_rule
                else base_qty_required
            )
            qty_required = stock_consumption_qty(qty_required)
            # if Decimal(str(inventory.stock_qty)) < qty_required:
            #     raise HTTPException(status_code=400, detail=f"{inventory.name} üçün anbarda kifayət qədər qalıq yoxdur")
            stock_ops.append((inventory, qty_required))
            line_cogs = (qty_required * Decimal(str(inventory.unit_cost or 0))).quantize(Decimal("0.0001"))
            cogs_total += line_cogs
            line_cogs_totals[index] += line_cogs
            if yield_rule:
                _record_doner_batch_consumption(
                    db,
                    tenant.id,
                    inventory.name,
                    sold_ready_qty.quantize(Decimal("0.001")),
                    qty_required.quantize(Decimal("0.001")),
                )

    sale_items_payload: list[dict] = []
    for index, item in enumerate(payload.cart_items):
        row = item.model_dump(mode="json")
        row["_cogs_snapshot"] = str(line_cogs_totals.get(index, Decimal("0.0000")).quantize(Decimal("0.0001")))
        row["_cogs_estimation_unresolved"] = bool(line_cogs_unresolved.get(index, False))
        promo_d = item_promo_discounts[index]
        if promo_d > 0:
            row["promo_discount"] = str(promo_d.quantize(Decimal("0.01")))
        sale_items_payload.append(row)

    receipt_code = secrets.token_hex(5).upper()
    receipt_token = secrets.token_hex(10)

    payment_method = str(payload.payment_method or "").strip().lower()
    staff_benefit_used = Decimal("0.00")
    if payment_method == "staff":
        staff_cfg = _setting_value(
            db,
            tenant.id,
            "staff_benefits",
            {"daily_limit_azn": 6, "allowed_scope": "all", "included_categories": [], "included_items": [], "item_unit_cap_azn": 6, "coffee_unit_cap_azn": 6, "other_unit_cap_azn": 2},
        )
        day_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = datetime.utcnow().replace(hour=23, minute=59, second=59, microsecond=999999)
        # Track usage from the ledger (source of truth). Legacy FinanceEntry
        # mirrors are optional (legacy_wallet_sync_enabled) and are no longer
        # created for staff benefits because they do not move cash.
        used_today = (
            db.query(FinanceTransaction)
            .filter(
                FinanceTransaction.tenant_id == tenant.id,
                FinanceTransaction.created_by == user.username,
                FinanceTransaction.category == "Staff Benefit",
                FinanceTransaction.transaction_type == "expense",
                FinanceTransaction.status == "posted",
                FinanceTransaction.created_at >= day_start,
                FinanceTransaction.created_at <= day_end,
            )
            .all()
        )
        used_total = sum((Decimal(str(row.amount or 0)) for row in used_today), Decimal("0.00"))
        total, staff_benefit_used, _ = _calculate_staff_due(payload.cart_items, used_total, staff_cfg)

    sale = Sale(
        tenant_id=tenant.id,
        cashier=user.username,
        customer_card_id=payload.customer_card_id,
        payment_method=payload.payment_method,
        order_type=payload.order_type,
        offline_request_id=payload.offline_request_id,
        receipt_code=receipt_code,
        receipt_token=receipt_token,
        total=total,
        discount_amount=discount,
        discount_reason=sale_reason,
        campaign_id=campaign_id_for_sale,
        reward_claim_code=str(payload.reward_claim_code or "").strip().upper() or None,
        cogs=cogs_total.quantize(Decimal("0.0001")),
        items_json=json.dumps(sale_items_payload, ensure_ascii=False),
        customer_stars_after=customer_stars_after if customer else 0,
        free_coffees_applied=free_coffees if customer else 0,
        status="COMPLETED",
        created_at=datetime.utcnow(),
    )
    db.add(sale)
    db.flush()

    for inventory, qty_required in stock_ops:
        inventory.stock_qty = (Decimal(str(inventory.stock_qty)) - qty_required).quantize(Decimal("0.001"))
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
                        "source": "pos_sale",
                    },
                    ensure_ascii=False,
                ),
            )
        )

    if payment_method == "split":
        split_cash = Decimal(str(payload.split_cash or "0")).quantize(Decimal("0.01"))
        split_card = Decimal(str(payload.split_card or "0")).quantize(Decimal("0.01"))
        if split_cash < 0 or split_card < 0:
            raise HTTPException(status_code=400, detail="Split amounts cannot be negative")
        if (split_cash + split_card - total).copy_abs() > Decimal("0.01"):
            raise HTTPException(status_code=400, detail="Split amounts must equal total")

        if split_cash > 0:
            post_sale_payment(
                db,
                tenant_id=tenant.id,
                sale_id=sale.id,
                amount=split_cash,
                payment_source="cash",
                created_by=user.username,
                category="Satış (Nağd)",
                note=f"POS Sale {sale.id} split cash",
            )
        if split_card > 0:
            post_sale_payment(
                db,
                tenant_id=tenant.id,
                sale_id=sale.id,
                amount=split_card,
                payment_source="card",
                created_by=user.username,
                category="Satış (Kart)",
                note=f"POS Sale {sale.id} split card",
                card_fee_percent=card_sale_percent,
            )
    else:
        if payment_method == "staff":
            if staff_benefit_used > 0:
                # No cash leaves the drawer for the covered part of a staff
                # meal. Book it as revenue -> staff benefit expense so P&L shows
                # the benefit cost while the cash wallet / Z-report expected
                # cash stay untouched. (Previously cash -> expense, which made
                # every staff meal look like a cash surplus at close.)
                benefit_txn = post_finance_transaction(
                    db,
                    tenant_id=tenant.id,
                    transaction_type="expense",
                    amount=staff_benefit_used,
                    source_code="revenue",
                    destination_code="expense",
                    created_by=user.username,
                    category="Staff Benefit",
                    note=f"Staff benefit usage {sale.id}",
                    related_order_id=sale.id,
                )
                mirror_posted_transaction_to_legacy_wallet(db, benefit_txn, user.username)
            if total > 0:
                post_sale_payment(
                    db,
                    tenant_id=tenant.id,
                    sale_id=sale.id,
                    amount=total,
                    payment_source="cash",
                    created_by=user.username,
                    category="Staff Ödənişi",
                    note=f"Staff payment {sale.id}",
                )
        else:
            source = "cash" if payment_method in ["cash", "nəğd"] else "card"
            category = "Satış (Nağd)" if source == "cash" else "Satış (Kart)"
            post_sale_payment(
                db,
                tenant_id=tenant.id,
                sale_id=sale.id,
                amount=total,
                payment_source=source,
                created_by=user.username,
                category=category,
                note=f"POS Sale {sale.receipt_code or sale.id[:8]}",
                card_fee_percent=card_sale_percent if source == "card" else Decimal("0"),
            )

    post_sale_cogs(
        db,
        tenant_id=tenant.id,
        sale_id=sale.id,
        amount=Decimal(str(cogs_total or 0)).quantize(Decimal("0.01")),
        created_by=user.username,
        note=f"POS sale COGS {sale.receipt_code or sale.id[:8]}",
    )

    # Finance v2: native compound journal in dual mode. Lazy + contained: no-op in legacy mode, never raises.
    emit_gl_sale(
        db, tenant.id, sale=sale, actor=user.username,
        payments=lambda: (
            [("cash", split_cash), ("card", split_card)] if payment_method == "split"
            else [("staff", total)] if payment_method == "staff"
            else [(payment_method, total)]
        ),
        card_fee_percent=card_sale_percent,
        staff_benefit=lambda: staff_benefit_used if payment_method == "staff" else 0,
    )

    if customer is not None:
        if program_mode != "cashback":
            customer.stars = customer_stars_after
            # Lifetime stars drive tier progression and are never reduced by redemption.
            customer.lifetime_stars = int(customer.lifetime_stars or 0) + int(earned_points or 0)
            # P1.1 — ulduz qazanmasının ledger izi. Əvvəl yalnız cashback ledger-ə
            # düşürdü; points rejimində qazanma/xərclənmə heç yerdə görünmürdü,
            # ona görə "balans niyə belədir" sualının cavabı yox idi (audit §3.11).
            if earned_points > 0:
                db.add(
                    LoyaltyLedgerEntry(
                        tenant_id=tenant.id,
                        card_id=customer.card_id,
                        unit="points",
                        entry_type="earn",
                        amount=Decimal(str(earned_points)).quantize(Decimal("0.01")),
                        source_sale_id=sale.id,
                        description=accrual.describe() if accrual is not None else "Points earn",
                    )
                )
            # Pulsuz içki `//` və `%` ilə tutulur — ledger-də görünməsə balans
            # cəmi ilə uyğunlaşmazdı.
            if free_coffees > 0:
                spent = int(free_coffees) * int(reward_threshold)
                db.add(
                    LoyaltyLedgerEntry(
                        tenant_id=tenant.id,
                        card_id=customer.card_id,
                        unit="points",
                        entry_type="redeem",
                        amount=Decimal("0.00") - Decimal(str(spent)).quantize(Decimal("0.01")),
                        source_sale_id=sale.id,
                        description=f"Free drink redeem x{free_coffees} ({spent} points)",
                    )
                )
        if reward_claim:
            if program_mode != "cashback":
                customer.stars = max(0, int(customer.stars or 0) - int(reward_claim.points_cost or 0))
            reward_claim.status = "REDEEMED"
            reward_claim.redeemed_sale_id = sale.id
            reward_claim.redeemed_at = datetime.utcnow()
            if program_mode == "cashback":
                db.add(
                    LoyaltyLedgerEntry(
                        tenant_id=tenant.id,
                        card_id=customer.card_id,
                        unit="cashback",
                        entry_type="redeem",
                        amount=Decimal("0.00") - Decimal(str(reward_claim.points_cost or 0)).quantize(Decimal("0.01")),
                        source_sale_id=sale.id,
                        description=f"Reward redeem {reward_claim.claim_code}",
                    )
                )
            else:
                # P1.1 — points tərəfində də ledger izi (yuxarıdaki `customer.stars`
                # azalmasının qarşılığı).
                if int(reward_claim.points_cost or 0) > 0:
                    db.add(
                        LoyaltyLedgerEntry(
                            tenant_id=tenant.id,
                            card_id=customer.card_id,
                            unit="points",
                            entry_type="redeem",
                            amount=Decimal("0.00") - Decimal(str(reward_claim.points_cost or 0)).quantize(Decimal("0.01")),
                            source_sale_id=sale.id,
                            description=f"Reward redeem {reward_claim.claim_code}",
                        )
                    )
        if program_mode == "cashback":
            cashback_amount = (total * (cashback_percent / Decimal("100"))).quantize(Decimal("0.01"))
            if cashback_amount > 0:
                db.add(
                    LoyaltyLedgerEntry(
                        tenant_id=tenant.id,
                        card_id=customer.card_id,
                        unit="cashback",
                        entry_type="earn",
                        amount=cashback_amount,
                        source_sale_id=sale.id,
                        description=f"Cashback earn {cashback_percent}%",
                    )
                )
        if program_mode != "cashback":
            sale.customer_stars_after = customer.stars

        # Trigger push notification if token exists
        if customer.push_token:
            title = "Yeni bildiriş!"
            body = "Loyallıq balansınız yeniləndi."
            if program_mode == "cashback":
                cashback_amount = (total * (cashback_percent / Decimal("100"))).quantize(Decimal("0.01"))
                if cashback_amount > 0:
                    title = "Cashback qazandınız! 💰"
                    body = f"Hesabınıza {cashback_amount} ₼ cashback əlavə edildi."
            else:
                # P1.1 — `points_label` ayarı burada da oxunur: tətbiqdə "Xal"
                # yazıb push-da "ulduz" demək tutarsızlıq idi.
                unit_label = str(customer_program.get("points_label") or "").strip() or "ulduz"
                if earned_points > 0:
                    title = f"{unit_label} balansınız yeniləndi! 🌟"
                    body = f"Siz bu alış-verişdən {earned_points} {unit_label} qazandınız. Yeni balansınız: {customer.stars} {unit_label}."
                elif reward_claim:
                    title = "Hədiyyə qəbul edildi! 🎁"
                    body = f"Reward kodunuz istifadə olundu. Yeni balansınız: {customer.stars} {unit_label}."
            try:
                # P1.4 — tenant konfiqurasiyası + jurnal `push_dispatch`-dədir.
                # Sətir aşağıdaki `db.commit()` ilə birlikdə yazılır.
                send_event_push(
                    db,
                    tenant.id,
                    event="checkout",
                    title=title,
                    body=body,
                    card_id=customer.card_id,
                    customer=customer,
                )
            except Exception as pe:
                logger.warning(f"Could not send push notification at checkout: {pe}")

    db.commit()

    return {
        "sale_id": sale.id,
        "receipt_code": receipt_code,
        "receipt_token": receipt_token,
        "total": total,
        "created_at": sale.created_at,
        "customer_stars_after": sale.customer_stars_after,
        "free_coffees_applied": sale.free_coffees_applied,
    }


@router.put("/sale/{sale_id}/receipt-html")
def save_sale_receipt_html(
    sale_id: str,
    payload: SaleReceiptHtmlIn,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
    user=Depends(get_current_user),
):
    row = (
        db.query(Sale)
        .filter(Sale.tenant_id == tenant.id, Sale.id == str(sale_id or "").strip())
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Sale not found")
    if _is_void_sale_status(row.status) or _sale_is_ledger_voided(db, tenant.id, row.id):
        row.receipt_html = None
        db.add(row)
        db.commit()
        return {"success": True, "ignored": True, "reason": "sale_voided"}
    row.receipt_html = str(payload.receipt_html or "").strip()
    db.add(row)
    db.commit()
    return {"success": True}


@router.post("/sync")
def sync_offline_sales(payload: list[SaleCreateIn], db: Session = Depends(get_db), tenant: Tenant = Depends(get_tenant), user=Depends(get_current_user)):
    synced = 0
    failed = 0
    SessionLocal = sessionmaker(bind=db.get_bind(), autoflush=False, autocommit=False)
    for row in payload:
        row_db = SessionLocal()
        try:
            create_sale(row, db=row_db, tenant=tenant, user=user)
            synced += 1
        except Exception as exc:
            failed += 1
            row_db.rollback()
            logger.warning(
                "Offline sale sync failed tenant=%s offline_request_id=%s error=%s",
                tenant.id,
                row.offline_request_id,
                str(exc),
            )
        finally:
            row_db.close()
    return {"synced": synced, "failed": failed}


@router.get("/receipt/{sale_ref}")
def public_receipt(
    sale_ref: str,
    token: str,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_tenant),
):
    ref = str(sale_ref or "").strip()
    row = (
        db.query(Sale)
        .filter(Sale.tenant_id == tenant.id)
        .filter((Sale.id == ref) | (func.lower(Sale.receipt_code) == ref.lower()))
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Receipt not found")
    if not token or row.receipt_token != token:
        raise HTTPException(status_code=403, detail="Invalid receipt token")

    items = safe_json_list(row.items_json)
    original_total = Decimal(str(row.total)) + Decimal(str(row.discount_amount or 0))
    split_cash, split_card = _sale_payment_split(db, tenant.id, row.id)
    is_void = _is_void_sale_status(row.status) or _sale_is_ledger_voided(db, tenant.id, row.id)
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "cashier": row.cashier,
        "customer_card_id": row.customer_card_id,
        "customer_stars_after": 0,
        "free_coffees_applied": 0,
        "payment_method": row.payment_method,
        "split_cash": str(split_cash) if split_cash > 0 else None,
        "split_card": str(split_card) if split_card > 0 else None,
        "order_type": row.order_type,
        "total": str(row.total),
        "original_total": str(original_total),
        "discount_amount": str(row.discount_amount or 0),
        "receipt_html": "" if is_void else (row.receipt_html or ""),
        "items": items,
        "status": "VOIDED" if is_void else row.status,
    }
