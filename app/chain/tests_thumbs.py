"""
サムネイルの取り込み（documents/Specification.md §7.5・§5・§14-6）。

押さえるのは 4 つ:
  - **画像と PDF の 1 ページ目**だけ作る（テキストや SVG は作らない）
  - **再エンコードする**（利用者投稿由来の中身をそのまま配らない）
  - 1 件の上限に収める
  - 総量を超えたら **LRU で捨てる**
"""

import io
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from datetime import timedelta

from django.utils import timezone

from chain.models import NftCache
from chain.thumbs import _encode, _is_thumbnailable, enforce_total_cap, fetch_and_store

ORIGIN = 'aa' * 32 + '_0'


def _png(width=800, height=600, colour=(200, 60, 60)):
    from PIL import Image

    buffer = io.BytesIO()
    Image.new('RGB', (width, height), colour).save(buffer, format='PNG')
    return buffer.getvalue()


class ContentTypeTests(SimpleTestCase):
    def test_images_are_allowed(self):
        for kind in ('image/png', 'image/jpeg', 'image/webp', 'IMAGE/GIF'):
            self.assertTrue(_is_thumbnailable(kind), kind)

    def test_other_content_is_not(self):
        for kind in ('text/plain', 'video/mp4', '', None):
            self.assertFalse(_is_thumbnailable(kind), kind)

    def test_pdf_is_allowed(self):
        """同人誌のような PDF 作品も板で見分けられるようにする（§7.5）。"""
        for kind in ('application/pdf', 'APPLICATION/PDF', 'application/pdf; charset=binary'):
            self.assertTrue(_is_thumbnailable(kind), kind)

    @override_settings(THUMB_PDF_ENABLED=False)
    def test_pdf_can_be_turned_off(self):
        self.assertFalse(_is_thumbnailable('application/pdf'))

    def test_svg_is_refused(self):
        """SVG はスクリプトを含み得るので再エンコードの対象にしない。"""
        self.assertFalse(_is_thumbnailable('image/svg+xml'))


@override_settings(THUMB_MAX_EDGE_PX=64, THUMB_MAX_BYTES=50 * 1024)
class EncodeTests(SimpleTestCase):
    def test_it_shrinks_and_reencodes_to_webp(self):
        from PIL import Image

        data = _encode(_png(800, 600))
        self.assertIsNotNone(data)
        image = Image.open(io.BytesIO(data))
        self.assertEqual(image.format, 'WEBP')
        self.assertLessEqual(max(image.size), 64)

    def test_broken_input_is_dropped(self):
        self.assertIsNone(_encode(b'not an image at all'))


def _pdf(pages=2, width=600, height=800):
    """小さな PDF（Pillow が書ける）。"""
    from PIL import Image

    buffer = io.BytesIO()
    images = [Image.new('RGB', (width, height), (40, 90, 120 + 30 * n))
              for n in range(pages)]
    images[0].save(buffer, format='PDF', save_all=True, append_images=images[1:])
    return buffer.getvalue()


