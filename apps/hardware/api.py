"""
Hardware & Probe Inventory Modular REST API (`apps.hardware.api`).
Exports `API_ROUTERS` for automatic plug-and-play mounting by `apps.core.api`.
Matches Web UI visibility: accessible to all authenticated active users (including `hw_viewer` and `sales_rep`).
"""

from __future__ import annotations

import datetime
from typing import Any, Optional

from django.apps import apps
from django.db.models import Count, Q
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Schema

from apps.core.api_auth import (
    API_AUTH,
    format_dt_taipei,
    get_api_user,
    paginate_queryset,
    today_taipei,
)
from .models import HardwareDevice, HardwareModel, InventoryTransaction, Supplier


# ---------------------------------------------------------------------------
# Pydantic Schemas - Hardware / Probes
# ---------------------------------------------------------------------------


class HardwareCustomSpecItemSchema(Schema):
    key: str
    label: str
    value: Any = None
    default: Any = ""
    is_overridden: bool = False
    show_in_list: bool = False


class HardwareDeviceListItemSchema(Schema):
    id: int
    code: str
    status: str
    status_display: str
    model_id: int
    model_code: str
    model_name: str
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    customer_id: Optional[int] = None
    customer_code: Optional[str] = None
    customer_name: Optional[str] = None
    acquired_at: Optional[datetime.date] = None
    expected_return_at: Optional[datetime.date] = None
    is_loan_overdue: bool
    days_overdue: Optional[int] = None
    days_until_return: Optional[int] = None
    effective_port_count: int
    effective_cpu: str
    effective_memory: str
    effective_hdd: str
    is_specs_overridden: bool
    custom_values: dict[str, Any]
    effective_custom_specs: list[HardwareCustomSpecItemSchema]
    note: str
    created_at: str
    updated_at: str


class PaginatedHardwareDeviceListSchema(Schema):
    items: list[HardwareDeviceListItemSchema]
    total: int
    page: int
    page_size: int
    total_pages: int


class InventoryTransactionItemSchema(Schema):
    id: int
    device_id: int
    device_code: str
    model_name: str
    type: str
    type_display: str
    quantity: int
    customer_id: Optional[int] = None
    customer_code: Optional[str] = None
    customer_name: Optional[str] = None
    occurred_at: str
    expected_return_at: Optional[datetime.date] = None
    note: str
    created_by: Optional[str] = None


class PaginatedTransactionListSchema(Schema):
    items: list[InventoryTransactionItemSchema]
    total: int
    page: int
    page_size: int
    total_pages: int


class HardwareDeviceDetailSchema(HardwareDeviceListItemSchema):
    active_maintenance_contracts: Optional[list[dict[str, Any]]] = None
    recent_transactions: list[InventoryTransactionItemSchema]


class HardwareModelSchema(Schema):
    id: int
    model_code: str
    name: str
    port_count: int
    cpu: str
    memory: str
    hdd: str
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    custom_field_schema: list[dict[str, Any]]
    note: str
    available_count: int
    shipped_count: int
    loaned_count: int
    pending_outbound_count: int
    scrapped_count: int


class SupplierSchema(Schema):
    id: int
    supplier_code: str
    name: str
    contact: str
    email: str
    phone: str
    address: str
    note: str


class HardwareModelSummaryStatSchema(Schema):
    model_id: int
    model_code: str
    model_name: str
    total: int
    available: int
    shipped: int
    loaned: int
    pending_outbound: int
    scrapped: int


class HardwareStatsResponseSchema(Schema):
    total: int
    available: int
    shipped: int
    loaned: int
    overdue_loaned: int
    pending_outbound: int
    scrapped: int
    by_model: list[HardwareModelSummaryStatSchema]


class UnreturnedProbeDeviceSchema(Schema):
    id: int
    code: str
    model_code: str
    model_name: str
    expected_return_at: Optional[datetime.date] = None
    is_overdue: bool
    days_overdue: int
    days_until_return: Optional[int] = None
    loaned_at: Optional[str] = None
    note: str


class UnreturnedProbeCustomerGroupSchema(Schema):
    customer_id: Optional[int] = None
    customer_code: str
    customer_name: str
    unreturned_count: int
    overdue_count: int
    earliest_expected_return_at: Optional[datetime.date] = None
    devices: list[UnreturnedProbeDeviceSchema]


