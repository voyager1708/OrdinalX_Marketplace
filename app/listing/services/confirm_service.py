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

**消えた tx も扱う**（2026-11-26 に実例を踏んだ）。購入 tx は他の誰かが同じ
OrdLock 出力を先に使うと落ちる — 1Sat 互換なので**外部マーケットからも
署名なしで買える**（v1 の購入分岐は売り手の署名を要さない）。実際に listing 7
の購入 `eb23b183…` は、外部の買い手の `425304c3…`（height 976927）に負けて
ネットワークから消え、WoC が永久に 404 を返すため履歴が「確認待ち」のまま
残り続けた。

猶予（`CONFIRM_LOST_AFTER_MINUTES`・既定 60 分）を過ぎてもチェーンが知らない
購入は `failed` にし、**その出品を reconcile に 1 件だけ見直させる**。
板の遷移を書くのはあくまで `reconcile_service`（誰が本当に買ったのか・
まだ売れていないのかを決めるのはチェーンの側）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Dict, List, Optional

from django.conf import settings
from django.utils import timezone

from listing.models import Listing, Purchase, PurchaseStatus
from listing.services import chain

logger = logging.getLogger('market.confirm')


@dataclass
class Result:
    purchase_id: int
    txid: str = ''
    height: int = 0
    changed: bool = False
    error: str = ''
    lost: bool = False
    listing_outcome: str = ''      # 見直しの結果（'sold' / 'active' など）


@dataclass
class Summary:
    checked: int = 0
    confirmed: int = 0
    lost: int = 0
    errors: int = 0
    results: List[Result] = field(default_factory=list)

    def add(self, result: Result) -> None:
        self.checked += 1
        if result.error:
            self.errors += 1
        elif result.lost:
            self.lost += 1
        elif result.changed:
            self.confirmed += 1
        self.results.append(result)

    def counts(self) -> Dict[str, int]:
        waiting = self.checked - self.confirmed - self.lost - self.errors
        return {'confirmed': self.confirmed, 'lost': self.lost,
                'waiting': waiting, 'error': self.errors}


def _lost_after() -> timedelta:
    return timedelta(minutes=getattr(settings, 'CONFIRM_LOST_AFTER_MINUTES', 60))


def _give_up(purchase: Purchase) -> Result:
    """チェーンが知らない購入を `failed` にし、出品を見直させる。

    見直しを自分でやらないのが要点。「結局誰が買ったのか／まだ売れていないのか」
    を決めるのはチェーンで、それを読むのは `reconcile_service` ひとつ。
    """
    from listing.services.reconcile_service import reconcile_listing

    purchase.status = PurchaseStatus.FAILED
    purchase.save(update_fields=['status'])
    logger.warning('purchase %s: broadcast → failed (tx %s… is not on chain)',
                   purchase.pk, (purchase.txid or '')[:16])

    outcome = ''
    failed_to_check = True
    try:
        result = reconcile_listing(purchase.listing)
        if result.error:
            logger.warning('purchase %s: listing re-check failed (%s)',
                           purchase.pk, result.error)
            outcome = f'recheck-{result.error}'
        else:
            failed_to_check = False
            outcome = result.after if result.changed else result.reason
    except Exception as exc:                    # noqa: BLE001 — 見直しの失敗で止めない
        logger.warning('purchase %s: listing re-check raised (%s)',
                       purchase.pk, exc.__class__.__name__)
        outcome = f'recheck-{exc.__class__.__name__}'

    if failed_to_check:
        # WoC が 429 を返しただけ、ということが実際に起きる（2026-11-26）。
        # ここで諦めると**記録が負けた tx のまま残る**。`reconciled_at` を
        # 消して「まだ見ていない」印にすると、閉じた出品でも reconcile の
        # batch が拾い直す（reconcile_listings の候補条件）。
        Listing.objects.filter(pk=purchase.listing_id).update(reconciled_at=None)

    return Result(purchase_id=purchase.pk, txid=purchase.txid or '',
                  changed=True, lost=True, listing_outcome=outcome)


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

    if height is None and timezone.now() - purchase.created_at > _lost_after():
        # チェーンも mempool も知らないまま猶予を過ぎた。他の誰かが同じ
        # OrdLock 出力を先に使ったのが典型（外部マーケットからの購入）。
        return _give_up(purchase)

    if not height:
        # None（索引がまだ追いついていない）も 0（mempool）も、ここでは「待ち」。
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
