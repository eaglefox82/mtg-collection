import { html, useState, api, fmt, icons, Spinner, Empty, useAsync, Seg } from "/static/app.js";

const RANGES = [[30, "30d"], [90, "90d"], [365, "1y"], [0, "All"]];

export default function SalesPage() {
  const [days, setDays] = useState(90);
  const [all, setAll] = useState([]);
  const [loading, setLoading] = useState(true);
  const data = useAsync(() => api.get("/api/v1/sales", { limit: 1000 }), []);

  if (data.loading) return html`<div class="row" style="justify-content:center;padding:40px"><${Spinner} /></div>`;
  if (data.error) return html`<${Empty}>${data.error.message}</${Empty}>`;

  const items = (data.data ? data.data.items : []).filter((s) => {
    if (!days) return true;
    const when = new Date(s.sold_at).getTime();
    return Date.now() - when <= days * 86400000;
  });
  const copies = items.reduce((n, s) => n + s.quantity, 0);

  return html`<div class="stack">
    <div class="row between wrap">
      <a class="btn ghost sm" href="#/collection">${icons.back()} Collection</a>
      <${Seg} options=${RANGES} value=${days} onChange=${setDays} />
    </div>
    <div>
      <h1>Sales</h1>
      <div class="small muted" style="margin-top:4px">
        ${items.length} sale${items.length === 1 ? "" : "s"} · ${copies} cop${copies === 1 ? "y" : "ies"}.
        Kept after the last copy leaves the collection.
      </div>
    </div>

    ${items.length ? html`<div class="card list">
      ${items.map((s, i) => html`<div class="item" key=${s.id || i} style="grid-template-columns:1fr auto">
        <div>
          <div class="title">${s.card_name}</div>
          <div class="sub">
            <span class="chip">${(s.set_code || "").toUpperCase()} ${s.collector_number || ""}</span>
            <span class="chip">${s.finish}</span>
            <span class="chip">${s.condition}</span>
            ${s.language && s.language !== "en" ? html`<span class="chip">${s.language}</span>` : null}
            ${s.location ? html`<span class="chip ok">📍 ${s.location}${s.location_detail ? ` · ${s.location_detail}` : ""}</span>` : null}
            ${s.note ? html`<span class="chip accent">${s.note}</span>` : null}
          </div>
          <div class="small muted" style="margin-top:4px">${fmt.datetime(s.sold_at)}${s.sold_by ? ` · ${s.sold_by}` : ""}</div>
        </div>
        <div class="meta"><div class="v">${s.quantity} ×</div></div>
      </div>`)}
    </div>` : html`<div class="card"><${Empty}>Nothing sold in this window.</${Empty}></div>`}
  </div>`;
}