class UnreturnedProbesSummarySchema(Schema):
    as_of_date: datetime.date
    total_unreturned_devices: int
    total_overdue_devices: int
    no_return_date_devices: int
    affected_customers_count: int
    by_customer: list[UnreturnedProbeCustomerGroupSchema]


# ---------------------------------------------------------------------------
# Serialization Helpers
# ---------------------------------------------------------------------------


def _serialize_device(dev: HardwareDevice, today: datetime.date) -> dict[str, Any]:
    eff_sup = dev.effective_supplier
    is_overdue = False
    days_overdue = None
    days_until = None
    if dev.status == HardwareDevice.STATUS_LOANED and dev.expected_return_at:
        diff = (dev.expected_return_at - today).days
        if diff < 0:
            is_overdue = True
            days_overdue = abs(diff)
            days_until = diff
        else:
            days_overdue = 0
            days_until = diff

    return {
        "id": dev.id,
        "code": dev.code,
        "status": dev.status,
        "status_display": dev.get_status_display(),
        "model_id": dev.model_id,
        "model_code": dev.model.model_code if dev.model_id and dev.model else "",
        "model_name": dev.model.name if dev.model_id and dev.model else "",
        "supplier_id": eff_sup.id if eff_sup else None,
        "supplier_name": eff_sup.name if eff_sup else None,
        "customer_id": dev.customer_id,
        "customer_code": dev.customer.code if dev.customer_id and dev.customer else None,
        "customer_name": dev.customer.name if dev.customer_id and dev.customer else None,
        "acquired_at": dev.acquired_at,
        "expected_return_at": dev.expected_return_at,
        "is_loan_overdue": is_overdue,
        "days_overdue": days_overdue,
        "days_until_return": days_until,
        "effective_port_count": dev.effective_port_count,
        "effective_cpu": dev.effective_cpu,
        "effective_memory": dev.effective_memory,
        "effective_hdd": dev.effective_hdd,
        "is_specs_overridden": dev.is_specs_overridden,
        "custom_values": dev.custom_values or {},
        "effective_custom_specs": dev.effective_custom_specs,
        "note": dev.note or "",
        "created_at": format_dt_taipei(dev.created_at) or "",
        "updated_at": format_dt_taipei(dev.updated_at) or "",
    }


def _serialize_transaction(txn: InventoryTransaction) -> dict[str, Any]:
    return {
        "id": txn.id,
        "device_id": txn.device_id,
        "device_code": txn.device.code if txn.device_id and txn.device else "",
        "model_name": txn.device.model.name if txn.device_id and txn.device and txn.device.model_id else "",
        "type": txn.type,
        "type_display": txn.get_type_display(),
        "quantity": txn.quantity,
        "customer_id": txn.customer_id,
        "customer_code": txn.customer.code if txn.customer_id and txn.customer else None,
        "customer_name": txn.customer.name if txn.customer_id and txn.customer else None,
        "occurred_at": format_dt_taipei(txn.occurred_at) or "",
        "expected_return_at": txn.expected_return_at,
        "note": txn.note or "",
        "created_by": txn.created_by.username if txn.created_by_id and txn.created_by else None,
    }


# ---------------------------------------------------------------------------
# Hardware Router (/api/v1/hardware/*)
# ---------------------------------------------------------------------------

hardware_router = Router(tags=["硬體設備與 Probe 模組 (Hardware)"])


