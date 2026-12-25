// EV charging card, served by the Device Costs integration.
// The session now or last, its peak and off-peak cost, and each month's business and personal totals.

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const RETRY = 10000;
const MARKS = [["business", "Business"], ["personal", "Personal"]];
const ICON = {
  bolt: "M7 2v11h3v9l7-12h-4l4-8z",
  close: "M19 6.4 17.6 5 12 10.6 6.4 5 5 6.4l5.6 5.6L5 17.6 6.4 19l5.6-5.6 5.6 5.6 1.4-1.4-5.6-5.6z",
  back: "M15.4 7.4 14 6l-6 6 6 6 1.4-1.4L10.8 12z",
  next: "M8.6 16.6 10 18l6-6-6-6-1.4 1.4L13.2 12z",
  save: "M5 20h14v-2H5v2zM19 9h-4V3H9v6H5l7 7 7-7z",
};
const icon = (name, cls = "") => `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true"><path d="${ICON[name]}"/></svg>`;
const usable = (s) => !!s && s.state !== "unavailable";

class EvChargingCard extends HTMLElement {
  static getConfigElement() { return document.createElement("ev-charging-card-editor"); }
  static getStubConfig(hass) {
    const found = Object.values(hass?.entities ?? {}).find((e) => e.platform === "device_costs" && e.entity_id.startsWith("binary_sensor."));
    return { entity: found?.entity_id ?? "" };
  }

  setConfig(config) {
    if (!config || typeof config !== "object") throw new Error("Invalid configuration");
    if (config.entity && !String(config.entity).startsWith("binary_sensor.")) throw new Error("Choose the charger's Charging sensor (entity)");
    const moved = config.entity !== this._config?.entity;
    this._config = config;
    if (moved) { this._data = undefined; this._view = "card"; this._month = undefined; this._subscribe(); }
    this._render();
  }

  set hass(hass) {
    const old = this._hass, id = this._config?.entity;
    this._hass = hass;
    // It comes back as unavailable then available when Home Assistant restarts or the device is edited.
    if (!old || (usable(hass.states[id]) && !usable(old.states[id]))) this._subscribe();
  }

