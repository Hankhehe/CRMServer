from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from apps.core.api import api_v1

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", api_v1.urls),
    path("", include("apps.core.urls")),
    path("customers/", include("apps.customers.urls")),
    path("hardware/", include("apps.hardware.urls")),
    path("probes/", include("apps.hardware.urls")),
    path("licenses/", include("apps.licenses.urls")),
    path("orders/", include("apps.orders.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