@hardware_router.get(
    "/stats",
    auth=API_AUTH,
    response=HardwareStatsResponseSchema,
    summary="硬體設備庫存與各型號狀態統計總覽",
)
def get_hardware_statistics(request: HttpRequest):
    get_api_user(request)
    today = today_taipei()

    base_qs = HardwareDevice.objects.filter(is_deleted=False)
    counts = base_qs.aggregate(
        total=Count("id"),
        available=Count("id", filter=Q(status=HardwareDevice.STATUS_AVAILABLE)),
        shipped=Count("id", filter=Q(status=HardwareDevice.STATUS_SHIPPED)),
        loaned=Count("id", filter=Q(status=HardwareDevice.STATUS_LOANED)),
        pending_outbound=Count(
            "id",
            filter=Q(
                status__in=[
                    HardwareDevice.STATUS_PENDING_SHIP,
                    HardwareDevice.STATUS_PENDING_LOAN,
                ]
            ),
        ),
        scrapped=Count("id", filter=Q(status=HardwareDevice.STATUS_SCRAPPED)),
    )
    overdue_loaned = base_qs.filter(
        status=HardwareDevice.STATUS_LOANED,
        expected_return_at__isnull=False,
        expected_return_at__lt=today,
    ).count()

    models_qs = HardwareModel.objects.annotate(
        cnt_total=Count("devices", filter=Q(devices__is_deleted=False)),
        cnt_available=Count(
            "devices",
            filter=Q(devices__status=HardwareDevice.STATUS_AVAILABLE, devices__is_deleted=False),
        ),
        cnt_shipped=Count(
            "devices",
            filter=Q(devices__status=HardwareDevice.STATUS_SHIPPED, devices__is_deleted=False),
        ),
        cnt_loaned=Count(
            "devices",
            filter=Q(devices__status=HardwareDevice.STATUS_LOANED, devices__is_deleted=False),
        ),
        cnt_pending=Count(
            "devices",
            filter=Q(
                devices__status__in=[
                    HardwareDevice.STATUS_PENDING_SHIP,
                    HardwareDevice.STATUS_PENDING_LOAN,
                ],
                devices__is_deleted=False,
            ),
        ),
        cnt_scrapped=Count(
            "devices",
            filter=Q(devices__status=HardwareDevice.STATUS_SCRAPPED, devices__is_deleted=False),
        ),
    ).order_by("name")

    by_model = [
        {
            "model_id": m.id,
            "model_code": m.model_code,
            "model_name": m.name,
            "total": m.cnt_total,
            "available": m.cnt_available,
            "shipped": m.cnt_shipped,
            "loaned": m.cnt_loaned,
            "pending_outbound": m.cnt_pending,
            "scrapped": m.cnt_scrapped,
        }
        for m in models_qs
    ]

    return {
        **counts,
        "overdue_loaned": overdue_loaned,
        "by_model": by_model,
    }


