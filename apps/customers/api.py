"""
Customers & Maintenance Contracts Modular REST API (`apps.customers.api`).
Exports `API_ROUTERS` for automatic plug-and-play mounting by `apps.core.api`.
Cross-module references (hardware / licenses) gracefully degrade via `django.apps.apps.is_installed`.
"""

from __future__ import annotations

import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from django.apps import apps
from django.db.models import Count, Prefetch, Q
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Schema
from ninja.errors import HttpError

from apps.core.api_auth import (
    API_AUTH,
    format_dt_taipei,
    paginate_queryset,
    paginate_sequence,
    require_crm_view_access,
    require_customer_object_access,
    today_taipei,
)
from apps.core.models import SystemSetting
from apps.core.permissions import (
    filter_by_customer_scope,
    filter_customers_for_user,
)
from .models import (
    ContactPerson,
    Customer,
    CustomerActivityLog,
    CustomerFollow,
    CustomerInfoSection,
    CustomerServiceRecord,
    MaintenanceContract,
)


# ---------------------------------------------------------------------------
# Cross-DB Custom Field Parsing & Evaluation Helpers (SQLite / MS-SQL / Postgres)
# ---------------------------------------------------------------------------


def _try_parse_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "")
    if not s:
        return None
    try:
        return float(Decimal(s))
    except (InvalidOperation, ValueError):
        return None


def _normalize_bool(val: Any) -> Optional[bool]:
    if isinstance(val, bool):
        return val
    if val in (1, "1", "true", "True", "TRUE", "yes", "Yes", "是", "Y", "y"):
        return True
    if val in (0, "0", "false", "False", "FALSE", "no", "No", "否", "N", "n"):
        return False
    return None


def _match_custom_field_value(raw_val: Any, target_str: str, field_type: str = "text") -> bool:
    target = (target_str or "").strip()
    if not target:
        return True
    if raw_val is None or raw_val == "" or raw_val == []:
        return False

    if field_type == "boolean":
        b_target = _normalize_bool(target)
        b_raw = _normalize_bool(raw_val)
        return b_target is not None and b_raw == b_target

    if field_type == "number":
        f_target = _try_parse_float(target)
        f_raw = _try_parse_float(raw_val)
        if f_target is not None and f_raw is not None:
            return f_raw == f_target

    if isinstance(raw_val, list):
        target_lower = target.lower()
        return any(target_lower == str(item).strip().lower() or target_lower in str(item).strip().lower() for item in raw_val)

    if field_type == "select":
        return str(raw_val).strip().lower() == target.lower()

    return target.lower() in str(raw_val).strip().lower()


def _compute_customer_contract_bucket(customer: Customer, today: datetime.date) -> tuple[Optional[datetime.date], str, str]:
    """
    從預載之 approved 未終止合約計算最新到期日、狀態分類代碼與中文狀態描述。
    回傳: (expiry_date, bucket_code, display_text)
    bucket_code in ('active', 'expiring_soon', 'expired', 'none')
    """
    prefetched = getattr(customer, "_prefetched_objects_cache", {})
    if "contracts" in prefetched:
        valid_cts = [
            c
            for c in customer.contracts.all()
            if not c.is_terminated and c.approval_status == "approved" and c.end_date is not None
        ]
        valid_cts.sort(key=lambda c: c.end_date, reverse=True)
        expiry = valid_cts[0].end_date if valid_cts else None
    else:
        expiry = customer.maintenance_expiry

    if not expiry:
        return None, "none", "無維護合約"

    diff = (expiry - today).days
    if diff < 0:
        return expiry, "expired", f"已過期 (逾期 {abs(diff)} 天)"
    if diff <= 30:
        return expiry, "expiring_soon", f"即將到期 (剩餘 {diff} 天)"
    if diff <= 60:
        return expiry, "active", f"注意續約 (剩餘 {diff} 天)"
    return expiry, "active", f"有效 (剩餘 {diff} 天)"


# ---------------------------------------------------------------------------
# Pydantic Schemas - Customers
# ---------------------------------------------------------------------------


class CustomFieldDefinitionSchema(Schema):
    key: str
    label: str
    type: str
    options: list[str]
    default: Any = ""
    required: bool = False
    show_in_list: bool = False


class CustomFieldSchemaResponse(Schema):
    count: int
    fields: list[CustomFieldDefinitionSchema]


class CustomerCustomFieldValueSchema(Schema):
    key: str
    label: str
    type: str
    raw_value: Any = None
    display_value: str
    has_value: bool
    show_in_list: bool


class CustomerNodeRefSchema(Schema):
    id: int
    code: str
    name: str


class CustomerListItemSchema(Schema):
    id: int
    code: str
    name: str
    tax_id: str
    contact: str
    email: str
    phone: str
    address: str
    note: str
    parent_id: Optional[int] = None
    parent_code: Optional[str] = None
    parent_name: Optional[str] = None
    children_count: int = 0
    is_followed_by_me: bool = False
    maintenance_expiry: Optional[datetime.date] = None
    contract_status_code: str
    contract_status_display: str
    custom_values: dict[str, Any]
    custom_fields: list[CustomerCustomFieldValueSchema]
    active_contracts_count: int = 0
    active_licenses_count: Optional[int] = None
    assigned_devices_count: Optional[int] = None
    loaned_devices_count: Optional[int] = None
    created_at: str
    updated_at: str


class PaginatedCustomerListSchema(Schema):
    items: list[CustomerListItemSchema]
    total: int
    page: int
    page_size: int
    total_pages: int


class ContactPersonSchema(Schema):
    id: int
    name: str
    title: str
    phone: str
    email: str
    is_primary: bool
    note: str
    created_at: str


class CustomerInfoSectionSchema(Schema):
    id: int
    title: str
    content: str
    sort_order: int
    updated_by: Optional[str] = None
    updated_at: str


class CustomerActivityLogSchema(Schema):
    id: int
    activity_type: str
    activity_type_display: str
    content: str
    contact_id: Optional[int] = None
    contact_name: Optional[str] = None
    follow_up_date: Optional[datetime.date] = None
    created_by: Optional[str] = None
    is_edited: bool
    attachments_count: int = 0
    created_at: str
    updated_at: str


class PaginatedCustomerActivitySchema(Schema):
    items: list[CustomerActivityLogSchema]
    total: int
    page: int
    page_size: int
    total_pages: int


class CustomerServiceRecordSchema(Schema):
    id: int
    service_no: str
    name: str
    description: str
    service_date: Optional[datetime.date] = None
    completed_at: Optional[datetime.date] = None
    status: str
    status_display: str
    quantity: int
    unit: str
    assigned_to: Optional[str] = None
    created_at: str
    updated_at: str


