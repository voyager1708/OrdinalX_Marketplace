"""
作品ごとのシステム鍵（S009 §17.4-b、2026-11-19 の決定「鍵の粒度は作品ごと」）。

vault は market とは別 settings・別 DB で動く:

    manage.py test vault --settings=yp_marketplace_vault.settings

押さえるのは 4 つ:
  - 同じ作品からは**毎回同じ鍵**が出る（保存しないので、再現しないと開けない）
  - **作品が違えば鍵が違う**（1 本漏れても波及しないことが、この決定の理由）
  - 封じたものは**その作品の鍵でしか開かない**
  - 失効した作品は**封じ先も出さない**（開かないだけだと新しい封筒が作れてしまう）
"""

import os
import unittest

from django.conf import settings
from django.test import TestCase, override_settings

if 'vault' not in settings.INSTALLED_APPS:
    raise unittest.SkipTest(
        'vault は別 settings で動かす: manage.py test vault '
        '--settings=yp_marketplace_vault.settings')

from vault import keys, services          # noqa: E402
from vault.models import KeyRelease, KeyRevocation, SealedKey  # noqa: E402

SEED = 'a1' * 32
OTHER_SEED = 'b2' * 32
TOKEN = 'service-token-for-tests'

with_seed = override_settings(VAULT_MASTER_KEY_ID='k1', VAULT_MASTER_KEY=SEED,
                              VAULT_RETIRED_MASTER_KEYS='', VAULT_API_TOKEN=TOKEN)


@with_seed
class DerivationTests(TestCase):
    def test_the_same_work_always_derives_the_same_key(self):
        """保存しないので、再現できなければ預かった封筒が開かなくなる。"""
        self.assertEqual(keys.public_key_for(7).hex(), keys.public_key_for(7).hex())

    def test_different_works_get_different_keys(self):
        """この決定の理由そのもの。1 本漏れても他の作品に波及しない。"""
        self.assertNotEqual(keys.public_key_for(7).hex(), keys.public_key_for(8).hex())

    def test_a_different_seed_gives_a_different_key_for_the_same_work(self):
        with override_settings(VAULT_MASTER_KEY=OTHER_SEED):
            other = keys.public_key_for(7).hex()
        self.assertNotEqual(keys.public_key_for(7).hex(), other)

    def test_the_reference_is_normalised(self):
        """work_id は数でも文字列でも同じ鍵へ落ちる（呼び出し側の型に依存しない）。"""
        self.assertEqual(keys.public_key_for(7).hex(), keys.public_key_for('7').hex())

    def test_without_a_seed_it_refuses(self):
        """鍵が無いときに黙って既定値を使わない。"""
        with override_settings(VAULT_MASTER_KEY=None):
            with self.assertRaises(keys.VaultKeyError):
                keys.public_key_for(7)

    def test_a_short_seed_is_refused(self):
        with override_settings(VAULT_MASTER_KEY='ab' * 8):
            with self.assertRaises(keys.VaultKeyError):
                keys.public_key_for(7)


@with_seed
class SealTests(TestCase):
    def test_the_envelope_opens_with_the_work_key(self):
        dek = os.urandom(32)
        self.assertEqual(keys.open_sealed(7, keys.seal(7, dek)), dek)

    def test_another_works_key_does_not_open_it(self):
        sealed = keys.seal(7, os.urandom(32))
        with self.assertRaises(keys.VaultKeyError):
            keys.open_sealed(8, sealed)

    def test_the_envelope_is_the_expected_size(self):
        """§17.1 の「封筒は 182 バイト」。転送 tx に載せても 1 sat に満たない。"""
        self.assertEqual(len(keys.seal(7, os.urandom(32))), 182)

    def test_a_retired_seed_still_opens_old_envelopes(self):
        """種を入れ替えても、退役分を残してあれば既存の作品は読める。"""
        sealed = keys.seal(7, b'k' * 32, key_id='k1')
        with override_settings(VAULT_MASTER_KEY_ID='k2', VAULT_MASTER_KEY=OTHER_SEED,
                               VAULT_RETIRED_MASTER_KEYS=f'k1:{SEED}'):
            self.assertEqual(keys.current_key_id(), 'k2')
            self.assertEqual(keys.open_sealed(7, sealed, key_id='k1'), b'k' * 32)

    def test_dropping_a_retired_seed_loses_the_work(self):
        """捨てたら読めなくなる、を**明示的に**固定しておく（運用の警告の根拠）。"""
        sealed = keys.seal(7, b'k' * 32, key_id='k1')
        with override_settings(VAULT_MASTER_KEY_ID='k2', VAULT_MASTER_KEY=OTHER_SEED,
                               VAULT_RETIRED_MASTER_KEYS=''):
            with self.assertRaises(keys.VaultKeyError):
                keys.open_sealed(7, sealed, key_id='k1')


