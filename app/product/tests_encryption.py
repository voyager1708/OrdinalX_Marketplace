"""
作品本体の暗号化と、復号して読ませるところ（S009 §17.1・§17.2・§17.6、S023）。

**暗号化も復号もシステム側**（S023 §10.1）。端末は関与しない。

押さえるのは 5 つ:
  - DEK は封じて預けたら捨てる。**market は自力で開けない**
  - 鍵を預けられなければ暗号文を残さない（「暗号文はあるが鍵が無い」を作らない）
  - チャンクは**その作品のその位置**に縛られる（差し替え・並べ替えを検知）
  - 誰が読めるかは**販売済みかどうか**で決まる（2026-12-07 の決定）
  - 復号後に平文全体のハッシュを突き合わせる（§17.6）
"""

import hashlib
import os
import shutil
import tempfile
from unittest import mock

from django.test import TestCase, override_settings

from bsv import PrivateKey
from bsv.encrypted_message import EncryptedMessage

from chain.models import ContentPart
from listing.models import Listing, ListingStatus, Purchase, PurchaseStatus
from product import delivery, encryption, vault_client
from product.models import Work, WorkFormat, WorkStatus
from vendor.models import Vendor

CREATOR = 228
BUYER = 542

# vault の代わり。**鍵は 1 本の作品鍵だけ**で、市場側からは公開鍵しか見えない
VAULT_KEY = PrivateKey()


class FakeVault:
    """vault の最小の替え玉。預かりと復号の往復だけを本物と同じ形で持つ。"""

    def __init__(self):
        self.sealed = {}
        self.releases = []
        self.revoked = set()

    def sealing_target(self, work_id):
        return {'work_id': work_id, 'key_id': 'k1', 'algorithm': 'ECIES-secp256k1',
                'cipher': 'AES-256-GCM', 'public_key': VAULT_KEY.public_key().hex()}

    def deposit(self, work_id, *, sealed_ck_hex, key_id, nft_origin='',
                cipher='AES-256-GCM', principal=None):
        # 本物と同じく、**開けることを確かめてから**預かる
        dek = EncryptedMessage.decrypt(bytes.fromhex(sealed_ck_hex), VAULT_KEY)
        self.sealed[work_id] = dek
        return {'work_id': work_id, 'held': True, 'key_id': key_id}

    def decrypt_part(self, work_id, *, index, blob_hex, principal, reason, evidence=None):
        if work_id in self.revoked:
            raise vault_client.VaultRefused('the key for this work is revoked', 'KEY_REVOKED')
        self.releases.append({'work_id': work_id, 'index': index,
                              'principal': principal, 'reason': reason,
                              'evidence': evidence})
        from vault.chunks import open_chunk
        return open_chunk(self.sealed[work_id], work_id, index, bytes.fromhex(blob_hex))


def _work(**overrides):
    vendor = Vendor.objects.create(name='ぺっぱー工房', slug=f'kobo-{Work.objects.count()}',
                                  owner_principal=CREATOR)
    fields = {'vendor': vendor, 'creator_principal': CREATOR, 'title': 'サンプル作品',
              'format': WorkFormat.PDF, 'price_satoshis': 2_000,
              'status': WorkStatus.DRAFT, 'chunk_bytes': 64}
    fields.update(overrides)
    return Work.objects.create(**fields)


class EncryptionBase(TestCase):
    def setUp(self):
        self.staging = tempfile.mkdtemp(prefix='market-staging-')
        self.addCleanup(shutil.rmtree, self.staging, True)
        self.vault = FakeVault()
        patch = mock.patch.multiple(
            'product.vault_client',
            sealing_target=self.vault.sealing_target,
            deposit=self.vault.deposit,
            decrypt_part=self.vault.decrypt_part)
        patch.start()
        self.addCleanup(patch.stop)
        self.settings_patch = override_settings(MARKET_STAGING_DIR=self.staging)
        self.settings_patch.enable()
        self.addCleanup(self.settings_patch.disable)


