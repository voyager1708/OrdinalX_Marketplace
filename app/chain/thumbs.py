"""
サムネイルの取り込み（documents/Specification.md §7.5・§5・§14-6）。

チェーン上の本体は ORDFS 系のゲートウェイから取る。**再エンコードしてから**
保存する（利用者投稿由来なので、content-type のホワイトリストと合わせないと
「画像のふりをした何か」をそのまま配ることになる）。

守ること:
  - 画像と **PDF の 1 ページ目**だけ。それ以外は作らない（テキストや動画は
    アイコンのまま）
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

# PDF は 1 ページ目をラスタライズしてから同じ経路に乗せる（§7.5）。
# 同人誌のような PDF 作品が板で見分けられないと、表紙が無いのと同じになる。
PDF_TYPES = ('application/pdf', 'application/x-pdf')
PDF_MAGIC = b'%PDF-'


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

    thumb = _encode(content, content_type)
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


def _is_pdf(content_type: Optional[str]) -> bool:
    kind = (content_type or '').lower().split(';')[0].strip()
    return kind in PDF_TYPES and bool(getattr(settings, 'THUMB_PDF_ENABLED', True))


def _is_thumbnailable(content_type: Optional[str]) -> bool:
    kind = (content_type or '').lower()
    if _is_pdf(kind):
        return True
    if not kind.startswith(ALLOWED_PREFIX):
        return False
    return not any(kind.endswith(skip) for skip in SKIP_SUBTYPES)


# 1 ページ目を PNG にして標準出力へ返すだけの小さなプログラム。
# **別プロセスで動かす**のが要点: 利用者が刻んだ PDF を web プロセスの中で
# 開かない（パーサの事故が刺さる面を分ける）。時間も別プロセスなら切れる。
_RENDER_SOURCE = """
import sys
import pypdfium2 as pdfium

data = sys.stdin.buffer.read()
doc = pdfium.PdfDocument(data)
try:
    if len(doc) < 1:
        raise SystemExit(2)
    page = doc[0]
    bitmap = page.render(scale=RENDER_SCALE)
    image = bitmap.to_pil().convert('RGB')
    image.save(sys.stdout.buffer, format='PNG')
finally:
    doc.close()
"""


def _render_pdf_first_page(content: bytes) -> Optional[bytes]:
    """PDF の 1 ページ目を PNG にする。描けなければ None。

    pypdfium2（PDFium 同梱の wheel）を**子プロセス**で使う。落ちても
    時間切れでも、こちらは None を返すだけで worker も画面も巻き込まない。
    """
    import subprocess
    import sys

    if not content.startswith(PDF_MAGIC):
        return None          # 宣言が PDF でも中身が違うなら触らない

    max_edge = int(getattr(settings, 'THUMB_MAX_EDGE_PX', 512))
    timeout = int(getattr(settings, 'THUMB_PDF_TIMEOUT_SECONDS', 20))
    # 1 ページ目の長辺が max_edge 程度になる倍率（PDF の 1pt = 1/72 inch）。
    # 大きすぎる倍率で巨大なビットマップを作らないよう、上限も掛ける。
    scale = min(max(max_edge / 612.0, 0.5), 2.0)

    source = _RENDER_SOURCE.replace('RENDER_SCALE', repr(scale))
    try:
        done = subprocess.run([sys.executable, '-c', source], input=content,
                              capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        logger.info('pdf render timed out after %ss', timeout)
        return None
    except Exception as exc:                # noqa: BLE001 — 実行自体の失敗
        logger.info('pdf render could not start: %s', exc.__class__.__name__)
        return None

    if done.returncode != 0 or not done.stdout:
        detail = (done.stderr or b'')[-200:].decode('utf-8', 'replace').strip()
        logger.info('pdf render failed (rc=%s) %s', done.returncode, detail)
        return None
    return done.stdout


def _encode(content: bytes, content_type: Optional[str] = None) -> Optional[bytes]:
    """長辺を縮めて WebP に**再エンコード**する。読めなければ None。

    PDF は先に 1 ページ目をラスタライズしてから、画像と同じ道を通す。
    """
    try:
        from PIL import Image
    except ImportError:                     # pragma: no cover
        logger.warning('Pillow is not installed; thumbnails are disabled')
        return None

    if _is_pdf(content_type) or content.startswith(PDF_MAGIC):
        content = _render_pdf_first_page(content)
        if content is None:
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