@with_seed
class StoreTests(TestCase):
    def _store(self, work_id=7, dek=b'd' * 32, **kwargs):
        return services.store_sealed_key(
            work_id=work_id, sealed_ck=keys.seal(work_id, dek),
            key_id=keys.current_key_id(), **kwargs)

    def test_it_holds_the_envelope(self):
        self._store(nft_origin='ab' * 32 + '_0', created_by_principal=228)
        row = SealedKey.objects.get(work_id=7)
        self.assertEqual(row.sealed_with_key_id, 'k1')
        self.assertEqual(row.created_by_principal, 228)

    def test_the_plaintext_key_is_never_returned(self):
        """預かりの応答に DEK も封筒も載せない。"""
        body = self._store()
        self.assertNotIn('sealed_ck', body)
        self.assertNotIn('dek', body)

    def test_an_envelope_that_does_not_open_is_refused(self):
        """開かない封筒を保存すると、暗号文だけがチェーンに残って戻せない。"""
        with self.assertRaises(services.VaultError) as caught:
            services.store_sealed_key(work_id=7, sealed_ck=keys.seal(8, b'd' * 32),
                                      key_id='k1')
        self.assertEqual(caught.exception.code, 'SEALED_KEY_DOES_NOT_OPEN')
        self.assertFalse(SealedKey.objects.filter(work_id=7).exists())

    def test_sealing_something_that_is_not_a_key_is_refused(self):
        with self.assertRaises(services.VaultError):
            services.store_sealed_key(work_id=7, sealed_ck=keys.seal(7, b'hello'),
                                      key_id='k1')

    def test_sending_the_same_envelope_twice_is_idempotent(self):
        sealed = keys.seal(7, b'd' * 32)
        services.store_sealed_key(work_id=7, sealed_ck=sealed, key_id='k1')
        services.store_sealed_key(work_id=7, sealed_ck=sealed, key_id='k1')
        self.assertEqual(SealedKey.objects.filter(work_id=7).count(), 1)

    def test_a_second_different_key_is_refused(self):
        """本体は 1 回だけ暗号化してチェーンに固定する（§17.1）。鍵が変わる方がおかしい。"""
        self._store()
        with self.assertRaises(services.VaultError) as caught:
            self._store(dek=b'e' * 32)
        self.assertEqual(caught.exception.code, 'KEY_ALREADY_HELD')

    def test_the_origin_can_be_attached_afterwards(self):
        """暗号化は inscribe より前なので、origin は後から決まる。"""
        self._store()
        origin = 'cd' * 32 + '_0'
        services.attach_origin(work_id=7, nft_origin=origin)
        self.assertEqual(services.resolve_work_id(nft_origin=origin), 7)

    def test_the_key_does_not_change_when_the_origin_is_attached(self):
        before = keys.public_key_for(7).hex()
        self._store()
        services.attach_origin(work_id=7, nft_origin='cd' * 32 + '_0')
        self.assertEqual(keys.public_key_for(7).hex(), before)

    def test_an_unknown_origin_does_not_resolve(self):
        """預かっていない作品の origin で封じ先を作らせない。"""
        with self.assertRaises(services.VaultError):
            services.resolve_work_id(nft_origin='ff' * 32 + '_0')

    def test_internal_open_returns_the_dek(self):
        self._store()
        self.assertEqual(services.open_for_internal_use(7), b'd' * 32)


@with_seed
class RevocationTests(TestCase):
    """失効（§20.3 の kill switch）は**入口**で効かせる。"""

    def setUp(self):
        KeyRevocation.objects.create(work_id=7, reason='申し立て', actor=1)

    def test_a_revoked_work_gets_no_sealing_target(self):
        """開かないだけにすると、失効後も新しい封筒を作れてしまう。"""
        with self.assertRaises(services.VaultError) as caught:
            services.sealing_target(7)
        self.assertEqual(caught.exception.code, 'KEY_REVOKED')

    def test_a_revoked_work_is_not_opened(self):
        with self.assertRaises(services.VaultError):
            services.open_for_internal_use(7)

    def test_lifting_the_revocation_restores_it(self):
        from django.utils import timezone
        revocation = KeyRevocation.objects.get(work_id=7)
        revocation.lifted_by_first, revocation.lifted_by_second = 1, 2
        revocation.lifted_at = timezone.now()
        revocation.save()
        self.assertIn('public_key', services.sealing_target(7))


