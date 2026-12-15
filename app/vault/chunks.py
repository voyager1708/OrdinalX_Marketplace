"""
暗号文チャンクの形（S009 §17.1・§17.6）。

    blob = iv(12) || ciphertext || tag(16)
    aad  = "ordinalx.work/1|<work_id>|<index>"

**封じる側（market の `product/encryption.py`）と開く側（vault）で同じ形**を使う。
片方だけ直すと、作品はチェーンに載ったまま誰も開けなくなる。綴りを 2 箇所に
書かないため、開く側はこのモジュールだけを見る。

vault は market を import できない（別プロセス・別 settings）ので、形の定義は
**小さく独立**させてここに置き、market 側はテストで同じ値になることを固定する。
"""

from __future__ import annotations

from bsv.aes_gcm import AESGCMError, aes_gcm_decrypt, aes_gcm_encrypt

SPEC = 'ordinalx.work/1'
IV_BYTES = 12
TAG_BYTES = 16


class ChunkError(RuntimeError):
    pass


def aad_for(work_id: int, index: int) -> bytes:
    return f'{SPEC}|{int(work_id)}|{int(index)}'.encode()


def seal_chunk(dek: bytes, work_id: int, index: int, plain: bytes, iv: bytes) -> bytes:
    ciphertext, tag = aes_gcm_encrypt(plain, dek, iv, aad_for(work_id, index))
    return iv + ciphertext + tag


def open_chunk(dek: bytes, work_id: int, index: int, blob: bytes) -> bytes:
    if len(blob) < IV_BYTES + TAG_BYTES:
        raise ChunkError('chunk is too short to be a sealed blob')
    iv, body, tag = blob[:IV_BYTES], blob[IV_BYTES:-TAG_BYTES], blob[-TAG_BYTES:]
    try:
        return aes_gcm_decrypt(body, dek, iv, tag, aad_for(work_id, index))
    except AESGCMError as exc:
        # 鍵違い・改竄・番号の取り違えを区別しない（区別すると当てる手掛かりになる）
        raise ChunkError('this chunk does not open') from exc