class CustomerDetailSchema(CustomerListItemSchema):
    ancestors: list[CustomerNodeRefSchema]
    children: list[CustomerNodeRefSchema]
    contacts: list[ContactPersonSchema]
    info_sections: list[CustomerInfoSectionSchema]
    recent_activities: list[CustomerActivityLogSchema]
    services: list[CustomerServiceRecordSchema]
    contracts_summary: list[dict[str, Any]]
    licenses_summary: Optional[list[dict[str, Any]]] = None
    hardware_devices_summary: Optional[list[dict[str, Any]]] = None


class NumericFieldSummarySchema(Schema):
    key: str
    label: str
    populated_count: int
    missing_count: int
    sum: float
    avg: Optional[float] = None
    min: Optional[float] = None
    max: Optional[float] = None


class CustomerGroupStatItemSchema(Schema):
    group_key: str
    group_label: str
    customer_count: int
    metric_field: Optional[str] = None
    metric_populated_count: int = 0
    metric_sum: Optional[float] = None
    metric_avg: Optional[float] = None
    metric_min: Optional[float] = None
    metric_max: Optional[float] = None


class CategoricalDistributionSchema(Schema):
    key: str
    label: str
    type: str
    buckets: list[dict[str, Any]]


class CustomerStatsResponseSchema(Schema):
    total_customers: int
    contract_status_breakdown: dict[str, int]
    numeric_fields_summary: list[NumericFieldSummarySchema]
    categorical_distributions: list[CategoricalDistributionSchema]
    group_by: Optional[str] = None
    metric_field: Optional[str] = None
    groups: list[CustomerGroupStatItemSchema]


# ---------------------------------------------------------------------------
# Pydantic Schemas - Maintenance Contracts (No `amount` financial field!)
# ---------------------------------------------------------------------------


class MaintenanceContractListItemSchema(Schema):
    id: int
    contract_no: str
    name: str
    customer_id: int
    customer_code: str
    customer_name: str
    start_date: Optional[datetime.date] = None
    end_date: Optional[datetime.date] = None
    dynamic_status: str
    status_display: str
    days_remaining: Optional[int] = None
    is_expired: bool
    is_expiring_soon: bool
    is_terminated: bool
    sla_level: str
    approval_status: str
    approval_status_display: str
    note: str
    covered_licenses_count: Optional[int] = None
    covered_devices_count: Optional[int] = None
    created_by: Optional[str] = None
    reviewed_by: Optional[str] = None
    created_at: str
    updated_at: str


class PaginatedContractListSchema(Schema):
    items: list[MaintenanceContractListItemSchema]
    total: int
    page: int
    page_size: int
    total_pages: int


class ContractReplacementLogSchema(Schema):
    id: int
    action_type: str
    action_type_display: str
    old_probe_code: str
    new_probe_code: str
    reason: str
    performed_by: Optional[str] = None
    replaced_at: str


class MaintenanceContractDetailSchema(MaintenanceContractListItemSchema):
    covered_licenses: Optional[list[dict[str, Any]]] = None
    covered_devices: Optional[list[dict[str, Any]]] = None
    replacement_logs: list[ContractReplacementLogSchema]


class ContractStatsResponseSchema(Schema):
    total_contracts: int
    active_count: int
    expiring_within_30_days_count: int
    expiring_within_60_days_count: int
    expired_count: int
    pending_effective_count: int
    terminated_count: int
    pending_approval_count: int
    expiring_soon_contracts: list[MaintenanceContractListItemSchema]


# ---------------------------------------------------------------------------
# Serialization Helpers
# ---------------------------------------------------------------------------


def _serialize_customer_list_item(
    cust: Customer,
    *,
    schema: list[dict[str, Any]],
    today: datetime.date,
    followed_ids: set[int],
    active_lic_map: Optional[dict[int, int]] = None,
    device_count_map: Optional[dict[int, tuple[int, int]]] = None,
) -> dict[str, Any]:
    expiry, bucket_code, status_display = _compute_customer_contract_bucket(cust, today)
    specs = cust.get_custom_specs_display(schema=schema)
    custom_fields_out = [
        {
            "key": sp["key"],
            "label": sp["label"],
            "type": sp["type"],
            "raw_value": sp["raw_value"],
            "display_value": sp["value"],
            "has_value": sp["has_value"],
            "show_in_list": sp["show_in_list"],
        }
        for sp in specs
    ]

    prefetched = getattr(cust, "_prefetched_objects_cache", {})
    if "contracts" in prefetched:
        active_cts_cnt = sum(
            1
            for c in cust.contracts.all()
            if not c.is_terminated
            and c.approval_status == "approved"
            and (c.start_date is None or c.start_date <= today)
            and (c.end_date is None or c.end_date >= today)
        )
    else:
        active_cts_cnt = cust.contracts.filter(
            is_terminated=False,
            approval_status="approved",
        ).filter(
            Q(start_date__isnull=True) | Q(start_date__lte=today),
            Q(end_date__isnull=True) | Q(end_date__gte=today),
        ).count()

    children_cnt = getattr(cust, "children_count_annotated", None)
    if children_cnt is None:
        children_cnt = cust.children.count()

    assigned_devs = None
    loaned_devs = None
    if device_count_map is not None:
        assigned_devs, loaned_devs = device_count_map.get(cust.id, (0, 0))

    return {
        "id": cust.id,
        "code": cust.code,
        "name": cust.name,
        "tax_id": cust.tax_id or "",
        "contact": cust.contact or "",
        "email": cust.email or "",
        "phone": cust.phone or "",
        "address": cust.address or "",
        "note": cust.note or "",
        "parent_id": cust.parent_id,
        "parent_code": cust.parent.code if cust.parent_id and cust.parent else None,
        "parent_name": cust.parent.name if cust.parent_id and cust.parent else None,
        "children_count": children_cnt,
        "is_followed_by_me": cust.id in followed_ids,
        "maintenance_expiry": expiry,
        "contract_status_code": bucket_code,
        "contract_status_display": status_display,
        "custom_values": cust.custom_values or {},
        "custom_fields": custom_fields_out,
        "active_contracts_count": active_cts_cnt,
        "active_licenses_count": active_lic_map.get(cust.id, 0) if active_lic_map is not None else None,
        "assigned_devices_count": assigned_devs,
        "loaned_devices_count": loaned_devs,
        "created_at": format_dt_taipei(cust.created_at) or "",
        "updated_at": format_dt_taipei(cust.updated_at) or "",
    }


