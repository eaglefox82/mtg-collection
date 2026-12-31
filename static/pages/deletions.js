import { html, useState, api, fmt, icons, Spinner, Empty, useAsync, Seg } from "/static/app.js";

const REASONS = [["", "All"], ["deleted", "Deleted"], ["quantity-zero", "Qty 0"], ["merged", "Merged"], ["sold", "Sold"]];

export default function DeletionsPage() {
  const [reason, setReason] = useState("");
  const data = useAsync(() => api.get("/api/v1/deletions", { limit: 1000, reason }), [reason]);

  if (data.loading) return html`<div class="row" style="justify-content:center;padding:40px"><${Spinner} /></div>`;
  if (data.error) return html`<${Empty}>${data.error.message}</${Empty}>`;

  const items = data.data ? data.data.items : [];
  const copies = items.reduce((n, x) => n + x.quantity, 0);

  return html`<div class="stack">
    <div class="row between wrap">
      <a class="btn ghost sm" href="#/collection">${icons.back()} Collection</a>
      <${Seg} options=${REASONS} value=${reason} onChange=${setReason} />
    </div>
    <div>
      <h1>Deleted</h1>
      <div class="small muted" style="margin-top:4px">
        ${items.length} row${items.length === 1 ? "" : "s"} · ${copies} cop${copies === 1 ? "y" : "ies"} left the
        collection. Each keeps a snapshot, so anything here can be rebuilt.
      </div>
    </div>

    ${items.length ? html`<div class="card list">
      ${items.map((d) => html`<div class="item" key=${d.id} style="grid-template-columns:1fr auto">
        <div>
          <div class="title">${d.card_name}</div>
          <div class="sub">
            <span class="chip">${(d.set_code || "").toUpperCase()} ${d.collector_number || ""}</span>
            <span class="chip">${d.finish}</span>
            <span class="chip">${d.condition}</span>
            ${d.language && d.language !== "en" ? html`<span class="chip">${d.language}</span>` : null}
            <span class="chip ${d.reason === "sold" ? "ok" : "accent"}">${d.reason}</span>
            ${d.location ? html`<span class="chip ok">📍 ${d.location}${d.location_detail ? ` · ${d.location_detail}` : ""}</span>` : null}
            ${d.tags ? html`<span class="chip">${d.tags}</span>` : null}
          </div>
          <div class="small muted" style="margin-top:4px">
            ${fmt.datetime(d.deleted_at)}${d.deleted_by ? ` · ${d.deleted_by}` : ""}${d.note ? ` · ${d.note}` : ""}
          </div>
        </div>
        <div class="meta"><div class="v">${d.quantity} ×</div></div>
      </div>`)}
    </div>` : html`<div class="card"><${Empty}>Nothing has been deleted.</${Empty}></div>`}
  </div>`;
}
