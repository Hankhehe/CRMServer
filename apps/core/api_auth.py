"""
API Authentication (OAuth2 Password Bearer + Personal API Token),
Permission Guards, Timezone Formatting (Asia/Taipei), and /auth Endpoints.
"""

from __future__ import annotations

import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from django.apps import apps
from django.contrib.auth import authenticate
from django.http import HttpRequest
from django.utils import timezone
from ninja import Form, Router, Schema
from ninja.errors import HttpError
from ninja.security.base import AuthBase
from ninja.security.http import HttpBearer

from .models import ApiToken, UserProfile
from .permissions import (
    get_user_profile,
    get_user_role,
    is_user_followed_only_scope,
    log_action,
    user_can_access_customer,
    user_can_approve_contracts,
    user_can_approve_hardware,
    user_can_approve_licenses,
    user_can_edit_customers,
    user_can_edit_hardware,
    user_can_edit_hardware_models,
    user_can_edit_licenses,
    user_can_edit_orders,
    user_can_edit_products,
    user_can_manage_system,
    user_can_view_crm,
)

TAIPEI_TZ = ZoneInfo("Asia/Taipei")

OAUTH2_ACCESS_TOKEN_TTL_SECONDS = 8 * 3600  # 8 hours
OAUTH2_REFRESH_TOKEN_TTL_SECONDS = 7 * 24 * 3600  # 7 days


def extract_client_ip(request: HttpRequest) -> Optional[str]:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def format_dt_taipei(dt: Optional[datetime.datetime]) -> Optional[str]:
    """將 datetime 統一轉換為台灣時區 Asia/Taipei (UTC+8) ISO-8601 字串"""
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = dt.replace(tzinfo=TAIPEI_TZ)
    else:
        dt = dt.astimezone(TAIPEI_TZ)
    return dt.isoformat(timespec="seconds")


def today_taipei() -> datetime.date:
    return timezone.now().astimezone(TAIPEI_TZ).date()


