"""
サムネイルの取り込み（documents/Specification.md §7.5・§5・§14-6）。

チェーン上の本体は ORDFS 系のゲートウェイから取る。**再エンコードしてから**
保存する（利用者投稿由来なので、content-type のホワイトリストと合わせないと
「画像のふりをした何か」をそのまま配ることになる）。

守ること:
  - 画像だけ。それ以外は作らない（テキストや動画はアイコンのまま）
  - 1 件 `THUMB_MAX_BYTES`（既定 50 KB）・長辺 `THUMB_MAX_EDGE_PX`（既定 512px）
  - 総量 `THUMB_CACHE_MAX_BYTES_TOTAL` を超えたら **LRU で捨てる**
  - 取れなかったことも記録する（毎回ゲートウェイへ行かない）
"""

from __future__ import annotations

import io
import logging
from typing import Optional

import requests
from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from chain.models import NftCache

logger = logging.getLogger('market.thumbs')

# 1Sat の本体を返すゲートウェイ。**User-Agent を付けないと 403**（実測）
GATEWAYS = (
    'https://ordfs.network/content/{origin}',
    'https://ordinals.gorillapool.io/content/{origin}',
)
USER_AGENT = 'OrdinalX-Market/1.0'
FETCH_TIMEOUT_SECONDS = 15
# 取りに行く本体の上限。これを超えるものはサムネを作らない（§5 のディスク注意）
SOURCE_MAX_BYTES = 8 * 1024 * 1024

ALLOWED_PREFIX = 'image/'
# アニメーションや SVG は再エンコードの対象外（SVG はスクリプトを含み得る）
SKIP_SUBTYPES = ('svg+xml',)


def fetch_and_store(origin: str) -> Optional[NftCache]:
    """本体を取ってサムネを作り、キャッシュに入れる。作れなければ None。"""
    row, _ = NftCache.objects.get_or_create(nft_origin=origin)

    content, content_type = _fetch(origin)
    row.fetched_at = timezone.now()
    if content is None:
        row.save(update_fields=['fetched_at'])
        return None

    row.content_type = content_type or ''
    if not _is_thumbnailable(content_type):
        # 画像でないものは「取りに行った」事実だけ残す（毎回行かないため）
        row.save(update_fields=['content_type', 'fetched_at'])
        return None

    thumb = _encode(content)
    if thumb is None:
        row.save(update_fields=['content_type', 'fetched_at'])
        return None

    row.thumb = thumb
    row.thumb_bytes = len(thumb)
    row.content_type = 'image/webp'
    row.last_used_at = timezone.now()
    row.save(update_fields=['thumb', 'thumb_bytes', 'content_type',
                            'fetched_at', 'last_used_at'])
    enforce_total_cap()
    logger.info('thumb stored for %s (%s bytes)', origin[:20], len(thumb))
    return row


def _fetch(origin: str):
    """ゲートウェイを順に試す。大きすぎる本体は途中で諦める。"""
    for template in GATEWAYS:
        url = template.format(origin=origin)
        try:
            with requests.get(url, timeout=FETCH_TIMEOUT_SECONDS, stream=True,
                              headers={'User-Agent': USER_AGENT}) as response:
                if response.status_code != 200:
                    continue
                declared = int(response.headers.get('Content-Length') or 0)
                if declared > SOURCE_MAX_BYTES:
                    logger.info('%s is %s bytes; too large for a thumb',
                                origin[:20], declared)
                    return None, response.headers.get('Content-Type')
                body = b''
                for chunk in response.iter_content(64 * 1024):
                    body += chunk
                    if len(body) > SOURCE_MAX_BYTES:
                        return None, response.headers.get('Content-Type')
                return body, (response.headers.get('Content-Type') or '').split(';')[0]
        except requests.RequestException as exc:
            logger.info('gateway %s failed for %s: %s', url[:30], origin[:20],
                        exc.__class__.__name__)
    return None, None


def _is_thumbnailable(content_type: Optional[str]) -> bool:
    kind = (content_type or '').lower()
    if not kind.startswith(ALLOWED_PREFIX):
        return False
    return not any(kind.endswith(skip) for skip in SKIP_SUBTYPES)


def _encode(content: bytes) -> Optional[bytes]:
    """長辺を縮めて WebP に**再エンコード**する。読めなければ None。"""
    try:
        from PIL import Image
    except ImportError:                     # pragma: no cover
        logger.warning('Pillow is not installed; thumbnails are disabled')
        return None

    max_edge = getattr(settings, 'THUMB_MAX_EDGE_PX', 512)
    max_bytes = getattr(settings, 'THUMB_MAX_BYTES', 50 * 1024)

    try:
        image = Image.open(io.BytesIO(content))
        image.load()
    except Exception:                       # noqa: BLE001 — 壊れた画像は捨てる
        return None

    if image.mode not in ('RGB', 'RGBA'):
        image = image.convert('RGBA' if 'A' in image.mode else 'RGB')
    image.thumbnail((max_edge, max_edge))

    # 上限に収まるまで品質を落とす（それでも駄目なら諦める）
    for quality in (80, 60, 45, 30):
        buffer = io.BytesIO()
        image.save(buffer, format='WEBP', quality=quality, method=4)
        data = buffer.getvalue()
        if len(data) <= max_bytes:
            return data
    return None


def enforce_total_cap() -> int:
    """総量上限を超えた分を **LRU で** 捨てる。捨てた件数を返す。"""
    cap = getattr(settings, 'THUMB_CACHE_MAX_BYTES_TOTAL', 256 * 1024 * 1024)
    total = NftCache.objects.aggregate(total=Sum('thumb_bytes'))['total'] or 0
    if total <= cap:
        return 0

    dropped = 0
    rows = (NftCache.objects.exclude(thumb=None)
            .order_by('last_used_at', 'id').values_list('pk', 'thumb_bytes'))
    for pk, size in rows:
        NftCache.objects.filter(pk=pk).update(thumb=None, thumb_bytes=0)
        total -= size or 0
        dropped += 1
        if total <= cap:
            break
    logger.info('thumb cache over cap; dropped %s entries (LRU)', dropped)
    return dropped
