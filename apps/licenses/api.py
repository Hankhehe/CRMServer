"""
Software Products & Customer Licenses Modular REST API (`apps.licenses.api`).
Exports `API_ROUTERS` for automatic plug-and-play mounting by `apps.core.api`.
Enforces CRM permission & customer data scope, and masks `license_key` unless authorized on detail view.
"""

from __future__ import annotations

import datetime
from typing import Any, Optional

from django.apps import apps
from django.db.models import Count, Q, Sum
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Schema

from apps.core.api_auth import (
    API_AUTH,
    can_user_reveal_license_key,
    format_dt_taipei,
    paginate_queryset,
    require_crm_view_access,
    require_customer_object_access,
    today_taipei,
)
from apps.core.permissions import filter_by_customer_scope
from .models import CustomerLicense, Product


# ---------------------------------------------------------------------------
# Pydantic Schemas - Products & Licenses
# ---------------------------------------------------------------------------


class ProductSchema(Schema):
    id: int
    code: str
    name: str
    category: str
    default_unit: str
    is_active: bool
    custom_field_schema: list[dict[str, Any]]
    note: str
    scoped_active_license_count: int
    scoped_total_quantity: int
    created_at: str
    updated_at: str


class LicenseCustomSpecSchema(Schema):
    key: str
    label: str
    value: str
    raw_value: Any = None
    show_in_list: bool = False


class CustomerLicenseListItemSchema(Schema):
    id: int
    license_no: str
    customer_id: int
    customer_code: str
    customer_name: str
    product_id: int
    product_code: str
    product_name: str
    product_category: str
    license_type: str
    license_type_display: str
    quantity: int
    unit: str
    start_date: Optional[datetime.date] = None
    end_date: Optional[datetime.date] = None
    is_perpetual: bool
    is_disabled: bool
    dynamic_status: str
    status_display: str
    days_remaining: Optional[int] = None
    is_expired: bool
    is_expiring_soon: bool
    approval_status: str
    approval_status_display: str
    has_license_key: bool
    custom_values: dict[str, Any]
    custom_specs: list[LicenseCustomSpecSchema]
    note: str
    created_by: Optional[str] = None
    reviewed_by: Optional[str] = None
    created_at: str
    updated_at: str


class PaginatedLicenseListSchema(Schema):
    items: list[CustomerLicenseListItemSchema]
    total: int
    page: int
    page_size: int
    total_pages: int


class CustomerLicenseDetailSchema(CustomerLicenseListItemSchema):
    license_key: Optional[str] = None
    license_key_masked: bool
    active_maintenance_contracts: Optional[list[dict[str, Any]]] = None


class ProductLicenseStatItemSchema(Schema):
    product_id: int
    product_code: str
    product_name: str
    category: str
    unit: str
    active_license_count: int
    active_quantity_sum: int
    total_license_count: int


class LicenseStatsResponseSchema(Schema):
    total_products: int
    active_products: int
    total_licenses: int
    active_licenses: int
    perpetual_licenses: int
    subscription_licenses: int
    trial_licenses: int
    expiring_within_30_days: int
    expired_licenses: int
    suspended_licenses: int
    pending_approval: int
    by_product: list[ProductLicenseStatItemSchema]


# ---------------------------------------------------------------------------
# Serialization Helper
# ---------------------------------------------------------------------------


