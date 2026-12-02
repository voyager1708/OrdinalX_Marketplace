"""
custodial の出品（S022）。

NC との違いは「誰が鍵を持っているか」だけで、チェーン上の形は同じ OrdLock。

    NC        : 端末がロックを組み直して検証 → 端末が署名 → 市場が放送
    custodial : **市場がロックを組む** → BE が署名して放送（画面が FE の BFF
                経由で呼ぶ。KEK は BE のセッションにしかない） → 市場は
                放送済みの tx を**チェーンで確かめてから**記帳する

押さえるのは 4 つ:
  - 取り下げの鍵は**市場のゲート鍵**（custodial の売り手は OrdLock を解けない）。
    鍵が無ければ出品させない — 取り下げられない出品は罠
  - 売上の受取先は BE が知っているアドレス（市場が勝手に決めない）
  - confirm は BE の応答を**鵜呑みにしない**。実際の tx にロックが 1 sat で
    載っていることをチェーンで見る
  - 取り下げは市場が代行するが、**戻り先は出品時に固定した売り手の受取先だけ**
"""

from unittest import mock

from django.test import TestCase, override_settings

from bsv import PrivateKey
from bsv.hash import hash160

from listing.models import (
    EventKind,
    GateMode,
    Listing,
    ListingEvent,
    ListingStatus,
    TxTemplate,
)
from listing.ordlock import decode as decode_ordlock
from listing.ordlock.gate import is_gated
from listing.ordlock.v2.script import p2pkh
from listing.services import cancel_service, listing_service
from yp_marketplace.api.errors import MarketError

PRINCIPAL = 228
TOKEN = 't'
NFT_ORIGIN = 'ab' * 32 + '_0'
SELLER_ADDRESS = '189XnL6VxQA4Z4kqpzsZpYxQVSsrpXviWv'
GATE_WIF = PrivateKey().wif()


def _addresses(address=SELLER_ADDRESS):
    return {'Address': [address]}


@override_settings(MARKET_ENV='dev', MARKET_DEV_PRINCIPALS=[str(PRINCIPAL)],
                   BE_API_BASE_URL='http://be.invalid:8002',
                   MARKET_GATE_WIF=GATE_WIF, MARKET_MIN_PRICE_SATOSHIS=1_000)
class CustodialDraftTests(TestCase):
    def _draft(self, **overrides):
        kwargs = dict(principal=PRINCIPAL, token=TOKEN, nft_origin=NFT_ORIGIN,
                      price_satoshis=10_000)
        kwargs.update(overrides)
        with mock.patch('listing.be_client.BackendClient.bsv_legacy_addresses',
                        return_value=_addresses()):
            return listing_service.create_custodial_listing_draft(**kwargs)

    def test_the_lock_burns_the_market_key_as_the_cancel_key(self):
        """custodial の売り手は OrdLock を解けないので、市場が代行する。"""
        data = self._draft()
        listing = Listing.objects.get(id=data['listing_id'])
        expected = PrivateKey(GATE_WIF).public_key().serialize()

        self.assertTrue(listing.seller_custodial)
        self.assertEqual(listing.cancel_pubkey, expected.hex())
        decoded = decode_ordlock(bytes.fromhex(listing.ordlock_script_hex))
        self.assertEqual(decoded.seller_pkh, hash160(expected))

    def test_the_payout_comes_from_the_backend(self):
        """売上の受取先を市場が勝手に決めない。"""
        data = self._draft()
        listing = Listing.objects.get(id=data['listing_id'])
        self.assertEqual(listing.payout_script, p2pkh(
            __import__('bsv.utils', fromlist=['x']).address_to_public_key_hash(
                SELLER_ADDRESS)).hex())
        decoded = decode_ordlock(bytes.fromhex(listing.ordlock_script_hex))
        self.assertEqual(decoded.price_satoshis, 10_000)

    def test_nothing_is_broadcast_yet(self):
        data = self._draft()
        listing = Listing.objects.get(id=data['listing_id'])
        self.assertEqual(listing.status, ListingStatus.DRAFT)
        self.assertEqual(listing.listing_txid, '')
        self.assertEqual(data['send_path'], '/api/v1/nft/locking-script/send')

    def test_the_market_only_mode_also_works(self):
        data = self._draft(gate_mode=GateMode.MARKET_ONLY)
        self.assertTrue(is_gated(bytes.fromhex(data['ordlock_script_hex'])))

    @override_settings(MARKET_GATE_WIF='')
    def test_without_the_market_key_it_refuses(self):
        """取り下げられない出品を作らない。"""
        with self.assertRaises(MarketError) as exc:
            self._draft()
        self.assertIn('MARKET_GATE_WIF', str(exc.exception))

    def test_a_price_below_the_floor_is_refused(self):
        with self.assertRaises(MarketError):
            self._draft(price_satoshis=1)

    def test_the_backend_must_return_an_address(self):
        with mock.patch('listing.be_client.BackendClient.bsv_legacy_addresses',
                        return_value={'Address': []}):
            with self.assertRaises(MarketError):
                listing_service.create_custodial_listing_draft(
                    principal=PRINCIPAL, token=TOKEN, nft_origin=NFT_ORIGIN,
                    price_satoshis=10_000)


@override_settings(MARKET_ENV='dev', MARKET_DEV_PRINCIPALS=[str(PRINCIPAL)],
                   BE_API_BASE_URL='http://be.invalid:8002',
                   MARKET_GATE_WIF=GATE_WIF, MARKET_MIN_PRICE_SATOSHIS=1_000)
