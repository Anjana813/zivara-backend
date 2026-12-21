"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from django.http import Http404
from django.views.static import serve
from pathlib import Path


def deny_private_media(request, **kwargs):
    raise Http404


def serve_public_media(request, path):
    if "\\" in path or any(part in ("", ".", "..") for part in path.split("/")):
        raise Http404
    root = Path(settings.MEDIA_ROOT).resolve()
    target = (root / path).resolve()
    if not any(target.is_relative_to(root / folder) for folder in ("products", "categories")):
        raise Http404
    return serve(request, path, document_root=root)


urlpatterns = [
    path('django-admin/', admin.site.urls),
    path('api/accounts/', include('accounts.urls')),
    path("api/adminpanel/", include("adminpanel.urls")),
    path("api/categories/", include("categories.urls")),
    path("api/products/", include("products.urls")),
    path("api/cart/", include("cart.urls")),
    path("api/wishlist/",include("wishlist.urls")),
    path("api/orders/", include("orders.urls")),
    path("api/payments/", include("payments.urls")),
    path("api/promotions/", include("promotions.urls")),
    path("api/shipping/", include("shipping.urls")),
    path("api/wallet/", include("wallet.urls")),
    path("api/referrals/", include("referrals.urls")),
]


# Media URL configuration
if settings.DEBUG:
    urlpatterns += [re_path(r"^media/(?P<path>(?:products|categories)/.+)$", serve_public_media)]

# Never serve private files directly, including legacy local uploads.
urlpatterns += [re_path(r"^media/.*$", deny_private_media)]