def _build_optional_module_maps(customer_ids: list[int], today: datetime.date):
    active_lic_map: Optional[dict[int, int]] = None
    device_count_map: Optional[dict[int, tuple[int, int]]] = None

    if not customer_ids:
        if apps.is_installed("apps.licenses"):
            active_lic_map = {}
        if apps.is_installed("apps.hardware"):
            device_count_map = {}
        return active_lic_map, device_count_map

    if apps.is_installed("apps.licenses"):
        CustomerLicense = apps.get_model("licenses", "CustomerLicense")
        active_lic_map = {}
        lic_rows = (
            CustomerLicense.objects.filter(
                customer_id__in=customer_ids,
                is_disabled=False,
                approval_status="approved",
            )
            .filter(Q(start_date__isnull=True) | Q(start_date__lte=today))
            .filter(
                Q(is_perpetual=True)
                | Q(license_type="perpetual")
                | Q(end_date__isnull=True)
                | Q(end_date__gte=today)
            )
            .values("customer_id")
            .annotate(cnt=Count("id"))
        )
        for row in lic_rows:
            active_lic_map[row["customer_id"]] = row["cnt"]

    if apps.is_installed("apps.hardware"):
        HardwareDevice = apps.get_model("hardware", "HardwareDevice")
        device_count_map = {}
        dev_rows = (
            HardwareDevice.objects.filter(
                customer_id__in=customer_ids,
                is_deleted=False,
            )
            .exclude(status="scrapped")
            .values("customer_id")
            .annotate(
                total_cnt=Count("id"),
                loaned_cnt=Count("id", filter=Q(status="loaned")),
            )
        )
        for row in dev_rows:
            device_count_map[row["customer_id"]] = (row["total_cnt"], row["loaned_cnt"])

    return active_lic_map, device_count_map


def _serialize_contract_item(ct: MaintenanceContract) -> dict[str, Any]:
    days_rem = ct.days_remaining if ct.end_date else None
    cov_lic_cnt = getattr(ct, "cov_lic_cnt", None)
    if cov_lic_cnt is None and apps.is_installed("apps.licenses"):
        cov_lic_cnt = ct.licenses.count()
    cov_dev_cnt = getattr(ct, "cov_dev_cnt", None)
    if cov_dev_cnt is None and apps.is_installed("apps.hardware"):
        cov_dev_cnt = ct.probes.filter(is_deleted=False).count()

    return {
        "id": ct.id,
        "contract_no": ct.contract_no,
        "name": ct.name or "",
        "customer_id": ct.customer_id,
        "customer_code": ct.customer.code,
        "customer_name": ct.customer.name,
        "start_date": ct.start_date,
        "end_date": ct.end_date,
        "dynamic_status": ct.dynamic_status,
        "status_display": ct.status_display,
        "days_remaining": days_rem,
        "is_expired": ct.is_expired,
        "is_expiring_soon": ct.is_expiring_soon,
        "is_terminated": ct.is_terminated,
        "sla_level": ct.sla_level or "",
        "approval_status": ct.approval_status,
        "approval_status_display": ct.get_approval_status_display(),
        "note": ct.note or "",
        "covered_licenses_count": cov_lic_cnt if apps.is_installed("apps.licenses") else None,
        "covered_devices_count": cov_dev_cnt if apps.is_installed("apps.hardware") else None,
        "created_by": ct.created_by.username if ct.created_by_id and ct.created_by else None,
        "reviewed_by": ct.reviewed_by.username if ct.reviewed_by_id and ct.reviewed_by else None,
        "created_at": format_dt_taipei(ct.created_at) or "",
        "updated_at": format_dt_taipei(ct.updated_at) or "",
    }


# ---------------------------------------------------------------------------
# Customers Router (/api/v1/customers/*)
# ---------------------------------------------------------------------------

customers_router = Router(tags=["客戶管理模組 (Customers)"])


@customers_router.get(
    "/custom-fields-schema",
    auth=API_AUTH,
    response=CustomFieldSchemaResponse,
    summary="取得客戶全域自訂欄位結構定義 (Schema)",
    description=(
        "回傳系統設定中定義的所有客戶自訂欄位 (`key`、`label`、`type`、`options`)。\n\n"
        "外部統計腳本或 Antigravity 可先呼叫此端點，確認「分數」、「客戶種類」、「產業別」等自訂欄位對應的 `key`，"
        "再帶入 `/api/v1/customers/` 或 `/api/v1/customers/stats` 進行篩選與加總統計。"
    ),
)
def get_customer_custom_fields_schema(request: HttpRequest):
    require_crm_view_access(request)
    schema = SystemSetting.get_settings().customer_custom_field_schema or []
    fields = [
        {
            "key": str(item.get("key", "")),
            "label": str(item.get("label", item.get("key", ""))),
            "type": str(item.get("type", "text")),
            "options": list(item.get("options") or []),
            "default": item.get("default", ""),
            "required": bool(item.get("required", False)),
            "show_in_list": bool(item.get("show_in_list", False)),
        }
        for item in schema
        if isinstance(item, dict) and item.get("key")
    ]
    return {"count": len(fields), "fields": fields}