class CustodialConfirmTests(TestCase):
    TXID = 'cd' * 32

    def setUp(self):
        with mock.patch('listing.be_client.BackendClient.bsv_legacy_addresses',
                        return_value=_addresses()):
            self.draft = listing_service.create_custodial_listing_draft(
                principal=PRINCIPAL, token=TOKEN, nft_origin=NFT_ORIGIN,
                price_satoshis=10_000)
        self.listing = Listing.objects.get(id=self.draft['listing_id'])

    def _raw_tx(self, lock_hex, satoshis=1, vout=0):
        """その出力を持つ tx の生 hex（最小形）。"""
        from bsv import Transaction, TransactionInput, TransactionOutput
        from bsv.script import Script

        tx = Transaction()
        tx.add_input(TransactionInput(source_txid='ef' * 32, source_output_index=0,
                                      unlocking_script=Script('')))
        outs = []
        for _ in range(vout):
            outs.append(TransactionOutput(locking_script=Script(p2pkh(bytes(20)).hex()),
                                          satoshis=546))
        outs.append(TransactionOutput(locking_script=Script(lock_hex), satoshis=satoshis))
        for out in outs:
            tx.add_output(out)
        return tx.hex()

    def _confirm(self, raw_hex, txid=None):
        with mock.patch('listing.services.chain.raw_tx', return_value=raw_hex):
            return listing_service.confirm_custodial_listing(
                principal=PRINCIPAL, listing_id=self.listing.id, txid=txid or self.TXID)

    def test_it_goes_pending_when_the_chain_shows_the_lock(self):
        with mock.patch('listing.services.reconcile_service.reconcile_listing'):
            result = self._confirm(self._raw_tx(self.listing.ordlock_script_hex))
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, ListingStatus.PENDING)
        self.assertEqual(self.listing.listed_outpoint, f'{self.TXID}:0')
        self.assertEqual(result['txid'], self.TXID)
        self.assertTrue(ListingEvent.objects.filter(
            listing=self.listing, kind=EventKind.BROADCAST_OK).exists())

    def test_it_finds_the_lock_at_any_output_index(self):
        with mock.patch('listing.services.reconcile_service.reconcile_listing'):
            self._confirm(self._raw_tx(self.listing.ordlock_script_hex, vout=2))
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.listed_outpoint, f'{self.TXID}:2')

    def test_a_transaction_without_our_lock_is_refused(self):
        """BE の応答を鵜呑みにしない。"""
        other = p2pkh(bytes([0x33]) * 20).hex()
        with self.assertRaises(MarketError):
            self._confirm(self._raw_tx(other))
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, ListingStatus.DRAFT)

    def test_a_lock_that_is_not_one_satoshi_is_refused(self):
        with self.assertRaises(MarketError):
            self._confirm(self._raw_tx(self.listing.ordlock_script_hex, satoshis=2))

    def test_someone_else_cannot_confirm_it(self):
        with self.assertRaises(MarketError):
            with mock.patch('listing.services.chain.raw_tx',
                            return_value=self._raw_tx(self.listing.ordlock_script_hex)):
                listing_service.confirm_custodial_listing(
                    principal=999, listing_id=self.listing.id, txid=self.TXID)

    def test_a_malformed_txid_is_refused(self):
        with self.assertRaises(MarketError):
            listing_service.confirm_custodial_listing(
                principal=PRINCIPAL, listing_id=self.listing.id, txid='not-a-txid')


@override_settings(MARKET_ENV='dev', MARKET_GATE_WIF=GATE_WIF,
                   MARKET_FEE_WALLET_WIF=PrivateKey().wif())
class CustodialCancelTests(TestCase):
    def setUp(self):
        key = PrivateKey(GATE_WIF)
        pub = key.public_key().serialize()
        payout = p2pkh(bytes([0x22]) * 20)
        from listing.ordlock import lock as build_ordlock
        script = build_ordlock(seller_pkh=hash160(pub), payout_script=payout,
                               price_satoshis=10_000)
        self.listing = Listing.objects.create(
            nft_origin=NFT_ORIGIN, seller_principal=PRINCIPAL,
            payout_script=payout.hex(), cancel_pubkey=pub.hex(),
            price_satoshis=10_000, ordlock_script_hex=script.hex(),
            listing_txid='ab' * 32, listed_outpoint='ab' * 32 + ':0',
            status=ListingStatus.ACTIVE, market_env='dev', seller_custodial=True)

    def test_an_nc_listing_is_not_cancelled_by_the_market(self):
        """端末で署名できる出品を市場が代行しない（鍵の持ち主を混ぜない）。"""
        self.listing.seller_custodial = False
        self.listing.save(update_fields=['seller_custodial'])
        with self.assertRaises(MarketError):
            cancel_service.cancel_custodial(principal=PRINCIPAL,
                                            listing_id=self.listing.id)

    @override_settings(MARKET_GATE_WIF=PrivateKey().wif())
    def test_a_listing_locked_with_another_key_is_refused(self):
        with self.assertRaises(MarketError):
            cancel_service.cancel_custodial(principal=PRINCIPAL,
                                            listing_id=self.listing.id)

    def test_the_return_output_is_the_sellers_payout(self):
        """市場にできるのは「出品時に固定した戻り先へ返す」ことだけ。"""
        captured = {}

        def _fake_assemble(listing, row, signature, public_key, signer=None):
            captured['outputs'] = row.outputs
            return '00'

        with mock.patch('listing.services.cancel_service._assemble_cancel_tx',
                        side_effect=_fake_assemble), \
             mock.patch('listing.services.chain.broadcast', return_value='ff' * 32):
            cancel_service.cancel_custodial(principal=PRINCIPAL, listing_id=self.listing.id)

        self.assertEqual(captured['outputs'][0]['locking_script'], self.listing.payout_script)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, ListingStatus.CANCELLED)
