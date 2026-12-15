"""
作品ごとのシステム鍵（S009 §17.4-b。2026-11-19 の決定「鍵の粒度は作品ごと」）。

ホストが鍵を 1 本しか持たないと、**その鍵が漏れた時点で渡した全作品が開く**。
作品ごとなら波及がその作品に閉じる。代償はやり取りが作品単位になることだけで、
鍵そのものは**種から決定的に導出**するので、作品が増えても保管するものは増えない。

    SK_work = HMAC-SHA256(種, "ordinalx.vault.work/1|<ref>") を秘密鍵スカラにしたもの
    PK_work = SK_work の公開鍵          ← 封じ先として外へ出す（公開してよい）

    W       = ECIES_Seal(PK_work, DEK)  ← ブラウザが封じる。182 バイト
    DEK     = ECIES_Open(SK_work, W)    ← vault の中だけ。外へは出さない

**秘密鍵は 1 本も保存しない。** 保存するのは封じられた W（`SealedKey.sealed_ck`）と、
どの種で導出したかの印（`sealed_with_key_id`）だけ。種を失うと**すべての暗号化作品が
永久に復号不能**になる（models.py の警告のとおり、ここのバックアップが最優先）。

種の入れ替え: `VAULT_MASTER_KEY_ID` / `VAULT_MASTER_KEY` を新しいものにし、古い種は
`VAULT_RETIRED_MASTER_KEYS`（`id:hex id:hex …`）に残す。既存の W は古い種で導出した
鍵でしか開かないので、**退役した種を捨てるとその作品は読めなくなる**。
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Dict, Optional

from django.conf import settings

from bsv import PrivateKey, PublicKey
from bsv.curve import curve
from bsv.encrypted_message import EncryptedMessage

# 導出の版。混ぜると同じ作品から別の鍵が出るので、変えるときは key_id の綴りも変える
DERIVATION = 'ordinalx.vault.work/1'

# secp256k1 の位数。HMAC の出力をそのままスカラにできない場合だけカウンタを回す
_ORDER = curve.n


class VaultKeyError(RuntimeError):
    """種が無い・綴りが壊れている等、**鍵を扱ってはいけない**状態。"""


def _parse_seed(raw: str) -> bytes:
    seed = bytes.fromhex(raw.strip())
    if len(seed) < 32:
        raise VaultKeyError('master key seed must be at least 32 bytes of hex')
    return seed


def _seeds() -> Dict[str, bytes]:
    """使える種を id → bytes で返す。先頭が現役。

    退役した種も載せる。**古い W を開くために要る**ので、入れ替えても捨てない。
    """
    key_id = getattr(settings, 'VAULT_MASTER_KEY_ID', None)
    raw = getattr(settings, 'VAULT_MASTER_KEY', None)
    if not key_id or not raw:
        raise VaultKeyError(
            'VAULT_MASTER_KEY_ID and VAULT_MASTER_KEY must be set; '
            'the vault refuses to derive keys without a seed')

    seeds: Dict[str, bytes] = {str(key_id): _parse_seed(raw)}

    retired = (getattr(settings, 'VAULT_RETIRED_MASTER_KEYS', '') or '').split()
    for entry in retired:
        if ':' not in entry:
            raise VaultKeyError(f'retired master key must be "id:hex": {entry[:12]}…')
        retired_id, _, retired_hex = entry.partition(':')
        retired_id = retired_id.strip()
        if not retired_id:
            raise VaultKeyError('retired master key has an empty id')
        # 現役と同じ id を退役側で上書きさせない（どちらで導出したか決まらなくなる）
        seeds.setdefault(retired_id, _parse_seed(retired_hex))
    return seeds


def current_key_id() -> str:
    """これから封じるときに使う種の id。"""
    return next(iter(_seeds()))


def normalize_ref(ref: object) -> str:
    """導出の入力を 1 つの綴りに寄せる。

    **導出に使うのは market の `Work.id`** にする。理由は順序で、本体の暗号化は
    inscribe より**前**に起きるので、そのとき `work_origin` はまだ存在しない。
    origin が決まった後は `SealedKey.nft_origin` から work_id を引いて同じ鍵へ戻る
    （§17.4-b が外のシステムに `work_origin` で引かせるのは、相手が work_id を
    知らないからで、鍵の実体は同じ 1 本）。
    """
    text = str(ref).strip()
    if not text:
        raise VaultKeyError('work reference must not be empty')
    return text


def _scalar(seed: bytes, ref: str) -> int:
    """種と作品参照から秘密鍵スカラを作る。

    HMAC の出力が 0 や位数以上になる確率は無視できるほど低いが、**起きたときに
    黙って同じ鍵を配らない**ようカウンタを回す（RFC 6979 と同じ考え方）。
    """
    for counter in range(256):
        message = f'{DERIVATION}|{ref}'.encode()
        if counter:
            message += b'|' + str(counter).encode()
        digest = hmac.new(seed, message, hashlib.sha256).digest()
        candidate = int.from_bytes(digest, 'big')
        if 0 < candidate < _ORDER:
            return candidate
    raise VaultKeyError('could not derive a scalar for this work')


def private_key_for(ref: object, key_id: Optional[str] = None) -> PrivateKey:
    """作品ごとの秘密鍵。**この関数の戻り値を vault の外へ出さない。**"""
    seeds = _seeds()
    wanted = str(key_id) if key_id else next(iter(seeds))
    seed = seeds.get(wanted)
    if seed is None:
        raise VaultKeyError(
            f'no master key seed for key_id {wanted!r}; '
            'a retired seed may have been dropped from VAULT_RETIRED_MASTER_KEYS')
    return PrivateKey(_scalar(seed, normalize_ref(ref)))


def public_key_for(ref: object, key_id: Optional[str] = None) -> PublicKey:
    """封じ先として外へ出す公開鍵。公開してよい。"""
    return private_key_for(ref, key_id).public_key()


def seal(ref: object, dek: bytes, key_id: Optional[str] = None) -> bytes:
    """DEK を作品の公開鍵へ封じる（182 バイト）。

    本番でこれを呼ぶのは**ブラウザ側**で、vault は封じられたものを受け取るだけ。
    ここに置いてあるのは、往復がずれていないことをテストで押さえるため
    （片方だけ正しくても意味が無い）。
    """
    if not isinstance(dek, (bytes, bytearray)) or not dek:
        raise VaultKeyError('dek must be non-empty bytes')
    # 送り手は使い捨ての鍵。封筒に公開鍵が入るので、開く側は受け手の鍵だけでよい
    return EncryptedMessage.encrypt(bytes(dek), PrivateKey(), public_key_for(ref, key_id))


def open_sealed(ref: object, sealed: bytes, key_id: Optional[str] = None) -> bytes:
    """封筒を開いて DEK を得る。**vault の中だけ**で使う。"""
    try:
        return EncryptedMessage.decrypt(bytes(sealed), private_key_for(ref, key_id))
    except VaultKeyError:
        raise
    except Exception as exc:                        # noqa: BLE001 — 失敗の中身は出さない
        # 「どの鍵なら開くか」を外へ漏らさない。理由は監査ログにだけ残す
        raise VaultKeyError('this envelope does not open with the work key') from exc
