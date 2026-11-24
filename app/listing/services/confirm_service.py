"""
購入の放送追跡（documents/Specification.md §11 `confirm_broadcasts`、1 分間隔）。

購入は**放送が受理された時点で成約として見せる**（板からは消え、履歴には
「放送済み（確認待ち）」で出る）。これはウォレットの paymail 送金と同じ理屈で、
ARC がエラーを返していないなら進んだものとして扱う。

ただしそこで止まっていた。板を `sold` にするのは購入処理そのもので、
`reconcile_listings` は**閉じた出品を見ない**（OPEN_STATUSES）。つまり
`Purchase` を `confirmed` に上げる人がどこにも居らず、採掘済みの購入まで
いつまでも「確認待ち」のままになる（2026-11-24 に実データで確認）。

ここが上げる。見るのは **Purchase だけ**で、`Listing.status` は触らない
（遷移の持ち主は `reconcile_listings` ひとつ。§11）。

negative 側（放送したのに消えた tx）はまだ扱わない。閉じた出品を開き直す話に
なり、その遷移の持ち主を決める必要がある（§11 の宿題として残す）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from django.conf import settings
from django.utils import timezone

from listing.models import Purchase, PurchaseStatus
from listing.services import chain

logger = logging.getLogger('market.confirm')


@dataclass
class Result:
    purchase_id: int
    txid: str = ''
    height: int = 0
    changed: bool = False
    error: str = ''


@dataclass
class Summary:
    checked: int = 0
    confirmed: int = 0
    errors: int = 0
    results: List[Result] = field(default_factory=list)

    def add(self, result: Result) -> None:
        self.checked += 1
        if result.error:
            self.errors += 1
        elif result.changed:
            self.confirmed += 1
        self.results.append(result)

    def counts(self) -> Dict[str, int]:
        return {'confirmed': self.confirmed, 'waiting':
                self.checked - self.confirmed - self.errors, 'error': self.errors}


def confirm_purchase(purchase: Purchase) -> Result:
    """1 件。採掘されていれば `confirmed` にする。例外は包んで返す。"""
    if not purchase.txid:
        return Result(purchase_id=purchase.pk, error='no_txid')

    try:
        height = chain.tx_block_height(purchase.txid)
    except Exception as exc:                    # noqa: BLE001 — worker を止めない
        logger.warning('purchase %s: lookup failed (%s)', purchase.pk,
                       exc.__class__.__name__)
        return Result(purchase_id=purchase.pk, txid=purchase.txid,
                      error=exc.__class__.__name__)

    if not height:
        # None（まだ見つからない）も 0（mempool）も、ここでは「待ち」。
        # 放送は受理されているので表示はすでに成約側で出ている。
        return Result(purchase_id=purchase.pk, txid=purchase.txid)

    purchase.status = PurchaseStatus.CONFIRMED
    purchase.confirmed_at = timezone.now()
    purchase.save(update_fields=['status', 'confirmed_at'])
    logger.info('purchase %s: broadcast → confirmed (height %s)', purchase.pk, height)
    return Result(purchase_id=purchase.pk, txid=purchase.txid,
                  height=height, changed=True)


def confirm_purchases(limit: Optional[int] = None,
                      purchase_ids: Optional[List[int]] = None) -> Summary:
    """放送済みの購入をまとめて追う。env で絞る（reconcile と同じ理由）。"""
    queryset = Purchase.objects.filter(status=PurchaseStatus.BROADCAST,
                                       market_env=settings.MARKET_ENV)
    if purchase_ids:
        queryset = Purchase.objects.filter(pk__in=purchase_ids)
    queryset = queryset.exclude(txid='').order_by('created_at', 'pk')
    if limit is None:
        limit = getattr(settings, 'CONFIRM_BATCH_SIZE', 50)
    if limit:
        queryset = queryset[:limit]

    summary = Summary()
    for purchase in list(queryset):
        summary.add(confirm_purchase(purchase))
    return summary
