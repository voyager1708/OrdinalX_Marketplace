"""
無償公開（S009 §17.5）。

購入は**所有権（NFT）の移転**であって、閲覧権の解錠ではない。本体は平文で
チェーン上にあるので、origin を知っていれば誰でも読める。`public_content` は
それを**市場の画面に出すかどうか**を切り替えるだけの印で、アクセス制御ではない。

押さえるのは 3 つ:
  - フラグが降りている間は読む導線が出ない（＝ 既定で board も詳細も今まで通り）
  - フラグを立てると詳細に「全ページを読む」が出て、一覧には印が付く
  - ゲートウェイの設定を空にすると導線だけが消える（板とサムネは壊れない）
"""

import json
import re
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse

from bsv import PrivateKey

from listing.models import Listing, ListingStatus
from listing.services import listing_service

NFT_ORIGIN = 'ab' * 32 + '_0'
GATEWAY = 'https://ordfs.network/content/{origin}'


def _listing(**overrides):
    fields = {
        'nft_origin': NFT_ORIGIN,
        'seller_principal': 228,
        'payout_script': '76a914' + '00' * 20 + '88ac',
        'price_satoshis': 2_000,
        'status': ListingStatus.ACTIVE,
        'market_env': 'dev',
        'title': 'Pepper&Carrot 第1話',
    }
    fields.update(overrides)
    return Listing.objects.create(**fields)


@override_settings(MARKET_ENV='dev', MARKET_CONTENT_GATEWAY=GATEWAY)
class ContentUrlTests(TestCase):
    """`Listing.content_url` — 導線を出すかどうかの判断はここ 1 箇所。"""

    def test_a_listing_is_not_public_by_default(self):
        self.assertFalse(_listing().public_content)

    def test_no_url_while_the_flag_is_down(self):
        self.assertEqual(_listing().content_url, '')

    def test_the_url_points_at_the_gateway(self):
        listing = _listing(public_content=True)
        self.assertEqual(listing.content_url,
                         f'https://ordfs.network/content/{NFT_ORIGIN}')

    @override_settings(MARKET_CONTENT_GATEWAY='')
    def test_clearing_the_gateway_removes_the_link(self):
        """ゲートウェイが信用できなくなったときの逃げ道（設定 1 つで導線が消える）。"""
        self.assertEqual(_listing(public_content=True).content_url, '')


@override_settings(MARKET_ENV='dev', MARKET_CONTENT_GATEWAY=GATEWAY)
class BoardTests(TestCase):
    """一覧には印だけ。読む導線は詳細に置く。"""

    def _html(self, **overrides):
        from django.template.loader import render_to_string
        return render_to_string('market/partials/board.html',
                                {'listings': [_listing(**overrides)], 'is_empty': False})

    def test_nothing_is_added_while_the_flag_is_down(self):
        self.assertNotIn('無償公開', self._html())

    def test_the_mark_is_shown_when_public(self):
        self.assertIn('無償公開', self._html(public_content=True))

    def test_the_price_slot_carries_the_mark_instead(self):
        """価格の代わりに出す（2026-12-08 の指示）。買わずに読めることを先に出す。"""
        html = self._html(public_content=True)
        self.assertNotIn('2,000', html, '無償公開の行に金額が残っている')

    def test_an_ordinary_listing_still_shows_its_price(self):
        self.assertIn('2,000', self._html())

    def test_the_row_still_links_to_the_detail_page(self):
        """一覧から直接ゲートウェイへ飛ばさない（詳細で出典と識別子を見せる）。"""
        self.assertNotIn('ordfs.network', self._html(public_content=True))


@override_settings(MARKET_ENV='dev', MARKET_CONTENT_GATEWAY=GATEWAY)
class DetailTests(TestCase):
    """詳細（購入画面）。買わずに読める作品はここから読ませる。"""

    def _html(self, **overrides):
        from django.template.loader import render_to_string
        return render_to_string('market/buy.html', {
            'listing': _listing(**overrides), 'fee_percent': '2.5', 'kit_urls': {},
        })

    def test_no_link_while_the_flag_is_down(self):
        html = self._html()
        self.assertNotIn('ordfs.network', html)
        self.assertNotIn('全ページを読む', html)

    def test_the_link_is_shown_when_public(self):
        html = self._html(public_content=True)
        self.assertIn(f'https://ordfs.network/content/{NFT_ORIGIN}', html)
        self.assertIn('全ページを読む', html)

    def test_it_says_buying_is_still_possible(self):
        """板で価格を「無償公開」に替えた分、ここで打ち消す（2026-12-08）。"""
        html = self._html(public_content=True)
        self.assertIn('購入も可能です', html)
        self.assertIn('2,000', html, '価格は消さない（購入が起きる画面）')

    def test_an_ordinary_listing_does_not_say_it(self):
        self.assertNotIn('購入も可能です', self._html())

    def test_the_link_does_not_hand_the_gateway_a_window_handle(self):
        """別タブで開く以上 `noopener` は要る（開いた先に window を渡さない）。"""
        link = re.search(r'<a[^>]*ordfs\.network[^>]*>', self._html(public_content=True))
        self.assertIsNotNone(link, '読む導線が見つからない')
        self.assertIn('noopener', link.group(0))