  connectedCallback() {
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" }).innerHTML = `<style>${STYLES}</style><ha-card></ha-card>`;
      this.shadowRoot.addEventListener("click", (e) => {
        const b = e.target.closest("button[data-do]");
        if (b) this._act(b.dataset);
      });
    }
    this._subscribe();
    this._render();
  }
  disconnectedCallback() { this._unsubscribe(); }

  getCardSize() { return this._small ? 4 : 9; }
  getGridOptions() { return { columns: 12, rows: "auto", min_columns: 9, min_rows: this._small ? 4 : 6 }; }
  get _small() { return this._config?.size === "small"; }

  _unsubscribe() {
    clearTimeout(this._retry);
    this._run = (this._run ?? 0) + 1;
    this._unsub?.then((stop) => stop(), () => {}).catch(() => {});
    this._unsub = undefined;
  }

  _subscribe() {
    this._unsubscribe();
    if (!this.isConnected || !this._hass || !this._config?.entity) return;
    const run = this._run, msg = { type: "device_costs/sessions/subscribe", entity_id: this._config.entity };
    if (this._month) msg.month = this._month;
    this._unsub = this._hass.connection.subscribeMessage((data) => {
      if (run !== this._run) return;
      this._error = undefined;
      this._data = data;
      this._render();
    }, msg);
    this._unsub.catch((err) => {
      if (run !== this._run) return;
      this._error = err?.code === "not_found" ? "Choose the charger's Charging sensor in this card's settings." : "Waiting for Device Costs…";
      this._data = undefined;
      this._render();
      this._retry = setTimeout(() => this._subscribe(), RETRY);
    });
  }

  _act({ do: what, id, mark }) {
    const d = this._data;
    if (!d) return;
    if (what === "open") { this._view = "sessions"; this._go(undefined); }
    else if (what === "close") { this._view = "card"; this._go(undefined); }
    else if (what === "older" || what === "newer") {
      const next = d.months[d.months.indexOf(d.month.key) + (what === "older" ? 1 : -1)];
      if (next) this._go(next === d.months[0] ? undefined : next);
    } else if (what === "mark") this._mark(id, mark);
    else if (what === "export") this._export(d.month.key);
  }
  _go(month) {
    const list = this.shadowRoot.querySelector(".list");
    if (list) list.scrollTop = 0;
    const same = month === this._month;
    this._month = month;
    if (same) this._render(); else this._subscribe();
  }

  async _mark(id, mark) {
    const d = this._data, now = [d.session, ...d.month.sessions].find((s) => s?.id === id)?.mark ?? null;
    const to = now === mark ? null : mark;
    // Shown at once; the totals follow from Home Assistant.
    for (const s of [d.session, ...d.month.sessions]) if (s?.id === id) s.mark = to;
    this._render();
    try {
      await this._hass.callWS({ type: "device_costs/sessions/mark", entity_id: this._config.entity, session_id: id, mark: to });
    } catch {
      this._subscribe();
      this.dispatchEvent(new CustomEvent("hass-notification", { detail: { message: "That wasn't saved. Try again." }, bubbles: true, composed: true }));
    }
  }

  async _export(month) {
    try {
      const { path } = await this._hass.callWS({ type: "auth/sign_path", path: `/api/device_costs/sessions/${this._config.entity}/${month}` });
      const a = document.createElement("a");
      a.href = this._hass.hassUrl ? this._hass.hassUrl(path) : path;
      a.download = "";
      document.body.appendChild(a);
      a.click();
      a.remove();
    } catch {
      this.dispatchEvent(new CustomEvent("hass-notification", { detail: { message: "Couldn't export this month." }, bubbles: true, composed: true }));
    }
  }

  // Months are worked out in Home Assistant's time zone, so times are shown in it too.
  _date(t, options) {
    return new Date(t * 1000).toLocaleString(this._hass?.locale?.language, { timeZone: this._hass?.config?.time_zone, ...options });
  }
  _time(t) { return this._date(t, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }); }
  _day(t) { return this._date(t, { weekday: "short", day: "numeric", month: "short" }).replace(",", ""); }
  _monthName(key, months) {
    const [y, m] = key.split("-").map(Number);
    const other = y !== Number(months[0].slice(0, 4));
    return new Date(y, m - 1, 1).toLocaleDateString(this._hass?.locale?.language, { month: other ? "short" : "long", ...(other ? { year: "numeric" } : {}) });
  }
  _money(v) {
    if (v == null) return "–";
    return new Intl.NumberFormat(this._hass?.locale?.language, { style: "currency", currency: this._data.currency, currencyDisplay: "narrowSymbol" }).format(v);
  }
  _perHour(v) {
    return `${this._data.currency === "GBP" && v < 0.995 ? `${Math.round(v * 100)}p` : this._money(v)} an hour now`;
  }
  _length(s) {
    const min = Math.max(0, Math.round((s.end - s.start) / 60));
    return min < 60 ? `${min} min` : `${Math.floor(min / 60)} h ${min % 60} min`;
  }
  _span(s) { return `${s.approx ? "About " : ""}${this._time(s.start)} to ${this._time(s.end)}`; }
  _marks(s) {
    return `<div class="marks" role="group" aria-label="Use for this session">${MARKS.map(([m, label]) =>
      `<button type="button" class="${m}" data-do="mark" data-id="${esc(s.id)}" data-mark="${m}" aria-pressed="${s.mark === m}">${label}</button>`).join("")}</div>`;
  }

  _render() {
    const card = this.shadowRoot?.querySelector("ha-card");
    if (!card || !this._config) return;
    const d = this._data;
    let html;
    if (!this._config.entity) html = `<div class="empty">Choose the charger's Charging sensor in this card's settings.</div>`;
    else if (!d) html = `<div class="empty">${esc(this._error ?? "Loading…")}</div>`;
    else if (this._view === "sessions" && !this._small) html = this._sessions(d);
    else html = this._main(d);
    card.className = this._small ? "small" : "large";
    // A push that changes nothing leaves the page, its scroll and the pulse alone.
    if (html === this._html) return;
    const top = card.querySelector(".list")?.scrollTop ?? 0;
    const held = this.shadowRoot.activeElement?.dataset, focus = held?.do && { ...held };
    this._html = html;
    card.innerHTML = html;
    const list = card.querySelector(".list");
    if (list) list.scrollTop = top;
    if (focus) [...card.querySelectorAll("button")].find((b) => b.dataset.do === focus.do && b.dataset.id === focus.id && b.dataset.mark === focus.mark)?.focus({ preventScroll: true });
  }

  _main(d) {
    const s = d.session, on = d.charging, name = esc(this._config.name || d.name);
    const status = !d.ready ? "Reading past sessions…" : on ? `Charging${d.kw != null ? `<i class="wide"> · ${d.kw.toFixed(1)} kW</i>` : ""}` : "Not charging";
    const head = `<div class="ttl"><b>${name}</b><span><span>${status}</span>${on ? icon("bolt", "bolt on") : ""}</span></div>`;
    if (!s) return `${head}<div class="main"><div class="empty">${d.ready ? "No sessions yet. The next charge will show here." : ""}</div></div>`;
    const split = s.cost > 0 ? (s.off_peak_cost / s.cost) * 100 : 0;
    const bar = `<div class="bar" aria-hidden="true">${split > 0 ? `<i class="off" style="width:${split.toFixed(1)}%"></i>` : ""}${split < 100 && s.cost > 0 ? `<i class="peak"></i>` : ""}</div>`;
    if (this._small) return `${head}<div class="main">
      <div class="sum"><div class="cost">${this._money(s.cost)}</div><div class="right lab">${on ? `Since ${this._time(s.start)}` : this._day(s.start)}<br>${s.kwh.toFixed(1)} kWh</div></div>
      <div>${bar}<div class="line"><span>Off-peak <b>${this._money(s.off_peak_cost)}</b></span><span>Peak <b>${this._money(s.peak_cost)}</b></span></div></div>
      ${this._marks(s)}
    </div>`;
    const m = d.this_month, left = m.unmarked.count, any = left + m.business.count + m.personal.count;
    const kwh = (v) => (v == null ? "" : `<small>${v.toFixed(1)} kWh</small>`);
    return `${head}<div class="main">
      <div class="sum"><div><div class="lab">${on ? `Since ${this._time(s.start)}` : this._day(s.start)} · ${this._length(s)}</div><div class="cost">${this._money(s.cost)}</div></div>
        <div class="right"><div class="mid">${s.kwh.toFixed(1)} kWh</div><div class="lab">${on ? (d.cost_per_hour != null ? this._perHour(d.cost_per_hour) : "") : this._span(s)}</div></div></div>
      <div>${bar}<div class="bands"><div><div class="lab"><i class="off"></i>Off-peak</div><div class="mid">${this._money(s.off_peak_cost)} ${kwh(s.off_peak_kwh)}</div></div>
        <div class="right"><div class="lab"><i class="peak"></i>Peak</div><div class="mid">${kwh(s.peak_kwh)} ${this._money(s.peak_cost)}</div></div></div></div>
      ${this._marks(s)}
      <button type="button" class="foot" data-do="open" aria-label="Sessions by month"><span class="mo"><span class="cut">${esc(this._monthName(m.key, d.months))}</span><span class="lab">${m.pricing ? "Getting prices…" : left ? `${left} to mark` : any ? "All marked" : "No sessions"}</span></span>
        ${MARKS.map(([k, label]) => `<span><span class="t ${k}">${label}</span><span class="mid">${this._money(m[k].cost)}</span></span>`).join("")}${icon("next", "chev")}</button>
    </div>`;
  }

  _sessions(d) {
    const m = d.month, at = d.months.indexOf(m.key);
    const total = (k, label) => `<div><div class="t ${k}">${label}</div><div class="n">${this._money(m[k].cost)}</div><div class="k">${m[k].kwh.toFixed(1)} kWh</div></div>`;
    return `<div class="bar2"><div class="mname">${esc(this._monthName(m.key, d.months))}</div><span class="gap"></span>
        <button type="button" class="ic" data-do="export" aria-label="Export this month as a spreadsheet">${icon("save")}</button>
        <button type="button" class="ic" data-do="older" aria-label="Earlier month"${at < 0 || at >= d.months.length - 1 ? " disabled" : ""}>${icon("back")}</button>
        <button type="button" class="ic" data-do="newer" aria-label="Later month"${at <= 0 ? " disabled" : ""}>${icon("next")}</button><button type="button" class="ic" data-do="close" aria-label="Back to the session">${icon("close")}</button></div>
      <div class="totals">${total("business", "Business")}${total("personal", "Personal")}${total("unmarked", "Not marked")}</div>
      <div class="list">${m.sessions.map((s) => {
        const now = s.live && d.charging;
        return `<div class="row"><div class="what"><div class="day">${this._day(s.start)}</div><div class="sub cut${now ? " on" : ""}">${now ? "Charging now" : this._span(s)}</div></div>
          <div class="right"><div class="amt">${s.cost == null && s.final ? "No price" : this._money(s.cost)}</div><div class="sub">${s.kwh.toFixed(1)} kWh</div></div>${this._marks(s)}</div>`;
      }).join("") || `<div class="empty">No sessions this month.</div>`}</div>`;
  }
}

