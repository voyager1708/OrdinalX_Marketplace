"""
鍵の預かり口（S009 §17.1・§17.4-b）。

出しているのは 2 つだけ:

    GET  /vault/api/v1/works/<work_id>/sealing-target   封じ先の公開鍵を返す
    POST /vault/api/v1/works/<work_id>/sealed-key       封じられた DEK を預かる

**鍵を返す EP はここに無い。** 所有確認（チェーン上の現在地とチャレンジ署名。
§17.2）が入るまで作らない — 空実装で置くと、うっかり通る経路が先に出来てしまう
（`yp_marketplace_vault/urls.py` の元の注記）。

入口の守りは当面**サービストークン 1 本**。vault は BE のイントロスペクションを
まだ繋いでいないので、「誰か」を確定できない。確定できないものを認証と呼ばず、
**market からしか叩けない閉じた口**にしておく。トークンが未設定なら全部 503 で、
開いたまま動くことはない。
"""

from __future__ import annotations

import binascii
import hmac
import logging

from django.conf import settings
from rest_framework.permissions import AllowAny
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from vault import services
from yp_marketplace.api.envelope import error, success
from yp_marketplace.api.errors import ErrorCode

audit = logging.getLogger('vault.audit')


class VaultKeyRateThrottle(AnonRateThrottle):
    scope = 'vault_key'


class ServiceTokenAPIView(APIView):
    """`X-Vault-Token` が合うときだけ通す。

    認証（誰か）ではなく**境界**（どのプロセスから来たか）。利用者の principal は
    呼び出し側（market）が確定済みで、こちらは body の `principal` を記録に
    残すだけ。鍵を出す EP が無いので、これで持ち出せるものは無い。
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [VaultKeyRateThrottle]

    def check_token(self, request):
        expected = (getattr(settings, 'VAULT_API_TOKEN', '') or '').strip()
        if not expected:
            # 開いたまま動かさない。設定漏れは「通る」ではなく「止まる」側へ倒す
            return error('the vault is not configured to accept calls',
                         ErrorCode.INTERNAL_ERROR, 503)
        given = request.META.get('HTTP_X_VAULT_TOKEN', '')
        if not hmac.compare_digest(given, expected):
            audit.info('vault call refused: bad service token')
            return error('bad service token', ErrorCode.FORBIDDEN, 403)
        return None


def _fail(exc: services.VaultError):
    return error(str(exc), getattr(ErrorCode, exc.code, exc.code), exc.status)


class SealingTargetAPIView(ServiceTokenAPIView):
    """この作品専用の公開鍵（§17.4-b）。ブラウザはこれへ DEK を封じる。"""

    def get(self, request, work_id: int):
        refused = self.check_token(request)
        if refused is not None:
            return refused
        try:
            return success(services.sealing_target(work_id))
        except services.VaultError as exc:
            return _fail(exc)
        except Exception:                           # noqa: BLE001
            # 種が無い・綴りが壊れている等。中身は出さない（鍵の話なので）
            audit.exception('work=%s sealing target failed', work_id)
            return error('the vault cannot derive a key right now',
                         ErrorCode.INTERNAL_ERROR, 503)


class SealedKeyAPIView(ServiceTokenAPIView):
    """封じられた DEK を預かる（冪等）。平文の DEK は受け取らない。"""

    def post(self, request, work_id: int):
        refused = self.check_token(request)
        if refused is not None:
            return refused

        body = request.data or {}
        sealed_hex = str(body.get('sealed_ck') or '').strip()
        if not sealed_hex:
            return error('missing: sealed_ck', ErrorCode.MISSING_PARAMETER, 400)
        try:
            sealed = binascii.unhexlify(sealed_hex)
        except (binascii.Error, ValueError):
            return error('sealed_ck must be hex', ErrorCode.INVALID_REQUEST, 400)

        principal = body.get('principal')
        try:
            principal = int(principal) if principal not in (None, '') else None
        except (TypeError, ValueError):
            return error('principal must be an integer', ErrorCode.INVALID_REQUEST, 400)

        try:
            return success(services.store_sealed_key(
                work_id=work_id,
                sealed_ck=sealed,
                key_id=str(body.get('key_id') or ''),
                nft_origin=str(body.get('nft_origin') or ''),
                cipher=str(body.get('cipher') or 'AES-256-GCM'),
                created_by_principal=principal,
            ))
        except services.VaultError as exc:
            return _fail(exc)
        except Exception:                           # noqa: BLE001
            audit.exception('work=%s storing the sealed key failed', work_id)
            return error('the vault cannot hold this key right now',
                         ErrorCode.INTERNAL_ERROR, 503)


class DecryptPartAPIView(ServiceTokenAPIView):
    """暗号文チャンクを中で開いて平文を返す（§17.1）。**DEK は返さない。**

    所有の判定は market 側で済んでいる（vault は market の帳簿を見られない）。
    ここが引き受けるのは「誰のために開いたか」を `KeyRelease` に残すこと。
    """

    def post(self, request, work_id: int):
        refused = self.check_token(request)
        if refused is not None:
            return refused

        body = request.data or {}
        blob_hex = str(body.get('blob') or '').strip()
        if not blob_hex:
            return error('missing: blob', ErrorCode.MISSING_PARAMETER, 400)
        try:
            blob = binascii.unhexlify(blob_hex)
        except (binascii.Error, ValueError):
            return error('blob must be hex', ErrorCode.INVALID_REQUEST, 400)
        try:
            index = int(body.get('index') or 0)
            principal = int(body.get('principal'))
        except (TypeError, ValueError):
            return error('index and principal must be integers',
                         ErrorCode.INVALID_REQUEST, 400)

        try:
            plain = services.decrypt_part(
                work_id=work_id, index=index, blob=blob, principal=principal,
                reason=str(body.get('reason') or 'owner'),
                evidence=body.get('evidence') or {})
        except services.VaultError as exc:
            return _fail(exc)
        return success({'work_id': int(work_id), 'index': index, 'plain': plain.hex()})


class WorkOriginAPIView(ServiceTokenAPIView):
    """inscribe 後に決まった origin を控える（索引。鍵は変わらない）。"""

    def post(self, request, work_id: int):
        refused = self.check_token(request)
        if refused is not None:
            return refused
        origin = str((request.data or {}).get('nft_origin') or '').strip()
        if not origin:
            return error('missing: nft_origin', ErrorCode.MISSING_PARAMETER, 400)
        try:
            return success(services.attach_origin(work_id=work_id, nft_origin=origin))
        except services.VaultError as exc:
            return _fail(exc)