class ChunkFormatTests(TestCase):
    """チャンクの形は market（封じる側）と vault（開く側）で同じでなければならない。"""

    def test_both_sides_agree_byte_for_byte(self):
        """片方だけ直すと、作品はチェーンに載ったまま誰も開けなくなる。"""
        from vault import chunks
        dek, iv = os.urandom(32), os.urandom(12)
        mine = encryption.seal_chunk(dek, 7, 3, b'hello', iv=iv)
        theirs = chunks.seal_chunk(dek, 7, 3, b'hello', iv)
        self.assertEqual(mine, theirs)
        self.assertEqual(chunks.open_chunk(dek, 7, 3, mine), b'hello')

    def test_the_aad_binds_the_work_and_the_index(self):
        self.assertEqual(encryption.aad_for(7, 3), b'ordinalx.work/1|7|3')

    def test_a_chunk_does_not_open_at_another_index(self):
        """並べ替えと差し替えを検知する（番号は鍵付きで縛られている）。"""
        dek = os.urandom(32)
        blob = encryption.seal_chunk(dek, 7, 3, b'hello')
        with self.assertRaises(encryption.EncryptionError):
            encryption.open_chunk(dek, 7, 4, blob)

    def test_a_chunk_does_not_open_for_another_work(self):
        dek = os.urandom(32)
        blob = encryption.seal_chunk(dek, 7, 3, b'hello')
        with self.assertRaises(encryption.EncryptionError):
            encryption.open_chunk(dek, 8, 3, blob)

    def test_a_tampered_chunk_does_not_open(self):
        dek = os.urandom(32)
        blob = bytearray(encryption.seal_chunk(dek, 7, 3, b'hello'))
        blob[20] ^= 1
        with self.assertRaises(encryption.EncryptionError):
            encryption.open_chunk(dek, 7, 3, bytes(blob))


class EncryptWorkTests(EncryptionBase):
    BODY = b'Pepper&Carrot / CC BY 4.0 / ' + b'x' * 200

    def test_it_splits_into_chunks_and_records_each(self):
        manifest = encryption.encrypt_work(_work(), self.BODY, principal=CREATOR)
        parts = ContentPart.objects.order_by('index')
        self.assertEqual(len(manifest['parts']), parts.count())
        self.assertGreater(parts.count(), 1, 'chunk_bytes=64 なので複数に割れるはず')
        for part in parts:
            blob = encryption.read_part(part.work_id, part.index)
            self.assertEqual(hashlib.sha256(blob).hexdigest(), part.sha256)

    def test_the_manifest_carries_the_plaintext_digest(self):
        manifest = encryption.encrypt_work(_work(), self.BODY)
        self.assertEqual(manifest['sha256_plain'],
                         hashlib.sha256(self.BODY).hexdigest())

    def test_the_staging_holds_ciphertext_not_plaintext(self):
        work = _work()
        encryption.encrypt_work(work, self.BODY)
        for index in range(ContentPart.objects.count()):
            self.assertNotIn(b'Pepper', encryption.read_part(work.id, index))

    def test_the_key_is_deposited_before_any_ciphertext_is_written(self):
        """預かりが失敗したら、暗号文を 1 バイトも残さない。"""
        work = _work()
        with mock.patch('product.vault_client.deposit',
                        side_effect=vault_client.VaultRefused('nope')):
            with self.assertRaises(vault_client.VaultRefused):
                encryption.encrypt_work(work, self.BODY)
        self.assertFalse(ContentPart.objects.exists())
        self.assertFalse(os.path.exists(os.path.join(self.staging, f'work_{work.id}')))

    def test_an_unreachable_vault_stops_before_encrypting(self):
        with mock.patch('product.vault_client.sealing_target',
                        side_effect=vault_client.VaultUnavailable('down')):
            with self.assertRaises(vault_client.VaultUnavailable):
                encryption.encrypt_work(_work(), self.BODY)
        self.assertFalse(ContentPart.objects.exists())

    def test_a_work_is_not_encrypted_twice(self):
        """本体は 1 回だけ暗号化してチェーンに固定する（§17.1）。"""
        work = _work()
        encryption.encrypt_work(work, self.BODY)
        with self.assertRaises(encryption.EncryptionError) as caught:
            encryption.encrypt_work(work, self.BODY)
        self.assertEqual(caught.exception.code, 'ALREADY_ENCRYPTED')

    def test_the_work_moves_to_staging_with_a_ttl(self):
        work = _work()
        encryption.encrypt_work(work, self.BODY)
        work.refresh_from_db()
        self.assertEqual(work.status, WorkStatus.STAGING)
        self.assertGreater(work.staging_bytes, 0)
        self.assertIsNotNone(work.staging_expires_at)

    def test_dropping_the_staging_removes_every_chunk(self):
        work = _work()
        encryption.encrypt_work(work, self.BODY)
        encryption.drop_staging(work.id)
        self.assertFalse(os.path.exists(os.path.join(self.staging, f'work_{work.id}')))
        work.refresh_from_db()
        self.assertEqual(work.staging_bytes, 0)


