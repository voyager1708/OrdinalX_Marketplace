"""
vault の URL（S009 §17.1・§17.4-b）。

    GET  /vault/api/v1/works/{work_id}/sealing-target  その作品専用の公開鍵
    POST /vault/api/v1/works/{work_id}/sealed-key      封じられた DEK を預かる
    POST /vault/api/v1/works/{work_id}/origin          inscribe 後の origin を控える
    POST /vault/api/v1/works/{work_id}/decrypt         暗号文チャンクを中で開く

**DEK を返す EP は無い。** `decrypt` は暗号文を受け取って平文を返す形で、鍵そのものは
vault の外へ出ない（§17.1）。往復のたびにチャンクが 2 回流れる代償を払っている。

所有の判定は **market 側**で行う（vault は market の帳簿を見られない。§13.4-2）。
だから vault が引き受けるのは「誰のために開いたか」を `KeyRelease` に残すことで、
これが後から辿れる唯一の記録になる。入口はサービストークン 1 本（S023 §7）。
"""

from django.urls import path

from vault import views

urlpatterns = [
    path('vault/api/v1/works/<int:work_id>/sealing-target',
         views.SealingTargetAPIView.as_view(), name='vault-sealing-target'),
    path('vault/api/v1/works/<int:work_id>/sealed-key',
         views.SealedKeyAPIView.as_view(), name='vault-sealed-key'),
    path('vault/api/v1/works/<int:work_id>/origin',
         views.WorkOriginAPIView.as_view(), name='vault-work-origin'),
    path('vault/api/v1/works/<int:work_id>/decrypt',
         views.DecryptPartAPIView.as_view(), name='vault-decrypt-part'),
]