def _serialize_license_item(lic: CustomerLicense) -> dict[str, Any]:
    is_perp = lic.is_perpetual or lic.license_type == CustomerLicense.TYPE_PERPETUAL
    days_rem = None if is_perp or not lic.end_date else lic.days_remaining

    return {
        "id": lic.id,
        "license_no": lic.license_no,
        "customer_id": lic.customer_id,
        "customer_code": lic.customer.code,
        "customer_name": lic.customer.name,
        "product_id": lic.product_id,
        "product_code": lic.product.code,
        "product_name": lic.product.name,
        "product_category": lic.product.category or "",
        "license_type": lic.license_type,
        "license_type_display": lic.get_license_type_display(),
        "quantity": lic.quantity,
        "unit": lic.unit,
        "start_date": lic.start_date,
        "end_date": lic.end_date,
        "is_perpetual": is_perp,
        "is_disabled": lic.is_disabled,
        "dynamic_status": lic.dynamic_status,
        "status_display": lic.status_display,
        "days_remaining": days_rem,
        "is_expired": lic.is_expired,
        "is_expiring_soon": lic.is_expiring_soon,
        "approval_status": lic.approval_status,
        "approval_status_display": lic.get_approval_status_display(),
        "has_license_key": bool((lic.license_key or "").strip()),
        "custom_values": lic.custom_values or {},
        "custom_specs": lic.custom_specs_display,
        "note": lic.note or "",
        "created_by": lic.created_by.username if lic.created_by_id and lic.created_by else None,
        "reviewed_by": lic.reviewed_by.username if lic.reviewed_by_id and lic.reviewed_by else None,
        "created_at": format_dt_taipei(lic.created_at) or "",
        "updated_at": format_dt_taipei(lic.updated_at) or "",
    }


def _active_license_q(today: datetime.date) -> Q:
    return (
        Q(approval_status=CustomerLicense.APPROVAL_APPROVED, is_disabled=False)
        & (Q(start_date__isnull=True) | Q(start_date__lte=today))
        & (
            Q(is_perpetual=True)
            | Q(license_type=CustomerLicense.TYPE_PERPETUAL)
            | Q(end_date__isnull=True)
            | Q(end_date__gte=today)
        )
    )


# ---------------------------------------------------------------------------
# Licenses Router (/api/v1/licenses/*)
# ---------------------------------------------------------------------------

licenses_router = Router(tags=["軟體產品與授權模組 (Licenses)"])


@licenses_router.get(
    "/stats",
    auth=API_AUTH,
    response=LicenseStatsResponseSchema,
    summary="軟體產品與客戶授權統計彙總（含各產品有效授權數與總數量加總）",
)
def get_license_statistics(request: HttpRequest):
    user = require_crm_view_access(request)
    today = today_taipei()
    in_30 = today + datetime.timedelta(days=30)

    scoped_lics = filter_by_customer_scope(user, CustomerLicense.objects.all())
    approved_enabled = scoped_lics.filter(
        approval_status=CustomerLicense.APPROVAL_APPROVED,
        is_disabled=False,
    )
    active_q = _active_license_q(today)

    products = list(Product.objects.order_by("code"))
    scoped_rows = (
        scoped_lics.values("product_id")
        .annotate(
            total_cnt=Count("id"),
            active_cnt=Count("id", filter=active_q),
            active_qty=Sum("quantity", filter=active_q),
        )
    )
    prod_stat_map = {
        r["product_id"]: (r["total_cnt"], r["active_cnt"], r["active_qty"] or 0)
        for r in scoped_rows
    }

    by_product = []
    for p in products:
        tot_c, act_c, act_q = prod_stat_map.get(p.id, (0, 0, 0))
        by_product.append(
            {
                "product_id": p.id,
                "product_code": p.code,
                "product_name": p.name,
                "category": p.category or "",
                "unit": p.default_unit,
                "active_license_count": act_c,
                "active_quantity_sum": act_q,
                "total_license_count": tot_c,
            }
        )

    return {
        "total_products": len(products),
        "active_products": sum(1 for p in products if p.is_active),
        "total_licenses": scoped_lics.count(),
        "active_licenses": scoped_lics.filter(active_q).count(),
        "perpetual_licenses": approved_enabled.filter(
            Q(is_perpetual=True) | Q(license_type=CustomerLicense.TYPE_PERPETUAL)
        ).count(),
        "subscription_licenses": approved_enabled.filter(
            is_perpetual=False,
            license_type=CustomerLicense.TYPE_SUBSCRIPTION,
        ).count(),
        "trial_licenses": approved_enabled.filter(
            is_perpetual=False,
            license_type=CustomerLicense.TYPE_TRIAL,
        ).count(),
        "expiring_within_30_days": approved_enabled.filter(
            is_perpetual=False,
            end_date__gte=today,
            end_date__lte=in_30,
        )
        .exclude(license_type=CustomerLicense.TYPE_PERPETUAL)
        .count(),
        "expired_licenses": approved_enabled.filter(
            is_perpetual=False,
            end_date__lt=today,
        )
        .exclude(license_type=CustomerLicense.TYPE_PERPETUAL)
        .count(),
        "suspended_licenses": scoped_lics.filter(
            approval_status=CustomerLicense.APPROVAL_APPROVED,
            is_disabled=True,
        ).count(),
        "pending_approval": scoped_lics.filter(
            approval_status=CustomerLicense.APPROVAL_PENDING
        ).count(),
        "by_product": by_product,
    }


