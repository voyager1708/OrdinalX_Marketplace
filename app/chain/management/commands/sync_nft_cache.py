"""
サムネイルの補充（documents/Specification.md §11 `sync_nft_cache`）。

    python manage.py sync_nft_cache [--limit N] [--retry] [--quiet]

板に出ている出品のうち、まだサムネを試していないものを取りに行く。API 側にも
その場で取る経路はあるが、**最初の閲覧者に待たせない**ためにここで先に埋める。

一度試して取れなかったもの（`fetched_at` が立っている）は再試行しない。
ゲートウェイが落ちていた等でやり直したいときだけ `--retry`。
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from chain.models import NftCache
from chain.thumbs import enforce_total_cap, fetch_and_store
from listing.queries import visible_listings


class Command(BaseCommand):
    help = 'Fetch thumbnails for listings that do not have one yet.'

    def add_arguments(self, parser) -> None:
        parser.add_argument('--limit', type=int, default=20,
                            help='1 回で取りに行く件数（既定 20）')
        parser.add_argument('--retry', action='store_true',
                            help='一度失敗したものも試し直す')
        parser.add_argument('--quiet', action='store_true', help='何も無ければ黙る')

    def handle(self, *args, **options) -> None:
        origins = list(visible_listings().values_list('nft_origin', flat=True))
        have = set(NftCache.objects.exclude(thumb=None)
                   .values_list('nft_origin', flat=True))
        if not options['retry']:
            tried = set(NftCache.objects.exclude(fetched_at=None)
                        .values_list('nft_origin', flat=True))
            have |= tried

        todo = [o for o in origins if o not in have][:options['limit']]
        stored = 0
        for origin in todo:
            if fetch_and_store(origin) is not None:
                stored += 1

        dropped = enforce_total_cap()
        if options['quiet'] and not todo and not dropped:
            return
        self.stdout.write(f'checked={len(todo)} stored={stored} dropped_lru={dropped}')