// Matches Halo Cards' NSP cards: always dark, flat, Roboto. Keep the colours in step with nspStyles there.
const STYLES = `
  :host { display: block; height: 100%; --pad: 20px; --ink: #f2f2f2; --soft: #b9b9bb; --line: #2b2b2d; --card: #1d1d1e; --peak: #ff8a3d; --off: #84502c; --go: #4cd964; --biz: #8cc0ff; --own: #dcc8ff; }
  ha-card { display: flex; flex-direction: column; box-sizing: border-box; height: 100%; overflow: hidden; border: 0; border-radius: 8px; box-shadow: none; background: var(--card); color: var(--ink);
    font-family: Roboto, var(--ha-font-family-body, sans-serif); font-size: 16px; line-height: 1.2; font-variant-numeric: tabular-nums; -webkit-user-select: none; user-select: none; -webkit-touch-callout: none; container-type: inline-size; }
  .large { min-height: 440px; } .small { min-height: 232px; }
  button { font: inherit; color: inherit; border: 0; margin: 0; padding: 0; min-width: 0; background: none; cursor: pointer; touch-action: manipulation; -webkit-tap-highlight-color: transparent; }
  button:active:not(:disabled) { opacity: .5; }
  button:disabled { cursor: default; opacity: .3; }
  button:focus-visible { outline: 2px solid var(--ink); outline-offset: -3px; }
  svg { display: block; width: 24px; height: 24px; fill: currentColor; }
  .cut { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .empty { margin: auto; padding: 20px; color: var(--soft); text-align: center; }
  .ttl { flex: none; display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin: 0 var(--pad); padding: 14px 0 12px; font-size: 15px; line-height: 1.2; color: var(--soft); border-bottom: 1px solid var(--line); }
  .ttl b { font-size: 21px; font-weight: 500; color: var(--ink); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .ttl > span { flex: none; white-space: nowrap; display: inline-flex; align-items: center; gap: 6px; }
  .ttl i.wide { white-space: pre; }
  .ttl i { font-style: normal; }
  .main { flex: 1; min-height: 0; box-sizing: border-box; padding: 14px var(--pad) 0; display: flex; flex-direction: column; justify-content: space-between; gap: 6px; }
  .small .main { padding-bottom: 16px; }
  .bolt { width: 20px; height: 20px; margin: -2px -4px -2px -2px; }
  .bolt.on { color: var(--go); animation: pulse 2s ease-in-out infinite; }
  @keyframes pulse { 50% { opacity: .35; } }
  @media (prefers-reduced-motion: reduce) { .bolt.on { animation: none; } }
  .on.sub { color: var(--go); }
  .lab { font-size: 15px; color: var(--soft); }
  .mid { font-size: 20px; font-weight: 500; white-space: nowrap; }
  .mid small { font-size: 14px; font-weight: 400; color: var(--soft); }
  .right { text-align: right; }
  .sum { display: flex; align-items: flex-end; justify-content: space-between; gap: 12px; }
  .sum .cost { font-size: 60px; line-height: 64px; font-weight: 300; letter-spacing: -1px; }
  .sum .right { padding-bottom: 8px; }
  .sum .right .lab { margin-top: 4px; }
  .small .sum { align-items: center; } .small .sum .right { padding: 0; line-height: 1.4; } .small .cost { flex: none; font-size: 40px; line-height: 44px; font-weight: 300; }
  .bar { display: flex; gap: 3px; height: 12px; border-radius: 3px; overflow: hidden; background: var(--line); }
  .small .bar { height: 10px; }
  .bar .off { background: var(--off); }
  .bar .peak { flex: 1; background: var(--peak); }
  .bands { display: flex; justify-content: space-between; margin-top: 10px; }
  .bands .lab { display: flex; align-items: center; gap: 7px; margin-bottom: 4px; }
  .bands .right .lab { justify-content: flex-end; }
  .bands i { width: 10px; height: 10px; border-radius: 2px; }
  .bands .off { background: var(--off); } .bands .peak { background: var(--peak); }
  .line { display: flex; justify-content: space-between; margin-top: 8px; font-size: 15px; color: var(--soft); }
  .line b { font-weight: 500; color: var(--ink); }
  .marks { display: flex; border-radius: 22px; background: var(--line); }
  .marks button { flex: 1; height: 44px; border-radius: 22px; font-size: 15px; font-weight: 500; color: var(--soft); }
  .small .marks button { height: 44px; }
  .marks .business[aria-pressed="true"] { background: var(--biz); color: #111112; }
  .marks .personal[aria-pressed="true"] { background: var(--own); color: #111112; }
  .foot { margin: 0 calc(-1 * var(--pad)); padding: 12px var(--pad) 14px; border-top: 1px solid var(--line); text-align: left; display: flex; align-items: center; gap: 12px; }
  .foot > span { flex: 1; min-width: 0; }
  .foot > span > span { display: block; }
  .foot .mo { flex: 1.1; font-weight: 500; }
  .foot .mo .lab { margin-top: 5px; font-size: 14px; font-weight: 400; }
  .foot .mid { margin-top: 3px; }
  .chev { flex: none; color: var(--soft); }
  .t { font-size: 14px; color: var(--soft); }
  .t.business { color: var(--biz); } .t.personal { color: var(--own); }
  .bar2 { flex: none; display: flex; align-items: center; height: 52px; margin: 0 var(--pad); border-bottom: 1px solid var(--line); } .bar2 .ic:last-child { margin-right: -12px; }
  .ic { flex: none; width: 48px; height: 48px; display: flex; align-items: center; justify-content: center; }
  .ic[data-do="export"] { color: var(--soft); }
  .gap { flex: 1; }
  .mname { font-size: 21px; font-weight: 500; white-space: nowrap; }
  .totals { flex: none; display: flex; gap: 12px; margin: 0 var(--pad); padding: 14px 0; border-bottom: 1px solid var(--line); }
  .totals > div { flex: 1; min-width: 0; }
  .n { margin-top: 2px; font-size: 26px; font-weight: 500; }
  .t.unmarked + .n { color: var(--soft); }
  .k { margin-top: 2px; font-size: 13px; color: var(--soft); }
  .list { flex: 1 1 0; min-height: 0; overflow-y: auto; scrollbar-width: none; }
  .list::-webkit-scrollbar { display: none; }
  .row { display: flex; align-items: center; gap: 10px; height: 62px; box-sizing: border-box; margin: 0 var(--pad); border-bottom: 1px solid var(--line); }
  .what { flex: 1; min-width: 0; }
  .day { font-weight: 500; white-space: nowrap; }
  .sub { margin-top: 4px; font-size: 13px; color: var(--soft); white-space: nowrap; }
  .amt { font-size: 18px; font-weight: 500; }
  
  .row .marks button { flex: none; width: 74px; height: 44px; font-size: 14px; }
  /* Phones and half-width columns. */
  @container (max-width: 400px) {
    .sum .cost { font-size: 48px; line-height: 52px; }
    .row { height: auto; flex-wrap: wrap; padding: 10px 0; }
    .row .marks { flex: 1 0 100%; }
    .row .marks button { flex: 1; }
    .mname { font-size: 17px; }
    .n { font-size: 20px; }
    .foot { gap: 8px; } .foot .mid { font-size: 18px; }
    .sum .right .lab { font-size: 14px; }
  }
  @container (max-width: 299px) { ha-card > * { --pad: 16px; } .ttl { font-size: 13px; } .ttl b { font-size: 17px; } .ttl .wide { display: none; } .sum .cost { font-size: 40px; line-height: 44px; } }
`;