def paginate_sequence(items: list[Any], page: int = 1, page_size: int = 50, max_page_size: int = 200) -> dict[str, Any]:
    safe_page = max(int(page or 1), 1)
    safe_size = min(max(int(page_size or 50), 1), max_page_size)
    total = len(items)
    total_pages = max((total + safe_size - 1) // safe_size, 1) if total > 0 else 0
    start = (safe_page - 1) * safe_size
    end = start + safe_size
    return {
        "items": items[start:end],
        "total": total,
        "page": safe_page,
        "page_size": safe_size,
        "total_pages": total_pages,
    }


def paginate_queryset(queryset, page: int = 1, page_size: int = 50, max_page_size: int = 200) -> tuple[list[Any], dict[str, int]]:
    safe_page = max(int(page or 1), 1)
    safe_size = min(max(int(page_size or 50), 1), max_page_size)
    total = queryset.count()
    total_pages = max((total + safe_size - 1) // safe_size, 1) if total > 0 else 0
    start = (safe_page - 1) * safe_size
    end = start + safe_size
    rows = list(queryset[start:end])
    meta = {
        "total": total,
        "page": safe_page,
        "page_size": safe_size,
        "total_pages": total_pages,
    }
    return rows, meta


def _verify_raw_bearer_token(request: HttpRequest, raw_token: str):
    cleaned = (raw_token or "").strip()
    if not cleaned:
        return None

    token_hash = ApiToken.hash_raw_token(cleaned)
    token_obj = (
        ApiToken.objects.select_related("user", "user__profile", "user__profile__role_obj")
        .filter(
            token_hash=token_hash,
            token_type__in=[
                ApiToken.TOKEN_TYPE_PERSONAL,
                ApiToken.TOKEN_TYPE_OAUTH_ACCESS,
            ],
        )
        .first()
    )
    if not token_obj or not token_obj.is_valid_now:
        return None

    now = timezone.now()
    client_ip = extract_client_ip(request)
    # 僅更新 Token 最後使用時間與來源 IP，不寫入 AuditLog 以免高頻 GET 查詢灌爆審計表
    ApiToken.objects.filter(pk=token_obj.pk).update(
        last_used_at=now,
        last_used_ip=client_ip,
    )
    token_obj.last_used_at = now
    token_obj.last_used_ip = client_ip

    request.user = token_obj.user
    request.api_token = token_obj
    return token_obj.user


class OAuth2PasswordBearer(AuthBase):
    """
    OpenAPI 3 OAuth2 Password Flow 驗證器。
    讓 Swagger UI 右上角 Authorize 顯示標準 username / password 與 `ad` scope 勾選登入框。
    """

    openapi_type: str = "oauth2"
    openapi_description: str = (
        "OAuth2 帳號密碼登入驗證：一般輸入走「本機帳號」；"
        "若使用 Active Directory 網域帳號，請勾選下方 `ad` Scope 或直接於帳號輸入 `ad\\帳號`。"
    )
    openapi_flows: dict[str, Any] = {
        "password": {
            "tokenUrl": "/api/v1/auth/token",
            "refreshUrl": "/api/v1/auth/refresh",
            "scopes": {
                "ad": "使用 Active Directory (AD / LDAP) 網域帳號驗證（不勾選則使用本機帳號）",
            },
        }
    }
    header: str = "Authorization"

    def __call__(self, request: HttpRequest) -> Optional[Any]:
        auth_value = request.headers.get(self.header)
        if not auth_value:
            return None
        parts = auth_value.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        return _verify_raw_bearer_token(request, parts[1])


class PersonalApiTokenBearer(HttpBearer):
    """
    HTTP Bearer Token 驗證器。
    供「個人帳號中心 -> API 金鑰管理」產生的個人 API Token（或已換發之 Access Token）直接貼上驗證。
    """

    openapi_description: str = (
        "Bearer Token 驗證：直接貼上於「個人帳號中心 -> API 金鑰管理」簽發的個人 API Token "
        "（格式如 `crm_pat_...`）或已取得的 OAuth2 Access Token。"
    )

    def authenticate(self, request: HttpRequest, token: str) -> Optional[Any]:
        return _verify_raw_bearer_token(request, token)


API_AUTH = [OAuth2PasswordBearer(), PersonalApiTokenBearer()]


# ---------------------------------------------------------------------------
# 權限檢核輔助函式 (供各模組 api.py 呼叫)
# ---------------------------------------------------------------------------


def get_api_user(request: HttpRequest):
    user = getattr(request, "auth", None) or getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        raise HttpError(401, "未通過身分驗證或帳號已停用。")
    return user


def require_crm_view_access(request: HttpRequest):
    user = get_api_user(request)
    if not user_can_view_crm(user):
        raise HttpError(403, "權限不足：您的帳號角色僅限查詢硬體設備資產，無法存取 CRM 客戶、合約或授權資料。")
    return user


def require_customer_object_access(request: HttpRequest, customer):
    user = require_crm_view_access(request)
    if not user_can_access_customer(user, customer):
        raise HttpError(403, "權限不足：您的帳號處於業務隔離視野，僅能存取您已關注的客戶資料。")
    return user


def can_user_reveal_license_key(user) -> bool:
    """僅具備授權編輯、授權簽核覆核或系統管理員權限者，可於單筆授權詳情檢視 license_key"""
    return bool(
        user_can_edit_licenses(user)
        or user_can_approve_licenses(user)
        or user_can_manage_system(user)
    )


def resolve_explicit_account_type(raw_username: str, scope: str = "", explicit_account_type: str = "") -> tuple[str, str]:
    """
    明確區分本機帳號與 AD 帳號（不做隱式 fallback）：
    1. 若 username 以 `ad\\` 或 `ad/` 開頭 -> 剝除前綴並走 AD 驗證
    2. 若 OAuth2 scope 包含 `ad` 或 account_type 明確指定 `ad` -> 走 AD 驗證
    3. 其餘一律走 `local` 本機帳號驗證
    """
    uname = (raw_username or "").strip()
    lower_uname = uname.lower()
    if lower_uname.startswith("ad\\") or lower_uname.startswith("ad/"):
        return uname[3:].strip(), "ad"

    scopes = {s.strip().lower() for s in (scope or "").split() if s.strip()}
    acc_type = (explicit_account_type or "").strip().lower()
    if "ad" in scopes or acc_type == "ad":
        return uname, "ad"

    return uname, "local"


# ---------------------------------------------------------------------------
# Auth Schemas & Endpoints (/api/v1/auth/*)
# ---------------------------------------------------------------------------


class OAuth2TokenResponseSchema(Schema):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    expires_at: str
    refresh_token: str
    refresh_expires_at: str
    scope: str
    account_type: str
    username: str


class RefreshTokenRequestSchema(Schema):
    refresh_token: str


class AuthErrorSchema(Schema):
    detail: str
    error: Optional[str] = None
    error_description: Optional[str] = None


class RevokeTokenResponseSchema(Schema):
    revoked: bool
    token_prefix: str
    detail: str


class CurrentUserTokenMetaSchema(Schema):
    token_type: str
    token_type_display: str
    token_prefix: str
    name: str
    created_at: str
    expires_at: Optional[str] = None


class CurrentUserPermissionsSchema(Schema):
    can_view_crm: bool
    can_edit_customers: bool
    can_edit_licenses: bool
    can_edit_products: bool
    can_edit_hardware: bool
    can_edit_hardware_models: bool
    can_edit_orders: bool
    can_manage_system: bool
    can_approve_licenses: bool
    can_approve_contracts: bool
    can_approve_hardware: bool
    can_reveal_license_key: bool


class CurrentUserProfileSchema(Schema):
    id: int
    username: str
    full_name: str
    email: str
    account_type: str
    role_code: str
    role_display: str
    customer_scope: str
    is_followed_only_scope: bool
    permissions: CurrentUserPermissionsSchema
    token: CurrentUserTokenMetaSchema
    enabled_modules: list[str]


auth_router = Router(tags=["認證與帳號權限 (Auth)"])


def _issue_oauth2_pair_response(user, account_type: str, ip_address: Optional[str], scope_str: str) -> dict[str, Any]:
    ApiToken.cleanup_expired_oauth_tokens()
    refresh_obj, raw_refresh = ApiToken.issue_token(
        user=user,
        token_type=ApiToken.TOKEN_TYPE_OAUTH_REFRESH,
        name=f"OAuth2 Refresh ({account_type.upper()})",
        expires_in_seconds=OAUTH2_REFRESH_TOKEN_TTL_SECONDS,
        account_type=account_type,
        created_by=user,
        ip_address=ip_address,
    )
    access_obj, raw_access = ApiToken.issue_token(
        user=user,
        token_type=ApiToken.TOKEN_TYPE_OAUTH_ACCESS,
        name=f"OAuth2 Access ({account_type.upper()})",
        expires_in_seconds=OAUTH2_ACCESS_TOKEN_TTL_SECONDS,
        account_type=account_type,
        parent_token=refresh_obj,
        created_by=user,
        ip_address=ip_address,
    )
    return {
        "access_token": raw_access,
        "token_type": "bearer",
        "expires_in": OAUTH2_ACCESS_TOKEN_TTL_SECONDS,
        "expires_at": format_dt_taipei(access_obj.expires_at) or "",
        "refresh_token": raw_refresh,
        "refresh_expires_at": format_dt_taipei(refresh_obj.expires_at) or "",
        "scope": scope_str,
        "account_type": account_type,
        "username": user.username,
    }


def _exchange_refresh_token(request: HttpRequest, raw_refresh_token: str) -> tuple[int, dict[str, Any]]:
    ip_addr = extract_client_ip(request)
    token_hash = ApiToken.hash_raw_token((raw_refresh_token or "").strip())
    refresh_obj = (
        ApiToken.objects.select_related("user")
        .filter(token_hash=token_hash, token_type=ApiToken.TOKEN_TYPE_OAUTH_REFRESH)
        .first()
    )
    if not refresh_obj or not refresh_obj.is_valid_now:
        log_action(
            user=refresh_obj.user if refresh_obj else None,
            action="API OAuth2 Refresh Token 換發失敗",
            target_type="ApiToken",
            target_identifier=refresh_obj.token_prefix if refresh_obj else "invalid_refresh_token",
            detail="Refresh Token 無效、已撤銷、已過期或所屬帳號已停用",
            ip_address=ip_addr,
        )
        return 401, {
            "detail": "Refresh Token 無效、已撤銷或已過期，請重新驗證帳號密碼。",
            "error": "invalid_grant",
            "error_description": "Invalid or expired refresh token.",
        }

    now = timezone.now()
    refresh_obj.last_used_at = now
    refresh_obj.last_used_ip = ip_addr
    refresh_obj.save(update_fields=["last_used_at", "last_used_ip"])

    access_obj, raw_access = ApiToken.issue_token(
        user=refresh_obj.user,
        token_type=ApiToken.TOKEN_TYPE_OAUTH_ACCESS,
        name=f"OAuth2 Access (Refreshed / {refresh_obj.account_type.upper()})",
        expires_in_seconds=OAUTH2_ACCESS_TOKEN_TTL_SECONDS,
        account_type=refresh_obj.account_type,
        parent_token=refresh_obj,
        created_by=refresh_obj.user,
        ip_address=ip_addr,
    )
    log_action(
        user=refresh_obj.user,
        action="換發 OAuth2 API Token",
        target_type="ApiToken",
        target_identifier=access_obj.token_prefix,
        detail=f"由 Refresh Token ({refresh_obj.token_prefix}) 換發新 Access Token，效期 8 小時",
        ip_address=ip_addr,
    )
    scope_str = "ad" if refresh_obj.account_type == "ad" else "local"
    return 200, {
        "access_token": raw_access,
        "token_type": "bearer",
        "expires_in": OAUTH2_ACCESS_TOKEN_TTL_SECONDS,
        "expires_at": format_dt_taipei(access_obj.expires_at) or "",
        "refresh_token": raw_refresh_token.strip(),
        "refresh_expires_at": format_dt_taipei(refresh_obj.expires_at) or "",
        "scope": scope_str,
        "account_type": refresh_obj.account_type,
        "username": refresh_obj.user.username,
    }


@auth_router.post(
    "/token",
    auth=None,
    response={200: OAuth2TokenResponseSchema, 400: AuthErrorSchema, 401: AuthErrorSchema},
    summary="OAuth2 帳號密碼換取 Bearer Token (支援本機與 AD 帳號)",
    description=(
        "標準 OAuth2 Password Flow 端點（支援 Swagger UI 右上角 `Authorize` 直接登入）。\n\n"
        "- **本機帳號**：直接輸入 `username` 與 `password`（不勾選 `ad` scope）。\n"
        "- **AD 網域帳號**：請於 `username` 輸入 `ad\\您的AD帳號`，或勾選 `ad` scope（或傳入 `account_type=ad`）。\n"
        "- 亦支援 `grant_type=refresh_token` 搭配 `refresh_token` 參數換發新 Access Token。"
    ),
)
def issue_oauth2_token(
    request: HttpRequest,
    grant_type: Form[str] = "password",
    username: Form[str] = "",
    password: Form[str] = "",
    scope: Form[str] = "",
    account_type: Form[str] = "",
    refresh_token: Form[str] = "",
):
    ip_addr = extract_client_ip(request)
    gt = (grant_type or "password").strip().lower()

    if gt == "refresh_token":
        if not refresh_token:
            return 400, {
                "detail": "使用 refresh_token 模式時必須提供 refresh_token 參數。",
                "error": "invalid_request",
                "error_description": "Missing refresh_token.",
            }
        return _exchange_refresh_token(request, refresh_token)

    if gt != "password":
        return 400, {
            "detail": f"不支援的 grant_type: {grant_type}（支援 password 或 refresh_token）。",
            "error": "unsupported_grant_type",
            "error_description": "Supported grant_types: password, refresh_token.",
        }

    if not username or not password:
        return 400, {
            "detail": "請提供 username 與 password。",
            "error": "invalid_request",
            "error_description": "Username and password are required.",
        }

    clean_username, resolved_account_type = resolve_explicit_account_type(
        raw_username=username,
        scope=scope,
        explicit_account_type=account_type,
    )

    user = authenticate(
        request,
        username=clean_username,
        password=password,
        account_type=resolved_account_type,
    )
    if user is None or not user.is_active:
        log_action(
            user=None,
            action="API OAuth2 登入驗證失敗",
            target_type="ApiToken",
            target_identifier=f"{resolved_account_type}:{clean_username}",
            detail=f"驗證模式: {resolved_account_type}，帳號密碼不符或帳號已停用",
            ip_address=ip_addr,
        )
        hint = (
            "（目前為本機帳號驗證；若您使用 AD 帳號，請輸入 ad\\帳號 或勾選 ad scope）"
            if resolved_account_type == "local"
            else "（目前為 AD 網域驗證；若您使用本機帳號，請取消勾選 ad scope 並移除 ad\\ 前綴）"
        )
        return 401, {
            "detail": f"帳號或密碼錯誤，或帳號未啟用 {hint}",
            "error": "invalid_grant",
            "error_description": "Invalid credentials or inactive account.",
        }

    scope_str = "ad" if resolved_account_type == "ad" else "local"
    payload = _issue_oauth2_pair_response(
        user=user,
        account_type=resolved_account_type,
        ip_address=ip_addr,
        scope_str=scope_str,
    )
    log_action(
        user=user,
        action="簽發 OAuth2 API Token",
        target_type="ApiToken",
        target_identifier=payload["access_token"][:16],
        detail=f"驗證模式: {resolved_account_type}，Access Token 效期 8 小時",
        ip_address=ip_addr,
    )
    return 200, payload


@auth_router.post(
    "/refresh",
    auth=None,
    response={200: OAuth2TokenResponseSchema, 401: AuthErrorSchema},
    summary="使用 Refresh Token 換發新的 OAuth2 Access Token",
)
def refresh_oauth2_token(request: HttpRequest, body: RefreshTokenRequestSchema):
    return _exchange_refresh_token(request, body.refresh_token)


@auth_router.post(
    "/revoke",
    auth=API_AUTH,
    response=RevokeTokenResponseSchema,
    summary="撤銷目前正在使用的 API Token",
)
def revoke_current_token(request: HttpRequest):
    user = get_api_user(request)
    token_obj: ApiToken = request.api_token
    ip_addr = extract_client_ip(request)
    prefix = token_obj.token_prefix
    if token_obj.parent_token_id:
        token_obj.parent_token.revoke()
    token_obj.revoke()
    log_action(
        user=user,
        action="透過 API 撤銷自身 Token",
        target_type="ApiToken",
        target_identifier=prefix,
        detail=f"類型: {token_obj.get_token_type_display()}",
        ip_address=ip_addr,
    )
    return {
        "revoked": True,
        "token_prefix": prefix,
        "detail": "此 API Token 已成功撤銷失效。",
    }


@auth_router.get(
    "/me",
    auth=API_AUTH,
    response=CurrentUserProfileSchema,
    summary="查詢目前 Token 所屬帳號資訊、角色權限與已啟用模組",
)
def get_current_user_info(request: HttpRequest):
    user = get_api_user(request)
    profile = get_user_profile(user)
    token_obj: ApiToken = request.api_token

    is_ad = bool(
        (profile and profile.distinguished_name)
        or user.username.endswith("_ad")
        or token_obj.account_type == "ad"
    )
    role_code = "superuser" if user.is_superuser else (profile.role if profile else UserProfile.ROLE_VIEW)
    if profile and profile.role_obj:
        role_code = profile.role_obj.code

    followed_only = is_user_followed_only_scope(user)
    customer_scope = UserProfile.SCOPE_FOLLOWED if followed_only else UserProfile.SCOPE_ALL

    enabled_modules = [
        app_cfg.label
        for app_cfg in apps.get_app_configs()
        if app_cfg.name.startswith("apps.")
    ]

    full_name = f"{user.last_name}{user.first_name}".strip() or user.get_full_name().strip() or user.username

    return {
        "id": user.id,
        "username": user.username,
        "full_name": full_name,
        "email": user.email or "",
        "account_type": "ad" if is_ad else "local",
        "role_code": role_code,
        "role_display": get_user_role(user),
        "customer_scope": customer_scope,
        "is_followed_only_scope": followed_only,
        "permissions": {
            "can_view_crm": user_can_view_crm(user),
            "can_edit_customers": user_can_edit_customers(user),
            "can_edit_licenses": user_can_edit_licenses(user),
            "can_edit_products": user_can_edit_products(user),
            "can_edit_hardware": user_can_edit_hardware(user),
            "can_edit_hardware_models": user_can_edit_hardware_models(user),
            "can_edit_orders": user_can_edit_orders(user),
            "can_manage_system": user_can_manage_system(user),
            "can_approve_licenses": user_can_approve_licenses(user),
            "can_approve_contracts": user_can_approve_contracts(user),
            "can_approve_hardware": user_can_approve_hardware(user),
            "can_reveal_license_key": can_user_reveal_license_key(user),
        },
        "token": {
            "token_type": token_obj.token_type,
            "token_type_display": token_obj.get_token_type_display(),
            "token_prefix": token_obj.token_prefix,
            "name": token_obj.name,
            "created_at": format_dt_taipei(token_obj.created_at) or "",
            "expires_at": format_dt_taipei(token_obj.expires_at),
        },
        "enabled_modules": enabled_modules,
    }
