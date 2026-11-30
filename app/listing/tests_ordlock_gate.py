"""
市場限定モードのゲート（S021 §4）。

**購入の枝だけ**市場の署名を要求する 41 バイトを、v1 のロックの手前に置く。
押さえるのは 4 つで、どれか外れるとゲートの意味が無くなる:

  - 市場の署名があれば買える／**無ければ買えない**
  - 他人の署名では買えない（鍵でなければ通らない）
  - **署名を流用して ordinal の宛先を差し替えられない**（front-running 耐性。
    署名の範囲 `ALL|ANYONECANPAY|FORKID` が全出力を含むため）
  - **取り下げは売り手の鍵だけで通る**（市場の鍵が失われても資産は閉じ込め
    られない）

判定はローカルのインタプリタ（`bsv.script.spend`）で実際に実行して行う。
mainnet での受理は S021 §4 の検証 2〜5 で別途確認する（スクリプトの自作は
v2 を `OP_2MUL` で失った経緯があるので、ローカルだけでは足りない）。
"""

from __future__ import annotations

from django.test import TestCase, override_settings

from bsv import PrivateKey, Transaction, TransactionInput, TransactionOutput
from bsv.constants import SIGHASH
from bsv.hash import hash160, hash256
from bsv.script import Script
from bsv.script.spend import Spend

from listing.ordlock.gate import GATE_LENGTH, gate, gated_lock, is_gated, market_pubkey_of
from listing.ordlock.v1.script import decode, lock as lock_v1
from listing.ordlock.v1.unlock import (
    cancel_unlocking_script,
    purchase_unlocking_script,
    serialize_outputs,
)
from listing.ordlock.v2.script import build_output, p2pkh

PRICE = 1_000
LISTED_TXID = 'ab' * 32
FUND_TXID = 'cd' * 32
PURCHASE_SIGHASH = SIGHASH.ALL_ANYONECANPAY_FORKID
CANCEL_SIGHASH = SIGHASH.SINGLE_ANYONECANPAY_FORKID


def _input(txid: str, vout: int, satoshis: int, script: bytes) -> TransactionInput:
    row = TransactionInput(source_txid=txid, source_output_index=vout)
    row.satoshis = satoshis
    row.locking_script = Script(script.hex())
    return row


def _validate(tx: Transaction, index: int, locking_script: bytes) -> bool:
    """1 入力をインタプリタで実行する。失敗は例外で来るので False に畳む。"""
    spend = Spend({
        'sourceTXID': tx.inputs[index].source_txid,
        'sourceOutputIndex': tx.inputs[index].source_output_index,
        'sourceSatoshis': tx.inputs[index].satoshis,
        'lockingScript': Script(locking_script.hex()),
        'transactionVersion': tx.version,
        'otherInputs': [i for n, i in enumerate(tx.inputs) if n != index],
        'inputIndex': index,
        'unlockingScript': tx.inputs[index].unlocking_script,
        'outputs': tx.outputs,
        'inputSequence': tx.inputs[index].sequence,
        'lockTime': tx.locktime,
    })
    try:
        return bool(spend.validate())
    except Exception:          # noqa: BLE001 — スクリプト失敗は False として見る
        return False


class GateShapeTests(TestCase):
    def setUp(self):
        self.market = PrivateKey()
        self.seller_pkh = hash160(PrivateKey().public_key().serialize())
        self.payout = p2pkh(bytes([0x22]) * 20)

    def test_the_gate_is_41_bytes(self):
        self.assertEqual(len(gate(self.market.public_key().serialize())), GATE_LENGTH)

    def test_it_does_not_touch_the_v1_lock(self):
        """v1 の 860 バイトは 1 バイトも変えない（自作部分を最小にする）。"""
        plain = lock_v1(self.seller_pkh, self.payout, PRICE)
        gated = gated_lock(self.seller_pkh, self.payout, PRICE,
                           self.market.public_key().serialize())
        self.assertEqual(len(gated), GATE_LENGTH + len(plain))
        self.assertEqual(gated[GATE_LENGTH:], plain)

    def test_the_market_key_can_be_read_back(self):
        pub = self.market.public_key().serialize()
        gated = gated_lock(self.seller_pkh, self.payout, PRICE, pub)
        self.assertEqual(market_pubkey_of(gated), pub)
        self.assertTrue(is_gated(gated))

    def test_a_plain_v1_lock_is_not_mistaken_for_a_gated_one(self):
        self.assertFalse(is_gated(lock_v1(self.seller_pkh, self.payout, PRICE)))

    def test_the_price_still_decodes(self):
        """板の表示や検算は v1 の decode を通る（offset がずれるだけ）。"""
        gated = gated_lock(self.seller_pkh, self.payout, PRICE,
                           self.market.public_key().serialize())
        listing = decode(gated)
        self.assertEqual(listing.price_satoshis, PRICE)
        self.assertEqual(listing.offset, GATE_LENGTH)


