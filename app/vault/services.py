"""
鍵の預かり（S009 §17.1・§17.4-b）。

vault がやるのはこれだけ:

    ① 作品ごとの**封じ先の公開鍵**を出す（誰でも取れてよい。公開鍵だから）
    ② ブラウザが封じた W を預かる（平文の DEK は受け取らない・保存しない）
    ③ 預かった W を**中で**開く（DEK は戻り値として外へ出さない）

③ を使う「所有者へ配信する」経路はまだ無い。所有確認（チェーン上の現在地と
チャレンジ署名。§17.2）が入るまで、**鍵を外へ出す EP は作らない**
（`yp_marketplace_vault/urls.py` の注記のとおり、空実装でも経路を先に作らない）。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from vault import keys
from vault.models import KeyRelease, KeyRevocation, ReleaseReason, SealedKey

audit = logging.getLogger('vault.audit')


class VaultError(RuntimeError):
    """呼び出し側の誤り。メッセージはそのまま外へ出る前提で書く。"""

    def __init__(self, message: str, code: str = 'INVALID_REQUEST', status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _work_id(ref: object) -> int:
    try:
        work_id = int(ref)
    except (TypeError, ValueError):
        raise VaultError('work_id must be an integer') from None
    if work_id <= 0:
        raise VaultError('work_id must be positive')
    return work_id


def resolve_work_id(*, work_id: object = None, nft_origin: str = '') -> int:
    """外から来た参照を、導出に使う 1 つの綴り（work_id）へ寄せる。

    origin で引けるのは**一度預けた後**だけ。まだ預かっていない作品の origin を
    渡されても鍵は出さない — 作品を知らないのに鍵を配ると、他人の origin で
    いくらでも封じ先を作れてしまう。
    """
    if work_id not in (None, ''):
        return _work_id(work_id)

    origin = (nft_origin or '').strip()
    if not origin:
        raise VaultError('either work_id or nft_origin is required')
    row = SealedKey.objects.filter(nft_origin=origin).first()
    if row is None:
        raise VaultError('no key is held for this nft_origin', 'NOT_FOUND', 404)
    return row.work_id


def sealing_target(work_id: int) -> Dict[str, Any]:
    """この作品の封じ先（§17.4-b「作品ごとの封じ先の鍵」）。

    返すのは公開鍵と、どの種で導出したかの印。印を一緒に返すのは、封じた側が
    `sealed_with_key_id` として送り返してくるため（種を入れ替えた後でも、
    どの鍵で開くかが封筒自身に書いてある状態にする）。
    """
    work_id = _work_id(work_id)
    _assert_not_revoked(work_id)
    key_id = keys.current_key_id()
    return {
        'work_id': work_id,
        'key_id': key_id,
        'algorithm': 'ECIES-secp256k1',
        'cipher': 'AES-256-GCM',
        'public_key': keys.public_key_for(work_id, key_id).hex(),
    }


def store_sealed_key(*, work_id: int, sealed_ck: bytes, key_id: str,
                     nft_origin: str = '', cipher: str = 'AES-256-GCM',
                     created_by_principal: Optional[int] = None) -> Dict[str, Any]:
    """封じられた DEK を預かる。

    **預かる前に開いてみる。** 開かない封筒を保存すると、作品はチェーン上に
    暗号文として残るのに鍵が無い、という戻せない状態になる（暗号文は消せない）。
    ここで弾けば、まだ inscribe 前なのでやり直せる。

    冪等。同じ作品に違う封筒を後から被せることは**しない** — 本体は 1 回だけ
    暗号化してチェーンに固定する（§17.1）ので、鍵が変わる方がおかしい。
    """
    work_id = _work_id(work_id)
    _assert_not_revoked(work_id)

    if not sealed_ck:
        raise VaultError('sealed_ck must not be empty')
    key_id = (key_id or '').strip() or keys.current_key_id()

    # 開けることを確かめるだけ。DEK はこの関数から出さない
    try:
        dek = keys.open_sealed(work_id, sealed_ck, key_id)
    except keys.VaultKeyError as exc:
        raise VaultError(str(exc), 'SEALED_KEY_DOES_NOT_OPEN') from None
    if len(dek) not in (16, 24, 32):
        raise VaultError('the sealed value is not an AES key', 'SEALED_KEY_DOES_NOT_OPEN')
    del dek

    existing = SealedKey.objects.filter(work_id=work_id).first()
    if existing is not None:
        if bytes(existing.sealed_ck) != bytes(sealed_ck):
            raise VaultError(
                'a different key is already held for this work; '
                'the body is encrypted once and fixed on chain',
                'KEY_ALREADY_HELD', 409)
        if nft_origin and existing.nft_origin != nft_origin:
            existing.nft_origin = nft_origin
            existing.save(update_fields=['nft_origin'])
        audit.info('work=%s sealed key re-sent (no change)', work_id)
        return _describe(existing)

    row = SealedKey.objects.create(
        work_id=work_id,
        nft_origin=(nft_origin or '').strip(),
        cipher=cipher or 'AES-256-GCM',
        sealed_ck=bytes(sealed_ck),
        sealed_with_key_id=key_id,
        created_by_principal=created_by_principal,
    )
    audit.info('work=%s sealed key stored (key_id=%s, by=%s)',
               work_id, key_id, created_by_principal)
    return _describe(row)


def attach_origin(*, work_id: int, nft_origin: str) -> Dict[str, Any]:
    """inscribe 後に決まった origin を控える。鍵そのものは変わらない。

    導出の入力は work_id のままなので（`keys.normalize_ref` の注記）、これは
    **外のシステムが origin で引けるようにするための索引**でしかない。
    """
    work_id = _work_id(work_id)
    origin = (nft_origin or '').strip()
    if not origin:
        raise VaultError('nft_origin must not be empty')

    row = SealedKey.objects.filter(work_id=work_id).first()
    if row is None:
        raise VaultError('no key is held for this work', 'NOT_FOUND', 404)
    if row.nft_origin and row.nft_origin != origin:
        raise VaultError('this work already points at another origin',
                         'ORIGIN_ALREADY_SET', 409)
    row.nft_origin = origin
    row.save(update_fields=['nft_origin'])
    audit.info('work=%s origin attached (%s)', work_id, origin[:20])
    return _describe(row)


def open_for_internal_use(work_id: int) -> bytes:
    """預かった W を開いて DEK を返す。**vault の中からしか呼ばない。**

    所有確認（§17.2）を通った配信経路がこれを使う。その経路はまだ無いので、
    いまの呼び出し元はテストだけ。公開 EP から直接繋がないこと。
    """
    work_id = _work_id(work_id)
    _assert_not_revoked(work_id)
    row = SealedKey.objects.filter(work_id=work_id).first()
    if row is None:
        raise VaultError('no key is held for this work', 'NOT_FOUND', 404)
    return keys.open_sealed(work_id, bytes(row.sealed_ck), row.sealed_with_key_id)


def decrypt_part(*, work_id: int, index: int, blob: bytes, principal: int,
                 reason: str, evidence: Optional[Dict[str, Any]] = None) -> bytes:
    """暗号文チャンクを**中で**開いて平文を返す。DEK は返さない（§17.1）。

    所有の判定は呼び出し側（market）が済ませている。vault は market の帳簿を
    見られない（別 DB・FK を張らない。§13.4-2）ので、ここでは**誰のために開いたかを
    必ず残す**ことで責任を引き受ける — `KeyRelease` が後から辿れる唯一の記録になる。

    開けなかったときも記録する。失敗だけが消える監査ログは意味が無い。
    """
    work_id = _work_id(work_id)
    evidence = dict(evidence or {})
    evidence.setdefault('index', int(index))

    def _log(granted: bool, denied_code: str = '') -> None:
        KeyRelease.objects.create(
            work_id=work_id, nft_origin=_origin_of(work_id), principal=int(principal),
            reason=reason if reason in ReleaseReason.values else ReleaseReason.OWNER,
            evidence=evidence, granted=granted, denied_code=denied_code)

    try:
        _assert_not_revoked(work_id)
    except VaultError as exc:
        _log(False, exc.code)
        raise

    row = SealedKey.objects.filter(work_id=work_id).first()
    if row is None:
        _log(False, 'NOT_FOUND')
        raise VaultError('no key is held for this work', 'NOT_FOUND', 404)

    from vault.chunks import open_chunk     # 形の定義は 1 箇所（market と共有の綴り）

    dek = keys.open_sealed(work_id, bytes(row.sealed_ck), row.sealed_with_key_id)
    try:
        plain = open_chunk(dek, work_id, int(index), bytes(blob))
    except Exception as exc:                        # noqa: BLE001
        _log(False, 'CHUNK_DOES_NOT_OPEN')
        raise VaultError('this chunk does not open', 'CHUNK_DOES_NOT_OPEN') from exc
    finally:
        dek = b'\x00' * len(dek)
        del dek

    _log(True)
    audit.info('work=%s part=%s released to principal=%s (%s)',
               work_id, index, principal, reason)
    return plain


def _origin_of(work_id: int) -> str:
    row = SealedKey.objects.filter(work_id=work_id).first()
    return row.nft_origin if row else ''


def _assert_not_revoked(work_id: int) -> None:
    """失効した作品は**封じ先も出さない**（§20.3 の kill switch）。

    開かないだけにすると、失効後も新しい封筒を作れてしまう。入口で止める。
    """
    revocation = KeyRevocation.objects.filter(work_id=work_id).first()
    if revocation is not None and revocation.is_active:
        audit.info('work=%s refused: key is revoked', work_id)
        raise VaultError('the key for this work is revoked', 'KEY_REVOKED', 403)


def _describe(row: SealedKey) -> Dict[str, Any]:
    """外へ返す形。**封筒の中身も封筒そのものも返さない。**"""
    return {
        'work_id': row.work_id,
        'nft_origin': row.nft_origin,
        'key_id': row.sealed_with_key_id,
        'cipher': row.cipher,
        'held': True,
    }
