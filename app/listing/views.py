"""
公開 EP（documents/Specification.md §6）。

Phase 1 は **書き込みなし**。出品・購入（draft / submit）は Phase 2 で、
端末の意図検証（§8.4）と一緒に入れる。

エンベロープは BE の NC と同形。view は `yp_marketplace.api` の
success/error だけを通して返す（dict を直に組むと FE の unwrap() が落ちる）。
"""

from __future__ import annotations

import logging

import base64
from datetime import datetime, timezone

from django.db.models import Min, Q, Sum
from django.http import HttpResponse
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from chain.models import NftCache
from listing.be_client import BackendClient
from listing.models import GateMode, Listing, ListingStatus, Purchase, PurchaseStatus
from listing.queries import blocked_origins, sorted_listings, visible_listings
from listing.serializers import ListingSerializer, StatsSerializer
from yp_marketplace.api import ErrorCode, error, success
from listing.services import cancel_service, listing_service, purchase_service
from yp_marketplace.api.throttles import (
    MarketDraftRateThrottle,
    MarketPublicRateThrottle,
    MarketSubmitRateThrottle,
    MarketThumbRateThrottle,
)

logger = logging.getLogger('market.views')

DEFAULT_PAGE_SIZE = 24
MAX_PAGE_SIZE = 100


def _encode_cursor(listing: Listing, sort: str) -> str:
    """
    カーソルは「最後に返した行の並び順の値 + id」。offset を使わない
    （板は出品と成約で動くので、offset だと行が飛んだり重複したりする）。
    """
    key = listing.created_at.isoformat() if sort == 'new' else str(listing.price_satoshis)
    raw = f'{key}|{listing.id}'.encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def _decode_cursor(cursor: str) -> tuple[str, int] | None:
    try:
        padded = cursor + '=' * (-len(cursor) % 4)
        key, _, raw_id = base64.urlsafe_b64decode(padded).decode().rpartition('|')
        return key, int(raw_id)
    except (ValueError, UnicodeDecodeError):
        return None


class PublicAPIView(APIView):
    """公開 EP の共通設定。集客のため**ログイン前でも見せる**（§6）。"""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MarketPublicRateThrottle]