class GateBehaviourTests(TestCase):
    """インタプリタで実際に解かせる。"""

    def setUp(self):
        self.seller = PrivateKey()
        self.market = PrivateKey()
        self.buyer = PrivateKey()
        self.stranger = PrivateKey()
        self.seller_pkh = hash160(self.seller.public_key().serialize())
        self.payout = p2pkh(self.seller_pkh)
        self.buyer_script = p2pkh(hash160(self.buyer.public_key().serialize()))
        self.lock = gated_lock(self.seller_pkh, self.payout, PRICE,
                               self.market.public_key().serialize())

    def _purchase_tx(self, with_change=True, lock=None):
        tx = Transaction()
        tx.add_input(_input(LISTED_TXID, 0, 1, lock or self.lock))
        tx.add_input(_input(FUND_TXID, 0, 50_000,
                            p2pkh(hash160(self.buyer.public_key().serialize()))))
        tx.add_output(TransactionOutput(
            locking_script=Script(self.buyer_script.hex()), satoshis=1))
        tx.add_output(TransactionOutput(
            locking_script=Script(self.payout.hex()), satoshis=PRICE))
        if with_change:
            tx.add_output(TransactionOutput(
                locking_script=Script(self.buyer_script.hex()), satoshis=48_800))
        return tx

    def _preimage(self, tx):
        tx.inputs[0].sighash = PURCHASE_SIGHASH
        return tx.preimage(0)

    def _sign(self, key, preimage, sighash=PURCHASE_SIGHASH):
        return key.sign(preimage, hasher=hash256) + bytes([sighash])

    def _trailing(self, tx):
        return serialize_outputs([(int(o.satoshis), o.locking_script.serialize())
                                  for o in tx.outputs[2:]]) or None

    def test_a_purchase_signed_by_the_market_goes_through(self):
        tx = self._purchase_tx()
        pre = self._preimage(tx)
        tx.inputs[0].unlocking_script = Script(purchase_unlocking_script(
            build_output(1, self.buyer_script), self._trailing(tx), pre,
            market_signature=self._sign(self.market, pre)).hex())
        self.assertTrue(_validate(tx, 0, self.lock))

    def test_a_purchase_without_the_market_signature_fails(self):
        """**ここが合格条件**。これが通るならゲートは無意味。"""
        tx = self._purchase_tx()
        pre = self._preimage(tx)
        tx.inputs[0].unlocking_script = Script(purchase_unlocking_script(
            build_output(1, self.buyer_script), self._trailing(tx), pre).hex())
        self.assertFalse(_validate(tx, 0, self.lock))

    def test_someone_elses_signature_does_not_work(self):
        tx = self._purchase_tx()
        pre = self._preimage(tx)
        tx.inputs[0].unlocking_script = Script(purchase_unlocking_script(
            build_output(1, self.buyer_script), self._trailing(tx), pre,
            market_signature=self._sign(self.stranger, pre)).hex())
        self.assertFalse(_validate(tx, 0, self.lock))

    def test_the_signature_cannot_be_reused_with_a_different_destination(self):
        """front-running 耐性。署名は**全出力**を含むので宛先を差し替えられない。"""
        tx = self._purchase_tx()
        approved = self._sign(self.market, self._preimage(tx))

        thief = p2pkh(hash160(self.stranger.public_key().serialize()))
        tx.outputs[0].locking_script = Script(thief.hex())
        pre = self._preimage(tx)                 # 差し替え後の preimage
        tx.inputs[0].unlocking_script = Script(purchase_unlocking_script(
            build_output(1, thief), self._trailing(tx), pre,
            market_signature=approved).hex())
        self.assertFalse(_validate(tx, 0, self.lock))

    def test_it_works_without_trailing_outputs(self):
        """解錠の項目数が変わってもゲートの OP_ROLL がずれない。"""
        tx = self._purchase_tx(with_change=False)
        pre = self._preimage(tx)
        tx.inputs[0].unlocking_script = Script(purchase_unlocking_script(
            build_output(1, self.buyer_script), None, pre,
            market_signature=self._sign(self.market, pre)).hex())
        self.assertTrue(_validate(tx, 0, self.lock))

    def test_cancel_still_needs_only_the_sellers_key(self):
        """市場の鍵が失われても売り手は引き上げられる。"""
        tx = Transaction()
        tx.add_input(_input(LISTED_TXID, 0, 1, self.lock))
        tx.add_output(TransactionOutput(
            locking_script=Script(self.payout.hex()), satoshis=1))
        tx.inputs[0].sighash = CANCEL_SIGHASH
        pre = tx.preimage(0)
        tx.inputs[0].unlocking_script = Script(cancel_unlocking_script(
            self._sign(self.seller, pre, CANCEL_SIGHASH),
            self.seller.public_key().serialize()).hex())
        self.assertTrue(_validate(tx, 0, self.lock))

    def test_the_public_mode_is_unaffected(self):
        """ゲート無しの v1 は今までどおり署名なしで買える（公開モード）。"""
        plain = lock_v1(self.seller_pkh, self.payout, PRICE)
        tx = self._purchase_tx(lock=plain)
        pre = self._preimage(tx)
        tx.inputs[0].unlocking_script = Script(purchase_unlocking_script(
            build_output(1, self.buyer_script), self._trailing(tx), pre).hex())
        self.assertTrue(_validate(tx, 0, plain))


