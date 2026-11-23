(() => {
  // src/js/market-history.js
  (function() {
    const LABELS = {
      pending: "\u4E88\u7D04\u4E2D",
      broadcast: "\u653E\u9001\u6E08\u307F\uFF08\u78BA\u8A8D\u5F85\u3061\uFF09",
      confirmed: "\u6210\u7ACB",
      failed: "\u5931\u6557",
      refunded: "\u8FD4\u91D1"
    };
    let current = "buy";
    function $(id) {
      return document.getElementById(id);
    }
    function fail(message) {
      const el = $("history-error");
      if (!el) return;
      el.textContent = message;
      el.classList.remove("hidden");
    }
    function escapeHtml(value) {
      const div = document.createElement("div");
      div.textContent = String(value == null ? "" : value);
      return div.innerHTML;
    }
    function money(satoshis) {
      return Number(satoshis || 0).toLocaleString();
    }
    function when(row) {
      return String(row.confirmed_at || row.created_at || "").slice(0, 16).replace("T", " ");
    }
    function thumbHtml(origin, icon) {
      const safe = encodeURIComponent(origin || "");
      if (!safe) return `<i class="bi bi-${icon}" aria-hidden="true"></i>`;
      return `<img src="/market/api/v1/nft/${safe}/thumb" alt="" loading="lazy" class="w-full h-full object-cover rounded-lg" onerror="this.replaceWith(Object.assign(document.createElement('i'), {className: 'bi bi-${icon}'}))">`;
    }
    function render(rows, kind) {
      const host = $("history-list");
      if (!rows.length) {
        host.innerHTML = `<div class="s006-empty"><div class="s006-empty__icon"><i class="bi bi-clock-history" aria-hidden="true"></i></div><p class="s006-empty__title">${kind === "buy" ? "\u307E\u3060\u8CB7\u3063\u3066\u3044\u307E\u305B\u3093" : "\u307E\u3060\u58F2\u308C\u3066\u3044\u307E\u305B\u3093"}</p></div>`;
        return;
      }
      const list = document.createElement("ul");
      list.className = "s006-txlist";
      list.setAttribute("role", "list");
      rows.forEach((row) => {
        const item = document.createElement("li");
        item.className = "s006-tx";
        const amount = kind === "sell" ? row.net_satoshis : row.paid_satoshis;
        const note = kind === "sell" ? `\u624B\u6570\u6599 ${money(row.fee_satoshis)} sat \u3092\u5DEE\u3057\u5F15\u304D` : `\u3046\u3061\u5E02\u5834\u624B\u6570\u6599 ${money(row.fee_satoshis)} sat`;
        const icon = kind === "buy" ? "bag-check" : "cash-coin";
        item.innerHTML = `<div class="s006-tx__icon overflow-hidden">${thumbHtml(row.nft_origin, icon)}</div><div class="s006-tx__body"><p class="s006-tx__title">${escapeHtml(row.work_title || row.nft_origin)}</p><p class="s006-meta">${escapeHtml(LABELS[row.status] || row.status)} \u30FB ${escapeHtml(when(row))}</p><p class="s006-meta">${escapeHtml(note)}</p>` + (row.txid ? `<p class="s006-meta s006-num break-all">${escapeHtml(row.txid)}</p>` : "") + `</div><p class="s006-tx__amount s006-num">${money(amount)} <span class="s006-sub">sat</span></p>`;
        list.appendChild(item);
      });
      host.innerHTML = "";
      host.appendChild(list);
    }
    async function load(kind) {
      current = kind;
      for (const [id, mine] of [
        ["history-tab-buy", kind === "buy"],
        ["history-tab-sell", kind === "sell"]
      ]) {
        $(id).classList.toggle("s006-cta--primary", mine);
        $(id).classList.toggle("s006-cta--ghost", !mine);
      }
      $("history-tab-buy").setAttribute("aria-selected", String(kind === "buy"));
      $("history-tab-sell").setAttribute("aria-selected", String(kind === "sell"));
      try {
        const path = kind === "buy" ? "/market/api/v1/me/purchases" : "/market/api/v1/me/sales";
        const data = await window.MarketSign.api(path);
        render(data.purchases || data.sales || [], kind);
      } catch (error) {
        if (error && error.message === "auth_required") {
          $("history-list").classList.add("hidden");
          $("history-signin").classList.remove("hidden");
          return;
        }
        $("history-list").innerHTML = "";
        fail("\u5C65\u6B74\u3092\u8AAD\u3081\u307E\u305B\u3093\u3067\u3057\u305F");
      }
    }
    function start() {
      if (!$("history-list")) return;
      $("history-tab-buy").addEventListener("click", () => load("buy"));
      $("history-tab-sell").addEventListener("click", () => load("sell"));
      load("buy");
    }
    document.addEventListener("DOMContentLoaded", start);
  })();
})();
