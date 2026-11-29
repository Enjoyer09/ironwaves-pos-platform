from datetime import datetime, date
from decimal import Decimal
from pydantic import BaseModel, Field, field_validator


class HealthOut(BaseModel):
    status: str
    app: str


class LoginIn(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    password: str = Field(min_length=6, max_length=128)
    tenant_id: str | None = None
    second_factor_code: str | None = Field(default=None, min_length=4, max_length=12)
    remember_device: bool | None = False

    @field_validator("second_factor_code", mode="before")
    @classmethod
    def normalize_second_factor_code(cls, value):
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None


class PinLoginIn(BaseModel):
    pin: str = Field(min_length=4, max_length=15)
    tenant_id: str | None = None
    terminal_token: str | None = None


class RefreshIn(BaseModel):
    refresh_token: str | None = Field(default=None, min_length=20, max_length=4096)


class VerifyPasswordIn(BaseModel):
    password: str


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: dict
    trusted_device_token: str | None = None


class BootstrapOwnerIn(BaseModel):
    username: str
    password: str


class TotpSetupOut(BaseModel):
    secret: str
    otpauth_url: str


class TotpVerifyIn(BaseModel):
    code: str


class TotpDisableIn(BaseModel):
    current_password: str
    code: str | None = None


class SystemResetIn(BaseModel):
    current_password: str
    code: str | None = None


class MenuItemOut(BaseModel):
    id: str
    tenant_id: str | None = None
    item_name: str
    category: str
    price: Decimal
    is_coffee: bool
    is_active: bool | None = None
    sort_order: int | None = None
    image_url: str | None = None
    description: str | None = None


class MenuItemCreateIn(BaseModel):
    item_name: str
    price: Decimal
    category: str
    is_coffee: bool = False
    image_url: str | None = None
    description: str | None = None


class MenuItemUpdateIn(BaseModel):
    item_name: str | None = None
    price: Decimal | None = None
    category: str | None = None
    is_coffee: bool | None = None
    image_url: str | None = None
    description: str | None = None


class InventoryItemCreateIn(BaseModel):
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=120)
    lot_code: str | None = Field(default=None, max_length=120)
    expires_on: date | None = None
    batch_status: str = Field(default="available", pattern="^(available|quarantine)$")
    expiry_required: bool = False
    name: str
    stock_qty: Decimal = Field(ge=0, decimal_places=3, max_digits=14)
    unit: str = Field(min_length=1, max_length=32)
    category: str | None = None
    type: str | None = None
    unit_cost: Decimal = Field(ge=0, decimal_places=4, max_digits=12)
    min_limit: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=3, max_digits=14)
    payment_source: str | None = "payable"
    supplier: str | None = None
    supplier_id: str | None = None
    invoice_no: str | None = Field(default=None, max_length=120)


class InventoryItemUpdateIn(BaseModel):
    legacy_negative_allowed: bool | None = None
    expiry_required: bool | None = None
    name: str | None = None
    unit: str | None = None
    category: str | None = None
    type: str | None = None
    min_limit: Decimal | None = None


class InventoryRestockIn(BaseModel):
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=120)
    lot_code: str | None = Field(default=None, max_length=120)
    expires_on: date | None = None
    batch_status: str = Field(default="available", pattern="^(available|quarantine)$")
    qty_added: Decimal = Field(gt=0, decimal_places=3, max_digits=14)
    total_price: Decimal = Field(ge=0, decimal_places=2, max_digits=14)
    payment_source: str | None = "payable"
    supplier: str | None = None
    supplier_id: str | None = None
    invoice_no: str | None = Field(default=None, max_length=120)


class InventoryLossIn(BaseModel):
    batch_id: str | None = None
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=120)
    qty_removed: Decimal = Field(gt=0, decimal_places=3, max_digits=14)
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, value):
        if not value.strip():
            raise ValueError("Loss reason is required")
        return value.strip()


