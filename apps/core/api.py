"""
CRMServer Central Modular REST API Engine (Django Ninja).
Automatically discovers and mounts `API_ROUTERS` from every installed app in `INSTALLED_APPS`,
allowing modules (e.g. customers, hardware, licenses, or future modules) to be added or removed
cleanly without breaking the central API gateway or Swagger documentation.
"""

from __future__ import annotations

import datetime
from importlib import import_module
import logging
from typing import Any, Optional

from django.apps import apps
from django.db.models import Count, Q
from django.http import HttpRequest
from ninja import NinjaAPI, Router, Schema

from .api_auth import (
    API_AUTH,
    auth_router,
    format_dt_taipei as filter_dt,
    get_api_user,
    today_taipei,
)
from .permissions import (
    filter_by_customer_scope,
    filter_customers_for_user,
    is_user_followed_only_scope,
    user_can_view_crm,
)
from .versioning import get_app_version

logger = logging.getLogger(__name__)


class SystemOverviewModuleStatsSchema(Schema):
    generated_at: str
    timezone: str = "Asia/Taipei"
    enabled_modules: list[str]
    can_view_crm: bool
    customer_scope: str
    customers: Optional[dict[str, Any]] = None
    contracts: Optional[dict[str, Any]] = None
    licenses: Optional[dict[str, Any]] = None
    hardware: Optional[dict[str, Any]] = None


overview_router = Router(tags=["系統總覽統計 (Overview)"])


@overview_router.get(
    "/overview",
    auth=API_AUTH,
    response=SystemOverviewModuleStatsSchema,
    summary="跨模組系統總覽摘要（自動依已安裝模組與帳號權限範圍聚合）",
    description=(
        "回傳目前帳號權限可見的跨模組關鍵統計指標（客戶數、有效/即將到期維護合約、有效/即將到期軟體授權、硬體設備各狀態與逾期未還借測數）。\n\n"
        "- 若帳號為 `hw_viewer`（僅硬體查詢權限），僅回傳 `hardware` 區塊，`customers / contracts / licenses` 為 `null`。\n"
        "- 若未來系統移除任一模組，該模組區塊自動降級為 `null`，不產生跨模組耦合錯誤。"
    ),
)
def get_system_overview(request: HttpRequest):
    from django.utils import timezone

    user = get_api_user(request)
    today = today_taipei()
    in_30_days = today + datetime.timedelta(days=30)
    can_crm = user_can_view_crm(user)
    followed_only = is_user_followed_only_scope(user)

    enabled_modules = [
        cfg.label for cfg in apps.get_app_configs() if cfg.name.startswith("apps.")
    ]

    customers_summary = None
    contracts_summary = None
    licenses_summary = None
    hardware_summary = None

    if can_crm and apps.is_installed("apps.customers"):
        Customer = apps.get_model("customers", "Customer")
        MaintenanceContract = apps.get_model("customers", "MaintenanceContract")

        visible_customers = filter_customers_for_user(user, Customer.objects.all())
        customers_summary = {
            "total_customers": visible_customers.count(),
            "top_level_customers": visible_customers.filter(parent__isnull=True).count(),
            "sub_customers": visible_customers.filter(parent__isnull=False).count(),
        }

        visible_contracts = filter_by_customer_scope(user, MaintenanceContract.objects.all())
        approved_contracts = visible_contracts.filter(
            approval_status="approved",
            is_terminated=False,
        )
        contracts_summary = {
            "total": visible_contracts.count(),
            "active": approved_contracts.filter(
                Q(start_date__isnull=True) | Q(start_date__lte=today),
                Q(end_date__isnull=True) | Q(end_date__gte=today),
            ).count(),
            "expiring_within_30_days": approved_contracts.filter(
                end_date__gte=today,
                end_date__lte=in_30_days,
            ).count(),
            "expired": approved_contracts.filter(end_date__lt=today).count(),
            "terminated": visible_contracts.filter(is_terminated=True).count(),
            "pending_approval": visible_contracts.filter(approval_status="pending").count(),
        }

    if can_crm and apps.is_installed("apps.licenses"):
        CustomerLicense = apps.get_model("licenses", "CustomerLicense")
        Product = apps.get_model("licenses", "Product")

        visible_licenses = filter_by_customer_scope(user, CustomerLicense.objects.all())
        approved_lics = visible_licenses.filter(
            approval_status="approved",
            is_disabled=False,
        )
        licenses_summary = {
            "active_products": Product.objects.filter(is_active=True).count(),
            "total_licenses": visible_licenses.count(),
            "active_licenses": approved_lics.filter(
                Q(start_date__isnull=True) | Q(start_date__lte=today)
            )
            .filter(
                Q(is_perpetual=True)
                | Q(license_type="perpetual")
                | Q(end_date__isnull=True)
                | Q(end_date__gte=today)
            )
            .count(),
            "expiring_within_30_days": approved_lics.filter(
                is_perpetual=False,
                end_date__gte=today,
                end_date__lte=in_30_days,
            )
            .exclude(license_type="perpetual")
            .count(),
            "expired_licenses": approved_lics.filter(
                is_perpetual=False,
                end_date__lt=today,
            )
            .exclude(license_type="perpetual")
            .count(),
            "pending_approval": visible_licenses.filter(approval_status="pending").count(),
        }

    if apps.is_installed("apps.hardware"):
        HardwareDevice = apps.get_model("hardware", "HardwareDevice")
        base_devices = HardwareDevice.objects.filter(is_deleted=False)
        agg = base_devices.aggregate(
            total=Count("id"),
            available=Count("id", filter=Q(status="available")),
            shipped=Count("id", filter=Q(status="shipped")),
            loaned=Count("id", filter=Q(status="loaned")),
            pending_outbound=Count(
                "id", filter=Q(status__in=["pending_ship", "pending_loan"])
            ),
            scrapped=Count("id", filter=Q(status="scrapped")),
        )
        overdue_loans = base_devices.filter(
            status="loaned",
            expected_return_at__isnull=False,
            expected_return_at__lt=today,
        ).count()
        hardware_summary = {
            **agg,
            "overdue_loaned": overdue_loans,
        }

    return {
        "generated_at": filter_dt(timezone.now()) or "",
        "timezone": "Asia/Taipei",
        "enabled_modules": enabled_modules,
        "can_view_crm": can_crm,
        "customer_scope": "followed" if followed_only else "all",
        "customers": customers_summary,
        "contracts": contracts_summary,
        "licenses": licenses_summary,
        "hardware": hardware_summary,
    }