@override_settings(THUMB_MAX_EDGE_PX=64, THUMB_MAX_BYTES=50 * 1024)
class PdfEncodeTests(SimpleTestCase):
    """PDF は 1 ページ目をラスタライズしてから、画像と同じ道を通す。"""

    def test_a_pdf_becomes_a_webp_thumbnail(self):
        from PIL import Image

        data = _encode(_pdf(), 'application/pdf')
        if data is None:
            self.skipTest('pypdfium2 が入っていない環境（描画は無効）')
        image = Image.open(io.BytesIO(data))
        self.assertEqual(image.format, 'WEBP')
        self.assertLessEqual(max(image.size), 64)

    def test_it_renders_the_first_page(self):
        """2 ページ目の色ではなく 1 ページ目の色になっていること。"""
        from PIL import Image

        data = _encode(_pdf(pages=2), 'application/pdf')
        if data is None:
            self.skipTest('pypdfium2 が入っていない環境（描画は無効）')
        image = Image.open(io.BytesIO(data)).convert('RGB')
        r, g, b = image.getpixel((image.width // 2, image.height // 2))
        self.assertLess(abs(b - 120), 20, f'1 ページ目の色でない: {(r, g, b)}')

    def test_a_pdf_declared_but_not_a_pdf_is_dropped(self):
        """宣言だけ PDF の中身は触らない（マジックで弾く）。"""
        self.assertIsNone(_encode(b'<html>not a pdf</html>', 'application/pdf'))

    def test_a_corrupt_pdf_is_dropped_without_raising(self):
        self.assertIsNone(_encode(b'%PDF-1.4\nbroken', 'application/pdf'))

    @override_settings(THUMB_PDF_TIMEOUT_SECONDS=0)
    def test_a_slow_render_is_given_up_on(self):
        """時間切れでも例外にせず None（worker も画面も巻き込まない）。"""
        self.assertIsNone(_encode(_pdf(), 'application/pdf'))


@override_settings(THUMB_MAX_EDGE_PX=64)
class FetchTests(TestCase):
    def _response(self, content, content_type):
        response = mock.MagicMock()
        response.status_code = 200
        response.headers = {'Content-Type': content_type,
                            'Content-Length': str(len(content))}
        response.iter_content = lambda size: [content]
        response.__enter__ = lambda self_: self_
        response.__exit__ = lambda *a: False
        return response

    def test_an_image_is_stored(self):
        with mock.patch('chain.thumbs.requests.get',
                        return_value=self._response(_png(), 'image/png')):
            row = fetch_and_store(ORIGIN)
        self.assertIsNotNone(row)
        self.assertGreater(row.thumb_bytes, 0)
        self.assertEqual(row.content_type, 'image/webp', '再エンコードしていない')

    def test_a_pdf_is_stored_as_an_image_thumbnail(self):
        with mock.patch('chain.thumbs.requests.get',
                        return_value=self._response(_pdf(), 'application/pdf')):
            row = fetch_and_store(ORIGIN)
        if row is None:
            self.skipTest('pypdfium2 が入っていない環境（描画は無効）')
        self.assertGreater(row.thumb_bytes, 0)
        self.assertEqual(row.content_type, 'image/webp')

    def test_text_is_remembered_as_having_no_thumbnail(self):
        """毎回ゲートウェイに行かないよう、試したことは残す。"""
        with mock.patch('chain.thumbs.requests.get',
                        return_value=self._response(b'hello', 'text/plain')):
            self.assertIsNone(fetch_and_store(ORIGIN))
        row = NftCache.objects.get(nft_origin=ORIGIN)
        self.assertIsNotNone(row.fetched_at)
        self.assertFalse(row.thumb)

    def test_a_dead_gateway_is_not_fatal(self):
        import requests

        with mock.patch('chain.thumbs.requests.get',
                        side_effect=requests.RequestException('down')):
            self.assertIsNone(fetch_and_store(ORIGIN))
        self.assertIsNotNone(NftCache.objects.get(nft_origin=ORIGIN).fetched_at)


class LruTests(TestCase):
    def _row(self, origin, size, used_days_ago):
        return NftCache.objects.create(
            nft_origin=origin, thumb=b'x' * size, thumb_bytes=size,
            last_used_at=timezone.now() - timedelta(days=used_days_ago))

    @override_settings(THUMB_CACHE_MAX_BYTES_TOTAL=100)
    def test_the_least_recently_used_goes_first(self):
        old = self._row('old_0', 60, used_days_ago=30)
        fresh = self._row('new_0', 60, used_days_ago=1)

        dropped = enforce_total_cap()

        old.refresh_from_db(); fresh.refresh_from_db()
        self.assertEqual(dropped, 1)
        self.assertEqual(old.thumb_bytes, 0, '古い方が残っている')
        self.assertEqual(fresh.thumb_bytes, 60, '新しい方を捨てている')

    @override_settings(THUMB_CACHE_MAX_BYTES_TOTAL=10_000)
    def test_nothing_is_dropped_under_the_cap(self):
        self._row('a_0', 60, 1)
        self.assertEqual(enforce_total_cap(), 0)
