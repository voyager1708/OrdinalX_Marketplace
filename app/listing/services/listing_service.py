"""
出品（documents/Specification.md §8.2・§5）。

出品とは「**ordinal を OrdLock へ移す 1 tx**」。market は未署名テンプレートを
作って返すだけで、**鍵には触らない**（§14-1）。署名は端末、放送は BE。

    draft  … OrdLock を組む → BE にテンプレートを作らせる → 控えを残して返す
    submit … 署名済み tx を受けて、テンプレートと**同じ形か**を確かめてから放送

監査証跡は NC と同じ 4 段（発行 / 署名受領 / 検証 / 送信結果。§14-7）。
これが無いと、端末と market のどちらが落としたのか後から分からない。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import timedelta
from typing import Any, Dict, Optional

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from listing.be_client import BackendClient
from listing.models import (
    EventKind,
    GateMode,
    Listing,
    ListingEvent,
    ListingKind,
    ListingStatus,
    TemplateKind,
    TxTemplate,
)
from listing.ordlock import decode as decode_ordlock
from listing.ordlock import lock as build_ordlock
from listing.ordlock.gate import gate as gate_script
from yp_marketplace.api.errors import (
    AlreadyListedError,
    ErrorCode,
    ForbiddenError,
    InvalidRequestError,
    MarketError,
    NotFoundError,
    TemplateExpiredError,
)

logger = logging.getLogger('market.listing')
audit = logging.getLogger('market.audit')


def _hash160(raw: bytes) -> bytes:
    from bsv.hash import hash160
    return hash160(raw)


def tx_fingerprint(inputs: Any, outputs: Any) -> str:
    """
    テンプレートの同一性。

    **BE と端末（キットの `txFingerprint`）と同じ正準形**を使う:
    `{"inputs":[{txid,vout,sats}],"outputs":[{sats,lock}]}` の SHA-256。
    3 者で式が違うと「同じ名前で中身が違う指紋」になり、突き合わせが
    意味を失う（BE: `compute_tx_fingerprint` / キット: `nc-send.js`）。
    """
    canonical = json.dumps(
        {
            'inputs': [
                {
                    'txid': i.get('txid'),
                    'vout': int(i.get('output_index') or 0),
                    'sats': int(i.get('satoshis') or 0),
                }
                for i in (inputs or [])
            ],
            'outputs': [
                {
                    'sats': int(o.get('satoshis') or 0),
                    'lock': str(o.get('locking_script')
                                or o.get('locking_script_hex') or '').lower(),
                }
                for o in (outputs or [])
            ],
        },
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _assert_allowed_in_dev(principal: int) -> None:
    """
    §13.3: BE の暫定本番と開発が同じ DB を見ているので、dev の出品は
    allowlist に限る。**本物のチェーンに出て、本物の手数料が出る**ため。
    """
    if settings.MARKET_ENV != 'dev':
        return
    allowed = {str(p) for p in settings.MARKET_DEV_PRINCIPALS}
    if str(principal) not in allowed:
        raise MarketError(
            'listing is limited to allow-listed principals in this environment',
            ErrorCode.NOT_ALLOWED_IN_DEV, 403)


def gate_key():
    """市場限定モードの署名鍵（S021）。env が空なら None（モードを選べない）。"""
    from bsv import PrivateKey

    wif = (getattr(settings, 'MARKET_GATE_WIF', '') or '').strip()
    if not wif:
        return None
    return PrivateKey(wif)


def gate_pubkey() -> Optional[bytes]:
    key = gate_key()
    return key.public_key().serialize() if key else None


def create_listing_draft(*, principal: int, token: str, nft_origin: str,
                         price_satoshis: int, payout_script: str,
                         cancel_pubkey: str, seller_paymail: str = '',
                         seller_nickname: str = '',
                         gate_mode: str = GateMode.PUBLIC,
                         public_content: bool = False) -> Dict[str, Any]:
    """出品の未署名テンプレートを作る。"""
    _assert_allowed_in_dev(principal)

    if price_satoshis <= 0:
        raise InvalidRequestError('price_satoshis must be positive')
    # 1 sat の出品は 100 sat 程度で誰にでも持っていかれる（S021 §7 の F。
    # 2026-11-26 に実際に起きた）。dev は検証のため 1 sat を許す設定にしてある。
    floor = int(getattr(settings, 'MARKET_MIN_PRICE_SATOSHIS', 1) or 1)
    if price_satoshis < floor:
        raise InvalidRequestError(
            f'price_satoshis must be at least {floor} '
            f'(a cheap listing can be taken by anyone who pays it)')

    if gate_mode not in GateMode.values:
        raise InvalidRequestError(f'unknown gate_mode: {gate_mode}')
    market_pubkey = None
    if gate_mode == GateMode.MARKET_ONLY:
        market_pubkey = gate_pubkey()
        if market_pubkey is None:
            raise InvalidRequestError(
                'market_only listings need MARKET_GATE_WIF to be configured')
    try:
        payout_raw = bytes.fromhex(payout_script)
        cancel_raw = bytes.fromhex(cancel_pubkey)
    except ValueError:
        raise InvalidRequestError('payout_script and cancel_pubkey must be hex') from None
    if len(cancel_raw) not in (33, 65):
        raise InvalidRequestError('cancel_pubkey must be a 33- or 65-byte public key')
    if not payout_raw:
        raise InvalidRequestError('payout_script must not be empty')

    # 価格と受取先を**ロックに焼き込む**（§14-3。これで価格は改竄不能になる）
    locking_script = build_ordlock(
        seller_pkh=_hash160(cancel_raw),
        payout_script=payout_raw,
        price_satoshis=price_satoshis,
    )
    if market_pubkey is not None:
        # 市場限定モード（S021）。v1 のロックは触らず、手前にゲートを置く。
        locking_script = gate_script(market_pubkey) + locking_script

    with transaction.atomic():
        # 二重出品。ordinal UTXO は 1 つしかないので最終的には ARC が落とすが、
        # 板の側で先に塞ぐ（§5）。部分一意インデックスと二重の守り。
        open_listing = (Listing.objects
                        .select_for_update()
                        .filter(nft_origin=nft_origin,
                                status__in=[ListingStatus.PENDING, ListingStatus.ACTIVE])
                        .first())
        if open_listing is not None:
            raise AlreadyListedError('this nft is already on the board')

        client = BackendClient(token)
        display = _nft_display(client, nft_origin)
        template = client.nft_script_template(
            nft_origin=nft_origin,
            recipient_locking_script=locking_script.hex(),
        )

        inputs = template.get('inputs') or []
        outputs = template.get('outputs') or []
        fingerprint = tx_fingerprint(inputs, outputs)

        try:
            listing = Listing.objects.create(
                kind=ListingKind.ORDLOCK,
                nft_origin=nft_origin,
                seller_principal=principal,
                seller_paymail=seller_paymail,
                seller_nickname=seller_nickname,
                payout_script=payout_script,
                cancel_pubkey=cancel_pubkey,
                price_satoshis=price_satoshis,
                gate_mode=gate_mode,
                gate_pubkey=market_pubkey.hex() if market_pubkey else '',
                title=display['title'],
                description=display['description'],
                public_content=bool(public_content),
                ordlock_script_hex=locking_script.hex(),
                status=ListingStatus.DRAFT,
            )
        except IntegrityError:
            raise AlreadyListedError('this nft is already on the board') from None

        row = TxTemplate.objects.create(
            kind=TemplateKind.LIST,
            principal=principal,
            listing=listing,
            # BE の ID を**必ず控える**。放送で BE へ返すのはこちら
            backend_template_id=str(template.get('template_id') or ''),
            unsigned_tx_hex=template.get('unsigned_transaction_hex') or '',
            inputs=inputs,
            outputs=outputs,
            tx_fingerprint=fingerprint,
            expires_at=timezone.now() + timedelta(seconds=settings.TX_TEMPLATE_TTL_SECONDS),
        )

        ListingEvent.objects.create(
            listing=listing, template=row, kind=EventKind.TEMPLATE_ISSUED,
            principal=principal, detail={'nft_origin': nft_origin,
                                         'price_satoshis': price_satoshis,
                                         'gate_mode': gate_mode})

    audit.info('TEMPLATE_ISSUED listing=%s template=%s principal=%s',
               listing.id, row.template_id, principal)

    # 端末が検証できるように、BE のテンプレートをそのまま渡す（§8.4）。
    # 端末は自分で OrdLock を組み直して**完全一致**を確かめてから署名する。
    # 手数料は **script で強制されない**（§14-4）。だから「いくら取るか」を
    # 告知し、端末に計算し直させる（キットの `assertAnnouncedFee`）。
    fee_satoshis = price_satoshis * listing.fee_bps // 10_000

    return {
        'listing_id': listing.id,
        'template_id': str(row.template_id),
        'tx_fingerprint': fingerprint,
        'ordlock_script_hex': locking_script.hex(),
        # 端末がロックを組み直して**完全一致**を確かめるために要る（§8.4）
        'gate_mode': gate_mode,
        'gate_pubkey': market_pubkey.hex() if market_pubkey else '',
        'price_satoshis': price_satoshis,
        'fee_bps': listing.fee_bps,
        'fee_satoshis': fee_satoshis,
        'expires_at': row.expires_at.isoformat(),
        'template': template,
    }


def _load_template(template_id: str, principal: int, kind: str) -> TxTemplate:
    row = TxTemplate.objects.filter(template_id=template_id, kind=kind).first()
    if row is None:
        raise NotFoundError('template not found')
    if row.principal != principal:
        # 他人のテンプレートには触らせない（存在は漏らさない）
        raise NotFoundError('template not found')
    if row.consumed_at is not None:
        raise MarketError('this template was already used',
                          ErrorCode.TEMPLATE_ALREADY_CONSUMED, 409)
    if row.expires_at <= timezone.now():
        raise TemplateExpiredError('this template has expired; request a new one')
    return row


def submit_listing(*, principal: int, token: str, template_id: str,
                   signed_transaction_hex: str) -> Dict[str, Any]:
    """署名済み tx を受け取り、検証してから BE に放送させる。"""
    row = _load_template(template_id, principal, TemplateKind.LIST)
    listing = row.listing
    if listing is None:
        raise NotFoundError('listing not found for this template')

    ListingEvent.objects.create(listing=listing, template=row,
                                kind=EventKind.SIGNED_RECEIVED, principal=principal)
    audit.info('SIGNED_RECEIVED listing=%s template=%s', listing.id, row.template_id)

    # 発行した形と同じかを見る。market が自分で出したテンプレート以外は放送しない
    # （端末が market を信頼しないのと対称に、market も端末を信頼しない）。
    try:
        verified = _verify_signed_tx(row, signed_transaction_hex)
    except MarketError as exc:
        ListingEvent.objects.create(listing=listing, template=row,
                                    kind=EventKind.VERIFY_FAIL, principal=principal,
                                    detail={'reason': str(exc)})
        audit.warning('VERIFY_FAIL listing=%s template=%s reason=%s',
                      listing.id, row.template_id, exc)
        raise

    ListingEvent.objects.create(listing=listing, template=row,
                                kind=EventKind.VERIFY_OK, principal=principal)

    try:
        # **BE の ID**を返す（市場の template_id は BE が知らない）
        if not row.backend_template_id:
            raise MarketError(
                'this draft was issued before the backend template id was recorded; '
                'request a new draft',
                ErrorCode.TEMPLATE_MISMATCH, 409)
        result = BackendClient(token).broadcast(row.backend_template_id,
                                                signed_transaction_hex)
    except MarketError as exc:
        ListingEvent.objects.create(listing=listing, template=row,
                                    kind=EventKind.BROADCAST_FAIL, principal=principal,
                                    detail={'reason': str(exc)})
        audit.warning('BROADCAST_FAIL listing=%s template=%s', listing.id, row.template_id)
        raise

    txid = (result or {}).get('txid') or verified['txid']
    # BE はチェーンの状態をそのまま返す。`DOUBLE_SPEND_ATTEMPTED` や
    # `SEEN_IN_ORPHAN_MEMPOOL` でも **tx はネットワークに在る**ので、
    # 失敗にせず pending として記録し、reconcile に確定させる（§11）。
    broadcast_status = str((result or {}).get('broadcast_status') or '')

    with transaction.atomic():
        row.consumed_at = timezone.now()
        row.save(update_fields=['consumed_at'])

        listing.listing_txid = txid
        listing.listed_outpoint = f'{txid}:{verified["ordlock_vout"]}'
        # 放送しただけでは「売れる」とは言えない。reconcile が UTXO の
        # 未使用性を確かめるまでは pending（§5 の状態遷移）。
        listing.status = ListingStatus.PENDING
        listing.save(update_fields=['listing_txid', 'listed_outpoint', 'status'])

        ListingEvent.objects.create(listing=listing, template=row,
                                    kind=EventKind.BROADCAST_OK, principal=principal,
                                    txid=txid,
                                    detail={'broadcast_status': broadcast_status})

    audit.info('BROADCAST_OK listing=%s txid=%s status=%s',
               listing.id, txid, broadcast_status)

    # ここで**一度だけ**突き合わせる。板は active しか出さないので、これを
    # しないと出品者は次の cron（5 分間隔）まで自分の出品が見えない
    # — 2026-11-24 に「出品したのに一覧に出ない」として実際に踏んだ。
    #
    # 遷移を書くのは reconcile_service ひとつという約束は崩さない（§11）。
    # ここでやるのはその関数を 1 件分呼ぶことだけで、状態の判断は向こうに
    # ある。照会が失敗しても放送は成功しているので、pending のまま返して
    # cron に任せる（出品を失敗にはしない）。
    try:
        from listing.services.reconcile_service import reconcile_listing
        outcome = reconcile_listing(listing)
        if outcome.changed:
            audit.info('BROADCAST_OK listing=%s reconciled %s → %s (%s)',
                       listing.id, outcome.before, outcome.after, outcome.reason)
    except Exception as exc:          # noqa: BLE001 — 突き合わせの失敗で出品を壊さない
        audit.warning('listing=%s post-broadcast reconcile failed: %s', listing.id, exc)

    listing.refresh_from_db(fields=['status'])
    return {'listing_id': listing.id, 'status': listing.status,
            'broadcast_status': broadcast_status,
            'txid': txid, 'listed_outpoint': listing.listed_outpoint}


# ---------------------------------------------------------------------------
# custodial の出品（S022）
# ---------------------------------------------------------------------------
#
# NC との違いは「誰が鍵を持っているか」だけで、チェーン上の形は同じ OrdLock。
#
#   NC        : 端末がロックを組み直して検証 → 端末が署名 → 市場が放送
#   custodial : **市場がロックを組む** → BE が署名して放送（画面が FE の BFF
#               経由で呼ぶ。KEK は BE のセッションにしか無い） → 市場は
#               放送済みの tx を**チェーンで確かめてから**記帳する
#
# 取り下げの鍵も違う。custodial の売り手は OrdLock を解ける鍵を持てないので
# （BE は P2PKH しか署名しない）、**市場のゲート鍵**を焼き込み、取り下げは
# 市場が代行する。市場にできるのは「売り手のアドレスへ戻す」ことだけで、
# 奪うことはできない（戻り先は出品時に固定する）。


def create_custodial_listing_draft(*, principal: int, token: str, nft_origin: str,
                                   price_satoshis: int,
                                   gate_mode: str = GateMode.PUBLIC,
                                   seller_paymail: str = '',
                                   seller_nickname: str = '',
                                   public_content: bool = False) -> Dict[str, Any]:
    """custodial 出品のロックを組んで DRAFT を作る。署名はまだ起きない。"""
    _assert_allowed_in_dev(principal)

    if price_satoshis <= 0:
        raise InvalidRequestError('price_satoshis must be positive')
    floor = int(getattr(settings, 'MARKET_MIN_PRICE_SATOSHIS', 1) or 1)
    if price_satoshis < floor:
        raise InvalidRequestError(
            f'price_satoshis must be at least {floor} '
            f'(a cheap listing can be taken by anyone who pays it)')
    if gate_mode not in GateMode.values:
        raise InvalidRequestError(f'unknown gate_mode: {gate_mode}')

    # 取り下げの鍵は市場のもの（上のコメント）。無ければ出品させない —
    # 取り下げられない出品は罠になる。
    cancel_key = gate_key()
    if cancel_key is None:
        raise InvalidRequestError(
            'custodial listings need MARKET_GATE_WIF to be configured '
            '(it signs the cancel branch on the seller\'s behalf)')
    cancel_pubkey = cancel_key.public_key().serialize()

    market_pubkey = None
    if gate_mode == GateMode.MARKET_ONLY:
        market_pubkey = gate_pubkey()

    client = BackendClient(token)
    payout_script = _custodial_payout_script(client)
    display = _nft_display(client, nft_origin)

    locking_script = build_ordlock(
        seller_pkh=_hash160(cancel_pubkey),
        payout_script=payout_script,
        price_satoshis=price_satoshis,
    )
    if market_pubkey is not None:
        locking_script = gate_script(market_pubkey) + locking_script

    with transaction.atomic():
        open_listing = (Listing.objects
                        .select_for_update()
                        .filter(nft_origin=nft_origin,
                                status__in=[ListingStatus.PENDING, ListingStatus.ACTIVE])
                        .first())
        if open_listing is not None:
            raise AlreadyListedError('this nft is already on the board')

        try:
            listing = Listing.objects.create(
                kind=ListingKind.ORDLOCK,
                nft_origin=nft_origin,
                seller_principal=principal,
                seller_paymail=seller_paymail,
                seller_nickname=seller_nickname,
                seller_custodial=True,
                payout_script=payout_script.hex(),
                cancel_pubkey=cancel_pubkey.hex(),
                price_satoshis=price_satoshis,
                gate_mode=gate_mode,
                gate_pubkey=market_pubkey.hex() if market_pubkey else '',
                title=display['title'],
                description=display['description'],
                public_content=bool(public_content),
                ordlock_script_hex=locking_script.hex(),
                status=ListingStatus.DRAFT,
            )
        except IntegrityError:
            raise AlreadyListedError('this nft is already on the board') from None

        ListingEvent.objects.create(
            listing=listing, kind=EventKind.TEMPLATE_ISSUED, principal=principal,
            detail={'nft_origin': nft_origin, 'price_satoshis': price_satoshis,
                    'gate_mode': gate_mode, 'custodial': True})

    audit.info('TEMPLATE_ISSUED(custodial) listing=%s principal=%s', listing.id, principal)
    fee_satoshis = price_satoshis * listing.fee_bps // 10_000
    return {
        'listing_id': listing.id,
        'ordlock_script_hex': locking_script.hex(),
        'price_satoshis': price_satoshis,
        'fee_bps': listing.fee_bps,
        'fee_satoshis': fee_satoshis,
        'gate_mode': gate_mode,
        'payout_script': payout_script.hex(),
        # 画面はこれを BE（FE の BFF 経由）へ渡して署名・放送させる
        'send_path': '/api/v1/nft/locking-script/send',
    }


def confirm_custodial_listing(*, principal: int, listing_id: int, txid: str) -> Dict[str, Any]:
    """BE が放送した tx を**チェーンで確かめて**から PENDING にする。

    市場は BE の応答を鵜呑みにしない。実際にその tx の出力に、こちらが
    組んだロックが 1 sat で載っていることを見る（NC の submit と同じ検査を、
    放送済みの tx に対して行う）。
    """
    txid = (txid or '').strip().lower()
    if len(txid) != 64 or any(c not in '0123456789abcdef' for c in txid):
        raise InvalidRequestError('txid must be a 64-character hex string')

    listing = Listing.objects.filter(pk=listing_id).first()
    if listing is None:
        raise MarketError('listing not found', ErrorCode.NOT_FOUND, 404)
    if listing.seller_principal != principal:
        raise MarketError('this listing belongs to someone else',
                          ErrorCode.NOT_OWNER, 403)
    if not listing.seller_custodial:
        raise InvalidRequestError('this listing is not a custodial one')
    if listing.status != ListingStatus.DRAFT:
        raise MarketError(f'this listing is already {listing.status}',
                          ErrorCode.TEMPLATE_MISMATCH, 409)

    from bsv import Transaction as BsvTransaction

    from listing.services import chain

    try:
        parsed = BsvTransaction.from_hex(chain.raw_tx(txid))
    except Exception as exc:                    # noqa: BLE001
        raise MarketError(f'could not read {txid[:12]}… from the chain '
                          f'({exc.__class__.__name__})',
                          ErrorCode.UPSTREAM_ERROR, 502) from None

    expected = (listing.ordlock_script_hex or '').lower()
    vout = next((n for n, out in enumerate(parsed.outputs)
                 if out.locking_script.hex().lower() == expected and out.satoshis == 1), None)
    if vout is None:
        raise MarketError('that transaction does not move the ordinal to this listing\'s lock',
                          ErrorCode.TEMPLATE_MISMATCH, 409)

    with transaction.atomic():
        listing.listing_txid = txid
        listing.listed_outpoint = f'{txid}:{vout}'
        listing.status = ListingStatus.PENDING
        listing.save(update_fields=['listing_txid', 'listed_outpoint', 'status'])
        ListingEvent.objects.create(
            listing=listing, kind=EventKind.BROADCAST_OK, principal=principal,
            txid=txid, detail={'custodial': True, 'vout': vout})

    audit.info('BROADCAST_OK(custodial) listing=%s txid=%s', listing.id, txid)

    # NC と同じく、ここで 1 件だけ突き合わせて板に出す（§11）
    try:
        from listing.services.reconcile_service import reconcile_listing
        reconcile_listing(listing)
    except Exception as exc:                    # noqa: BLE001
        audit.warning('listing=%s post-broadcast reconcile failed: %s', listing.id, exc)

    listing.refresh_from_db(fields=['status'])
    return {'listing_id': listing.id, 'status': listing.status, 'txid': txid,
            'listed_outpoint': listing.listed_outpoint}


def set_public_content(*, principal: int, listing_id: int,
                       public_content: bool) -> Dict[str, Any]:
    """無償公開の印を切り替える（§17.5）。売り手だけが動かせる。

    価格やロックと違って**チェーンに書いていない**ので、出品後でも変えられる。
    変えているのは「本体を読む導線を出すか」だけで、鍵の配り方ではない
    （守りは暗号化の側。S013）。

    取り下げ済み・売れた出品でも動かせるようにしてある。売れた後に
    「やはり読ませたい」はありうるし、禁じる理由が無い。
    """
    listing = Listing.objects.filter(pk=listing_id).first()
    if listing is None:
        raise MarketError('listing not found', ErrorCode.NOT_FOUND, 404)
    if listing.seller_principal != principal:
        raise MarketError('this listing belongs to someone else',
                          ErrorCode.NOT_OWNER, 403)

    listing.public_content = bool(public_content)
    listing.save(update_fields=['public_content'])
    audit.info('listing=%s public_content=%s by principal=%s',
               listing.id, listing.public_content, principal)
    return {'listing_id': listing.id,
            'public_content': listing.public_content,
            'content_url': listing.content_url}


def _nft_display(client: BackendClient, nft_origin: str) -> Dict[str, str]:
    """板に出す題名と概要を、**その NFT のメタデータから**取る。

    ordlock の出品は `product.Work` を持たないので、これが無いと板に
    `nft_origin`（txid 由来）がそのまま並ぶ（2026-12-03 の指摘）。
    出どころは BE の所有一覧で、題名は MAP の `name`、概要は
    `additional_info`（＝ inscription の `subTypeData`）。
    取れなくても出品は止めない — 題名が無いだけ。
    """
    blank = {'title': '', 'description': ''}
    try:
        rows = client.list_nfts()
    except Exception as exc:                    # noqa: BLE001 — 表示のための寄り道
        logger.info('could not read the nft list for %s: %s',
                    nft_origin[:20], exc.__class__.__name__)
        return blank
    if isinstance(rows, dict):
        rows = rows.get('results') or rows.get('nfts') or []

    for row in rows or []:
        if str(row.get('nft_origin') or '') != nft_origin:
            continue
        metadata = row.get('metadata') or {}
        map_data = metadata.get('MAP') if isinstance(metadata, dict) else None
        map_data = map_data if isinstance(map_data, dict) else {}
        title = (row.get('name') or map_data.get('name')
                 or row.get('original_file_name') or '')
        description = (row.get('additional_info') or map_data.get('subTypeData')
                       or row.get('description') or '')
        return {'title': str(title)[:255], 'description': str(description)[:2000]}
    return blank


def _custodial_payout_script(client: BackendClient) -> bytes:
    """売上の受取先（BE が知っている BSV の受金アドレス）。"""
    from bsv.script import P2PKH

    rows = client.bsv_legacy_addresses()
    if isinstance(rows, dict):
        rows = rows.get('Address') or rows.get('addresses') or rows.get('address') or []
    if isinstance(rows, str):
        rows = [rows]
    address = ''
    for row in rows or []:
        address = row.get('address') if isinstance(row, dict) else str(row)
        if address:
            break
    if not address:
        raise MarketError('the backend did not return a payout address',
                          ErrorCode.UPSTREAM_ERROR, 502)
    return P2PKH().lock(address).serialize()


def _verify_signed_tx(row: TxTemplate, signed_transaction_hex: str) -> Dict[str, Any]:
    """
    署名済み tx が、出したテンプレートと**同じ形**かを確かめる。

    見るのは「出力に、焼き込んだ OrdLock が 1 sat で載っているか」。
    ここを省くと、**別のスクリプトへ ordinal を移す tx を放送させられる**。
    """
    from bsv import Transaction as BsvTransaction

    try:
        tx = BsvTransaction.from_hex(signed_transaction_hex)
    except Exception:
        raise InvalidRequestError('signed_transaction_hex is not a transaction') from None

    expected = (row.listing.ordlock_script_hex or '').lower()
    for vout, output in enumerate(tx.outputs):
        script_hex = output.locking_script.hex().lower()
        if script_hex == expected and output.satoshis == 1:
            return {'txid': tx.txid(), 'ordlock_vout': vout}

    raise InvalidRequestError(
        'the signed transaction does not move the ordinal to the listed OrdLock script')