@hardware_router.get(
    "/stats/unreturned-probes",
    auth=API_AUTH,
    response=UnreturnedProbesSummarySchema,
    summary="查詢尚未歸還 / 借測逾期之 Probe 客戶彙總清單（依客戶分組）",
    description=(
        "快速查詢「哪些客戶的 Probe 借測還沒還」以及「哪些已經超過預計歸還日」：\n\n"
        "- 預設列出所有 `status=loaned`（借測中未歸還）的設備，並依借測客戶自動分組。\n"
        "- 傳入 `overdue_only=true` 可僅篩選已經超過預計歸還日的逾期設備。"
    ),
)
def get_unreturned_probes_summary(
    request: HttpRequest,
    overdue_only: bool = Query(False, description="若為 true，僅列出已超過預計歸還日的逾期未還設備"),
    customer_id: Optional[int] = Query(None, description="限定查詢特定客戶 ID"),
    q: Optional[str] = Query(None, description="關鍵字篩選（客戶代號/名稱、設備序號、型號名稱）"),
):
    get_api_user(request)
    today = today_taipei()

    qs = (
        HardwareDevice.objects.filter(
            is_deleted=False,
            status=HardwareDevice.STATUS_LOANED,
        )
        .select_related("model", "customer")
        .order_by("expected_return_at", "code")
    )

    if overdue_only:
        qs = qs.filter(expected_return_at__isnull=False, expected_return_at__lt=today)

    if customer_id is not None:
        qs = qs.filter(customer_id=customer_id)

    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(code__icontains=kw)
            | Q(model__name__icontains=kw)
            | Q(customer__name__icontains=kw)
            | Q(customer__code__icontains=kw)
            | Q(note__icontains=kw)
        )

    devices = list(qs)
    dev_ids = [d.id for d in devices]

    # 取得每台設備最近一次借測出庫時間 (TYPE_LOAN)
    latest_loan_at_map: dict[int, datetime.datetime] = {}
    if dev_ids:
        loan_txns = (
            InventoryTransaction.objects.filter(
                device_id__in=dev_ids,
                type=InventoryTransaction.TYPE_LOAN,
            )
            .order_by("device_id", "-occurred_at")
            .values_list("device_id", "occurred_at")
        )
        for d_id, occ_at in loan_txns:
            if d_id not in latest_loan_at_map:
                latest_loan_at_map[d_id] = occ_at

    total_overdue = 0
    no_return_date = 0
    grouped: dict[Optional[int], dict[str, Any]] = {}

    for dev in devices:
        is_overdue = False
        days_overdue = 0
        days_until = None
        if dev.expected_return_at:
            diff = (dev.expected_return_at - today).days
            days_until = diff
            if diff < 0:
                is_overdue = True
                days_overdue = abs(diff)
                total_overdue += 1
        else:
            no_return_date += 1

        cid = dev.customer_id
        c_code = dev.customer.code if cid and dev.customer else "UNASSIGNED"
        c_name = dev.customer.name if cid and dev.customer else "(未綁定客戶)"

        grp = grouped.setdefault(
            cid,
            {
                "customer_id": cid,
                "customer_code": c_code,
                "customer_name": c_name,
                "unreturned_count": 0,
                "overdue_count": 0,
                "earliest_expected_return_at": None,
                "devices": [],
            },
        )
        grp["unreturned_count"] += 1
        if is_overdue:
            grp["overdue_count"] += 1
        if dev.expected_return_at:
            cur_earliest = grp["earliest_expected_return_at"]
            if cur_earliest is None or dev.expected_return_at < cur_earliest:
                grp["earliest_expected_return_at"] = dev.expected_return_at

        loan_dt = latest_loan_at_map.get(dev.id)
        grp["devices"].append(
            {
                "id": dev.id,
                "code": dev.code,
                "model_code": dev.model.model_code if dev.model_id and dev.model else "",
                "model_name": dev.model.name if dev.model_id and dev.model else "",
                "expected_return_at": dev.expected_return_at,
                "is_overdue": is_overdue,
                "days_overdue": days_overdue,
                "days_until_return": days_until,
                "loaned_at": format_dt_taipei(loan_dt),
                "note": dev.note or "",
            }
        )

    groups_list = sorted(
        grouped.values(),
        key=lambda g: (
            -g["overdue_count"],
            g["earliest_expected_return_at"] or datetime.date.max,
            -g["unreturned_count"],
            g["customer_code"],
        ),
    )

    return {
        "as_of_date": today,
        "total_unreturned_devices": len(devices),
        "total_overdue_devices": total_overdue,
        "no_return_date_devices": no_return_date,
        "affected_customers_count": len([g for g in groups_list if g["customer_id"] is not None]),
        "by_customer": groups_list,
    }