@licenses_router.get(
    "/products",
    auth=API_AUTH,
    response=list[ProductSchema],
    summary="查詢軟體產品主檔清單（含動態欄位規格與權限範圍內有效授權數量）",
)
def list_products(
    request: HttpRequest,
    q: Optional[str] = Query(None, description="搜尋產品代碼、名稱、分類、備註"),
    active_only: bool = Query(False, description="若為 true，僅回傳啟用中的軟體產品"),
):
    user = require_crm_view_access(request)
    today = today_taipei()

    qs = Product.objects.order_by("code")
    if active_only:
        qs = qs.filter(is_active=True)
    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(code__icontains=kw)
            | Q(name__icontains=kw)
            | Q(category__icontains=kw)
            | Q(note__icontains=kw)
        )

    products = list(qs)
    prod_ids = [p.id for p in products]

    active_q = _active_license_q(today)
    scoped_rows = (
        filter_by_customer_scope(user, CustomerLicense.objects.filter(product_id__in=prod_ids))
        .values("product_id")
        .annotate(
            act_cnt=Count("id", filter=active_q),
            act_qty=Sum("quantity", filter=active_q),
        )
    )
    stat_map = {r["product_id"]: (r["act_cnt"], r["act_qty"] or 0) for r in scoped_rows}

    return [
        {
            "id": p.id,
            "code": p.code,
            "name": p.name,
            "category": p.category or "",
            "default_unit": p.default_unit,
            "is_active": p.is_active,
            "custom_field_schema": p.custom_field_schema or [],
            "note": p.note or "",
            "scoped_active_license_count": stat_map.get(p.id, (0, 0))[0],
            "scoped_total_quantity": stat_map.get(p.id, (0, 0))[1],
            "created_at": format_dt_taipei(p.created_at) or "",
            "updated_at": format_dt_taipei(p.updated_at) or "",
        }
        for p in products
    ]