class RecipeIngredientCreateIn(BaseModel):
    inventory_item_id: str | None = None
    menu_item_id: str | None = None
    menu_item_name: str
    ingredient_name: str
    quantity_required: Decimal = Field(gt=0, decimal_places=4)
    quantity_unit: str | None = None


class SaleItemIn(BaseModel):
    item_name: str
    price: Decimal = Field(ge=0)
    qty: int = Field(ge=1)
    category: str | None = None
    is_coffee: bool = False
    cup_mode: str | None = None
    promo_discount: Decimal | None = None


class SaleCreateIn(BaseModel):
    cart_items: list[SaleItemIn]
    payment_method: str
    discount_percent: Decimal = Field(default=Decimal("0"), ge=0, le=100)
    discount_reason: str | None = None
    order_type: str | None = "Take Away"
    customer_card_id: str | None = None
    reward_claim_code: str | None = None
    campaign_id: str | None = None
    activation_id: str | None = None
    split_cash: Decimal | None = None
    split_card: Decimal | None = None
    offline_request_id: str | None = None


class SaleCreateOut(BaseModel):
    sale_id: str
    receipt_code: str | None = None
    receipt_token: str | None = None
    total: Decimal
    created_at: datetime
    customer_stars_after: int | None = None
    free_coffees_applied: int | None = None


class SaleReceiptHtmlIn(BaseModel):
    receipt_html: str = Field(min_length=1, max_length=200_000)


class ZReportReceiptHtmlIn(BaseModel):
    receipt_html: str = Field(min_length=1, max_length=300_000)


class OpenShiftIn(BaseModel):
    opening_cash: Decimal = Decimal("0")
    funding_source: str | None = None
    target_cash: Decimal | None = None
    topup_amount: Decimal | None = None


class XReportIn(BaseModel):
    actual_cash: Decimal = Field(ge=0)


class ZReportIn(BaseModel):
    actual_cash: Decimal = Field(ge=0)
    wage_amount: Decimal = Field(default=Decimal("0"), ge=0, le=10000)
    allow_open_deposit_close: bool = False


class ShiftHandoverIn(BaseModel):
    received_by: str
    declared_cash: Decimal


class ShiftHandoverAcceptIn(BaseModel):
    actual_cash: Decimal


class FinanceRequestIn(BaseModel):
    # Optional for old clients. New clients retain this key through retries.
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")


class FinanceEntryIn(FinanceRequestIn):
    counterparty: str | None = Field(default=None, max_length=120)
    type: str
    category: str
    category_code: str | None = None
    source: str
    amount: Decimal = Field(gt=0)
    description: str | None = None
    include_bank_commission: bool = False


class TransferIn(FinanceRequestIn):
    direction: str
    amount: Decimal = Field(gt=0)
    description: str | None = None
    allow_pending_approval: bool = False


class InvestorRepayIn(FinanceRequestIn):
    amount: Decimal = Field(gt=0)
    pay_from: str
    description: str | None = None


class FinanceTransactionIn(FinanceRequestIn):
    transaction_type: str
    source_account_code: str | None = None
    destination_account_code: str | None = None
    amount: Decimal = Field(gt=0)
    category: str | None = None
    category_code: str | None = None
    counterparty: str | None = None
    reference: str | None = None
    note: str | None = None
    requires_approval: bool | None = None


class FinanceReconciliationIn(BaseModel):
    account_code: str
    expected_balance: Decimal = Field(ge=0)
    counted_balance: Decimal = Field(ge=0)
    notes: str | None = None


class TenantCreateIn(BaseModel):
    name: str
    slug: str
    domain: str
    admin_username: str
    admin_password: str


class TenantCloneIn(BaseModel):
    name: str
    slug: str
    domain: str
    admin_username: str
    admin_password: str


class TenantOut(BaseModel):
    id: str
    name: str
    slug: str
    domain: str
    status: str


class FloorPlanCreateIn(BaseModel):
    name: str
    width_units: int = 12
    height_units: int = 8
    is_active: bool = True