@customers_router.get(
    "/stats",
    auth=API_AUTH,
    response=CustomerStatsResponseSchema,
    summary="客戶與自訂欄位動態統計彙總（支援依客戶種類分組、計算分數總和/平均/最大最小值）",
    description=(
        "針對目前帳號權限可見的客戶進行即時統計分析：\n\n"
        "1. **不帶參數直接呼叫**：自動彙總所有數值型 (`number`) 自訂欄位的 `sum / avg / min / max`，以及所有單選/多選/布林自訂欄位的選項分布與維護合約狀態分布。\n"
        "2. **指定分組與加總指標**：例如傳入 `group_by=customer_type&metric_field=score`，即可計算每一種「客戶種類」的客戶數量及「分數」總和、平均、最高與最低分。\n"
        "   - `group_by` 亦支援內建維度：`parent`（依上層經銷商分組）、`contract_status`（依維護合約狀態分組）。\n"
        "3. **支援篩選範圍**：可搭配 `q`、`parent_id` + `include_descendants=true`、`followed_only=true` 先縮小統計母體。"
    ),
)
def get_customer_statistics(
    request: HttpRequest,
    q: Optional[str] = Query(None, description="關鍵字篩選（客戶代號、名稱、統編、聯絡人）"),
    parent_id: Optional[int] = Query(None, description="限定特定上層客戶/經銷商 ID 底下的客戶"),
    include_descendants: bool = Query(False, description="搭配 parent_id 時，是否遞迴包含所有多層下游客戶"),
    followed_only: bool = Query(False, description="僅統計我個人關注的客戶"),
    group_by: Optional[str] = Query(
        None,
        description="分組維度：可填任一自訂欄位 key（例如 customer_type），或內建維度 `parent`、`contract_status`",
    ),
    metric_field: Optional[str] = Query(
        None,
        description="數值統計目標自訂欄位 key（例如 score），搭配 group_by 計算各組總和/平均/最大/最小",
    ),
):
    user = require_crm_view_access(request)
    today = today_taipei()
    schema = SystemSetting.get_settings().customer_custom_field_schema or []
    schema_map = {item.get("key"): item for item in schema if isinstance(item, dict) and item.get("key")}

    qs = filter_customers_for_user(
        user,
        Customer.objects.select_related("parent").prefetch_related("contracts").all(),
    )

    if followed_only:
        qs = qs.filter(followers__user=user).distinct()

    if parent_id is not None:
        if include_descendants:
            parent_obj = Customer.objects.filter(pk=parent_id).first()
            desc_ids = parent_obj.get_descendant_ids() if parent_obj else set()
            qs = qs.filter(pk__in=desc_ids) if desc_ids else qs.none()
        else:
            qs = qs.filter(parent_id=parent_id)

    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(code__icontains=kw)
            | Q(name__icontains=kw)
            | Q(tax_id__icontains=kw)
            | Q(contact__icontains=kw)
        )

    customers = list(qs)
    total_customers = len(customers)

    # 1. 維護合約狀態分布
    contract_breakdown = {"active": 0, "expiring_soon": 0, "expired": 0, "none": 0}
    customer_contract_bucket_map: dict[int, str] = {}
    for c in customers:
        _, bucket, _ = _compute_customer_contract_bucket(c, today)
        contract_breakdown[bucket] = contract_breakdown.get(bucket, 0) + 1
        customer_contract_bucket_map[c.id] = bucket

    # 2. 所有數值型自訂欄位全域摘要 (加上若使用者指定了非 number 標記但實際存數值的 metric_field)
    numeric_keys: list[tuple[str, str]] = [
        (item["key"], item.get("label", item["key"]))
        for item in schema
        if isinstance(item, dict) and item.get("key") and item.get("type") == "number"
    ]
    if metric_field and metric_field not in {k for k, _ in numeric_keys}:
        lbl = schema_map.get(metric_field, {}).get("label", metric_field)
        numeric_keys.append((metric_field, lbl))

    numeric_summaries = []
    for n_key, n_label in numeric_keys:
        vals: list[float] = []
        for c in customers:
            raw = (c.custom_values or {}).get(n_key)
            parsed = _try_parse_float(raw)
            if parsed is not None:
                vals.append(parsed)
        pop_cnt = len(vals)
        total_sum = round(sum(vals), 4) if vals else 0.0
        numeric_summaries.append(
            {
                "key": n_key,
                "label": n_label,
                "populated_count": pop_cnt,
                "missing_count": total_customers - pop_cnt,
                "sum": total_sum,
                "avg": round(total_sum / pop_cnt, 4) if pop_cnt > 0 else None,
                "min": min(vals) if vals else None,
                "max": max(vals) if vals else None,
            }
        )

    # 3. 類別型 (select / multiselect / boolean) 自訂欄位分布
    categorical_distributions = []
    for item in schema:
        if not isinstance(item, dict) or not item.get("key"):
            continue
        f_type = item.get("type", "text")
        if f_type not in ("select", "multiselect", "boolean"):
            continue
        f_key = item["key"]
        f_label = item.get("label", f_key)
        bucket_counts: dict[str, int] = {}
        unfilled = 0
        for c in customers:
            raw = (c.custom_values or {}).get(f_key)
            if raw in (None, "", []):
                unfilled += 1
                continue
            if f_type == "multiselect" and isinstance(raw, list):
                clean_tags = [str(v).strip() for v in raw if str(v).strip()]
                if not clean_tags:
                    unfilled += 1
                for tag in clean_tags:
                    bucket_counts[tag] = bucket_counts.get(tag, 0) + 1
            elif f_type == "boolean":
                b_val = _normalize_bool(raw)
                lbl = "是" if b_val else "否"
                bucket_counts[lbl] = bucket_counts.get(lbl, 0) + 1
            else:
                s_val = str(raw).strip()
                bucket_counts[s_val] = bucket_counts.get(s_val, 0) + 1

        buckets_out = [
            {"value": k, "count": cnt}
            for k, cnt in sorted(bucket_counts.items(), key=lambda x: (-x[1], x[0]))
        ]
        if unfilled > 0:
            buckets_out.append({"value": "(未填寫)", "count": unfilled})

        categorical_distributions.append(
            {
                "key": f_key,
                "label": f_label,
                "type": f_type,
                "buckets": buckets_out,
            }
        )

    # 4. 動態分組統計 (group_by + optional metric_field)
    groups_out: list[dict[str, Any]] = []
    if group_by and group_by.strip():
        gb_key = group_by.strip()
        grouped_Buckets: dict[str, dict[str, Any]] = {}

        def _add_to_group(g_key: str, g_label: str, cust_obj: Customer):
            entry = grouped_Buckets.setdefault(
                g_key,
                {"group_key": g_key, "group_label": g_label, "count": 0, "metrics": []},
            )
            entry["count"] += 1
            if metric_field:
                m_val = _try_parse_float((cust_obj.custom_values or {}).get(metric_field))
                if m_val is not None:
                    entry["metrics"].append(m_val)

        contract_labels = {
            "active": "有效維護合約",
            "expiring_soon": "即將到期 (30天內)",
            "expired": "維護合約已過期",
            "none": "無維護合約",
        }

        for c in customers:
            if gb_key == "parent":
                if c.parent_id and c.parent:
                    _add_to_group(str(c.parent_id), f"{c.parent.code} - {c.parent.name}", c)
                else:
                    _add_to_group("none", "(頂層直客 / 無上層經銷商)", c)
            elif gb_key == "contract_status":
                b_code = customer_contract_bucket_map.get(c.id, "none")
                _add_to_group(b_code, contract_labels.get(b_code, b_code), c)
            else:
                raw_g = (c.custom_values or {}).get(gb_key)
                g_type = schema_map.get(gb_key, {}).get("type", "text")
                if raw_g in (None, "", []):
                    _add_to_group("__empty__", "(未填寫)", c)
                elif isinstance(raw_g, list):
                    tags = [str(x).strip() for x in raw_g if str(x).strip()]
                    if not tags:
                        _add_to_group("__empty__", "(未填寫)", c)
                    for tag in tags:
                        _add_to_group(tag, tag, c)
                elif g_type == "boolean":
                    b_val = _normalize_bool(raw_g)
                    lbl = "是" if b_val else "否"
                    _add_to_group("true" if b_val else "false", lbl, c)
                else:
                    s_val = str(raw_g).strip()
                    _add_to_group(s_val, s_val, c)

        for entry in grouped_Buckets.values():
            m_vals: list[float] = entry["metrics"]
            m_cnt = len(m_vals)
            m_sum = round(sum(m_vals), 4) if m_vals else (0.0 if metric_field else None)
            groups_out.append(
                {
                    "group_key": entry["group_key"],
                    "group_label": entry["group_label"],
                    "customer_count": entry["count"],
                    "metric_field": metric_field or None,
                    "metric_populated_count": m_cnt,
                    "metric_sum": m_sum,
                    "metric_avg": round(sum(m_vals) / m_cnt, 4) if m_cnt > 0 else None,
                    "metric_min": min(m_vals) if m_vals else None,
                    "metric_max": max(m_vals) if m_vals else None,
                }
            )

        if metric_field:
            groups_out.sort(
                key=lambda g: (-(g["metric_sum"] or 0.0), -g["customer_count"], g["group_label"])
            )
        else:
            groups_out.sort(key=lambda g: (-g["customer_count"], g["group_label"]))

    return {
        "total_customers": total_customers,
        "contract_status_breakdown": contract_breakdown,
        "numeric_fields_summary": numeric_summaries,
        "categorical_distributions": categorical_distributions,
        "group_by": group_by,
        "metric_field": metric_field,
        "groups": groups_out,
    }


