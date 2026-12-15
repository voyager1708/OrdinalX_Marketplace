"""
暗号化作品の閲覧 EP（S009 §17.2、[`S023`](../../documents/S023_marketplace_system_item_key.md)）。

    GET /market/api/v1/works/{work_id}/content   復号した本体を返す

判定は `product.delivery.entitlement`（販売済みかどうか）、復号は vault の中。
**この EP が返すのは平文そのもの**なので、throttle を厳しめに置き、
誰に配ったかは vault の `KeyRelease` に残る。
"""

from __future__ import annotations

import logging

from django.http import HttpResponse
from drf_spectacular.utils import extend_schema
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from product import delivery, vault_client
from product.models import Work
from yp_marketplace.api.envelope import error
from yp_marketplace.api.errors import ErrorCode
from yp_marketplace.api.throttles import MarketContentRateThrottle

logger = logging.getLogger('market.content')

CONTENT_TYPES = {
    'pdf': 'application/pdf',
    'image': 'image/webp',
    'cbz': 'application/vnd.comicbook+zip',
    'audio': 'audio/mpeg',
    'video': 'video/mp4',
    'text': 'text/plain; charset=utf-8',
}


class WorkContentAPIView(APIView):
    """復号した本体を返す。**無償公開でなければサインインが要る。**"""

    permission_classes = [AllowAny]
    throttle_classes = [MarketContentRateThrottle]

    def _principal_id(self, request):
        principal = getattr(request, 'market_principal', None) or request.auth
        return int(principal.be_user_id) if principal else None

    @extend_schema(summary='暗号化作品の本体を復号して返す', tags=['market'])
    def get(self, request, work_id: int):
        work = Work.objects.filter(pk=work_id).first()
        if work is None:
            return error('work not found', ErrorCode.WORK_NOT_FOUND, 404)

        try:
            plain = delivery.read_plaintext(work, self._principal_id(request))
        except delivery.NotEntitled as exc:
            status = 401 if exc.code == 'SIGN_IN_REQUIRED' else 403
            if exc.code in ('NOT_ENCRYPTED', 'DIGEST_MISMATCH'):
                status = 409
            return error(str(exc), getattr(ErrorCode, exc.code, exc.code), status)
        except vault_client.VaultRefused as exc:
            return error(str(exc), getattr(ErrorCode, exc.code, ErrorCode.FORBIDDEN), 403)
        except vault_client.VaultUnavailable as exc:
            # 鍵サービスが落ちているのは利用者の問題ではない。そう見えるように返す
            logger.warning('work=%s vault unavailable: %s', work_id, exc)
            return error('the key service is unavailable',
                         ErrorCode.BACKEND_UNAVAILABLE, 503)

        response = HttpResponse(
            plain, content_type=CONTENT_TYPES.get(work.format, 'application/octet-stream'))
        # 復号した本体をブラウザや中間にため込ませない（配るたびに判定を通す）
        response['Cache-Control'] = 'private, no-store'
        response['Content-Disposition'] = f'inline; filename="work-{work.id}"'
        return response