@override_settings(MARKET_ENV='dev', MARKET_DEV_PRINCIPALS=['2'],
                   BE_API_BASE_URL='http://be.invalid:8002',
                   MARKET_GATE_WIF=PrivateKey().wif())
class GateModeTests(TestCase):
    """出品時にモードを選ぶ（S021 §7）。既定は公開（1Sat 互換）のまま。"""

    PRINCIPAL = 2
    TOKEN = 't'
    NFT_ORIGIN = 'ab' * 32 + '_0'
    PAYOUT = p2pkh(bytes([0x22]) * 20).hex()

    def setUp(self):
        self.cancel_key = PrivateKey()
        self.cancel_pubkey = self.cancel_key.public_key().serialize().hex()

    def _draft(self, **overrides):
        from unittest import mock

        from listing.services import listing_service

        kwargs = dict(principal=self.PRINCIPAL, token=self.TOKEN,
                      nft_origin=self.NFT_ORIGIN, price_satoshis=10_000,
                      payout_script=self.PAYOUT, cancel_pubkey=self.cancel_pubkey)
        kwargs.update(overrides)
        with mock.patch('listing.be_client.BackendClient.nft_script_template') as be:
            be.side_effect = lambda **kw: {
                'template_id': 'be-1',
                'unsigned_transaction_hex': '00',
                'inputs': [], 'outputs': [{'locking_script': kw['recipient_locking_script'],
                                           'satoshis': 1}],
            }
            return listing_service.create_listing_draft(**kwargs)

    def test_the_default_is_the_public_mode(self):
        """既定を変えない。1Sat 互換を捨てるのは出品者の選択（S021 §7）。"""
        from listing.models import GateMode, Listing

        data = self._draft()
        self.assertEqual(data['gate_mode'], GateMode.PUBLIC)
        self.assertEqual(data['gate_pubkey'], '')
        self.assertFalse(is_gated(bytes.fromhex(data['ordlock_script_hex'])))
        self.assertEqual(Listing.objects.get(id=data['listing_id']).gate_mode,
                         GateMode.PUBLIC)

    def test_market_only_burns_the_gate_into_the_lock(self):
        from listing.models import GateMode, Listing
        from listing.services.listing_service import gate_pubkey

        data = self._draft(gate_mode=GateMode.MARKET_ONLY)
        lock = bytes.fromhex(data['ordlock_script_hex'])
        self.assertTrue(is_gated(lock))
        self.assertEqual(market_pubkey_of(lock), gate_pubkey())
        self.assertEqual(data['gate_pubkey'], gate_pubkey().hex())

        row = Listing.objects.get(id=data['listing_id'])
        self.assertEqual(row.gate_mode, GateMode.MARKET_ONLY)
        self.assertEqual(row.gate_pubkey, gate_pubkey().hex())

    def test_an_unknown_mode_is_refused(self):
        from yp_marketplace.api.errors import MarketError

        with self.assertRaises(MarketError):
            self._draft(gate_mode='whatever')

    @override_settings(MARKET_GATE_WIF='')
    def test_market_only_needs_a_configured_key(self):
        """鍵が無いのに市場限定で出せてしまうと、買えない出品ができる。"""
        from listing.models import GateMode
        from yp_marketplace.api.errors import MarketError

        with self.assertRaises(MarketError) as exc:
            self._draft(gate_mode=GateMode.MARKET_ONLY)
        self.assertIn('MARKET_GATE_WIF', str(exc.exception))

    @override_settings(MARKET_MIN_PRICE_SATOSHIS=1_000)
    def test_a_price_below_the_floor_is_refused(self):
        """1 sat の出品は 100 sat 程度で持っていかれる（2026-11-26 の実例）。"""
        from yp_marketplace.api.errors import MarketError

        with self.assertRaises(MarketError) as exc:
            self._draft(price_satoshis=1)
        self.assertIn('at least 1000', str(exc.exception))


