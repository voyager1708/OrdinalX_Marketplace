/**
 * 売買の履歴（Specification.md §6）。
 *
 * 「買った」（`me/purchases`）と「売れた」（`me/sales`）を切り替えて見せる。
 * 市場の記録であって最終的な正ではないので、**各行に txid を出して**
 * チェーンで確かめられるようにする。
 *
 * 依存（実行時）: window.ncAuth / MarketSign
 */
(function () {
    const LABELS = {
        pending: '予約中', broadcast: '放送済み（確認待ち）',
        confirmed: '成立', failed: '失敗', refunded: '返金',
    };

    let current = 'buy';

    function $(id) { return document.getElementById(id); }

    function fail(message) {
        const el = $('history-error');
        if (!el) return;
        el.textContent = message;
        el.classList.remove('hidden');
    }

    function escapeHtml(value) {
        const div = document.createElement('div');
        div.textContent = String(value == null ? '' : value);
        return div.innerHTML;
    }

    function money(satoshis) {
        return Number(satoshis || 0).toLocaleString();
    }

    function when(row) {
        return String(row.confirmed_at || row.created_at || '').slice(0, 16).replace('T', ' ');
    }

    /**
     * サムネイル（§7.5）。市場の API を通す（運営 blocklist を効かせるため、
     * ゲートウェイを直接参照しない）。無い作品は 404 なのでアイコンに戻す。
     */
    function thumbHtml(origin, icon) {
        const safe = encodeURIComponent(origin || '');
        if (!safe) return `<i class="bi bi-${icon}" aria-hidden="true"></i>`;
        return `<img src="/market/api/v1/nft/${safe}/thumb" alt="" loading="lazy"`
            + ' class="w-full h-full object-cover rounded-lg"'
            + ` onerror="this.replaceWith(Object.assign(document.createElement('i'),`
            + ` {className: 'bi bi-${icon}'}))">`;
    }

    function render(rows, kind) {
        const host = $('history-list');
        if (!rows.length) {
            host.innerHTML = '<div class="s006-empty">'
                + '<div class="s006-empty__icon"><i class="bi bi-clock-history" aria-hidden="true"></i></div>'
                + `<p class="s006-empty__title">${kind === 'buy' ? 'まだ買っていません' : 'まだ売れていません'}</p>`
                + '</div>';
            return;
        }
        const list = document.createElement('ul');
        list.className = 's006-txlist';
        list.setAttribute('role', 'list');

        rows.forEach((row) => {
            const item = document.createElement('li');
            item.className = 's006-tx';
            // 売れた側は手取り（市場手数料を引いた額）を主に出す
            const amount = kind === 'sell' ? row.net_satoshis : row.paid_satoshis;
            const note = kind === 'sell'
                ? `手数料 ${money(row.fee_satoshis)} sat を差し引き`
                : `うち市場手数料 ${money(row.fee_satoshis)} sat`;
            const icon = kind === 'buy' ? 'bag-check' : 'cash-coin';
            item.innerHTML =
                '<div class="s006-tx__icon overflow-hidden">'
                + `${thumbHtml(row.nft_origin, icon)}</div>`
                + '<div class="s006-tx__body">'
                + `<p class="s006-tx__title">${escapeHtml(row.work_title || row.nft_origin)}</p>`
                + `<p class="s006-meta">${escapeHtml(LABELS[row.status] || row.status)}`
                + ` ・ ${escapeHtml(when(row))}</p>`
                + `<p class="s006-meta">${escapeHtml(note)}</p>`
                + (row.txid
                    ? `<p class="s006-meta s006-num break-all">${escapeHtml(row.txid)}</p>`
                    : '')
                + '</div>'
                + `<p class="s006-tx__amount s006-num">${money(amount)}`
                + ' <span class="s006-sub">sat</span></p>';
            list.appendChild(item);
        });
        host.innerHTML = '';
        host.appendChild(list);
    }

    async function load(kind) {
        current = kind;
        // 選択は primary、未選択は ghost。どちらも実体のあるクラス
        for (const [id, mine] of [['history-tab-buy', kind === 'buy'],
                                  ['history-tab-sell', kind === 'sell']]) {
            $(id).classList.toggle('s006-cta--primary', mine);
            $(id).classList.toggle('s006-cta--ghost', !mine);
        }
        $('history-tab-buy').setAttribute('aria-selected', String(kind === 'buy'));
        $('history-tab-sell').setAttribute('aria-selected', String(kind === 'sell'));

        try {
            const path = kind === 'buy'
                ? '/market/api/v1/me/purchases'
                : '/market/api/v1/me/sales';
            const data = await window.MarketSign.api(path);
            render(data.purchases || data.sales || [], kind);
        } catch (error) {
            if (error && error.message === 'auth_required') {
                $('history-list').classList.add('hidden');
                $('history-signin').classList.remove('hidden');
                return;
            }
            $('history-list').innerHTML = '';
            fail('履歴を読めませんでした');
        }
    }

    function start() {
        if (!$('history-list')) return;
        $('history-tab-buy').addEventListener('click', () => load('buy'));
        $('history-tab-sell').addEventListener('click', () => load('sell'));
        load('buy');
    }

    document.addEventListener('DOMContentLoaded', start);
})();