def build_crm_api() -> NinjaAPI:
    api = NinjaAPI(
        title="CRM Server REST API",
        version=get_app_version(),
        urls_namespace="api-v1",
        docs_url="/docs",
        openapi_url="/openapi.json",
        description=(
            "CRM & 資產管理系統模組化查詢與統計 API 服務（時區統一採用 `Asia/Taipei` UTC+8）。\n\n"
            "### 驗證方式（點擊右上角 `Authorize`）\n"
            "1. **OAuth2 Password Flow**：直接輸入系統帳號密碼換取 8 小時效期之 Bearer Token"
            "（一般輸入為本機帳號；**AD 網域帳號**請勾選 `ad` Scope 或輸入 `ad\\帳號`）。\n"
            "2. **個人 API Token (PersonalApiTokenBearer)**：可於系統「個人帳號中心 -> API 金鑰管理」簽發金鑰並直接貼上使用。\n\n"
            "### 權限與資料視野\n"
            "- 所有端點皆依登入帳號之系統角色 (`Role` / `UserProfile`) 與客戶資料視野 (`customer_scope`: 全域可見 / 僅限已關注客戶) 自動過濾。\n"
            "- 各功能模組（客戶管理、維護合約、軟體授權、硬體設備 Probe）採獨立插拔式路由掛載。"
        ),
    )

    # 1. 核心認證與跨模組總覽路由
    api.add_router("/auth", auth_router)
    api.add_router("", overview_router)

    # 2. 自動探索並掛載 INSTALLED_APPS 中各業務模組的 `api.py` (API_ROUTERS)
    for app_config in apps.get_app_configs():
        if not app_config.name.startswith("apps.") or app_config.name == "apps.core":
            continue
        module_path = f"{app_config.name}.api"
        try:
            mod = import_module(module_path)
        except ModuleNotFoundError as exc:
            # 僅當該 App 尚未實作 api.py 時靜默略過；若 api.py 內部有語法或匯入錯誤則正常拋出以便偵錯
            if exc.name == module_path:
                continue
            raise

        routers = getattr(mod, "API_ROUTERS", None)
        if routers:
            for prefix, router in routers:
                api.add_router(prefix, router)

        register_fn = getattr(mod, "register_api_routers", None)
        if callable(register_fn):
            register_fn(api)

    return api


api_v1 = build_crm_api()
