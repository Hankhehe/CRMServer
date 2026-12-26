import datetime
import json
import time
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase

from apps.core.api import build_crm_api
from apps.core.api_auth import today_taipei
from apps.core.models import ApiToken, AuditLog, Role, SystemSetting, UserProfile
from apps.customers.models import (
    ContactPerson,
    Customer,
    CustomerActivityLog,
    CustomerFollow,
    CustomerInfoSection,
    CustomerServiceRecord,
    MaintenanceContract,
)
from apps.hardware.models import HardwareDevice, HardwareModel, Supplier
from apps.licenses.models import CustomerLicense, Product

User = get_user_model()


class ModularRestApiServiceTests(TestCase):
    def setUp(self):
        Role.ensure_system_roles()
        self.client = Client()
        self.today = today_taipei()

        # 設定客戶全域自訂欄位 Schema (分數 number + 客戶種類 select + 標籤 multiselect)
        sys_setting = SystemSetting.get_settings()
        sys_setting.customer_custom_field_schema = [
            {
                "key": "score",
                "label": "客戶分數",
                "type": "number",
                "options": [],
                "default": 0,
                "required": False,
                "show_in_list": True,
            },
            {
                "key": "customer_type",
                "label": "客戶種類",
                "type": "select",
                "options": ["金融", "製造", "政府"],
                "default": "",
                "required": False,
                "show_in_list": True,
            },
            {
                "key": "tags",
                "label": "重點標籤",
                "type": "multiselect",
                "options": ["VIP", "POC", "高潛力"],
                "default": [],
                "required": False,
                "show_in_list": False,
            },
        ]
        sys_setting.idle_timeout_minutes = 10
        sys_setting.save()

        # 建立不同角色之測試帳號
        self.admin_user = self._create_user_with_role("api_admin", "Pass1234!", "all_admin", scope="all")
        self.viewer_user = self._create_user_with_role("api_viewer", "Pass1234!", "view", scope="all")
        self.sales_user = self._create_user_with_role("api_sales", "Pass1234!", "sales_rep", scope="followed")
        self.hw_user = self._create_user_with_role("api_hw", "Pass1234!", "hw_viewer", scope="all")
        self.lic_user = self._create_user_with_role("api_lic", "Pass1234!", "license_admin", scope="all")

        # 建立客戶資料 (含上層經銷商與下層客戶、不同分數與種類)
        self.cust_a = Customer.objects.create(
            code="CUST-A",
            name="富邦測試金控",
            tax_id="11112222",
            contact="王經理",
            custom_values={"score": 95, "customer_type": "金融", "tags": ["VIP", "高潛力"]},
        )
        self.cust_b = Customer.objects.create(
            code="CUST-B",
            name="台積測試製造",
            tax_id="33334444",
            contact="林處長",
            parent=self.cust_a,
            custom_values={"score": "85", "customer_type": "製造", "tags": ["VIP"]},
        )
        self.cust_c = Customer.objects.create(
            code="CUST-C",
            name="一般小型企業",
            tax_id="55556666",
            contact="陳先生",
            custom_values={"score": 40, "customer_type": "金融", "tags": ["POC"]},
        )

        # 業務僅關注 CUST-A
        CustomerFollow.objects.create(customer=self.cust_a, user=self.sales_user)

        ContactPerson.objects.create(
            customer=self.cust_a,
            name="王經理",
            title="資安部經理",
            phone="02-12345678",
            email="wang@example.com",
            is_primary=True,
        )
        CustomerInfoSection.objects.create(
            customer=self.cust_a,
            title="機房架構",
            content="雙核心 HA 部署",
            sort_order=1,
            updated_by=self.admin_user,
        )
        CustomerActivityLog.objects.create(
            customer=self.cust_a,
            activity_type=CustomerActivityLog.TYPE_MEETING,
            content="年度續約會議討論",
            created_by=self.admin_user,
        )
        CustomerServiceRecord.objects.create(
            customer=self.cust_a,
            name="駐點健康檢查",
            amount=Decimal("150000"),
            status=CustomerServiceRecord.STATUS_IN_PROGRESS,
        )

        # 維護合約 (含敏感金額 amount，API 不得洩漏)
        self.contract_a = MaintenanceContract.objects.create(
            customer=self.cust_a,
            contract_no="W-20261226-0001",
            name="富邦年度白金保固",
            start_date=self.today - datetime.timedelta(days=30),
            end_date=self.today + datetime.timedelta(days=15),  # 30天內即將到期
            amount=Decimal("880000"),
            sla_level="7x24x4",
            approval_status="approved",
        )
        self.contract_b = MaintenanceContract.objects.create(
            customer=self.cust_b,
            contract_no="W-20261226-0002",
            name="台積過期保固",
            start_date=self.today - datetime.timedelta(days=400),
            end_date=self.today - datetime.timedelta(days=10),  # 已過期
            amount=Decimal("500000"),
            sla_level="5x8",
            approval_status="approved",
        )

        # 軟體產品與授權 (含敏感啟動金鑰 license_key)
        self.product = Product.objects.create(
            code="FLOW-PRO",
            name="Flow Inspector Pro",
            category="核心軟體",
            default_unit="節點",
            custom_field_schema=[{"key": "ha_mode", "label": "HA 模式", "type": "text"}],
        )
        self.license_a = CustomerLicense.objects.create(
            customer=self.cust_a,
            product=self.product,
            license_no="L-20261226-0001",
            license_type=CustomerLicense.TYPE_SUBSCRIPTION,
            quantity=50,
            unit="節點",
            start_date=self.today - datetime.timedelta(days=20),
            end_date=self.today + datetime.timedelta(days=20),
            license_key="SECRET-LICENSE-KEY-AAAA-9999",
            custom_values={"ha_mode": "Active-Active"},
            approval_status="approved",
        )
        self.license_b = CustomerLicense.objects.create(
            customer=self.cust_b,
            product=self.product,
            license_no="L-20261226-0002",
            license_type=CustomerLicense.TYPE_PERPETUAL,
            is_perpetual=True,
            quantity=100,
            unit="節點",
            license_key="SECRET-LICENSE-KEY-BBBB-8888",
            approval_status="approved",
        )

        # 硬體設備 Probe (含庫存、已出貨、借測未逾期、借測已逾期)
        self.supplier = Supplier.objects.create(name="原廠硬體商", contact="張業務")
        self.hw_model = HardwareModel.objects.create(
            model_code="PRB-10G",
            name="Probe 10G Enterprise",
            port_count=8,
            cpu="Xeon Silver",
            memory="64GB",
            hdd="2TB NVMe",
            supplier=self.supplier,
        )
        self.probe_avail = HardwareDevice.objects.create(
            code="SN-AVAIL-01",
            model=self.hw_model,
            status=HardwareDevice.STATUS_AVAILABLE,
        )
        self.probe_overdue_a = HardwareDevice.objects.create(
            code="SN-LOAN-OVERDUE-A1",
            model=self.hw_model,
            customer=self.cust_a,
            status=HardwareDevice.STATUS_LOANED,
            expected_return_at=self.today - datetime.timedelta(days=7),
            note="POC 借測逾期未還",
        )
        self.probe_loan_b = HardwareDevice.objects.create(
            code="SN-LOAN-ACTIVE-B1",
            model=self.hw_model,
            customer=self.cust_b,
            status=HardwareDevice.STATUS_LOANED,
            expected_return_at=self.today + datetime.timedelta(days=14),
            note="二期借測中",
        )

    def _create_user_with_role(self, username: str, password: str, role_code: str, scope: str) -> User:
        user = User.objects.create_user(username=username, password=password, email=f"{username}@example.com")
        role_obj = Role.objects.get(code=role_code)
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.role = role_code
        profile.role_obj = role_obj
        profile.customer_scope = scope
        profile.apply_role_defaults()
        profile.save()
        return user

    def _auth_header(self, raw_token: str) -> dict:
        return {"HTTP_AUTHORIZATION": f"Bearer {raw_token}"}

    def _issue_pat(self, user: User, name: str = "Test PAT") -> str:
        _, raw = ApiToken.issue_token(user=user, name=name)
        return raw

    # -----------------------------------------------------------------------
    # 1. Swagger UI & OpenAPI 3 Schema
    # -----------------------------------------------------------------------

    def test_swagger_docs_and_openapi_schema_accessible_without_token_while_data_protected(self):
        docs_res = self.client.get("/api/v1/docs")
        self.assertEqual(docs_res.status_code, 200)
        self.assertIn("Swagger", docs_res.content.decode("utf-8"))

        schema_res = self.client.get("/api/v1/openapi.json")
        self.assertEqual(schema_res.status_code, 200)
        schema = schema_res.json()
        schemes = schema["components"]["securitySchemes"]
        self.assertIn("OAuth2PasswordBearer", schemes)
        self.assertIn("PersonalApiTokenBearer", schemes)
        self.assertEqual(
            schemes["OAuth2PasswordBearer"]["flows"]["password"]["tokenUrl"],
            "/api/v1/auth/token",
        )
        self.assertIn("ad", schemes["OAuth2PasswordBearer"]["flows"]["password"]["scopes"])

        # 未帶 Token 呼叫資料端點必須回傳 401
        for protected_url in (
            "/api/v1/customers/",
            "/api/v1/customers/stats",
            "/api/v1/contracts/",
            "/api/v1/hardware/devices",
            "/api/v1/hardware/stats/unreturned-probes",
            "/api/v1/licenses/",
            "/api/v1/overview",
        ):
            res = self.client.get(protected_url)
            self.assertEqual(res.status_code, 401, f"Expected 401 for {protected_url}")

    # -----------------------------------------------------------------------
    # 2. OAuth2 Password Flow (Local vs AD explicit distinction), Refresh, Revoke
    # -----------------------------------------------------------------------

    def test_oauth2_local_vs_ad_explicit_distinction_refresh_and_revoke(self):
        # (A) 本機帳號正常登入
        res = self.client.post(
            "/api/v1/auth/token",
            data={"grant_type": "password", "username": "api_viewer", "password": "Pass1234!"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["scope"], "local")
        self.assertEqual(data["account_type"], "local")
        access_token = data["access_token"]
        refresh_token = data["refresh_token"]

        # (B) 本機帳號若勾選 scope=ad 或加 ad\ 前綴，絕不可隱式 fallback 回本機帳號
        res_wrong_ad_scope = self.client.post(
            "/api/v1/auth/token",
            data={
                "grant_type": "password",
                "username": "api_viewer",
                "password": "Pass1234!",
                "scope": "ad",
            },
        )
        self.assertEqual(res_wrong_ad_scope.status_code, 401)

        res_wrong_ad_prefix = self.client.post(
            "/api/v1/auth/token",
            data={
                "grant_type": "password",
                "username": r"ad\api_viewer",
                "password": "Pass1234!",
            },
        )
        self.assertEqual(res_wrong_ad_prefix.status_code, 401)

        # (C) 模擬 AD 帳號以 ad\ 前綴登入，確認精準傳遞 account_type='ad'
        ad_user = self._create_user_with_role("hank_ad", "UnusedLocal!", "view", scope="all")
        with patch("apps.core.backends.ActiveDirectoryBackend.authenticate", return_value=ad_user) as mock_ad:
            res_ad = self.client.post(
                "/api/v1/auth/token",
                data={
                    "grant_type": "password",
                    "username": r"ad\hank",
                    "password": "DomainSecret!",
                },
            )
            self.assertEqual(res_ad.status_code, 200)
            self.assertEqual(res_ad.json()["account_type"], "ad")
            _, kwargs = mock_ad.call_args
            self.assertEqual(kwargs.get("username"), "hank")
            self.assertEqual(kwargs.get("account_type"), "ad")

        # (D) /auth/me 檢視資訊，且確認一般 GET 不會新增 AuditLog，但會更新 last_used_at
        audit_before = AuditLog.objects.count()
        me_res = self.client.get("/api/v1/auth/me", **self._auth_header(access_token))
        self.assertEqual(me_res.status_code, 200)
        me_json = me_res.json()
        self.assertEqual(me_json["username"], "api_viewer")
        self.assertIn("+08:00", me_json["token"]["created_at"])
        self.assertEqual(AuditLog.objects.count(), audit_before)
        tok_record = ApiToken.objects.get(token_hash=ApiToken.hash_raw_token(access_token))
        self.assertIsNotNone(tok_record.last_used_at)

        # (E) Refresh Token 不可直接當作 Bearer Access Token 打資料 API
        bad_use = self.client.get("/api/v1/auth/me", **self._auth_header(refresh_token))
        self.assertEqual(bad_use.status_code, 401)

        # (F) 使用 /auth/refresh 換發新 Access Token
        ref_res = self.client.post(
            "/api/v1/auth/refresh",
            data=json.dumps({"refresh_token": refresh_token}),
            content_type="application/json",
        )
        self.assertEqual(ref_res.status_code, 200)
        new_access = ref_res.json()["access_token"]
        self.assertEqual(
            self.client.get("/api/v1/auth/me", **self._auth_header(new_access)).status_code,
            200,
        )

        # (G) 呼叫 /auth/revoke 撤銷後，Access 與 Refresh Token 皆立即失效
        rev_res = self.client.post("/api/v1/auth/revoke", **self._auth_header(new_access))
        self.assertEqual(rev_res.status_code, 200)
        self.assertEqual(
            self.client.get("/api/v1/auth/me", **self._auth_header(new_access)).status_code,
            401,
        )
        ref_after_rev = self.client.post(
            "/api/v1/auth/refresh",
            data=json.dumps({"refresh_token": refresh_token}),
            content_type="application/json",
        )
        self.assertEqual(ref_after_rev.status_code, 401)

    def test_deactivating_user_or_expired_web_session_handling(self):
        pat = self._issue_pat(self.viewer_user)

        # 模擬瀏覽器同時帶有已閒置超時 (超過 10 分鐘) 的 Web Session Cookie，確認 /api/ 不會被 302 導向 /login/
        self.client.force_login(self.viewer_user)
        session = self.client.session
        session["last_activity"] = time.time() - 3600
        session.save()

        api_res = self.client.get("/api/v1/customers/", **self._auth_header(pat))
        self.assertEqual(api_res.status_code, 200)

        # 停用帳號後，既有 Personal API Token 必須立即失效
        self.viewer_user.is_active = False
        self.viewer_user.save(update_fields=["is_active"])
        disabled_res = self.client.get("/api/v1/customers/", **self._auth_header(pat))
        self.assertEqual(disabled_res.status_code, 401)

    # -----------------------------------------------------------------------
    # 3. Web UI Personal API Token & Admin Token Management
    # -----------------------------------------------------------------------

    def test_account_center_pat_lifecycle_and_admin_force_revoke(self):
        self.client.force_login(self.sales_user)
        create_res = self.client.post(
            "/account-center/?tab=api_tokens",
            data={
                "action": "create_api_token",
                "token_name": "Antigravity CRM 查詢金鑰",
                "expiry_days": "90",
            },
            follow=True,
        )
        self.assertEqual(create_res.status_code, 200)
        html = create_res.content.decode("utf-8")
        self.assertIn("crm_pat_", html)

        tok_obj = ApiToken.objects.filter(user=self.sales_user, token_type="personal").first()
        self.assertIsNotNone(tok_obj)

        # 重新整理頁面後，明文金鑰不再顯示（僅出現前綴）
        reload_res = self.client.get("/account-center/?tab=api_tokens")
        reload_html = reload_res.content.decode("utf-8")
        self.assertNotIn('id="newly-created-token-box"', reload_html)
        self.assertIn(tok_obj.token_prefix, reload_html)

        # 管理員於 /accounts/?tab=api_tokens 檢視並強制撤銷該業務的 Token
        self.client.force_login(self.admin_user)
        admin_page = self.client.get("/accounts/?tab=api_tokens")
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn("Antigravity CRM 查詢金鑰", admin_page.content.decode("utf-8"))

        revoke_res = self.client.post(
            "/accounts/?tab=api_tokens",
            data={"action": "admin_revoke_api_token", "token_id": tok_obj.pk},
            follow=True,
        )
        self.assertEqual(revoke_res.status_code, 200)
        tok_obj.refresh_from_db()
        self.assertFalse(tok_obj.is_active)

    # -----------------------------------------------------------------------
    # 4. Permissions, Customer Scope Isolation & Sensitive Field Masking
    # -----------------------------------------------------------------------

    def test_role_permissions_customer_scope_and_sensitive_fields(self):
        hw_token = self._issue_pat(self.hw_user)
        sales_token = self._issue_pat(self.sales_user)
        viewer_token = self._issue_pat(self.viewer_user)
        lic_token = self._issue_pat(self.lic_user)

        # (A) hw_viewer: 禁止存取 CRM (403)，允許存取 Hardware (200)
        self.assertEqual(
            self.client.get("/api/v1/customers/", **self._auth_header(hw_token)).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/v1/contracts/", **self._auth_header(hw_token)).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/v1/licenses/", **self._auth_header(hw_token)).status_code,
            403,
        )
        hw_devs = self.client.get("/api/v1/hardware/devices", **self._auth_header(hw_token))
        self.assertEqual(hw_devs.status_code, 200)
        self.assertEqual(hw_devs.json()["total"], 3)

        hw_overview = self.client.get("/api/v1/overview", **self._auth_header(hw_token)).json()
        self.assertIsNone(hw_overview["customers"])
        self.assertIsNotNone(hw_overview["hardware"])

        # (B) sales_rep (customer_scope='followed'): 客戶/合約/授權僅見已關注 CUST-A，硬體設備比照 Web 全公司可見
        sales_custs = self.client.get("/api/v1/customers/", **self._auth_header(sales_token)).json()
        self.assertEqual(sales_custs["total"], 1)
        self.assertEqual(sales_custs["items"][0]["code"], "CUST-A")

        # 直接存取未關注客戶 CUST-B 詳情應回傳 403
        self.assertEqual(
            self.client.get(f"/api/v1/customers/{self.cust_b.id}", **self._auth_header(sales_token)).status_code,
            403,
        )

        # 但查詢未歸還 Probe 時比照現有 Web 可看到全公司 2 台借測中設備 (CUST-A 與 CUST-B)
        sales_unreturned = self.client.get(
            "/api/v1/hardware/stats/unreturned-probes", **self._auth_header(sales_token)
        ).json()
        self.assertEqual(sales_unreturned["total_unreturned_devices"], 2)

        # (C) 敏感欄位保護：維護合約與服務單皆不揭露金額 amount
        ct_list = self.client.get("/api/v1/contracts/", **self._auth_header(lic_token)).json()
        self.assertNotIn("amount", ct_list["items"][0])
        ct_detail = self.client.get(
            f"/api/v1/contracts/{self.contract_a.id}", **self._auth_header(lic_token)
        ).json()
        self.assertNotIn("amount", ct_detail)

        srv_list = self.client.get(
            f"/api/v1/customers/{self.cust_a.id}/services", **self._auth_header(lic_token)
        ).json()
        self.assertNotIn("amount", srv_list[0])

        # (D) 授權啟動金鑰 license_key：列表一律不回傳；詳情頁一般唯讀帳號遮罩，授權管理員可見
        lic_list = self.client.get("/api/v1/licenses/", **self._auth_header(lic_token)).json()
        self.assertNotIn("license_key", lic_list["items"][0])
        self.assertTrue(lic_list["items"][0]["has_license_key"])

        viewer_lic_detail = self.client.get(
            f"/api/v1/licenses/{self.license_a.id}", **self._auth_header(viewer_token)
        ).json()
        self.assertIsNone(viewer_lic_detail["license_key"])
        self.assertTrue(viewer_lic_detail["license_key_masked"])

        admin_lic_detail = self.client.get(
            f"/api/v1/licenses/{self.license_a.id}", **self._auth_header(lic_token)
        ).json()
        self.assertEqual(admin_lic_detail["license_key"], "SECRET-LICENSE-KEY-AAAA-9999")
        self.assertFalse(admin_lic_detail["license_key_masked"])

    # -----------------------------------------------------------------------
    # 5. Core Analytical Scenarios (High-Score Customers, Stats, Unreturned Probes)
    # -----------------------------------------------------------------------

    def test_custom_field_filtering_sorting_stats_and_unreturned_probes(self):
        token = self._issue_pat(self.viewer_user)
        headers = self._auth_header(token)

        # (A) 取得客戶自訂欄位 Schema
        schema_res = self.client.get("/api/v1/customers/custom-fields-schema", **headers).json()
        self.assertEqual(schema_res["count"], 3)
        keys = [f["key"] for f in schema_res["fields"]]
        self.assertEqual(keys, ["score", "customer_type", "tags"])

        # (B) 查詢大分數客戶 (score >= 80) 並依分數由高至低排序
        high_score_res = self.client.get(
            "/api/v1/customers/?cf_key=score&cf_min=80&sort_by=-cf:score",
            **headers,
        ).json()
        self.assertEqual(high_score_res["total"], 2)
        self.assertEqual(
            [item["code"] for item in high_score_res["items"]],
            ["CUST-A", "CUST-B"],
        )

        # (C) 依客戶種類分組並加總客戶分數 (group_by=customer_type&metric_field=score)
        # 金融: CUST-A (95) + CUST-C (40) = 135 (2 間, avg 67.5)
        # 製造: CUST-B (85) = 85 (1 間, avg 85.0)
        stats_res = self.client.get(
            "/api/v1/customers/stats?group_by=customer_type&metric_field=score",
            **headers,
        ).json()
        self.assertEqual(stats_res["total_customers"], 3)
        score_summary = next(s for s in stats_res["numeric_fields_summary"] if s["key"] == "score")
        self.assertEqual(score_summary["sum"], 220.0)
        self.assertEqual(score_summary["max"], 95.0)
        self.assertEqual(score_summary["min"], 40.0)

        groups_by_label = {g["group_label"]: g for g in stats_res["groups"]}
        self.assertEqual(groups_by_label["金融"]["customer_count"], 2)
        self.assertEqual(groups_by_label["金融"]["metric_sum"], 135.0)
        self.assertEqual(groups_by_label["金融"]["metric_avg"], 67.5)
        self.assertEqual(groups_by_label["製造"]["customer_count"], 1)
        self.assertEqual(groups_by_label["製造"]["metric_sum"], 85.0)

        # (D) 查詢哪些客戶的 Probe 還沒還 (/api/v1/hardware/stats/unreturned-probes)
        probes_res = self.client.get("/api/v1/hardware/stats/unreturned-probes", **headers).json()
        self.assertEqual(probes_res["total_unreturned_devices"], 2)
        self.assertEqual(probes_res["total_overdue_devices"], 1)
        self.assertEqual(probes_res["affected_customers_count"], 2)
        # 逾期客戶 CUST-A 自動排第一順位
        first_group = probes_res["by_customer"][0]
        self.assertEqual(first_group["customer_code"], "CUST-A")
        self.assertEqual(first_group["overdue_count"], 1)
        self.assertEqual(first_group["devices"][0]["code"], "SN-LOAN-OVERDUE-A1")
        self.assertEqual(first_group["devices"][0]["days_overdue"], 7)

        # 只查已逾期未還 (overdue_only=true)
        overdue_res = self.client.get(
            "/api/v1/hardware/stats/unreturned-probes?overdue_only=true",
            **headers,
        ).json()
        self.assertEqual(overdue_res["total_unreturned_devices"], 1)
        self.assertEqual(overdue_res["by_customer"][0]["customer_code"], "CUST-A")

    # -----------------------------------------------------------------------
    # 6. Modular Pluggability Check
    # -----------------------------------------------------------------------

    def test_modular_api_builder_tolerates_uninstalled_optional_modules(self):
        from django.apps import apps as django_apps

        token = self._issue_pat(self.viewer_user)
        headers = self._auth_header(token)

        real_is_installed = django_apps.is_installed
        real_get_app_configs = django_apps.get_app_configs

        # 模擬未來從 INSTALLED_APPS 移除 `apps.hardware` 模組：
        # 1. 中央 API 自動卸載 /hardware/* 路由且不報錯
        # 2. 客戶列表、客戶詳情與系統總覽自動將硬體關聯欄位降級為 None，完全不發生耦合錯誤
        with patch.object(
            django_apps,
            "is_installed",
            side_effect=lambda name: False if name == "apps.hardware" else real_is_installed(name),
        ), patch.object(
            django_apps,
            "get_app_configs",
            side_effect=lambda: [c for c in real_get_app_configs() if c.name != "apps.hardware"],
        ):
            res_overview = self.client.get("/api/v1/overview", **headers)
            self.assertEqual(res_overview.status_code, 200)
            self.assertIsNone(res_overview.json()["hardware"])
            self.assertIsNotNone(res_overview.json()["customers"])

            res_custs = self.client.get("/api/v1/customers/", **headers)
            self.assertEqual(res_custs.status_code, 200)
            self.assertIsNone(res_custs.json()["items"][0]["assigned_devices_count"])

            res_detail = self.client.get(f"/api/v1/customers/{self.cust_a.id}", **headers)
            self.assertEqual(res_detail.status_code, 200)
            self.assertIsNone(res_detail.json()["hardware_devices_summary"])