@override_settings(MARKET_ENV='dev', MARKET_CONTENT_GATEWAY=GATEWAY)
class ApiTests(TestCase):
    """板の API にも出す（画面以外の面でも同じ判断ができるように）。"""

    def test_the_flag_and_url_are_in_the_listing(self):
        from django.urls import reverse
        _listing(public_content=True)
        row = self.client.get(reverse('market:listings')).json()['data']['listings'][0]
        self.assertTrue(row['public_content'])
        self.assertEqual(row['content_url'],
                         f'https://ordfs.network/content/{NFT_ORIGIN}')

    def test_a_private_listing_carries_an_empty_url(self):
        from django.urls import reverse
        _listing()
        row = self.client.get(reverse('market:listings')).json()['data']['listings'][0]
        self.assertFalse(row['public_content'])
        self.assertEqual(row['content_url'], '')


@override_settings(MARKET_ENV='dev', MARKET_CONTENT_GATEWAY=GATEWAY,
                   MARKET_DEV_PRINCIPALS=['228'],
                   BE_API_BASE_URL='http://be.invalid:8002',
                   MARKET_GATE_WIF=PrivateKey().wif(),
                   MARKET_MIN_PRICE_SATOSHIS=1_000)
class SetAtListingTimeTests(TestCase):
    """出品画面のチェックボックス（§17.5）。売り手が自分で立てる。"""

    def _draft(self, **overrides):
        kwargs = dict(principal=228, token='t', nft_origin=NFT_ORIGIN,
                      price_satoshis=10_000)
        kwargs.update(overrides)
        with mock.patch('listing.be_client.BackendClient.bsv_legacy_addresses',
                        return_value={'Address': ['189XnL6VxQA4Z4kqpzsZpYxQVSsrpXviWv']}):
            return listing_service.create_custodial_listing_draft(**kwargs)

    def test_the_flag_is_off_unless_asked_for(self):
        listing = Listing.objects.get(pk=self._draft()['listing_id'])
        self.assertFalse(listing.public_content)

    def test_the_seller_can_turn_it_on_while_listing(self):
        listing = Listing.objects.get(pk=self._draft(public_content=True)['listing_id'])
        self.assertTrue(listing.public_content)


@override_settings(MARKET_ENV='dev', MARKET_CONTENT_GATEWAY=GATEWAY)
class ToggleTests(TestCase):
    """出品したあとの切り替え。チェーンに書いていない印なので動かせる。"""

    def setUp(self):
        self.listing = _listing(seller_principal=228)

    def _post(self, principal, payload):
        """認証は差し替え点（`set_verifier`）から入れる。BE は叩かない。"""
        from yp_marketplace.auth import Principal, TokenVerifier, set_verifier

        class _Stub(TokenVerifier):
            def verify(self, token):
                return Principal(be_user_id=principal, username='seller')

        set_verifier(_Stub())
        try:
            return self.client.post(
                reverse('market:listing-public-content', args=[self.listing.id]),
                data=json.dumps(payload), content_type='application/json',
                HTTP_AUTHORIZATION='Bearer t')
        finally:
            set_verifier(None)

    def test_the_seller_can_turn_it_on(self):
        response = self._post(228, {'public_content': True})
        self.assertEqual(response.status_code, 200)
        self.listing.refresh_from_db()
        self.assertTrue(self.listing.public_content)
        self.assertIn(NFT_ORIGIN, response.json()['data']['content_url'])

    def test_the_seller_can_turn_it_off_again(self):
        self.listing.public_content = True
        self.listing.save(update_fields=['public_content'])
        self._post(228, {'public_content': False})
        self.listing.refresh_from_db()
        self.assertFalse(self.listing.public_content)
        self.assertEqual(self.listing.content_url, '')

    def test_someone_else_cannot_touch_it(self):
        """他人の出品を無償公開にできてはいけない（作品を勝手に配れてしまう）。"""
        response = self._post(999, {'public_content': True})
        self.assertEqual(response.status_code, 403)
        self.listing.refresh_from_db()
        self.assertFalse(self.listing.public_content)

    def test_the_flag_is_required(self):
        response = self._post(228, {})
        self.assertEqual(response.status_code, 400)

    def test_a_sold_listing_can_still_be_opened(self):
        """売れた後に「やはり読ませたい」はありうる。禁じる理由が無い。"""
        self.listing.status = ListingStatus.SOLD
        self.listing.save(update_fields=['status'])
        self.assertEqual(self._post(228, {'public_content': True}).status_code, 200)