@licenses_router.get(
    "/",
    auth=API_AUTH,
    response=PaginatedLicenseListSchema,
    summary="查詢客戶軟體授權書列表（依客戶視野隔離，列表不回傳啟動金鑰 license_key）",
)
def list_licenses(
    request: HttpRequest,
    q: Optional[str] = Query(None, description="搜尋授權書編號、客戶代號/名稱、產品代碼/名稱、備註"),
    customer_id: Optional[int] = Query(None, description="篩選特定客戶 ID"),
    product_id: Optional[int] = Query(None, description="篩選特定軟體產品 ID"),
    product_code: Optional[str] = Query(None, description="篩選特定軟體產品代碼"),
    license_type: Optional[str] = Query(
        None, description="授權類型：`perpetual` (永久買斷)、`subscription` (定期訂閱)、`trial` (測試授權)"
    ),
    status: Optional[str] = Query(
        None,
        description="狀態篩選：`active` (生效中)、`expiring_soon` (30天內到期)、`expired` (已到期)、`suspended` (已停用)、`pending` (待生效)",
    ),
    expiring_within_days: Optional[int] = Query(
        None, ge=0, le=365, description="篩選 N 天內即將到期的非永久授權"
    ),
    approval_status: Optional[str] = Query(
        None, description="簽核覆核狀態：`approved`, `pending`, `rejected`"
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    user = require_crm_view_access(request)
    today = today_taipei()

    qs = filter_by_customer_scope(
        user,
        CustomerLicense.objects.select_related("customer", "product", "created_by", "reviewed_by").all(),
    )

    if customer_id is not None:
        qs = qs.filter(customer_id=customer_id)
    if product_id is not None:
        qs = qs.filter(product_id=product_id)
    if product_code and product_code.strip():
        qs = qs.filter(product__code__iexact=product_code.strip())

    if license_type in (
        CustomerLicense.TYPE_PERPETUAL,
        CustomerLicense.TYPE_SUBSCRIPTION,
        CustomerLicense.TYPE_TRIAL,
    ):
        if license_type == CustomerLicense.TYPE_PERPETUAL:
            qs = qs.filter(Q(is_perpetual=True) | Q(license_type=CustomerLicense.TYPE_PERPETUAL))
        else:
            qs = qs.filter(is_perpetual=False, license_type=license_type)

    if approval_status in ("approved", "pending", "rejected"):
        qs = qs.filter(approval_status=approval_status)

    if expiring_within_days is not None:
        target_end = today + datetime.timedelta(days=expiring_within_days)
        qs = qs.filter(
            approval_status=CustomerLicense.APPROVAL_APPROVED,
            is_disabled=False,
            is_perpetual=False,
            end_date__gte=today,
            end_date__lte=target_end,
        ).exclude(license_type=CustomerLicense.TYPE_PERPETUAL)

    if status:
        st = status.strip()
        if st == "suspended":
            qs = qs.filter(approval_status=CustomerLicense.APPROVAL_APPROVED, is_disabled=True)
        elif st == "pending":
            qs = qs.filter(
                approval_status=CustomerLicense.APPROVAL_APPROVED,
                is_disabled=False,
                start_date__gt=today,
            )
        elif st == "expired":
            qs = qs.filter(
                approval_status=CustomerLicense.APPROVAL_APPROVED,
                is_disabled=False,
                is_perpetual=False,
                end_date__lt=today,
            ).exclude(license_type=CustomerLicense.TYPE_PERPETUAL)
        elif st == "expiring_soon":
            in_30 = today + datetime.timedelta(days=30)
            qs = qs.filter(
                approval_status=CustomerLicense.APPROVAL_APPROVED,
                is_disabled=False,
                is_perpetual=False,
                end_date__gte=today,
                end_date__lte=in_30,
            ).exclude(license_type=CustomerLicense.TYPE_PERPETUAL)
        elif st == "active":
            qs = qs.filter(_active_license_q(today))

    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(license_no__icontains=kw)
            | Q(customer__code__icontains=kw)
            | Q(customer__name__icontains=kw)
            | Q(product__code__icontains=kw)
            | Q(product__name__icontains=kw)
            | Q(note__icontains=kw)
        )

    qs = qs.order_by("-created_at", "-id")
    rows, meta = paginate_queryset(qs, page=page, page_size=page_size)
    return {
        "items": [_serialize_license_item(lic) for lic in rows],
        **meta,
    }


@licenses_router.get(
    "/{license_id}",
    auth=API_AUTH,
    response=CustomerLicenseDetailSchema,
    summary="查詢單筆客戶軟體授權書詳情（僅具備授權編輯/覆核或系統管理員權限者可檢視 license_key）",
)
def get_license_detail(request: HttpRequest, license_id: int):
    lic = get_object_or_404(
        CustomerLicense.objects.select_related("customer", "product", "created_by", "reviewed_by"),
        pk=license_id,
    )
    user = require_customer_object_access(request, lic.customer)

    base_data = _serialize_license_item(lic)
    can_reveal = can_user_reveal_license_key(user)
    raw_key = lic.license_key or ""

    active_contracts = None
    if apps.is_installed("apps.customers"):
        active_contracts = [
            {
                "id": ct.id,
                "contract_no": ct.contract_no,
                "name": ct.name or "",
                "start_date": ct.start_date,
                "end_date": ct.end_date,
                "sla_level": ct.sla_level or "",
                "status_display": ct.status_display,
            }
            for ct in lic.active_maintenance_contracts
        ]

    return {
        **base_data,
        "license_key": raw_key if can_reveal else None,
        "license_key_masked": bool(raw_key and not can_reveal),
        "active_maintenance_contracts": active_contracts,
    }


# 模組插拔匯出清單：由 `apps.core.api` 自動探索掛載
API_ROUTERS = [
    ("/licenses", licenses_router),
]