@hardware_router.get(
    "/devices",
    auth=API_AUTH,
    response=PaginatedHardwareDeviceListSchema,
    summary="查詢硬體設備 / Probe 庫存列表（支援借測未還、逾期借測、型號與客戶篩選）",
)
def list_hardware_devices(
    request: HttpRequest,
    q: Optional[str] = Query(None, description="搜尋關鍵字（設備序號、型號、客戶代號/名稱、備註）"),
    status: Optional[str] = Query(
        None,
        description="設備狀態：`available` (庫存中)、`shipped` (已出貨)、`loaned` (借測中)、`pending_outbound` (出庫待審)、`scrapped` (已報廢)",
    ),
    loaned_only: bool = Query(False, description="捷徑篩選：僅列出目前借測中未歸還 (`status=loaned`) 的設備"),
    overdue_only: bool = Query(False, description="捷徑篩選：僅列出借測中且已超過預計歸還日的逾期設備"),
    customer_id: Optional[int] = Query(None, description="篩選特定客戶名下（出貨或借測）的設備"),
    model_id: Optional[int] = Query(None, description="篩選特定硬體型號 ID"),
    supplier_id: Optional[int] = Query(None, description="篩選特定供應商 ID"),
    sort_by: str = Query(
        "code",
        description="排序：`code`, `-code`, `expected_return_at`, `-expected_return_at`, `acquired_at`, `-acquired_at`, `status`, `-status`",
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    get_api_user(request)
    today = today_taipei()

    qs = HardwareDevice.objects.filter(is_deleted=False).select_related(
        "model",
        "model__supplier",
        "supplier",
        "customer",
    )

    if overdue_only:
        qs = qs.filter(
            status=HardwareDevice.STATUS_LOANED,
            expected_return_at__isnull=False,
            expected_return_at__lt=today,
        )
    elif loaned_only:
        qs = qs.filter(status=HardwareDevice.STATUS_LOANED)
    elif status:
        st = status.strip()
        if st == "pending_outbound":
            qs = qs.filter(
                status__in=[
                    HardwareDevice.STATUS_PENDING_SHIP,
                    HardwareDevice.STATUS_PENDING_LOAN,
                ]
            )
        else:
            qs = qs.filter(status=st)

    if customer_id is not None:
        qs = qs.filter(customer_id=customer_id)

    if model_id is not None:
        qs = qs.filter(model_id=model_id)

    if supplier_id is not None:
        qs = qs.filter(
            Q(supplier_id=supplier_id)
            | (Q(supplier__isnull=True) & Q(model__supplier_id=supplier_id))
        )

    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(code__icontains=kw)
            | Q(note__icontains=kw)
            | Q(model__name__icontains=kw)
            | Q(model__model_code__icontains=kw)
            | Q(customer__name__icontains=kw)
            | Q(customer__code__icontains=kw)
        )

    valid_sorts = {
        "code",
        "-code",
        "expected_return_at",
        "-expected_return_at",
        "acquired_at",
        "-acquired_at",
        "status",
        "-status",
    }
    order_field = sort_by if sort_by in valid_sorts else "code"
    qs = qs.order_by(order_field, "id")

    rows, meta = paginate_queryset(qs, page=page, page_size=page_size)
    return {
        "items": [_serialize_device(dev, today) for dev in rows],
        **meta,
    }


@hardware_router.get(
    "/devices/{device_id}",
    auth=API_AUTH,
    response=HardwareDeviceDetailSchema,
    summary="查詢單一硬體設備 / Probe 完整詳情與異動交易歷程",
)
def get_hardware_device_detail(request: HttpRequest, device_id: int):
    get_api_user(request)
    today = today_taipei()

    dev = get_object_or_404(
        HardwareDevice.objects.filter(is_deleted=False).select_related(
            "model",
            "model__supplier",
            "supplier",
            "customer",
        ),
        pk=device_id,
    )
    base_data = _serialize_device(dev, today)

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
            for ct in dev.active_maintenance_contracts
        ]

    txns = (
        InventoryTransaction.objects.filter(device=dev)
        .select_related("device__model", "customer", "created_by")
        .order_by("-occurred_at", "-id")[:30]
    )

    return {
        **base_data,
        "active_maintenance_contracts": active_contracts,
        "recent_transactions": [_serialize_transaction(t) for t in txns],
    }


@hardware_router.get(
    "/models",
    auth=API_AUTH,
    response=list[HardwareModelSchema],
    summary="查詢硬體規格主檔清單（含動態規格欄位定義與即時各狀態庫存數）",
)
def list_hardware_models(
    request: HttpRequest,
    q: Optional[str] = Query(None, description="搜尋型號代碼、名稱、CPU、備註"),
):
    get_api_user(request)

    qs = (
        HardwareModel.objects.select_related("supplier")
        .annotate(
            cnt_available=Count(
                "devices",
                filter=Q(devices__status=HardwareDevice.STATUS_AVAILABLE, devices__is_deleted=False),
            ),
            cnt_shipped=Count(
                "devices",
                filter=Q(devices__status=HardwareDevice.STATUS_SHIPPED, devices__is_deleted=False),
            ),
            cnt_loaned=Count(
                "devices",
                filter=Q(devices__status=HardwareDevice.STATUS_LOANED, devices__is_deleted=False),
            ),
            cnt_pending=Count(
                "devices",
                filter=Q(
                    devices__status__in=[
                        HardwareDevice.STATUS_PENDING_SHIP,
                        HardwareDevice.STATUS_PENDING_LOAN,
                    ],
                    devices__is_deleted=False,
                ),
            ),
            cnt_scrapped=Count(
                "devices",
                filter=Q(devices__status=HardwareDevice.STATUS_SCRAPPED, devices__is_deleted=False),
            ),
        )
        .order_by("name")
    )

    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(model_code__icontains=kw)
            | Q(name__icontains=kw)
            | Q(cpu__icontains=kw)
            | Q(note__icontains=kw)
        )

    return [
        {
            "id": m.id,
            "model_code": m.model_code,
            "name": m.name,
            "port_count": m.port_count or 0,
            "cpu": m.cpu or "",
            "memory": m.memory or "",
            "hdd": m.hdd or "",
            "supplier_id": m.supplier_id,
            "supplier_name": m.supplier.name if m.supplier_id and m.supplier else None,
            "custom_field_schema": m.custom_field_schema or [],
            "note": m.note or "",
            "available_count": m.cnt_available,
            "shipped_count": m.cnt_shipped,
            "loaned_count": m.cnt_loaned,
            "pending_outbound_count": m.cnt_pending,
            "scrapped_count": m.cnt_scrapped,
        }
        for m in qs
    ]