@customers_router.get(
    "/",
    auth=API_AUTH,
    response=PaginatedCustomerListSchema,
    summary="查詢客戶名冊列表（支援自訂欄位篩選、分數區間比較與動態排序）",
    description=(
        "依帳號權限範圍回傳客戶名冊列表（若帳號為 `followed` 業務隔離視野，自動過濾僅回傳已關注客戶）。\n\n"
        "### 自訂欄位進階查詢用法\n"
        "- **查大分數客戶**：例如 `cf_key=score&cf_min=80&sort_by=-cf:score`（篩選 `score >= 80` 並依分數由高至低排序）。\n"
        "- **查特定客戶種類**：例如 `cf_key=customer_type&cf_value=VIP`，亦支援直接在 Query 帶 `cf_<欄位key>=<值>`（可同時帶多個自訂欄位條件）。\n"
        "- **排序 (`sort_by`)**：支援 `code`、`-code`、`name`、`-name`、`created_at`、`-created_at`、`updated_at`、`-updated_at`，以及自訂欄位 `cf:<key>`（由小到大）或 `-cf:<key>`（由大到小）。"
    ),
)
def list_customers(
    request: HttpRequest,
    q: Optional[str] = Query(None, description="搜尋關鍵字（代號、名稱、統編、聯絡人、Email、電話、備註）"),
    parent_id: Optional[int] = Query(None, description="篩選特定上層客戶/經銷商 ID"),
    include_descendants: bool = Query(False, description="搭配 parent_id 時，是否遞迴包含所有多層下游客戶"),
    top_level_only: bool = Query(False, description="若為 true，僅回傳沒有上層客戶的頂層客戶"),
    followed_only: bool = Query(False, description="若為 true，僅回傳目前帳號已關注的客戶"),
    contract_status: Optional[str] = Query(
        None,
        description="依維護合約狀態篩選：`active` (有效)、`expiring_soon` (30天內到期)、`expired` (已過期)、`none` (無合約)",
    ),
    cf_key: Optional[str] = Query(None, description="目標自訂欄位代碼 (Key)，例如 `score` 或 `customer_type`"),
    cf_value: Optional[str] = Query(None, description="搭配 cf_key 進行自訂欄位文字/選項/布林值比對"),
    cf_min: Optional[float] = Query(None, description="搭配 cf_key 進行數值型自訂欄位下限篩選 (>= cf_min)"),
    cf_max: Optional[float] = Query(None, description="搭配 cf_key 進行數值型自訂欄位上限篩選 (<= cf_max)"),
    sort_by: str = Query(
        "code",
        description="排序欄位：`code`, `-code`, `name`, `-name`, `created_at`, `-created_at`, `cf:<key>`, `-cf:<key>`",
    ),
    page: int = Query(1, ge=1, description="頁碼 (從 1 開始)"),
    page_size: int = Query(50, ge=1, le=200, description="每頁筆數 (預設 50，最大 200)"),
):
    user = require_crm_view_access(request)
    today = today_taipei()
    schema = SystemSetting.get_settings().customer_custom_field_schema or []
    schema_type_map = {
        item.get("key"): item.get("type", "text")
        for item in schema
        if isinstance(item, dict) and item.get("key")
    }

    qs = (
        filter_customers_for_user(user, Customer.objects.all())
        .select_related("parent")
        .prefetch_related("contracts")
        .annotate(children_count_annotated=Count("children", distinct=True))
    )

    if followed_only:
        qs = qs.filter(followers__user=user).distinct()

    if top_level_only:
        qs = qs.filter(parent__isnull=True)
    elif parent_id is not None:
        if include_descendants:
            parent_obj = Customer.objects.filter(pk=parent_id).first()
            desc_ids = parent_obj.get_descendant_ids() if parent_obj else set()
            qs = qs.filter(pk__in=desc_ids) if desc_ids else qs.none()
        else:
            qs = qs.filter(parent_id=parent_id)

    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(code__icontains=kw)
            | Q(name__icontains=kw)
            | Q(tax_id__icontains=kw)
            | Q(contact__icontains=kw)
            | Q(email__icontains=kw)
            | Q(phone__icontains=kw)
            | Q(note__icontains=kw)
        )

    # 收集額外透過 `cf_<key>=<val>` 傳入的動態自訂欄位篩選參數
    reserved_cf_params = {"cf_key", "cf_value", "cf_min", "cf_max"}
    extra_cf_filters: list[tuple[str, str]] = []
    for param_k, param_v in request.GET.items():
        if param_k.startswith("cf_") and param_k not in reserved_cf_params and param_v.strip():
            extra_cf_filters.append((param_k[3:], param_v.strip()))

    needs_python_post_processing = bool(
        contract_status
        or cf_key
        or extra_cf_filters
        or sort_by.startswith("cf:")
        or sort_by.startswith("-cf:")
    )

    valid_sql_sorts = {
        "code",
        "-code",
        "name",
        "-name",
        "created_at",
        "-created_at",
        "updated_at",
        "-updated_at",
    }

    if not needs_python_post_processing:
        order_field = sort_by if sort_by in valid_sql_sorts else "code"
        qs = qs.order_by(order_field, "id")
        page_customers, meta = paginate_queryset(qs, page=page, page_size=page_size)
    else:
        candidates = list(qs.order_by("code", "id"))
        filtered: list[Customer] = []
        target_cf_type = schema_type_map.get(cf_key or "", "text")

        for cust in candidates:
            if contract_status:
                _, bucket, _ = _compute_customer_contract_bucket(cust, today)
                if bucket != contract_status.strip():
                    continue

            c_vals = cust.custom_values or {}

            if cf_key:
                raw_v = c_vals.get(cf_key)
                if cf_value is not None and cf_value != "":
                    if not _match_custom_field_value(raw_v, cf_value, target_cf_type):
                        continue
                if cf_min is not None or cf_max is not None:
                    num_v = _try_parse_float(raw_v)
                    if num_v is None:
                        continue
                    if cf_min is not None and num_v < cf_min:
                        continue
                    if cf_max is not None and num_v > cf_max:
                        continue
                if cf_value is None and cf_min is None and cf_max is None:
                    # 僅指定 cf_key 時，篩選該自訂欄位「有填值」的客戶
                    if raw_v in (None, "", []):
                        continue

            matched_extra = True
            for ext_key, ext_val in extra_cf_filters:
                ext_type = schema_type_map.get(ext_key, "text")
                if not _match_custom_field_value(c_vals.get(ext_key), ext_val, ext_type):
                    matched_extra = False
                    break
            if not matched_extra:
                continue

            filtered.append(cust)

        # Sorting
        if sort_by.startswith("cf:") or sort_by.startswith("-cf:"):
            desc = sort_by.startswith("-cf:")
            sort_cf_key = sort_by[4:] if desc else sort_by[3:]
            with_val = []
            without_val = []
            for cust in filtered:
                raw_v = (cust.custom_values or {}).get(sort_cf_key)
                if raw_v in (None, "", []):
                    without_val.append(cust)
                    continue
                num_v = _try_parse_float(raw_v)
                sort_token = (0, num_v) if num_v is not None else (1, str(raw_v).lower())
                with_val.append((sort_token, cust))
            with_val.sort(key=lambda pair: pair[0], reverse=desc)
            sorted_customers = [pair[1] for pair in with_val] + without_val
        elif sort_by in valid_sql_sorts:
            desc = sort_by.startswith("-")
            attr = sort_by[1:] if desc else sort_by
            sorted_customers = sorted(
                filtered,
                key=lambda c: getattr(c, attr) or "",
                reverse=desc,
            )
        else:
            sorted_customers = filtered

        paged = paginate_sequence(sorted_customers, page=page, page_size=page_size)
        page_customers = paged["items"]
        meta = {
            "total": paged["total"],
            "page": paged["page"],
            "page_size": paged["page_size"],
            "total_pages": paged["total_pages"],
        }

    cust_ids = [c.id for c in page_customers]
    followed_ids = set(
        CustomerFollow.objects.filter(user=user, customer_id__in=cust_ids).values_list(
            "customer_id", flat=True
        )
    )
    active_lic_map, device_count_map = _build_optional_module_maps(cust_ids, today)

    items_out = [
        _serialize_customer_list_item(
            c,
            schema=schema,
            today=today,
            followed_ids=followed_ids,
            active_lic_map=active_lic_map,
            device_count_map=device_count_map,
        )
        for c in page_customers
    ]
    return {
        "items": items_out,
        **meta,
    }