class EntitlementTests(EncryptionBase):
    """誰が読めるか = **販売済みかどうか**（2026-12-07 の決定）。"""

    def _listing(self, work, **overrides):
        fields = {'nft_origin': 'ab' * 32 + '_0', 'seller_principal': CREATOR,
                  'payout_script': '76a914' + '00' * 20 + '88ac',
                  'price_satoshis': 2_000, 'status': ListingStatus.ACTIVE,
                  'market_env': 'dev', 'work': work}
        fields.update(overrides)
        return Listing.objects.create(**fields)

    def _sell_to(self, listing, buyer=BUYER):
        return Purchase.objects.create(listing=listing, buyer_principal=buyer,
                                       paid_satoshis=2_000, txid='cd' * 32,
                                       status=PurchaseStatus.CONFIRMED)

    def test_an_unlisted_work_belongs_to_its_creator(self):
        right = delivery.entitlement(_work(), CREATOR)
        self.assertEqual(right.reason, 'creator')

    def test_an_unsold_listing_is_read_by_the_seller(self):
        work = _work()
        self._listing(work)
        self.assertEqual(delivery.entitlement(work, CREATOR).reason, 'owner')

    def test_a_stranger_cannot_read_an_unsold_work(self):
        work = _work()
        self._listing(work)
        with self.assertRaises(delivery.NotEntitled):
            delivery.entitlement(work, 999)

    def test_after_the_sale_the_buyer_reads_it(self):
        work = _work()
        self._sell_to(self._listing(work, status=ListingStatus.SOLD))
        self.assertEqual(delivery.entitlement(work, BUYER).reason, 'owner')

    def test_after_the_sale_the_seller_cannot(self):
        """売った人はもう読めない。ここが「販売済みかどうか」の要。"""
        work = _work()
        self._sell_to(self._listing(work, status=ListingStatus.SOLD))
        with self.assertRaises(delivery.NotEntitled):
            delivery.entitlement(work, CREATOR)

    def test_a_pending_purchase_does_not_transfer_the_right(self):
        """放送しただけ・予約しただけでは移らない（confirmed だけを見る）。"""
        work = _work()
        listing = self._listing(work)
        Purchase.objects.create(listing=listing, buyer_principal=BUYER,
                                paid_satoshis=2_000, status=PurchaseStatus.PENDING)
        self.assertEqual(delivery.entitlement(work, CREATOR).reason, 'owner')
        with self.assertRaises(delivery.NotEntitled):
            delivery.entitlement(work, BUYER)

    def test_a_public_work_is_read_by_anyone(self):
        """無償公開（§17.5）はサインインも要らない。"""
        work = _work()
        self._listing(work, public_content=True)
        self.assertEqual(delivery.entitlement(work, None).reason, 'public')

    def test_a_private_work_needs_a_sign_in(self):
        work = _work()
        self._listing(work)
        with self.assertRaises(delivery.NotEntitled) as caught:
            delivery.entitlement(work, None)
        self.assertEqual(caught.exception.code, 'SIGN_IN_REQUIRED')


class ReadPlaintextTests(EncryptionBase):
    BODY = b'the body of the work, ' * 20

    def setUp(self):
        super().setUp()
        self.work = _work()
        encryption.encrypt_work(self.work, self.BODY, principal=CREATOR)
        self.work.refresh_from_db()

    def test_the_owner_gets_the_original_bytes_back(self):
        self.assertEqual(delivery.read_plaintext(self.work, CREATOR), self.BODY)

    def test_the_market_cannot_open_it_without_the_vault(self):
        """DEK は捨ててあるので、vault を外すと market は何も読めない。"""
        with mock.patch('product.vault_client.decrypt_part',
                        side_effect=vault_client.VaultUnavailable('down')):
            with self.assertRaises(vault_client.VaultUnavailable):
                delivery.read_plaintext(self.work, CREATOR)

    def test_a_stranger_is_refused_before_any_chunk_is_opened(self):
        before = len(self.vault.releases)
        with self.assertRaises(delivery.NotEntitled):
            delivery.read_plaintext(self.work, 999)
        self.assertEqual(len(self.vault.releases), before, '断る前に開いてはいけない')

    def test_every_chunk_release_carries_the_evidence(self):
        delivery.read_plaintext(self.work, CREATOR)
        self.assertTrue(self.vault.releases)
        for release in self.vault.releases:
            self.assertEqual(release['principal'], CREATOR)
            self.assertEqual(release['evidence']['determined_by'], 'market_ledger')

    def test_a_swapped_chunk_is_caught(self):
        """market がチャンクを差し替えても、AAD と全体ハッシュで気づく（§17.6）。"""
        swapped = encryption.read_part(self.work.id, 1)
        encryption.write_part(self.work.id, 0, swapped)
        with self.assertRaises(Exception):
            delivery.read_plaintext(self.work, CREATOR)

    def test_a_truncated_body_is_caught_by_the_digest(self):
        """チャンクを 1 つ落とすと AAD は通るが、全体のハッシュが合わない。"""
        ContentPart.objects.filter(work=self.work).order_by('-index').first().delete()
        with self.assertRaises(delivery.NotEntitled) as caught:
            delivery.read_plaintext(self.work, CREATOR)
        self.assertEqual(caught.exception.code, 'DIGEST_MISMATCH')

    def test_a_revoked_work_is_not_delivered(self):
        self.vault.revoked.add(self.work.id)
        with self.assertRaises(vault_client.VaultRefused):
            delivery.read_plaintext(self.work, CREATOR)