const SCHEMA = [
  { name: "entity", required: true, selector: { entity: { filter: { domain: "binary_sensor", integration: "device_costs" } } } },
  { name: "name", selector: { text: {} } },
  { name: "size", selector: { select: { mode: "dropdown", options: [{ value: "large", label: "Large" }, { value: "small", label: "Small" }] } } },
];
const LABELS = { entity: "Charger's Charging sensor", name: "Name", size: "Size" };

/** Visual editor. */
class EvChargingCardEditor extends HTMLElement {
  setConfig(config) { this._config = config; this._render(); }
  set hass(hass) { this._hass = hass; if (this._form) this._form.hass = hass; }
  _render() {
    if (!this._form) {
      this._form = document.createElement("ha-form");
      this._form.computeLabel = (s) => LABELS[s.name] ?? s.name;
      this._form.schema = SCHEMA;
      this._form.addEventListener("value-changed", (e) => {
        this.dispatchEvent(new CustomEvent("config-changed", { detail: { config: { ...this._config, ...e.detail.value } }, bubbles: true, composed: true }));
      });
      this.appendChild(this._form);
    }
    this._form.hass = this._hass;
    this._form.data = { size: "large", ...this._config };
  }
}

if (!customElements.get("ev-charging-card-editor")) customElements.define("ev-charging-card-editor", EvChargingCardEditor);
if (!customElements.get("ev-charging-card")) {
  customElements.define("ev-charging-card", EvChargingCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "ev-charging-card",
    name: "EV charging",
    description: "Each charging session's cost, marked business or personal, with monthly totals.",
    preview: false,
  });
}