@customers_router.get(
    "/{customer_id}",
    auth=API_AUTH,
    response=CustomerDetailSchema,
    summary="查詢單一客戶完整詳情（含自訂欄位、聯絡人、環境區塊、近期軌跡與關聯資產摘要）",
)
def get_customer_detail(request: HttpRequest, customer_id: int):
    cust = get_object_or_404(
        Customer.objects.select_related("parent")
        .prefetch_related("contracts", "contacts", "info_sections__updated_by", "children")
        .annotate(children_count_annotated=Count("children", distinct=True)),
        pk=customer_id,
    )
    user = require_customer_object_access(request, cust)
    today = today_taipei()
    schema = SystemSetting.get_settings().customer_custom_field_schema or []

    followed_ids = (
        {cust.id}
        if CustomerFollow.objects.filter(user=user, customer=cust).exists()
        else set()
    )
    active_lic_map, device_count_map = _build_optional_module_maps([cust.id], today)

    base_data = _serialize_customer_list_item(
        cust,
        schema=schema,
        today=today,
        followed_ids=followed_ids,
        active_lic_map=active_lic_map,
        device_count_map=device_count_map,
    )

    ancestors = [
        {"id": anc.id, "code": anc.code, "name": anc.name}
        for anc in cust.get_ancestors()
    ]
    children = [
        {"id": ch.id, "code": ch.code, "name": ch.name}
        for ch in sorted(cust.children.all(), key=lambda x: x.code)
    ]
    contacts = [
        {
            "id": cp.id,
            "name": cp.name,
            "title": cp.title or "",
            "phone": cp.phone or "",
            "email": cp.email or "",
            "is_primary": cp.is_primary,
            "note": cp.note or "",
            "created_at": format_dt_taipei(cp.created_at) or "",
        }
        for cp in cust.contacts.all()
    ]
    info_sections = [
        {
            "id": sec.id,
            "title": sec.title,
            "content": sec.content,
            "sort_order": sec.sort_order,
            "updated_by": sec.updated_by.username if sec.updated_by_id and sec.updated_by else None,
            "updated_at": format_dt_taipei(sec.updated_at) or "",
        }
        for sec in cust.info_sections.all()
    ]

    recent_acts_qs = (
        CustomerActivityLog.objects.filter(customer=cust)
        .select_related("contact", "created_by")
        .annotate(att_cnt=Count("attachments"))
        .order_by("-created_at")[:10]
    )
    recent_activities = [
        {
            "id": act.id,
            "activity_type": act.activity_type,
            "activity_type_display": act.get_activity_type_display(),
            "content": act.content,
            "contact_id": act.contact_id,
            "contact_name": act.contact.name if act.contact_id and act.contact else None,
            "follow_up_date": act.follow_up_date,
            "created_by": act.created_by.username if act.created_by_id and act.created_by else None,
            "is_edited": act.is_edited,
            "attachments_count": act.att_cnt,
            "created_at": format_dt_taipei(act.created_at) or "",
            "updated_at": format_dt_taipei(act.updated_at) or "",
        }
        for act in recent_acts_qs
    ]

    services = [
        {
            "id": srv.id,
            "service_no": srv.service_no,
            "name": srv.name,
            "description": srv.description or "",
            "service_date": srv.service_date,
            "completed_at": srv.completed_at,
            "status": srv.status,
            "status_display": srv.get_status_display(),
            "quantity": srv.quantity,
            "unit": srv.unit,
            "assigned_to": srv.assigned_to.username if srv.assigned_to_id and srv.assigned_to else None,
            "created_at": format_dt_taipei(srv.created_at) or "",
            "updated_at": format_dt_taipei(srv.updated_at) or "",
        }
        for srv in CustomerServiceRecord.objects.filter(customer=cust)
        .select_related("assigned_to")
        .order_by("-created_at")
    ]

    contracts_summary = [
        {
            "id": ct.id,
            "contract_no": ct.contract_no,
            "name": ct.name or "",
            "start_date": ct.start_date,
            "end_date": ct.end_date,
            "dynamic_status": ct.dynamic_status,
            "status_display": ct.status_display,
            "sla_level": ct.sla_level or "",
            "approval_status": ct.approval_status,
        }
        for ct in cust.contracts.all()
    ]

    licenses_summary = None
    if apps.is_installed("apps.licenses"):
        CustomerLicense = apps.get_model("licenses", "CustomerLicense")
        licenses_summary = [
            {
                "id": lic.id,
                "license_no": lic.license_no,
                "product_code": lic.product.code,
                "product_name": lic.product.name,
                "license_type": lic.license_type,
                "quantity": lic.quantity,
                "unit": lic.unit,
                "start_date": lic.start_date,
                "end_date": lic.end_date,
                "is_perpetual": lic.is_perpetual,
                "dynamic_status": lic.dynamic_status,
                "status_display": lic.status_display,
                "approval_status": lic.approval_status,
            }
            for lic in CustomerLicense.objects.filter(customer=cust)
            .select_related("product")
            .order_by("-created_at")
        ]

    hardware_devices_summary = None
    if apps.is_installed("apps.hardware"):
        HardwareDevice = apps.get_model("hardware", "HardwareDevice")
        hardware_devices_summary = [
            {
                "id": dev.id,
                "code": dev.code,
                "model_name": dev.model.name if dev.model_id else "",
                "status": dev.status,
                "status_display": dev.get_status_display(),
                "expected_return_at": dev.expected_return_at,
                "is_loan_overdue": dev.is_loan_overdue,
            }
            for dev in HardwareDevice.objects.filter(customer=cust, is_deleted=False)
            .select_related("model")
            .order_by("code")
        ]

    return {
        **base_data,
        "ancestors": ancestors,
        "children": children,
        "contacts": contacts,
        "info_sections": info_sections,
        "recent_activities": recent_activities,
        "services": services,
        "contracts_summary": contracts_summary,
        "licenses_summary": licenses_summary,
        "hardware_devices_summary": hardware_devices_summary,
    }