class ListingListAPIView(PublicAPIView):
    @extend_schema(
        summary='板の一覧',
        description='出品中の NFT を返す。ログイン不要。'
                    'MARKET_ENV と運営 blocklist で絞った結果だけが出る。',
        tags=['market'],
        parameters=[
            OpenApiParameter('status', str, description='既定は active'),
            OpenApiParameter('sort', str, description='new（既定）| price | price_desc'),
            OpenApiParameter('cursor', str, description='前回の応答の next_cursor'),
            OpenApiParameter('limit', int, description=f'既定 {DEFAULT_PAGE_SIZE}・最大 {MAX_PAGE_SIZE}'),
        ],
    )
    def get(self, request):
        status = request.query_params.get('status') or ListingStatus.ACTIVE
        if status not in ListingStatus.values:
            return error(f'unknown status: {status}', ErrorCode.INVALID_REQUEST, 400)

        sort = request.query_params.get('sort') or 'new'
        try:
            limit = min(int(request.query_params.get('limit') or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE)
        except ValueError:
            return error('limit must be an integer', ErrorCode.INVALID_REQUEST, 400)
        if limit < 1:
            return error('limit must be positive', ErrorCode.INVALID_REQUEST, 400)

        queryset = sorted_listings(visible_listings(status), sort)

        cursor = request.query_params.get('cursor')
        if cursor:
            decoded = _decode_cursor(cursor)
            if decoded is None:
                return error('malformed cursor', ErrorCode.INVALID_REQUEST, 400)
            key, last_id = decoded
            if sort == 'new':
                try:
                    moment = datetime.fromisoformat(key)
                except ValueError:
                    return error('malformed cursor', ErrorCode.INVALID_REQUEST, 400)
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                queryset = queryset.filter(created_at__lte=moment).exclude(id__gte=last_id,
                                                                          created_at=moment)
            else:
                queryset = queryset.filter(price_satoshis__gte=key).exclude(
                    id__lte=last_id, price_satoshis=key)

        rows = list(queryset[:limit + 1])
        has_more = len(rows) > limit
        rows = rows[:limit]

        return success({
            'listings': ListingSerializer(rows, many=True).data,
            'next_cursor': _encode_cursor(rows[-1], sort) if (has_more and rows) else None,
        })


class ListingDetailAPIView(PublicAPIView):
    @extend_schema(summary='板の 1 件', tags=['market'])
    def get(self, request, listing_id: int):
        listing = visible_listings(status='').filter(id=listing_id).first()
        if listing is None:
            # blocklist に当たったものも「無い」として扱う（存在を漏らさない）
            return error('listing not found', ErrorCode.NOT_FOUND, 404)
        return success({'listing': ListingSerializer(listing).data})


class NftThumbAPIView(PublicAPIView):
    """
    サムネイル（§7.5・§14-6）。

    バイト列は DB に持つ（BE と違って /media を配らない）。運営 blocklist に
    当たるものは**サムネも返さない**。
    """

    throttle_classes = [MarketThumbRateThrottle]

    @extend_schema(summary='NFT のサムネイル', tags=['market'])
    def get(self, request, origin: str):
        if origin in blocked_origins():
            return error('not found', ErrorCode.NOT_FOUND, 404)

        cache_row = NftCache.objects.filter(nft_origin=origin).first()

        # 無ければ**その場で取りに行く**（§7.5）。`sync_nft_cache` を待つと、
        # 出品した直後の板がいつまでもアイコンのままになる。一度でも試した
        # ものは `fetched_at` が立つので、毎回ゲートウェイへは行かない。
        if cache_row is None or (not cache_row.thumb and cache_row.fetched_at is None):
            from chain.thumbs import fetch_and_store
            try:
                cache_row = fetch_and_store(origin) or cache_row
            except Exception:              # noqa: BLE001 — 画像が無いのは致命傷でない
                logger.warning('thumbnail fetch failed for %s', origin[:20])

        if cache_row is None or not cache_row.thumb:
            return error('no thumbnail for this nft', ErrorCode.NOT_FOUND, 404)

        # LRU の基準（§5「総量上限と LRU を最初から」）
        NftCache.objects.filter(pk=cache_row.pk).update(last_used_at=_now())

        return HttpResponse(bytes(cache_row.thumb),
                            content_type=cache_row.content_type or 'image/webp')


def _now():
    from django.utils import timezone as dj_timezone
    return dj_timezone.now()


class StatsAPIView(PublicAPIView):
    @extend_schema(summary='板の統計', tags=['market'], responses=StatsSerializer)
    def get(self, request):
        from listing.models import Purchase

        active = visible_listings()
        confirmed = Purchase.objects.filter(
            market_env=_market_env(), status=PurchaseStatus.CONFIRMED)

        data = {
            'active_listings': active.count(),
            'total_volume_satoshis': confirmed.aggregate(total=Sum('paid_satoshis'))['total'] or 0,
            'sold_count': confirmed.count(),
            'floor_price_satoshis': active.aggregate(floor=Min('price_satoshis'))['floor'],
        }
        return success(StatsSerializer(data).data)


def _market_env() -> str:
    from django.conf import settings
    return settings.MARKET_ENV


# =============================================================================
# 出品（§6 の認証必須 EP）。Phase 2。
# =============================================================================
# 端末が market を信頼しないのと対称に、market も端末を信頼しない。
# draft は緩め・submit は厳しめの throttle（BE の nc_template / nc_broadcast と同じ）。

class AuthenticatedAPIView(APIView):
    """Bearer（BE の access token）を中継してイントロスペクションで本人確定（§7）。"""

    throttle_classes = [MarketDraftRateThrottle]

    def _principal(self, request):
        """イントロスペクションで確定した「誰か」。表示名もここから取る。"""
        return getattr(request, 'market_principal', None) or request.auth

    def principal_id(self, request) -> int:
        return int(self._principal(request).be_user_id)

    def bearer(self, request) -> str:
        header = request.META.get('HTTP_AUTHORIZATION', '')
        return header.split(' ', 1)[1].strip() if ' ' in header else ''


class ListingDraftAPIView(AuthenticatedAPIView):
    @extend_schema(
        summary='出品の未署名テンプレートを作る',
        description='ordinal を OrdLock へ移すテンプレートを返す。署名は端末、放送は submit。'
                    'gate_mode=public（既定・1Sat 互換で誰でも買える）/ '
                    'market_only（購入に市場の共同署名が必要。S021）。',
        tags=['market'],
    )
    def post(self, request):
        body = request.data or {}
        missing = [k for k in ('nft_origin', 'price_satoshis', 'payout_script', 'cancel_pubkey')
                   if not body.get(k)]
        if missing:
            return error(f'missing: {", ".join(missing)}', ErrorCode.MISSING_PARAMETER, 400)
        try:
            price = int(body['price_satoshis'])
        except (TypeError, ValueError):
            return error('price_satoshis must be an integer', ErrorCode.INVALID_REQUEST, 400)

        data = listing_service.create_listing_draft(
            principal=self.principal_id(request),
            token=self.bearer(request),
            nft_origin=str(body['nft_origin']),
            price_satoshis=price,
            payout_script=str(body['payout_script']),
            cancel_pubkey=str(body['cancel_pubkey']),
            seller_paymail=self._principal(request).paymail,
            seller_nickname=self._principal(request).nickname,
            # 誰が買えるか（S021）。未指定なら公開（1Sat 互換）のまま
            gate_mode=str(body.get('gate_mode') or GateMode.PUBLIC),
            # 無償公開（§17.5）。買わずに読ませるかどうかで、鍵の話ではない
            public_content=bool(body.get('public_content')),
        )
        return success(data)


class CustodialCancelAPIView(AuthenticatedAPIView):
    """custodial 出品の取り下げ（市場が代行・S022）。

    custodial の売り手は OrdLock を解ける鍵を持てないので、出品時に焼き込んだ
    市場の鍵で解錠する。戻り先は出品時に固定した売り手の受取先だけ。
    """

    @extend_schema(summary='custodial 出品を取り下げる（市場が代行）', tags=['market'])
    def post(self, request):
        body = request.data or {}
        if not body.get('listing_id'):
            return error('missing: listing_id', ErrorCode.MISSING_PARAMETER, 400)
        try:
            listing_id = int(body['listing_id'])
        except (TypeError, ValueError):
            return error('listing_id must be an integer', ErrorCode.INVALID_REQUEST, 400)

        data = cancel_service.cancel_custodial(
            principal=self.principal_id(request), listing_id=listing_id)
        return success(data)


class CustodialListingDraftAPIView(AuthenticatedAPIView):
    """custodial 出品のロックを組む（S022）。署名はまだ起きない。

    応答の `ordlock_script_hex` を、画面が **FE の BFF 経由**で BE の
    `/api/v1/nft/locking-script/send` に渡して署名・放送させる。KEK は BE の
    セッションにしか無いので、市場（JWT 委譲）からは署名させられない。
    """

    @extend_schema(
        summary='custodial 出品のロックを組む',
        description='NFT を入れる OrdLock を返す。署名と放送は BE（画面が FE の '
                    'BFF 経由で呼ぶ）。放送後に custodial/confirm で txid を戻す。',
        tags=['market'],
    )
    def post(self, request):
        body = request.data or {}
        missing = [k for k in ('nft_origin', 'price_satoshis') if not body.get(k)]
        if missing:
            return error(f'missing: {", ".join(missing)}', ErrorCode.MISSING_PARAMETER, 400)
        try:
            price = int(body['price_satoshis'])
        except (TypeError, ValueError):
            return error('price_satoshis must be an integer', ErrorCode.INVALID_REQUEST, 400)

        data = listing_service.create_custodial_listing_draft(
            principal=self.principal_id(request),
            token=self.bearer(request),
            nft_origin=str(body['nft_origin']),
            price_satoshis=price,
            gate_mode=str(body.get('gate_mode') or GateMode.PUBLIC),
            seller_paymail=self._principal(request).paymail,
            seller_nickname=self._principal(request).nickname,
            public_content=bool(body.get('public_content')),
        )
        return success(data)


class ListingPublicContentAPIView(AuthenticatedAPIView):
    """無償公開の印を切り替える（§17.5）。売り手だけ。

    チェーンに書いていない印なので、出品後でも動かせる（価格やロックと違う）。
    動かしているのは**本体を読む導線を出すか**だけで、鍵の配り方ではない。
    """

    @extend_schema(summary='無償公開の切り替え', tags=['market'])
    def post(self, request, listing_id: int):
        body = request.data or {}
        if 'public_content' not in body:
            return error('missing: public_content', ErrorCode.MISSING_PARAMETER, 400)

        data = listing_service.set_public_content(
            principal=self.principal_id(request),
            listing_id=listing_id,
            public_content=bool(body.get('public_content')),
        )
        return success(data)


class CustodialListingConfirmAPIView(AuthenticatedAPIView):
    """BE が放送した tx を**チェーンで確かめて**から板に載せる（S022）。"""

    @extend_schema(
        summary='custodial 出品の放送を確認する',
        description='BE の応答は鵜呑みにせず、その txid の出力に出品のロックが '
                    '1 sat で載っていることをチェーンで確かめる。',
        tags=['market'],
    )
    def post(self, request):
        body = request.data or {}
        missing = [k for k in ('listing_id', 'txid') if not body.get(k)]
        if missing:
            return error(f'missing: {", ".join(missing)}', ErrorCode.MISSING_PARAMETER, 400)
        try:
            listing_id = int(body['listing_id'])
        except (TypeError, ValueError):
            return error('listing_id must be an integer', ErrorCode.INVALID_REQUEST, 400)

        data = listing_service.confirm_custodial_listing(
            principal=self.principal_id(request),
            listing_id=listing_id,
            txid=str(body['txid']),
        )
        return success(data)


class ListingSubmitAPIView(AuthenticatedAPIView):
    throttle_classes = [MarketSubmitRateThrottle]

    @extend_schema(summary='署名済みの出品 tx を放送する', tags=['market'])
    def post(self, request):
        body = request.data or {}
        missing = [k for k in ('template_id', 'signed_transaction_hex') if not body.get(k)]
        if missing:
            return error(f'missing: {", ".join(missing)}', ErrorCode.MISSING_PARAMETER, 400)

        data = listing_service.submit_listing(
            principal=self.principal_id(request),
            token=self.bearer(request),
            template_id=str(body['template_id']),
            signed_transaction_hex=str(body['signed_transaction_hex']),
        )
        return success(data)


class MyListingsAPIView(AuthenticatedAPIView):
    @extend_schema(summary='自分の出品', tags=['market'])
    def get(self, request):
        rows = (Listing.objects
                .filter(seller_principal=self.principal_id(request),
                        market_env=_market_env())
                .select_related('work', 'edition')
                .order_by('-created_at')[:DEFAULT_PAGE_SIZE])
        return success({'listings': ListingSerializer(rows, many=True).data})


class PurchaseDraftAPIView(AuthenticatedAPIView):
    throttle_classes = [MarketDraftRateThrottle]

    @extend_schema(summary='購入の未署名テンプレートを作る', tags=['market'])
    def post(self, request):
        body = request.data or {}
        missing = [k for k in ('listing_id', 'receive_script') if not body.get(k)]
        if missing:
            return error(f'missing: {", ".join(missing)}', ErrorCode.MISSING_PARAMETER, 400)
        try:
            listing_id = int(body['listing_id'])
        except (TypeError, ValueError):
            return error('listing_id must be an integer', ErrorCode.INVALID_REQUEST, 400)

        data = purchase_service.create_purchase_draft(
            principal=self.principal_id(request),
            token=self.bearer(request),
            listing_id=listing_id,
            receive_script=str(body['receive_script']),
        )
        return success(data)


class PurchaseSubmitAPIView(AuthenticatedAPIView):
    throttle_classes = [MarketSubmitRateThrottle]

    @extend_schema(summary='署名済みの購入 tx を放送する', tags=['market'])
    def post(self, request):
        body = request.data or {}
        missing = [k for k in ('template_id', 'signed_transaction_hex') if not body.get(k)]
        if missing:
            return error(f'missing: {", ".join(missing)}', ErrorCode.MISSING_PARAMETER, 400)

        data = purchase_service.submit_purchase(
            principal=self.principal_id(request),
            template_id=str(body['template_id']),
            signed_transaction_hex=str(body['signed_transaction_hex']),
        )
        return success(data)


# 履歴に出すのは「ネットワークに出たもの」だけ。`pending` で txid も無い行は
# draft を発行しただけの**予約**（TTL 3 分）で、署名されずに放置されたもの。
# 放送していないのだから取引ではなく、「予約中」として履歴に残り続けると
# 買っていないものを買ったように見える。放送の失敗（`failed`）は残す。
# `txid` は null=True なので、空文字と NULL の**両方**を見る（片方だけだと
# 予約の行がそのまま履歴に出る）。
TRADED = ~(Q(status=PurchaseStatus.PENDING)
           & (Q(txid='') | Q(txid__isnull=True)))


class MyPurchasesAPIView(AuthenticatedAPIView):
    @extend_schema(summary='自分の購入', tags=['market'])
    def get(self, request):
        rows = (Purchase.objects
                .filter(TRADED,
                        buyer_principal=self.principal_id(request),
                        market_env=_market_env())
                .select_related('listing', 'listing__work')
                .order_by('-created_at')[:DEFAULT_PAGE_SIZE])
        return success({'purchases': [{
            'id': row.id,
            'listing_id': row.listing_id,
            'work_title': getattr(row.listing.work, 'title', '') or '',
            'nft_origin': row.listing.nft_origin,
            'paid_satoshis': row.paid_satoshis,
            'fee_satoshis': row.fee_satoshis,
            'status': row.status,
            'txid': row.txid or '',
            'created_at': row.created_at.isoformat(),
            'confirmed_at': row.confirmed_at.isoformat() if row.confirmed_at else '',
        } for row in rows]})


class MySalesAPIView(AuthenticatedAPIView):
    """
    自分が**売った**ぶん（§6）。買い手側の `me/purchases` と対になる。

    売上は OrdLock に焼き込まれた payout がそのまま入るので、ここで数えるのは
    「市場の記録として何が成約したか」。最終的な正は常にチェーンで、
    状態は `reconcile_listings` が上書きする（§11）。
    """

    @extend_schema(summary='自分の売上', tags=['market'])
    def get(self, request):
        rows = (Purchase.objects
                .filter(TRADED,
                        listing__seller_principal=self.principal_id(request),
                        market_env=_market_env())
                .select_related('listing', 'listing__work')
                .order_by('-created_at')[:DEFAULT_PAGE_SIZE])
        return success({'sales': [{
            'id': row.id,
            'listing_id': row.listing_id,
            'work_title': getattr(row.listing.work, 'title', '') or '',
            'nft_origin': row.listing.nft_origin,
            'paid_satoshis': row.paid_satoshis,
            'fee_satoshis': row.fee_satoshis,
            # 売り手の手取り（市場手数料は売上から引く。§10）
            'net_satoshis': max(0, row.paid_satoshis - row.fee_satoshis),
            'status': row.status,
            'txid': row.txid or '',
            'created_at': row.created_at.isoformat(),
            'confirmed_at': row.confirmed_at.isoformat() if row.confirmed_at else '',
        } for row in rows]})


class MyNftsAPIView(AuthenticatedAPIView):
    """
    出品できる手持ちの NFT（§6・§7）。

    市場は所有を自分で持たない。BE の所有一覧を**利用者の Bearer のまま中継**し、
    板の都合（すでに出品中・運営 blocklist）だけを足して返す。

    ここを置かずに画面から BE を直叩きにすると、FE のプロキシ（`/api/v1/nc/...`）
    に無いパスを足す話になり、市場が FE の内部に依存してしまう（S009 §15）。
    """

    @extend_schema(summary='出品できる手持ちの NFT', tags=['market'])
    def get(self, request):
        rows = BackendClient(self.bearer(request)).list_nfts()
        if isinstance(rows, dict):
            rows = rows.get('results') or rows.get('nfts') or []

        origins = [str(row.get('nft_origin') or '') for row in rows]
        open_now = set(
            Listing.objects.filter(nft_origin__in=origins,
                                   status__in=[ListingStatus.PENDING, ListingStatus.ACTIVE],
                                   market_env=_market_env())
            .values_list('nft_origin', flat=True))
        blocked = blocked_origins()

        nfts = []
        for row in rows:
            origin = str(row.get('nft_origin') or '')
            if origin in blocked:
                continue            # 運営が止めたものは出品の候補にも出さない
            nfts.append({
                'nft_origin': origin,
                'name': row.get('name') or row.get('original_file_name') or '',
                'content_type': row.get('content_type') or '',
                'current_nft_location': row.get('current_nft_location') or '',
                'listed': origin in open_now,
            })
        return success({'nfts': nfts})


class ListingCancelDraftAPIView(AuthenticatedAPIView):
    @extend_schema(summary='出品を取り下げる未署名 tx を作る', tags=['market'])
    def post(self, request, listing_id: int):
        body = request.data or {}
        if not body.get('receive_script'):
            return error('missing: receive_script', ErrorCode.MISSING_PARAMETER, 400)
        data = cancel_service.create_cancel_draft(
            principal=self.principal_id(request),
            listing_id=listing_id,
            receive_script=str(body['receive_script']),
        )
        return success(data)


class ListingCancelSubmitAPIView(AuthenticatedAPIView):
    throttle_classes = [MarketSubmitRateThrottle]

    @extend_schema(summary='署名を受けて取り下げを放送する', tags=['market'])
    def post(self, request, listing_id: int):
        body = request.data or {}
        missing = [k for k in ('template_id', 'signature', 'public_key')
                   if not body.get(k)]
        if missing:
            return error(f'missing: {", ".join(missing)}', ErrorCode.MISSING_PARAMETER, 400)
        data = cancel_service.submit_cancel(
            principal=self.principal_id(request),
            template_id=str(body['template_id']),
            signature_hex=str(body['signature']),
            public_key_hex=str(body['public_key']),
        )
        return success(data)
