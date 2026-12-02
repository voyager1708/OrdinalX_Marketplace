"""板の公開 EP（documents/Specification.md §6）。実パスは /market/api/v1/...。"""

from django.urls import path

from listing import views

urlpatterns = [
    path('listings', views.ListingListAPIView.as_view(), name='listings'),
    path('listings/<int:listing_id>', views.ListingDetailAPIView.as_view(), name='listing-detail'),
    path('nft/<str:origin>/thumb', views.NftThumbAPIView.as_view(), name='nft-thumb'),
    path('stats', views.StatsAPIView.as_view(), name='stats'),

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
