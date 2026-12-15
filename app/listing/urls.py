"""板の公開 EP（documents/Specification.md §6）。実パスは /market/api/v1/...。"""

from django.urls import path

from listing import views
from product import views as product_views

urlpatterns = [
    path('listings', views.ListingListAPIView.as_view(), name='listings'),
    path('listings/<int:listing_id>', views.ListingDetailAPIView.as_view(), name='listing-detail'),
    path('nft/<str:origin>/thumb', views.NftThumbAPIView.as_view(), name='nft-thumb'),
    path('stats', views.StatsAPIView.as_view(), name='stats'),
    # 暗号化作品の本体（§17.2・S023）。判定は販売済みかどうか、復号は vault の中
    path('works/<int:work_id>/content', product_views.WorkContentAPIView.as_view(),
         name='work-content'),

    # 出品（認証必須・§6）。Phase 2
    path('listings/draft', views.ListingDraftAPIView.as_view(), name='listing-draft'),
    path('listings/submit', views.ListingSubmitAPIView.as_view(), name='listing-submit'),
    # custodial の出品（S022）。鍵は BE にあるので draft → （画面が FE の BFF
    # 経由で BE に署名・放送させる）→ confirm の 3 段になる
    path('listings/custodial/draft', views.CustodialListingDraftAPIView.as_view(),
         name='listing-custodial-draft'),
    path('listings/custodial/confirm', views.CustodialListingConfirmAPIView.as_view(),
         name='listing-custodial-confirm'),
    path('listings/custodial/cancel', views.CustodialCancelAPIView.as_view(),
         name='listing-custodial-cancel'),
    # 無償公開の切り替え（§17.5）。チェーンに書かない印なので出品後も動かせる
    path('listings/<int:listing_id>/public-content',
         views.ListingPublicContentAPIView.as_view(), name='listing-public-content'),
    path('listings/<int:listing_id>/cancel/draft',
         views.ListingCancelDraftAPIView.as_view(), name='cancel-draft'),
    path('listings/<int:listing_id>/cancel/submit',
         views.ListingCancelSubmitAPIView.as_view(), name='cancel-submit'),
    # 購入（認証必須・§8.3）。Phase 3
    path('purchases/draft', views.PurchaseDraftAPIView.as_view(), name='purchase-draft'),
    path('purchases/submit', views.PurchaseSubmitAPIView.as_view(), name='purchase-submit'),

    path('me/listings', views.MyListingsAPIView.as_view(), name='my-listings'),
    path('me/purchases', views.MyPurchasesAPIView.as_view(), name='my-purchases'),
    path('me/sales', views.MySalesAPIView.as_view(), name='my-sales'),
    path('me/nfts', views.MyNftsAPIView.as_view(), name='my-nfts'),
]
