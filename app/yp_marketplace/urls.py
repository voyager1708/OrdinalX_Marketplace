"""
market-web の URL（documents/Specification.md §6・§13.1）。

fe-nginx は `location /market/` を **パスを落とさずに** proxy_pass するので、
Django 側も `market/` 付きで受ける。実パスは `/market/api/v1/...`。
開発の runserver :8100 でも同じパスで叩けるのが狙い（経路差を作らない）。

`accounts` のログイン・登録・パスワード再設定は**作らない**（§7）。
認証主体は BE 1 つだけ。例外は admin で、露出先は ADMIN_URL + nginx で遮断する。
"""

from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

from yp_marketplace.views import (
    MarketBoardFragmentView,
    MarketIndexView,
    MarketBuyView,
    MarketHistoryView,
    MarketMineView,
    MarketSellView,
)

_admin_url = settings.ADMIN_URL if settings.ADMIN_URL.endswith('/') else settings.ADMIN_URL + '/'

urlpatterns = [
    path(_admin_url, admin.site.urls),

    path('market/api/v1/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('market/api/v1/schema/swagger-ui/',
         SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    path('market/api/v1/schema/redoc/',
         SpectacularRedocView.as_view(url_name='schema'), name='redoc'),

    # 板の公開 EP（§6）。Phase 1 は読み取りだけで、書き込み（draft / submit）は
    # Phase 2 で端末の意図検証と一緒に入れる。
    path('market/api/v1/', include(('listing.urls', 'market'), namespace='market')),

    # 市場の画面。API より後に置く（/market/ の prefix が API と重なるため、
    # 先に置くと longest prefix ではなく定義順で拾ってしまう）
    path('market/', MarketIndexView.as_view(), name='index'),
    # 板の中身。骨組みを先に返して HTMX が取りに来る（S012 §8.1 の画面の作法）
    path('market/board', MarketBoardFragmentView.as_view(), name='board-fragment'),

    # 出品と取り下げ（Phase 2）。認証は JS 側（市場は認証主体を持たない）
    path('market/sell', MarketSellView.as_view(), name='sell'),
    path('market/mine', MarketMineView.as_view(), name='mine'),
    path('market/history', MarketHistoryView.as_view(), name='history'),
    path('market/listing/<int:listing_id>', MarketBuyView.as_view(), name='buy'),
]

# 板・作品・購入の API（§6）は Phase 1 以降でここに足す。
# Phase 0 の時点では URL を予約せず、view と一緒に入れる。