@customers_router.get(
    "/{customer_id}/contacts",
    auth=API_AUTH,
    response=list[ContactPersonSchema],
    summary="查詢特定客戶的所有聯絡人清單",
)
def list_customer_contacts(request: HttpRequest, customer_id: int):
    cust = get_object_or_404(Customer, pk=customer_id)
    require_customer_object_access(request, cust)
    return [
        {
            "id": cp.id,
            "name": cp.name,
            "title": cp.title or "",
            "phone": cp.phone or "",
            "email": cp.email or "",
            "is_primary": cp.is_primary,
            "note": cp.note or "",
            "created_at": format_dt_taipei(cp.created_at) or "",
        }
        for cp in ContactPerson.objects.filter(customer=cust).order_by("-is_primary", "name")
    ]


@customers_router.get(
    "/{customer_id}/activities",
    auth=API_AUTH,
    response=PaginatedCustomerActivitySchema,
    summary="查詢特定客戶的溝通執行軌跡紀錄（支援類型與關鍵字篩選）",
)
def list_customer_activities(
    request: HttpRequest,
    customer_id: int,
    activity_type: Optional[str] = Query(
        None,
        description="紀錄類型篩選：`meeting`, `call`, `requirement`, `support`, `quotation`, `other`",
    ),
    q: Optional[str] = Query(None, description="內容關鍵字搜尋"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
):
    cust = get_object_or_404(Customer, pk=customer_id)
    require_customer_object_access(request, cust)

    qs = (
        CustomerActivityLog.objects.filter(customer=cust)
        .select_related("contact", "created_by")
        .annotate(att_cnt=Count("attachments"))
        .order_by("-created_at", "-id")
    )
    if activity_type:
        qs = qs.filter(activity_type=activity_type.strip())
    if q and q.strip():
        qs = qs.filter(content__icontains=q.strip())

    rows, meta = paginate_queryset(qs, page=page, page_size=page_size)
    items = [
        {
            "id": act.id,
            "activity_type": act.activity_type,
            "activity_type_display": act.get_activity_type_display(),
            "content": act.content,
            "contact_id": act.contact_id,
            "contact_name": act.contact.name if act.contact_id and act.contact else None,
            "follow_up_date": act.follow_up_date,
            "created_by": act.created_by.username if act.created_by_id and act.created_by else None,
            "is_edited": act.is_edited,
            "attachments_count": act.att_cnt,
            "created_at": format_dt_taipei(act.created_at) or "",
            "updated_at": format_dt_taipei(act.updated_at) or "",
        }
        for act in rows
    ]
    return {"items": items, **meta}


@customers_router.get(
    "/{customer_id}/services",
    auth=API_AUTH,
    response=list[CustomerServiceRecordSchema],
    summary="查詢特定客戶的專業服務單紀錄清單",
)
def list_customer_services(
    request: HttpRequest,
    customer_id: int,
    status: Optional[str] = Query(None, description="執行狀態篩選：`pending`, `in_progress`, `completed`, `cancelled`"),
):
    cust = get_object_or_404(Customer, pk=customer_id)
    require_customer_object_access(request, cust)

    qs = (
        CustomerServiceRecord.objects.filter(customer=cust)
        .select_related("assigned_to")
        .order_by("-created_at", "-id")
    )
    if status:
        qs = qs.filter(status=status.strip())

    return [
        {
            "id": srv.id,
            "service_no": srv.service_no,
            "name": srv.name,
            "description": srv.description or "",
            "service_date": srv.service_date,
            "completed_at": srv.completed_at,
            "status": srv.status,
            "status_display": srv.get_status_display(),
            "quantity": srv.quantity,
            "unit": srv.unit,
            "assigned_to": srv.assigned_to.username if srv.assigned_to_id and srv.assigned_to else None,
            "created_at": format_dt_taipei(srv.created_at) or "",
            "updated_at": format_dt_taipei(srv.updated_at) or "",
        }
        for srv in qs
    ]


# ---------------------------------------------------------------------------
# Maintenance Contracts Router (/api/v1/contracts/*)
# ---------------------------------------------------------------------------

contracts_router = Router(tags=["維護保固合約模組 (Contracts)"])


@contracts_router.get(
    "/stats",
    auth=API_AUTH,
    response=ContractStatsResponseSchema,
    summary="維護合約到期預警與狀態統計（不揭露合約金額）",
)
def get_contract_statistics(
    request: HttpRequest,
    expiring_days: int = Query(30, ge=1, le=365, description="即將到期清單預警天數 (預設 30 天)"),
):
    user = require_crm_view_access(request)
    today = today_taipei()
    in_30 = today + datetime.timedelta(days=30)
    in_60 = today + datetime.timedelta(days=60)
    in_custom = today + datetime.timedelta(days=expiring_days)

    base_qs = filter_by_customer_scope(
        user,
        MaintenanceContract.objects.select_related("customer", "created_by", "reviewed_by").all(),
    )
    approved_active_base = base_qs.filter(approval_status="approved", is_terminated=False)

    expiring_qs = (
        approved_active_base.filter(end_date__gte=today, end_date__lte=in_custom)
        .order_by("end_date", "id")[:50]
    )

    return {
        "total_contracts": base_qs.count(),
        "active_count": approved_active_base.filter(
            Q(start_date__isnull=True) | Q(start_date__lte=today),
            Q(end_date__isnull=True) | Q(end_date__gte=today),
        ).count(),
        "expiring_within_30_days_count": approved_active_base.filter(
            end_date__gte=today, end_date__lte=in_30
        ).count(),
        "expiring_within_60_days_count": approved_active_base.filter(
            end_date__gte=today, end_date__lte=in_60
        ).count(),
        "expired_count": approved_active_base.filter(end_date__lt=today).count(),
        "pending_effective_count": approved_active_base.filter(start_date__gt=today).count(),
        "terminated_count": base_qs.filter(is_terminated=True).count(),
        "pending_approval_count": base_qs.filter(approval_status="pending").count(),
        "expiring_soon_contracts": [_serialize_contract_item(ct) for ct in expiring_qs],
    }


@contracts_router.get(
    "/",
    auth=API_AUTH,
    response=PaginatedContractListSchema,
    summary="查詢維護保固合約列表（支援有效、即將到期天數、已過期篩選，不含合約金額）",
)
def list_contracts(
    request: HttpRequest,
    q: Optional[str] = Query(None, description="搜尋關鍵字（合約編號、名稱、客戶代號/名稱、SLA、備註）"),
    customer_id: Optional[int] = Query(None, description="篩選特定客戶 ID"),
    status: Optional[str] = Query(
        None,
        description="合約狀態篩選：`active` (生效中)、`expiring_soon` (30天內到期)、`expired` (已到期)、`pending` (待生效)、`terminated` (已終止)",
    ),
    expiring_within_days: Optional[int] = Query(
        None, ge=0, le=365, description="篩選 N 天內即將到期之已核准有效合約"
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
        MaintenanceContract.objects.select_related("customer", "created_by", "reviewed_by").all(),
    )

    if customer_id is not None:
        qs = qs.filter(customer_id=customer_id)

    if q and q.strip():
        kw = q.strip()
        qs = qs.filter(
            Q(contract_no__icontains=kw)
            | Q(name__icontains=kw)
            | Q(customer__code__icontains=kw)
            | Q(customer__name__icontains=kw)
            | Q(sla_level__icontains=kw)
            | Q(note__icontains=kw)
        )

    if approval_status in ("approved", "pending", "rejected"):
        qs = qs.filter(approval_status=approval_status)

    if expiring_within_days is not None:
        target_end = today + datetime.timedelta(days=expiring_within_days)
        qs = qs.filter(
            approval_status="approved",
            is_terminated=False,
            end_date__gte=today,
            end_date__lte=target_end,
        )

    if status:
        st = status.strip()
        if st == "terminated":
            qs = qs.filter(is_terminated=True)
        elif st == "pending":
            qs = qs.filter(approval_status="approved", is_terminated=False, start_date__gt=today)
        elif st == "expired":
            qs = qs.filter(approval_status="approved", is_terminated=False, end_date__lt=today)
        elif st == "expiring_soon":
            in_30 = today + datetime.timedelta(days=30)
            qs = qs.filter(
                approval_status="approved",
                is_terminated=False,
                end_date__gte=today,
                end_date__lte=in_30,
            )
        elif st == "active":
            qs = qs.filter(
                approval_status="approved",
                is_terminated=False,
            ).filter(
                Q(start_date__isnull=True) | Q(start_date__lte=today),
                Q(end_date__isnull=True) | Q(end_date__gte=today),
            )

    qs = qs.order_by("-end_date", "-id")
    rows, meta = paginate_queryset(qs, page=page, page_size=page_size)
    return {
        "items": [_serialize_contract_item(ct) for ct in rows],
        **meta,
    }


@contracts_router.get(
    "/{contract_id}",
    auth=API_AUTH,
    response=MaintenanceContractDetailSchema,
    summary="查詢單筆維護保固合約詳情（含涵蓋授權、涵蓋設備與 RMA 換機紀錄，不含合約金額）",
)
def get_contract_detail(request: HttpRequest, contract_id: int):
    ct = get_object_or_404(
        MaintenanceContract.objects.select_related("customer", "created_by", "reviewed_by"),
        pk=contract_id,
    )
    require_customer_object_access(request, ct.customer)

    base_data = _serialize_contract_item(ct)

    covered_licenses = None
    if apps.is_installed("apps.licenses"):
        covered_licenses = [
            {
                "id": lic.id,
                "license_no": lic.license_no,
                "product_code": lic.product.code,
                "product_name": lic.product.name,
                "quantity": lic.quantity,
                "unit": lic.unit,
                "dynamic_status": lic.dynamic_status,
                "status_display": lic.status_display,
            }
            for lic in ct.licenses.select_related("product").all()
        ]

    covered_devices = None
    if apps.is_installed("apps.hardware"):
        covered_devices = [
            {
                "id": dev.id,
                "code": dev.code,
                "model_name": dev.model.name if dev.model_id else "",
                "status": dev.status,
                "status_display": dev.get_status_display(),
            }
            for dev in ct.probes.filter(is_deleted=False).select_related("model").all()
        ]

    replacement_logs = [
        {
            "id": log.id,
            "action_type": log.action_type,
            "action_type_display": log.get_action_type_display(),
            "old_probe_code": log.old_probe_code,
            "new_probe_code": log.new_probe_code or "",
            "reason": log.reason,
            "performed_by": log.performed_by.username if log.performed_by_id and log.performed_by else None,
            "replaced_at": format_dt_taipei(log.replaced_at) or "",
        }
        for log in ct.replacement_logs.select_related("performed_by").all()
    ]

    return {
        **base_data,
        "covered_licenses": covered_licenses,
        "covered_devices": covered_devices,
        "replacement_logs": replacement_logs,
    }


# 模組插拔匯出清單：由 `apps.core.api` 自動探索掛載
API_ROUTERS = [
    ("/customers", customers_router),
    ("/contracts", contracts_router),
]
