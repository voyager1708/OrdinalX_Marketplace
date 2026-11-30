"""
市場限定モードのゲート（S021 §4）。

**購入の枝だけ**市場の署名を要求する。v1 のロック（860 バイト）は 1 バイトも
書き換えず、**手前に 41 バイト置く**だけ。自作部分を最小にするのは、v2 を
`OP_2MUL` で失った経緯（S018）があるため。

    lock' = GATE || lock_v1

    GATE
      OP_DUP OP_NOTIF                    # 選択子が 0（＝購入）のときだけ
        OP_DEPTH OP_1SUB OP_ROLL         #   最下段の <市場の署名> を取り出す
        push(市場の公開鍵) OP_CHECKSIGVERIFY
      OP_ENDIF
                                         # 以降は v1 がそのまま走る

なぜこれで足りるか:

- 枝の選択子は**解錠の最後の 1 バイト**（`OP_0`=購入 / `OP_1`=取り下げ）なので、
  実行開始時にスタックの最上段にある。`OP_DUP`+`OP_NOTIF` で覗いて、購入の
  ときだけ署名を要求できる
- 署名は `OP_DEPTH OP_1SUB OP_ROLL` で**最下段**から取り出す。解錠の項目数に
  依らないので、trailing の有無で壊れない
- ゲートは v1 より**先に**走るので、`OP_CODESEPARATOR` はまだ実行されていない。
  したがって署名の scriptCode は **lock' 全体**になる（preimage も同じ）
- 取り下げの解錠（`<sig> <pubkey> OP_1`）は**変更なし**。選択子が真なので
  `OP_NOTIF` の中に入らない。市場の鍵が失われても売り手は引き上げられる

解錠（購入）: `<市場の署名> <出力0> <出力2以降|OP_0> <preimage> OP_0`
"""

from __future__ import annotations

from typing import Optional

from listing.ordlock.v1.artifact import PREFIX
from listing.ordlock.v1.script import lock as lock_v1
from listing.ordlock.v2.script import _read_push, encode_push

__all__ = ['GATE_LENGTH', 'gate', 'gated_lock', 'market_pubkey_of', 'is_gated']

OP_DUP = 0x76
OP_NOTIF = 0x64
OP_DEPTH = 0x74
OP_1SUB = 0x8c
OP_ROLL = 0x7a
OP_CHECKSIGVERIFY = 0xad
OP_ENDIF = 0x68

# 33 バイトの圧縮公開鍵を前提とした長さ（push 1 + 鍵 33 + 命令 7）
GATE_LENGTH = 41


def gate(market_pubkey: bytes) -> bytes:
    """購入の枝に市場の署名を要求する前置きスクリプト。"""
    if len(market_pubkey) not in (33, 65):
        raise ValueError('market public key must be 33 or 65 bytes')
    return (bytes([OP_DUP, OP_NOTIF, OP_DEPTH, OP_1SUB, OP_ROLL])
            + encode_push(market_pubkey)
            + bytes([OP_CHECKSIGVERIFY, OP_ENDIF]))


def gated_lock(seller_pkh: bytes, payout_script: bytes, price_satoshis: int,
               market_pubkey: bytes) -> bytes:
    """市場限定モードの locking script（ゲート + v1）。"""
    return gate(market_pubkey) + lock_v1(seller_pkh, payout_script, price_satoshis)


def market_pubkey_of(script: bytes) -> Optional[bytes]:
    """ゲート付きなら市場の公開鍵を返す。付いていなければ None。

    判定は形で行う（PREFIX の手前がちょうどゲートの形か）。v1 の `decode` は
    前に余分なデータが付いていても読めるので、**ゲートの有無はここで見る**。
    """
    start = script.find(PREFIX)
    if start != GATE_LENGTH:
        return None
    if script[0:5] != bytes([OP_DUP, OP_NOTIF, OP_DEPTH, OP_1SUB, OP_ROLL]):
        return None
    read = _read_push(script, 5)
    if read is None:
        return None
    pubkey, size = read
    if len(pubkey) not in (33, 65):
        return None
    if script[5 + size:start] != bytes([OP_CHECKSIGVERIFY, OP_ENDIF]):
        return None
    return pubkey


def is_gated(script: bytes) -> bool:
    return market_pubkey_of(script) is not None