@with_seed
class EndpointTests(TestCase):
    """預かり口。鍵を**返す** EP はまだ無い（§17.2 の所有確認が入るまで）。"""

    TARGET = '/vault/api/v1/works/7/sealing-target'
    DEPOSIT = '/vault/api/v1/works/7/sealed-key'

    def test_without_the_service_token_it_refuses(self):
        self.assertEqual(self.client.get(self.TARGET).status_code, 403)

    def test_with_the_token_it_returns_the_public_key(self):
        response = self.client.get(self.TARGET, HTTP_X_VAULT_TOKEN=TOKEN)
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        self.assertEqual(data['public_key'], keys.public_key_for(7).hex())
        self.assertEqual(data['key_id'], 'k1')

    def test_an_unconfigured_vault_refuses_everything(self):
        """設定漏れは「通る」ではなく「止まる」側へ倒す。"""
        with override_settings(VAULT_API_TOKEN=''):
            response = self.client.get(self.TARGET, HTTP_X_VAULT_TOKEN=TOKEN)
        self.assertEqual(response.status_code, 503)

    def test_depositing_an_envelope(self):
        response = self.client.post(
            self.DEPOSIT,
            data={'sealed_ck': keys.seal(7, b'd' * 32).hex(), 'key_id': 'k1',
                  'principal': 228},
            content_type='application/json', HTTP_X_VAULT_TOKEN=TOKEN)
        self.assertEqual(response.status_code, 200, response.content[:200])
        self.assertTrue(SealedKey.objects.filter(work_id=7).exists())

    def test_a_malformed_envelope_is_refused(self):
        response = self.client.post(
            self.DEPOSIT, data={'sealed_ck': 'not-hex'},
            content_type='application/json', HTTP_X_VAULT_TOKEN=TOKEN)
        self.assertEqual(response.status_code, 400)

    def test_there_is_no_endpoint_that_hands_out_a_key(self):
        """所有確認が入るまで、鍵を出す経路は作らない。"""
        from django.urls import get_resolver
        patterns = [str(p.pattern) for p in get_resolver().url_patterns]
        self.assertNotIn('vault/api/v1/works/<int:work_id>/key', patterns)


@with_seed
class DecryptTests(TestCase):
    """復号は vault の中で起きる。**DEK は外へ出ない**（§17.1）。"""

    BODY = b'the body of the work'

    def setUp(self):
        from vault import chunks
        self.dek = b'd' * 32
        services.store_sealed_key(work_id=7, sealed_ck=keys.seal(7, self.dek),
                                  key_id='k1')
        self.blob = chunks.seal_chunk(self.dek, 7, 0, self.BODY, b'i' * 12)

    def test_it_returns_the_plaintext(self):
        self.assertEqual(
            services.decrypt_part(work_id=7, index=0, blob=self.blob,
                                  principal=228, reason='owner'),
            self.BODY)

    def test_every_release_is_recorded(self):
        """§9.1「誰がいつどの作品を開いたか」。これが後から辿れる唯一の記録。"""
        services.decrypt_part(work_id=7, index=0, blob=self.blob,
                              principal=228, reason='owner',
                              evidence={'basis': 'listing.unsold'})
        release = KeyRelease.objects.get()
        self.assertTrue(release.granted)
        self.assertEqual(release.principal, 228)
        self.assertEqual(release.evidence['basis'], 'listing.unsold')

    def test_a_refusal_is_recorded_too(self):
        """失敗だけが消える監査ログは意味が無い。"""
        KeyRevocation.objects.create(work_id=7, reason='申し立て', actor=1)
        with self.assertRaises(services.VaultError):
            services.decrypt_part(work_id=7, index=0, blob=self.blob,
                                  principal=228, reason='owner')
        release = KeyRelease.objects.get()
        self.assertFalse(release.granted)
        self.assertEqual(release.denied_code, 'KEY_REVOKED')

    def test_a_chunk_from_another_index_does_not_open(self):
        with self.assertRaises(services.VaultError) as caught:
            services.decrypt_part(work_id=7, index=1, blob=self.blob,
                                  principal=228, reason='owner')
        self.assertEqual(caught.exception.code, 'CHUNK_DOES_NOT_OPEN')

    def test_a_work_without_a_key_is_refused(self):
        with self.assertRaises(services.VaultError) as caught:
            services.decrypt_part(work_id=8, index=0, blob=self.blob,
                                  principal=228, reason='owner')
        self.assertEqual(caught.exception.code, 'NOT_FOUND')

    def test_the_endpoint_never_returns_the_key(self):
        response = self.client.post(
            '/vault/api/v1/works/7/decrypt',
            data={'index': 0, 'blob': self.blob.hex(), 'principal': 228,
                  'reason': 'owner'},
            content_type='application/json', HTTP_X_VAULT_TOKEN=TOKEN)
        self.assertEqual(response.status_code, 200, response.content[:200])
        data = response.json()['data']
        self.assertEqual(bytes.fromhex(data['plain']), self.BODY)
        self.assertNotIn('dek', data)
        self.assertNotIn('sealed_ck', data)

    def test_the_endpoint_needs_the_service_token(self):
        response = self.client.post(
            '/vault/api/v1/works/7/decrypt',
            data={'index': 0, 'blob': self.blob.hex(), 'principal': 228},
            content_type='application/json')
        self.assertEqual(response.status_code, 403)
