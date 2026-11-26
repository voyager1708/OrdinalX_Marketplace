"""
購入の放送追跡（documents/Specification.md §11、1 分間隔）。

    python manage.py confirm_broadcasts [--limit N] [--purchase-id N ...] [--quiet]

**`Listing.status` は触らない。** 板の遷移の持ち主は `reconcile_listings`
ひとつで、2 つの worker が同じ列を書くと、どちらが正かを決められない。
ここが書くのは `Purchase.status`（`broadcast` → `confirmed`）だけ。

終了コードは照会に失敗しても 0（WoC の一時的な 429 で cron のメールが
飛び続けるのを避ける。reconcile_listings と同じ方針）。
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from listing.services.confirm_service import confirm_purchases


class Command(BaseCommand):
    help = ('Confirm broadcast purchases once they are in a block, and give up on '
            'the ones the chain never took (letting reconcile re-check the listing).')

    def add_arguments(self, parser) -> None:
        parser.add_argument('--limit', type=int, default=None,
                            help='1 回で見る件数（既定 CONFIRM_BATCH_SIZE）')
        parser.add_argument('--purchase-id', type=int, action='append', dest='purchase_ids',
                            help='この id だけを見る（env と状態の絞り込みを外す）')
        parser.add_argument('--quiet', action='store_true', help='変化が無ければ黙る')

    def handle(self, *args, **options) -> None:
        summary = confirm_purchases(limit=options['limit'],
                                    purchase_ids=options.get('purchase_ids'))

        if options['quiet'] and not summary.confirmed and not summary.errors:
            return

        self.stdout.write(f'checked={summary.checked} confirmed={summary.confirmed} '
                          f'lost={summary.lost} errors={summary.errors} {summary.counts()}')
        for result in summary.results:
            if result.error:
                self.stderr.write(f'  purchase {result.purchase_id}: {result.error}')
            elif result.lost:
                self.stderr.write(f'  purchase {result.purchase_id}: lost '
                                  f'{result.txid[:16]}… → listing '
                                  f'{result.listing_outcome or "unchanged"}')
            elif result.changed:
                self.stdout.write(f'  purchase {result.purchase_id}: '
                                  f'confirmed at height {result.height} '
                                  f'{result.txid[:16]}…')