@hardware_router.get(
    "/suppliers",
    auth=API_AUTH,
    response=list[SupplierSchema],
    summary="查詢硬體供應商清單",
)
def list_suppliers(
    request: HttpRequest,
    q: Optional[str] = Query(None, description="搜尋供應商代號、名稱、聯絡人"),
):
    get_api_user(request)
    qs = Supplier.objects.order_by("name")
    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(supplier_code__icontains=kw)
            | Q(name__icontains=kw)
            | Q(contact__icontains=kw)
        )
    return [
        {
            "id": s.id,
            "supplier_code": s.supplier_code,
            "name": s.name,
            "contact": s.contact or "",
            "email": s.email or "",
            "phone": s.phone or "",
            "address": s.address or "",
            "note": s.note or "",
        }
        for s in qs
    ]


@hardware_router.get(
    "/transactions",
    auth=API_AUTH,
    response=PaginatedTransactionListSchema,
    summary="查詢硬體設備進出庫與借測歸還交易歷程",
)
def list_hardware_transactions(
    request: HttpRequest,
    device_id: Optional[int] = Query(None, description="篩選特定設備 ID"),
    device_code: Optional[str] = Query(None, description="篩選設備序號"),
    customer_id: Optional[int] = Query(None, description="篩選特定交易客戶 ID"),
    type: Optional[str] = Query(
        None,
        description="交易類別：`IN` (進貨)、`OUT` (出貨)、`LOAN` (借測)、`RETURN_LOAN` (借測歸還)、`RETURN_OUT` (退貨)、`SCRAP` (報廢)",
    ),
    date_from: Optional[datetime.date] = Query(None, description="起始日期 (YYYY-MM-DD)"),
    date_to: Optional[datetime.date] = Query(None, description="結束日期 (YYYY-MM-DD)"),
    q: Optional[str] = Query(None, description="搜尋設備序號、客戶名稱、備註"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    get_api_user(request)

    qs = InventoryTransaction.objects.select_related(
        "device",
        "device__model",
        "customer",
        "created_by",
    ).order_by("-occurred_at", "-id")

    if device_id is not None:
        qs = qs.filter(device_id=device_id)
    if device_code and device_code.strip():
        qs = qs.filter(device__code__icontains=device_code.strip())
    if customer_id is not None:
        qs = qs.filter(customer_id=customer_id)
    if type and type.strip():
        qs = qs.filter(type=type.strip())
    if date_from:
        qs = qs.filter(occurred_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(occurred_at__date__lte=date_to)
    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(device__code__icontains=kw)
            | Q(customer__name__icontains=kw)
            | Q(customer__code__icontains=kw)
            | Q(note__icontains=kw)
        )

    rows, meta = paginate_queryset(qs, page=page, page_size=page_size)
    return {
        "items": [_serialize_transaction(t) for t in rows],
        **meta,
    }


# 模組插拔匯出清單：由 `apps.core.api` 自動探索掛載
API_ROUTERS = [
    ("/hardware", hardware_router),
]
