"""
market から vault を叩く口（S009 §17.1、[`S023`](../../documents/S023_marketplace_system_item_key.md)）。

vault は**別プロセス・別 DB・別鍵**なので、Python の import では繋がない。
HTTP で、サービストークン付きで叩く（S023 §7）。

ここが握るのは 4 つだけ:

    sealing_target  … その作品専用の公開鍵をもらう
    deposit         … 封じた DEK を預ける
    attach_origin   … inscribe 後の origin を控えさせる
    decrypt_part    … 暗号文チャンクを**中で**開いてもらう（DEK は返ってこない）

`decrypt_part` が「暗号文を送って平文を受け取る」形なのは、**DEK を vault の外へ
出さない**ため（§17.1）。往復のたびにチャンクが 2 回流れる代償を払っている。
market の側に DEK を渡す形にすれば速いが、鍵を持つプロセスが 2 つに増える。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import requests
from django.conf import settings

logger = logging.getLogger('market.vault')

TIMEOUT_SECONDS = 20


class VaultUnavailable(RuntimeError):
    """vault が応えない・設定されていない。**暗号化を続行してはいけない。**"""


class VaultRefused(RuntimeError):
    """vault が断った（失効・封筒が開かない等）。理由をそのまま上へ返す。"""

    def __init__(self, message: str, code: str = 'VAULT_REFUSED'):
        super().__init__(message)
        self.code = code


def _base() -> str:
    base = (getattr(settings, 'VAULT_BASE_URL', '') or '').strip().rstrip('/')
    token = (getattr(settings, 'VAULT_API_TOKEN', '') or '').strip()
    if not base or not token:
        # 設定漏れで「暗号化したつもり」になる方が、止まるより危ない
        raise VaultUnavailable('VAULT_BASE_URL and VAULT_API_TOKEN must be set')
    return base


def _call(method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base = _base()
    token = (getattr(settings, 'VAULT_API_TOKEN', '') or '').strip()
    url = f'{base}{path}'
    try:
        response = requests.request(
            method, url, json=payload, timeout=TIMEOUT_SECONDS,
            headers={'X-Vault-Token': token, 'Content-Type': 'application/json'})
    except requests.RequestException as exc:
        raise VaultUnavailable(f'vault is unreachable: {exc.__class__.__name__}') from exc

    try:
        body = response.json()
    except ValueError:
        raise VaultUnavailable(f'vault returned {response.status_code} with no json') from None

    if response.status_code >= 400 or body.get('status') != 'success':
        error = body.get('error') or {}
        message = error.get('message') or f'vault returned {response.status_code}'
        code = error.get('code') or 'VAULT_REFUSED'
        # 5xx は「向こうの都合」、4xx は「こちらの申告の問題」として分ける
        if response.status_code >= 500:
            raise VaultUnavailable(message)
        raise VaultRefused(message, code)
    return body.get('data') or {}


def sealing_target(work_id: int) -> Dict[str, Any]:
    """この作品の封じ先（公開鍵・key_id・方式）。"""
    return _call('GET', f'/vault/api/v1/works/{int(work_id)}/sealing-target')


def deposit(work_id: int, *, sealed_ck_hex: str, key_id: str,
            nft_origin: str = '', cipher: str = 'AES-256-GCM',
            principal: Optional[int] = None) -> Dict[str, Any]:
    """封じた DEK を預ける。vault 側で**開けることを確かめてから**保存される。"""
    return _call('POST', f'/vault/api/v1/works/{int(work_id)}/sealed-key', {
        'sealed_ck': sealed_ck_hex, 'key_id': key_id,
        'nft_origin': nft_origin, 'cipher': cipher, 'principal': principal,
    })


def attach_origin(work_id: int, nft_origin: str) -> Dict[str, Any]:
    """inscribe 後に決まった origin を控えさせる（索引。鍵は変わらない）。"""
    return _call('POST', f'/vault/api/v1/works/{int(work_id)}/origin',
                 {'nft_origin': nft_origin})


def decrypt_part(work_id: int, *, index: int, blob_hex: str,
                 principal: int, reason: str, evidence: Optional[Dict] = None) -> bytes:
    """暗号文チャンクを vault の中で開いてもらう。**DEK は返ってこない。**

    所有の判定は market 側で済ませてから呼ぶ（S023 §7 の境界。vault は market の
    帳簿を見られない）。誰のために開いたかは vault の `KeyRelease` に残る。
    """
    data = _call('POST', f'/vault/api/v1/works/{int(work_id)}/decrypt', {
        'index': int(index), 'blob': blob_hex,
        'principal': int(principal), 'reason': reason,
        'evidence': evidence or {},
    })
    return bytes.fromhex(data['plain'])