class FloorPlanUpdateIn(BaseModel):
    name: str | None = None
    width_units: int | None = None
    height_units: int | None = None
    is_active: bool | None = None


class GuestCreateIn(BaseModel):
    full_name: str
    phone: str | None = None
    email: str | None = None
    notes: str | None = None


class ReservationCreateIn(BaseModel):
    guest_name: str
    phone: str | None = None
    email: str | None = None
    reservation_at: datetime
    duration_minutes: int = 90
    party_size: int = 2
    special_note: str | None = None
    assigned_table_id: str | None = None
    status: str | None = None


class ReservationUpdateIn(BaseModel):
    guest_name: str | None = None
    phone: str | None = None
    email: str | None = None
    reservation_at: datetime | None = None
    duration_minutes: int | None = None
    party_size: int | None = None
    special_note: str | None = None
    assigned_table_id: str | None = None
    status: str | None = None


class ReservationSeatIn(BaseModel):
    table_id: str
    guest_count: int | None = None
    assigned_waiter: str | None = None


class TableLayoutUpdateIn(BaseModel):
    floor_plan_id: str | None = None
    label: str | None = None
    pos_x: int | None = None
    pos_y: int | None = None
    width_units: int | None = None
    height_units: int | None = None
    capacity: int | None = None
    shape: str | None = None
    status: str | None = None
    # Waiter-editable: guest count of the active session (was silently dropped before).
    guest_count: int | None = Field(default=None, ge=1, le=99)


class TableCombineIn(BaseModel):
    target_table_id: str


class TableSplitIn(BaseModel):
    merged_group_id: str | None = None


class TableLockTransferIn(BaseModel):
    new_owner: str
    reason: str | None = None


class TableUnlockIn(BaseModel):
    reason: str | None = None


class TableCancelIn(BaseModel):
    reason: str | None = None


class RestaurantRoundItemIn(BaseModel):
    id: str | None = None
    item_name: str
    price: Decimal
    qty: int = Field(ge=1)
    category: str | None = None
    is_coffee: bool = False
    seat_no: int | None = None
    course_no: int | None = 1
    note: str | None = None
    modifier_json: str | None = None


class SendRoundIn(BaseModel):
    items: list[RestaurantRoundItemIn]
    sent_by: str | None = None
    course_no: int | None = 1


class SendDraftItemsIn(BaseModel):
    sent_by: str | None = None
    course_no: int | None = 1


class DraftItemUpdateIn(BaseModel):
    qty: int | None = Field(default=None, ge=1)
    note: str | None = None
    modifier_json: str | None = None
    course_no: int | None = Field(default=None, ge=1, le=9)


class OrderItemActionIn(BaseModel):
    action: str
    reason: str | None = None
    reason_code: str | None = None
    quantity_delta: int | None = Field(default=None, ge=1)
    note: str | None = None
    modifier_json: str | None = None
    manager_password: str | None = None
    remake_note: str | None = None


class RestaurantPaymentPartIn(BaseModel):
    method: str
    amount: Decimal


class SettleCheckIn(BaseModel):
    payment_method: str
    split_cash: Decimal | None = None
    split_card: Decimal | None = None
    discount_percent: Decimal = Field(default=Decimal("0"), ge=0, le=100)
    discount_reason: str | None = None
    parts: list[RestaurantPaymentPartIn] | None = None


class SupplierBase(BaseModel):
    name: str
    contact_person: str | None = None
    phone: str | None = None
    email: str | None = None
    address: str | None = None
    notes: str | None = None


class SupplierCreate(SupplierBase):
    pass


class SupplierUpdate(BaseModel):
    name: str | None = None
    contact_person: str | None = None
    phone: str | None = None
    email: str | None = None
    address: str | None = None
    notes: str | None = None


class SupplierOut(SupplierBase):
    id: str
    tenant_id: str
    balance: Decimal
    balance_source: str = "legacy"
    created_at: datetime
