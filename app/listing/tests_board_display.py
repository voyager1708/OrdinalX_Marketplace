"""
板の見え方（2026-12-03 の指摘）。

アプリで見て出た 3 つ:
  ① タイトルが欲しい
  ② 概要が欲しい
  ③ txid は一覧に要らない（詳細で出す）

ordlock の出品は `product.Work` を持たないので、何もしないと
`nft_origin`（txid 由来）がそのまま並ぶ。題名と概要は**出品時に NFT の
メタデータから取って固定する**（売れた後に元が変わっても表示は動かさない）。

出品者の表示はプロフィールの**ニックネーム**（S022 の後に追加）。
username / paymail は識別子なので、人前に出す名前とは別に持つ。
"""

import re
from unittest import mock

from django.test import TestCase, override_settings

from bsv import PrivateKey

from listing.models import Listing, ListingStatus
from listing.ordlock import lock as build_ordlock
from listing.ordlock.v2.script import p2pkh
from listing.services import listing_service

PRINCIPAL = 228
NFT_ORIGIN = 'ab' * 32 + '_0'


def _listing(**overrides):
    payout = p2pkh(bytes([0x22]) * 20)
    script = build_ordlock(seller_pkh=bytes(20), payout_script=payout, price_satoshis=2_000)
    defaults = dict(
        nft_origin=NFT_ORIGIN, seller_principal=PRINCIPAL,
        payout_script=payout.hex(), cancel_pubkey='02' + '11' * 32,
        price_satoshis=2_000, ordlock_script_hex=script.hex(),
        listing_txid='cd' * 32, listed_outpoint='cd' * 32 + ':0',
        status=ListingStatus.ACTIVE, market_env='dev',
        title='Pepper&Carrot 第1話', description='(c) David Revoy / CC BY 4.0',
        seller_nickname='ぺっぱー工房',
    )
    defaults.update(overrides)
    return Listing.objects.create(**defaults)


@override_settings(MARKET_ENV='dev')
class BoardRowTests(TestCase):
    """一覧（HTMX のフラグメント）。"""

    def _html(self):
        from django.template.loader import render_to_string
        return render_to_string('market/partials/board.html',
                                {'listings': [self.listing], 'is_empty': False})

    def _text(self):
        """**見えるところ**だけを見る。

        origin はサムネイルの URL（`/market/api/v1/nft/<origin>/thumb`）に
        どうしても入るが、それは利用者の目には出ない。判定したいのは
        「作品名の代わりに txid が**並んでいない**こと」なので、タグと属性を
        落としたテキストで見る。
        """
        return re.sub(r'<[^>]+>', ' ', self._html())

    def setUp(self):
        self.listing = _listing()

    def test_the_title_is_shown(self):
        self.assertIn('Pepper&amp;Carrot 第1話', self._html())

    def test_the_description_is_shown(self):
        self.assertIn('David Revoy', self._html())

    def test_the_txid_is_not_shown(self):
        """**ここが指摘の核**。作品名の代わりに txid が並ばないこと。"""
        text = self._text()
        self.assertNotIn(self.listing.nft_origin[:32], text)
        self.assertNotIn(self.listing.listing_txid[:32], text)

    def test_the_seller_is_the_nickname(self):
        self.assertIn('ぺっぱー工房', self._html())

    def test_a_listing_without_a_title_does_not_fall_back_to_the_txid(self):
        self.listing.title = ''
        self.listing.save(update_fields=['title'])
        self.assertIn('（名称未設定）', self._html())
        self.assertNotIn(self.listing.nft_origin[:32], self._text())

    def test_a_seller_without_a_nickname_is_not_named_by_their_paymail(self):
        """名乗っていない人の識別子を勝手に晒さない。"""
        self.listing.seller_nickname = ''
        self.listing.seller_paymail = 'doujin1@spv.buxbit.net'
        self.listing.save(update_fields=['seller_nickname', 'seller_paymail'])
        html = self._html()
        self.assertIn('名無しの出品者', html)
        self.assertNotIn('doujin1@spv.buxbit.net', html)


@override_settings(MARKET_ENV='dev', MARKET_FEE_BPS=250)
class DetailTests(TestCase):
    """詳細（購入画面）。識別子はここで出す。"""

    def setUp(self):
        self.listing = _listing()

    def _html(self):
        from django.template.loader import render_to_string
        return render_to_string('market/buy.html', {
            'listing': self.listing, 'fee_percent': '2.5', 'kit_urls': {},
        })

    def test_the_identifiers_are_shown_here(self):
        html = self._html()
        self.assertIn(self.listing.nft_origin, html, 'origin が詳細にも無い')
        self.assertIn(self.listing.listing_txid, html, '出品 tx が詳細にも無い')

    def test_the_title_and_description_are_shown(self):
        html = self._html()
        self.assertIn('Pepper&amp;Carrot 第1話', html)
        self.assertIn('David Revoy', html)


@override_settings(MARKET_ENV='dev', MARKET_DEV_PRINCIPALS=[str(PRINCIPAL)],
                   BE_API_BASE_URL='http://be.invalid:8002',
                   MARKET_GATE_WIF=PrivateKey().wif(), MARKET_MIN_PRICE_SATOSHIS=1_000)
class TitleCaptureTests(TestCase):
    """題名と概要は**出品時に NFT のメタデータから**取る。"""

    NFTS = {'results': [{
        'nft_origin': NFT_ORIGIN,
        'name': 'Pepper&Carrot 第1話 空とぶポーション',
        'original_file_name': 'pepper-carrot-ep01-ja.pdf',
        'additional_info': '(c) David Revoy / www.peppercarrot.com / CC BY 4.0',
        'content_type': 'application/pdf',
    }]}

    def _draft(self, nfts=None):
        with mock.patch('listing.be_client.BackendClient.bsv_legacy_addresses',
                        return_value={'Address': ['189XnL6VxQA4Z4kqpzsZpYxQVSsrpXviWv']}), \
             mock.patch('listing.be_client.BackendClient.list_nfts',
                        return_value=self.NFTS if nfts is None else nfts):
            return listing_service.create_custodial_listing_draft(
                principal=PRINCIPAL, token='t', nft_origin=NFT_ORIGIN,
                price_satoshis=2_000, seller_nickname='ぺっぱー工房')

    def test_it_takes_the_name_and_info_from_the_nft(self):
        data = self._draft()
        row = Listing.objects.get(id=data['listing_id'])
        self.assertEqual(row.title, 'Pepper&Carrot 第1話 空とぶポーション')
        self.assertIn('David Revoy', row.description)
        self.assertEqual(row.seller_nickname, 'ぺっぱー工房')

    def test_a_missing_name_falls_back_to_the_file_name(self):
        rows = {'results': [dict(self.NFTS['results'][0], name='')]}
        data = self._draft(nfts=rows)
        self.assertEqual(Listing.objects.get(id=data['listing_id']).title,
                         'pepper-carrot-ep01-ja.pdf')

    def test_a_backend_hiccup_does_not_stop_the_listing(self):
        """題名が取れないだけで出品は止めない。"""
        with mock.patch('listing.be_client.BackendClient.bsv_legacy_addresses',
                        return_value={'Address': ['189XnL6VxQA4Z4kqpzsZpYxQVSsrpXviWv']}), \
             mock.patch('listing.be_client.BackendClient.list_nfts',
                        side_effect=RuntimeError('be down')):
            data = listing_service.create_custodial_listing_draft(
                principal=PRINCIPAL, token='t', nft_origin=NFT_ORIGIN,
                price_satoshis=2_000)
        self.assertEqual(Listing.objects.get(id=data['listing_id']).title, '')
