"""
暗号化作品の閲覧（S009 §17.2、[`S023`](../../documents/S023_marketplace_system_item_key.md) §10.1）。

復号は**システム側**で行う。利用者の端末に DEK は渡らないし、復号そのものも
vault の中で起きる（market は暗号文を送って平文を受け取る）。

## 誰が読めるか — 「販売済みかどうか」で決める

市場の帳簿で判定する（2026-12-07 の決定）。

| 作品の状態 | 読める人 |
|---|---|
| まだ売れていない | **出品者（＝作成者）** |
| 売れた | **買い手**（成約 `confirmed` の `buyer_principal`） |
| 無償公開（`public_content`） | **誰でも**（§17.5。買わずに読ませる作品） |
| 失効（`KeyRevocation`） | 誰も（vault が入口で断る） |

> ⚠ **これは市場の帳簿による判定であって、チェーン上の所有ではない。**
> S009 §17.2 の本来の形は「チェーン上の現在地＋その ordinal を握る鍵での
> チャレンジ署名」で、帳簿はそこでは**自社利用者向けの速い経路**と位置づけられている。
>
> ずれるのは、**市場を通さずに ordinal が動いたとき**。直接送付や外部 1Sat
> マーケットでの成約は `reconcile_listings` が出品の状態としては拾うが、
> 出品していない作品の移転は帳簿に現れない。その場合:
>
>   - 手放した人がまだ読める（失効するまで）
>   - 新しい持ち主が読めない（市場に記録が無いので）
>
> 判定は `entitlement()` 1 箇所に閉じてあるので、チェーン照合を足すときは
> ここだけを変える。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from listing.models import Listing, ListingStatus, Purchase, PurchaseStatus
from product import encryption, vault_client
from product.models import Work

audit = logging.getLogger('market.audit')


class NotEntitled(RuntimeError):
    def __init__(self, message: str, code: str = 'NOT_ENTITLED'):
        super().__init__(message)
        self.code = code


@dataclass
class Entitlement:
    """読んでよい根拠。vault の `KeyRelease.evidence` にそのまま載せる。"""

    reason: str                 # owner / creator / public
    basis: str                  # どの帳簿で決めたか（監査で辿る手掛かり）
    listing_id: Optional[int] = None
    purchase_id: Optional[int] = None

    def as_evidence(self) -> dict:
        return {'reason': self.reason, 'basis': self.basis,
                'listing_id': self.listing_id, 'purchase_id': self.purchase_id,
                'determined_by': 'market_ledger'}


def entitlement(work: Work, principal: Optional[int]) -> Entitlement:
    """この人はこの作品を読んでよいか。**判定はここ 1 箇所だけ。**"""
    listing = (Listing.objects.filter(work=work)
               .exclude(status=ListingStatus.DRAFT)
               .order_by('-id').first())

    # 無償公開は買わずに読ませる作品（§17.5）。暗号化されていても同じ扱いにする
    if listing is not None and listing.public_content:
        return Entitlement('public', 'listing.public_content', listing.id)

    if principal is None:
        raise NotEntitled('this work is not public', 'SIGN_IN_REQUIRED')

    purchase = None
    if listing is not None:
        purchase = (Purchase.objects.filter(listing=listing,
                                            status=PurchaseStatus.CONFIRMED)
                    .order_by('-id').first())

    if purchase is not None:
        # 売れた作品は買い手のもの。**売り手はもう読めない**
        if int(purchase.buyer_principal) == int(principal):
            return Entitlement('owner', 'purchase.confirmed',
                               listing.id, purchase.id)
        raise NotEntitled('this work has been sold to someone else')

    # まだ売れていない。出品していれば出品者、していなければ作成者
    holder = listing.seller_principal if listing is not None else work.creator_principal
    if int(holder) == int(principal):
        return Entitlement('creator' if listing is None else 'owner',
                           'listing.unsold' if listing is not None else 'work.creator',
                           listing.id if listing else None)

    raise NotEntitled('this work belongs to someone else')


def read_plaintext(work: Work, principal: Optional[int]) -> bytes:
    """本体を復号して返す。

    チャンクを 1 つずつ vault に開いてもらい、**最後に平文全体のハッシュを
    突き合わせる**（§17.6）。market がチャンクを差し替えても、ここで気づく
    （鍵は読めても**改竄はできない**、が成立するのはこの照合があるから）。
    """
    right = entitlement(work, principal)

    parts = list(work.parts.order_by('index').values_list('index', flat=True))
    if not parts:
        raise NotEntitled('this work has no encrypted body', 'NOT_ENCRYPTED')

    import hashlib
    digest = hashlib.sha256()
    pieces = []
    for index in parts:
        blob = encryption.read_part(work.id, index)
        plain = vault_client.decrypt_part(
            work.id, index=index, blob_hex=blob.hex(),
            principal=int(principal or 0), reason=right.reason,
            evidence=right.as_evidence())
        digest.update(plain)
        pieces.append(plain)

    if work.sha256_plain and digest.hexdigest() != work.sha256_plain:
        # ここで止めないと、差し替えられた本体を「正しい作品」として配ってしまう
        audit.error('work=%s plaintext digest mismatch', work.id)
        raise NotEntitled('the decrypted body does not match the manifest',
                          'DIGEST_MISMATCH')

    audit.info('work=%s delivered to principal=%s (%s/%s)',
               work.id, principal, right.reason, right.basis)
    return b''.join(pieces)
