"""
作品本体の暗号化（S009 §17.1・§17.6、[`S023`](../../documents/S023_marketplace_system_item_key.md)）。

**暗号化は market のプロセスで行う**（S023 §10.1 の「システム側で暗号化する」側）。
平文は market のディスクを通るので、staging の寿命管理（§20.3）が守りの一部になる。

チャンクの形（これが `ContentPart` の 1 要素の実体）:

    blob = iv(12) || ciphertext || tag(16)
    aad  = "ordinalx.work/1|<work_id>|<index>"      ← 番号を鍵付きで縛る
    sha256 = sha256(blob)                            ← マニフェストに載る

AAD にチャンク番号を入れるのは、**チャンクの差し替えと並べ替えを検知する**ため。
番号が違う位置に同じ暗号文を置いても開かない。平文全体の `sha256_plain` も
マニフェストに入れ、復号後に突き合わせる（§17.6。market がチャンクを差し替えても
検知できる＝鍵は読めても**改竄はできない**）。

DEK はこのモジュールの中だけに存在し、**封じて預けたら捨てる**。
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from typing import Dict, Iterator, List

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from bsv import PrivateKey, PublicKey
from bsv.aes_gcm import AESGCMError, aes_gcm_decrypt, aes_gcm_encrypt
from bsv.encrypted_message import EncryptedMessage

from chain.models import ContentPart, Manifest, PartStatus
from product import vault_client
from product.models import Work, WorkStatus

logger = logging.getLogger('market.encryption')
audit = logging.getLogger('market.audit')

SPEC = 'ordinalx.work/1'
IV_BYTES = 12
TAG_BYTES = 16
DEK_BYTES = 32           # AES-256


class EncryptionError(RuntimeError):
    def __init__(self, message: str, code: str = 'ENCRYPTION_FAILED'):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- チャンクの形

def aad_for(work_id: int, index: int) -> bytes:
    """チャンクを**その作品のその位置**に縛る追加認証データ。"""
    return f'{SPEC}|{int(work_id)}|{int(index)}'.encode()


def seal_chunk(dek: bytes, work_id: int, index: int, plain: bytes,
               iv: bytes | None = None) -> bytes:
    iv = iv or secrets.token_bytes(IV_BYTES)
    ciphertext, tag = aes_gcm_encrypt(plain, dek, iv, aad_for(work_id, index))
    return iv + ciphertext + tag


def open_chunk(dek: bytes, work_id: int, index: int, blob: bytes) -> bytes:
    if len(blob) < IV_BYTES + TAG_BYTES:
        raise EncryptionError('chunk is too short to be a sealed blob', 'CHUNK_MALFORMED')
    iv, body, tag = blob[:IV_BYTES], blob[IV_BYTES:-TAG_BYTES], blob[-TAG_BYTES:]
    try:
        return aes_gcm_decrypt(body, dek, iv, tag, aad_for(work_id, index))
    except AESGCMError as exc:
        # 鍵違い・改竄・番号の取り違えを区別しない（区別すると当てる手掛かりになる）
        raise EncryptionError('this chunk does not open', 'CHUNK_DOES_NOT_OPEN') from exc


# ---------------------------------------------------------------- staging

def staging_dir() -> str:
    base = getattr(settings, 'MARKET_STAGING_DIR', '') or ''
    if not base:
        raise EncryptionError('MARKET_STAGING_DIR is not configured', 'NOT_CONFIGURED')
    return str(base)


def _part_path(work_id: int, index: int) -> str:
    return os.path.join(staging_dir(), f'work_{int(work_id)}', f'{int(index):06d}.bin')


def write_part(work_id: int, index: int, blob: bytes) -> None:
    path = _part_path(work_id, index)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as handle:
        handle.write(blob)
    os.chmod(path, 0o600)


def read_part(work_id: int, index: int) -> bytes:
    """暗号文チャンクを読む。

    放送が入るまでは staging が唯一の在処。オンチェーンに載った後は
    `ContentPart.txid` から取るのが正なので、**ここが差し替え点**になる。
    """
    path = _part_path(work_id, index)
    if not os.path.exists(path):
        raise EncryptionError('this chunk is not in staging', 'PART_NOT_FOUND')
    with open(path, 'rb') as handle:
        return handle.read()


def drop_staging(work_id: int) -> int:
    """staging を消す（却下・TTL 切れ・放送完了。§9.1「即削除」）。

    **平文は最初から置かない**ので、ここで消えるのは暗号文だけ。それでも
    消すのは、市場のディスクに作品の実体を残さないため。
    """
    folder = os.path.join(staging_dir(), f'work_{int(work_id)}')
    if not os.path.isdir(folder):
        return 0
    removed = 0
    for name in os.listdir(folder):
        os.remove(os.path.join(folder, name))
        removed += 1
    os.rmdir(folder)
    Work.objects.filter(pk=work_id).update(staging_bytes=0, staging_expires_at=None)
    audit.info('work=%s staging dropped (%s parts)', work_id, removed)
    return removed


# ---------------------------------------------------------------- 暗号化

def _chunks(data: bytes, size: int) -> Iterator[bytes]:
    for start in range(0, max(len(data), 1), size):
        yield data[start:start + size]


def encrypt_work(work: Work, plaintext: bytes, *,
                 principal: int | None = None) -> Dict[str, object]:
    """作品本体を暗号化し、鍵を vault に預け、マニフェストを組む。

    順番が肝心。**鍵を預けられたことを確かめてから**暗号文を残す — 逆にすると
    「暗号文はあるが鍵が無い」が作れてしまい、チェーンに載せた後なら戻せない。

    冪等ではない。一度暗号化した作品をもう一度暗号化しようとしたら拒む
    （本体は 1 回だけ暗号化してチェーンに固定する。S009 §17.1）。
    """
    if not plaintext:
        raise EncryptionError('there is nothing to encrypt')
    if work.status not in (WorkStatus.DRAFT, WorkStatus.STAGING):
        raise EncryptionError(f'a {work.status} work is not encrypted again',
                              'WORK_NOT_ENCRYPTABLE')
    if ContentPart.objects.filter(work=work).exists():
        raise EncryptionError('this work is already encrypted', 'ALREADY_ENCRYPTED')

    chunk_bytes = int(work.chunk_bytes or 0) or 4 * 1024 * 1024

    # ① 封じ先をもらう（vault が応えないならここで止まる。暗号化を始めない）
    target = vault_client.sealing_target(work.id)
    public_key = PublicKey(target['public_key'])

    dek = secrets.token_bytes(DEK_BYTES)
    try:
        # ② 封じて預ける。**暗号文を作る前**に鍵が預かられたことを確かめる
        sealed = EncryptedMessage.encrypt(dek, PrivateKey(), public_key)
        vault_client.deposit(work.id, sealed_ck_hex=sealed.hex(),
                             key_id=str(target['key_id']),
                             cipher=work.cipher or 'AES-256-GCM',
                             principal=principal)

        # ③ チャンクごとに暗号化して staging へ
        sha256_plain = hashlib.sha256(plaintext).hexdigest()
        parts: List[Dict[str, object]] = []
        staged = 0
        for index, piece in enumerate(_chunks(plaintext, chunk_bytes)):
            blob = seal_chunk(dek, work.id, index, piece)
            write_part(work.id, index, blob)
            staged += len(blob)
            parts.append({'index': index, 'bytes': len(blob),
                          'sha256': hashlib.sha256(blob).hexdigest()})
    finally:
        # ④ DEK を捨てる。ここから先、market は自力では開けない
        dek = b'\x00' * DEK_BYTES
        del dek

    manifest = {
        'spec': SPEC,
        'work_id': work.id,
        'cipher': work.cipher or 'AES-256-GCM',
        'access': 'owner_only',
        'size_bytes': len(plaintext),
        'chunk_bytes': chunk_bytes,
        'sha256_plain': sha256_plain,
        'key_service': (getattr(settings, 'VAULT_PUBLIC_BASE_URL', '') or '').strip(),
        'key_id': str(target['key_id']),
        'parts': parts,
    }

    with transaction.atomic():
        ContentPart.objects.bulk_create([
            ContentPart(work=work, index=part['index'], bytes=part['bytes'],
                        sha256=part['sha256'], status=PartStatus.PENDING)
            for part in parts
        ])
        Manifest.objects.update_or_create(
            work=work,
            defaults={'spec': SPEC, 'json': manifest,
                      'sha256': hashlib.sha256(
                          repr(sorted(manifest.items())).encode()).hexdigest()},
        )
        work.size_bytes = len(plaintext)
        work.chunk_bytes = chunk_bytes
        work.sha256_plain = sha256_plain
        work.cipher = work.cipher or 'AES-256-GCM'
        work.status = WorkStatus.STAGING
        work.staging_bytes = staged
        work.staging_expires_at = timezone.now() + timezone.timedelta(
            seconds=int(getattr(settings, 'MARKET_STAGING_TTL_SECONDS', 7 * 24 * 3600)))
        work.save(update_fields=['size_bytes', 'chunk_bytes', 'sha256_plain', 'cipher',
                                 'status', 'staging_bytes', 'staging_expires_at'])

    audit.info('work=%s encrypted (%s bytes → %s parts, key_id=%s)',
               work.id, len(plaintext), len(parts), target['key_id'])
    return manifest
