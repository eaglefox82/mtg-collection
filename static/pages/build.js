import { html, useState, api, toast, fmt, icons, CardImage, Sheet, Spinner, Empty, Seg, Autocomplete, SetBadge, navigate } from "/static/app.js";

const FORMATS = [["commander", "Commander"], ["standard", "Standard"], ["pauper", "Pauper"]];
const COLOURS = ["", "W", "U", "B", "R", "G", "WU", "UB", "BR", "RG", "WG", "WB", "UR", "BG", "WR", "UG", "WUB", "UBR", "BRG", "RGW", "GWU", "WBG", "URW", "BGU", "WUBR", "UBRG", "BRGW", "RGWU", "GWUB", "WUBRG"];

export default function BuildPage() {
  const [format, setFormat] = useState("commander");
  const [theme, setTheme] = useState("");
  const [colours, setColours] = useState("");
  const [commander, setCommander] = useState(null);
  const [basicArt, setBasicArt] = useState({});
  const [artPick, setArtPick] = useState(null);   // land type whose art is being chosen
  const [prints, setPrints] = useState([]);
  const [llmOff, setLlmOff] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);

  const run = async () => {
    if (theme.trim().length < 2) { toast("Give it a theme first", "danger"); return; }
    setBusy(true); setError(null);
    try {
      const data = await api.post("/api/v1/advisor/build", {
        theme: theme.trim(), format, colours: colours || null,
        commander_id: commander ? commander.id : null, basic_art: basicArt, llm_off: llmOff,
      });
      setResult(data);
    } catch (e) { setError(e.message); } finally { setBusy(false); }
  };

  const createDeck = async () => {
    if (!result) return;
    const name = result.suggested_name || prompt("Deck name", `${theme} ${result.format_name}`);
    if (!name) return;
    try {
      const deck = await api.post("/api/v1/decks", { name, format: result.format, description: result.suggested_plan || `Built from my collection around: ${theme}` });
      const cards = result.deck.map((item) => ({ card_id: item.card.id, quantity: item.quantity, role: "main" }));
      for (const land of result.lands || []) {
        if (land.card) cards.push({ card_id: land.card.id, quantity: land.quantity, role: "main" });
      }
      if (result.commander) cards.push({ card_id: result.commander.id, quantity: 1, role: "commander" });
      await api.put(`/api/v1/decks/${deck.id}/cards`, { cards, mode: "set" });
      toast("Deck created", "ok");
      navigate(`/decks/${deck.id}`);
    } catch (e) { toast(e.message, "danger"); }
  };

  const openArt = async (type) => {
    setArtPick(type);
    setPrints([]);
    try {
      const r = await api.get("/api/v1/cards/search", { q: type, unique: "prints", per_page: 40, sort: "released" });
      setPrints(r.items.filter((c) => c.name === type));
    } catch (e) { toast(e.message, "danger"); }
  };
  const chooseArt = (type, card) => {
    setBasicArt((a) => ({ ...a, [type]: card ? card.id : undefined }));
    setArtPick(null);
    setTimeout(run, 0);
  };
  const jobs = result ? Object.entries(result.counts.jobs || {}).sort((a, b) => b[1] - a[1]) : [];
  return html`<div class="stack">
    <div class="row between wrap">
      <a class="btn ghost sm" href="#/decks">${icons.back()} Decks</a>
      <a class="btn ghost sm" href="#/collection">Collection</a>
    </div>
    <div>
      <h1>Build from my cards</h1>
      <div class="small muted" style="margin-top:4px">Assembles a deck out of loose copies you own, around a theme. Nothing is saved until you press Create deck.</div>
    </div>

    <div class="card pad stack">
      <div><label class="field">Format</label>
        <div class="row wrap" style="gap:6px">${FORMATS.map(([k, l]) => html`<button class=${"btn sm " + (format === k ? "primary" : "ghost")} onClick=${() => setFormat(k)}>${l}</button>`)}</div>
      </div>
      <div><label class="field">Theme</label>
        <input class="input" placeholder="e.g. vampires, tokens, lands, artifacts, graveyard" value=${theme} onInput=${(e) => setTheme(e.target.value)} onKeyDown=${(e) => e.key === "Enter" && run()} />
      </div>
      <div><label class="field">Colours ${format === "commander" ? "(commander overrides this)" : ""}</label>
        <select class="input" value=${colours} onChange=${(e) => setColours(e.target.value)}>${COLOURS.map((c) => html`<option value=${c}>${c || "any"}</option>`)}</select>
      </div>
      ${format === "commander" ? html`<div><label class="field">Commander (optional — otherwise the best fit you own is picked)</label>
        <${Autocomplete} onPick=${(name) => api.get("/api/v1/cards/search", { q: name, per_page: 5 }).then((r) => {
          const exact = r.items.find((c) => c.name.toLowerCase() === name.toLowerCase()) || r.items[0];
          if (exact) setCommander(exact);
        })} placeholder="Search a legendary creature" />
        ${commander ? html`<div class="row between small" style="margin-top:6px"><span>Commander: <strong>${commander.name}</strong></span><button class="btn sm ghost" onClick=${() => setCommander(null)}>Clear</button></div>` : null}
      </div>` : null}
      <div class="row between wrap">
        <button class="btn sm ghost" onClick=${() => setLlmOff(!llmOff)}>${llmOff ? "Local model off" : "Local model on (names the deck)"}</button>
        <button class="btn primary" onClick=${run} disabled=${busy}>${busy ? "Building…" : "Build"}</button>
      </div>
    </div>

    ${busy ? html`<div class="row" style="justify-content:center;padding:24px"><${Spinner} /></div>` : null}
    ${error ? html`<div class="card pad"><div class="problem"><span class="code">error</span><span>${error}</span></div></div>` : null}

    ${result ? html`<div class="stack">
      <div class="stats">
        <div class="card stat"><div class="k">Cards</div><div class="v">${result.counts.total}<span class="small muted"> / ${result.need.total}</span></div></div>
        <div class="card stat"><div class="k">Lands</div><div class="v">${result.counts.lands}</div><div class="small muted">target ${result.need.lands}</div></div>
        <div class="card stat"><div class="k">Colours</div><div class="v">${result.colour_identity || "—"}</div></div>
        <div class="card stat"><div class="k">Status</div><div class="v" style=${result.complete ? "color:var(--ok)" : "color:var(--warn)"}>${result.complete ? "Complete" : "Short"}</div></div>
      </div>
      ${result.commander ? html`<div class="card pad"><div class="small muted">Commander</div><div class="title">${result.commander.name}</div></div>` : null}
      ${result.suggested_name ? html`<div class="card pad"><div class="title">${result.suggested_name}</div><div class="small muted">${result.suggested_plan || ""}</div></div>` : null}
      ${result.shortfall && (result.shortfall.nonland || result.shortfall.lands) ? html`<div class="card pad small">
        <div class="small muted" style="margin-bottom:4px">What the collection cannot cover</div>
        ${result.shortfall.nonland ? html`<div>· ${result.shortfall.nonland} non-land cards short</div>` : null}
        ${result.shortfall.lands ? html`<div>· ${result.shortfall.lands} land slots unfilled</div>` : null}
        ${result.shortfall.basics ? html`<div>· ${result.shortfall.basics} basic land copies short of loose stock — buy basics or move them between decks (the build still works)</div>` : null}
      </div>` : null}
      <div class="row wrap" style="gap:4px">${jobs.map(([k, v]) => html`<span class="chip">${k} ${v}</span>`)}</div>

      ${(result.lands || []).length ? html`<div class="card pad stack" style="gap:6px">
        <div class="row between"><div><div class="small muted">Mana base</div><div class="title">${result.counts.lands} lands</div></div>
          <button class="btn sm ghost" onClick=${() => { setBasicArt({}); setTimeout(run, 0); }}>All generic</button></div>
        <div class="list">${(result.lands || []).map((land) => html`<div class="item" style="grid-template-columns:1fr auto" key=${land.type}>
          <div>
            <div class="title">${land.quantity}× ${land.type}</div>
            <div class="sub">
              <span class="chip">owned ${land.owned}</span>
              <span class=${"chip " + (land.loose >= land.quantity ? "ok" : land.loose === 0 ? "danger" : "warn")}>loose ${land.loose}</span>
              ${land.shortfall ? html`<span class="chip danger">${land.shortfall} short</span>` : html`<span class="chip ok">covered</span>`}
              ${land.art
                ? html`<span class="chip accent">${(land.card.set_code || "").toUpperCase()} ${land.card.collector_number || ""} · chosen art</span>`
                : land.card
                  ? html`<span class="small muted">saved as ${(land.card.set_code || "").toUpperCase()} ${land.card.collector_number || ""}${land.card.owned_quantity ? ` · you own ${land.card.owned_quantity}` : ""}</span>`
                  : html`<span class="chip danger">no printing found</span>`}
            </div>
          </div>
          <button class="btn sm" onClick=${() => openArt(land.type)}>Art</button>
        </div>`)}</div>
        <div class="small muted">Loose is what is free to sleeve right now: owned minus the copies already in decks. Generic types are a count — picked from your box. Choose art only where you care about the set.</div>
      </div>` : null}
      <div class="card list">
        ${result.deck.map((item) => html`<div class="item" style="grid-template-columns:36px 1fr auto" key=${item.card.id}>
          <${CardImage} card=${item.card} class="thumb" style="width:36px;height:50px" />
          <div><div class="title">${item.quantity}× ${item.card.name}</div><div class="sub"><span class="chip">${item.category}</span> ${item.card.type_line || ""}</div></div>
          <div style="text-align:right">${fmt.aud((item.card.price || {}).aud || 0)}</div>
        </div>`)}
      </div>
      <div class="row"><button class="btn primary block" onClick=${createDeck}>Create deck from this list</button></div>
      <div class="small muted">${result.note}</div>
    </div>` : null}

    <${Sheet} open=${!!artPick} onClose=${() => setArtPick(null)} title=${`Art for ${artPick || ""}`}>
      <div class="stack">
        <button class="btn ghost block" onClick=${() => chooseArt(artPick, null)}>Any printing (just a count)</button>
        <div class="list">${prints.map((c) => html`<div class="item" style="grid-template-columns:36px 1fr auto" key=${c.id}>
          <${CardImage} card=${c} class="thumb" style="width:36px;height:50px" />
          <div><div class="title">${c.set_name || c.set_code}</div><div class="sub"><${SetBadge} card=${c} /> ${fmt.aud((c.prices || {}).aud || 0)}</div></div>
          <button class="btn icon sm" aria-label="Choose" onClick=${() => chooseArt(artPick, c)}>${icons.check ? icons.check() : "Use"}</button>
        </div>`)}</div>
      </div>
    </${Sheet}>
  </div>`;
}