GATE_WIF = PrivateKey().wif()


@override_settings(MARKET_ENV='dev', MARKET_FEE_BPS=250,
                   MARKET_FEE_WALLET_ADDRESS='13wWZDg914diEzP7Ca4YadUKrJBgJH57Vu',
                   MARKET_GATE_WIF=GATE_WIF)
class GatedPurchaseTests(TestCase):
    """市場限定モードの出品を、**サービス経路そのまま**で買えるか。

    スクリプト単体はローカルでも mainnet でも通っている（S021 §9）。ここで見る
    のは「`purchase_service` が実際に組む tx が、その通る形になっているか」。
    組み上がった tx の入力 0 をインタプリタに通して確かめる。
    """

    PRICE = 50_000
    SELLER = 2
    BUYER = 9
    LISTED_TXID = 'c3' * 32
    FUND_TXID = 'd4' * 32

    def setUp(self):
        from listing.models import GateMode, Listing

        self.seller = PrivateKey()
        self.buyer = PrivateKey()
        self.seller_pkh = hash160(self.seller.public_key().serialize())
        self.buyer_pkh = hash160(self.buyer.public_key().serialize())
        self.payout = p2pkh(self.seller_pkh)
        self.gate_key = PrivateKey(GATE_WIF)
        self.lock = gated_lock(self.seller_pkh, self.payout, self.PRICE,
                               self.gate_key.public_key().serialize())
        self.listing = Listing.objects.create(
            nft_origin='a1' * 32 + '_0', seller_principal=self.SELLER,
            payout_script=self.payout.hex(),
            cancel_pubkey=self.seller.public_key().serialize().hex(),
            price_satoshis=self.PRICE, ordlock_script_hex=self.lock.hex(),
            listing_txid=self.LISTED_TXID, listed_outpoint=f'{self.LISTED_TXID}:0',
            status='active', market_env='dev',
            gate_mode=GateMode.MARKET_ONLY,
            gate_pubkey=self.gate_key.public_key().serialize().hex())

    def _draft(self):
        from unittest import mock

        from listing.services import purchase_service

        utxos = {'utxos': [{
            'txid': self.FUND_TXID, 'output_index': 0, 'satoshis': 200_000,
            'address': '1Buyer', 'locking_script': p2pkh(self.buyer_pkh).hex(),
            'derivation_path': {'path': 'm/1/0', 'change': 1, 'change_index': 0},
        }]}
        addresses = {'addresses': [{'address': '1GpryYtQeUB69gcDj61BzPzNQ3jpBtq8mw',
                                    'change': 3, 'change_index': 1, 'path': 'm/3/1'}]}
        with mock.patch('listing.be_client.BackendClient.list_utxos', return_value=utxos), \
             mock.patch('listing.be_client.BackendClient.nft_legacy_addresses',
                        return_value=addresses):
            return purchase_service.create_purchase_draft(
                principal=self.BUYER, token='t', listing_id=self.listing.id,
                receive_script=p2pkh(self.buyer_pkh).hex())

    def _buyer_signed_hex(self, draft):
        """買い手の端末がやること（自分の input だけ署名）。"""
        from bsv import Transaction, TransactionInput, TransactionOutput
        from bsv.script import P2PKH

        template = draft['template']
        tx = Transaction()
        for n, item in enumerate(template['inputs']):
            row = TransactionInput(source_txid=item['txid'],
                                   source_output_index=int(item['output_index']))
            row.satoshis = int(item['satoshis'])
            row.locking_script = Script(item['locking_script'])
            if n in template['client_signs_input_indices']:
                row.unlocking_script_template = P2PKH().unlock(self.buyer)
            else:
                row.unlocking_script = Script('')
            tx.add_input(row)
        for item in template['outputs']:
            tx.add_output(TransactionOutput(
                locking_script=Script(item['locking_script']),
                satoshis=int(item['satoshis'])))
        tx.sign()
        return tx.hex()

    def test_the_market_signs_the_purchase_and_the_script_passes(self):
        from bsv import Transaction

        from listing.services.purchase_service import _complete_purchase_tx
        from listing.models import TxTemplate

        draft = self._draft()
        row = TxTemplate.objects.get(template_id=draft['template_id'])
        raw = _complete_purchase_tx(row, self._buyer_signed_hex(draft))

        tx = Transaction.from_hex(raw)
        tx.inputs[0].satoshis = 1
        tx.inputs[0].locking_script = Script(self.lock.hex())
        self.assertTrue(_validate(tx, 0, self.lock),
                        '市場限定モードの購入がスクリプトを通らない')

    def test_without_the_gate_key_the_purchase_is_refused(self):
        """鍵が無いまま成約させない（買えない tx を放送しない）。"""
        from listing.models import TxTemplate
        from listing.services.purchase_service import _complete_purchase_tx
        from yp_marketplace.api.errors import MarketError

        draft = self._draft()
        row = TxTemplate.objects.get(template_id=draft['template_id'])
        signed = self._buyer_signed_hex(draft)
        with override_settings(MARKET_GATE_WIF=''):
            with self.assertRaises(MarketError):
                _complete_purchase_tx(row, signed)

    def test_a_listing_gated_with_another_key_is_refused(self):
        """鍵を替えた後に古い出品を黙って壊さない（売り手は取り下げられる）。"""
        from listing.models import TxTemplate
        from listing.services.purchase_service import _complete_purchase_tx
        from yp_marketplace.api.errors import MarketError

        draft = self._draft()
        row = TxTemplate.objects.get(template_id=draft['template_id'])
        signed = self._buyer_signed_hex(draft)
        self.listing.gate_pubkey = PrivateKey().public_key().serialize().hex()
        self.listing.save(update_fields=['gate_pubkey'])
        with self.assertRaises(MarketError):
            _complete_purchase_tx(row, signed)

    def test_the_fee_estimate_covers_the_extra_signature(self):
        """署名 74 バイトを漏らすと ARC が Fees are insufficient で弾く。"""
        from listing.services.purchase_service import _estimate_tx_size
        from listing.ordlock.v1.script import lock as lock_v1

        plain = lock_v1(self.seller_pkh, self.payout, self.PRICE)
        gated = _estimate_tx_size(self.lock, funding_inputs=2, outputs=4)
        public = _estimate_tx_size(plain, funding_inputs=2, outputs=4)
        self.assertGreater(gated, public + 74 - 10)
