/* DDX-ES Graph page: the neighbourhood of a resource drawn as nodes and links in SVG.

   Layout: force-directed, after Fruchterman and Reingold (1991). Every pair of nodes repels with k²/d, every link
   pulls its two ends together with d²/k, a weak pull keeps loose parts near the centre, and each move is limited by a
   temperature that falls step by step, so the drawing settles. k is the ideal length of a link (shorter inside a
   rule's structure). Starting positions come from a hash of each node's identifier, so the same graph is drawn the
   same way every time.

   A busy node (a pathology with dozens of links) gets longer links, so that its neighbours spread out. Labels are
   placed in order of importance (the focus, the selected node, pathologies, rules, questions, …) and a label that would
   overlap one already placed is hidden; it shows on hover and when its node is selected. Nodes and text keep their
   size on the screen when the drawing is zoomed.

   Use: click a node to read it in the panel; double-click it, or press Expand, to add its own links; drag a node to
   move it (it then stays put), drag the background to pan, zoom with Ctrl + wheel or the buttons. The data comes from
   the JSON in #graph-data and, for every expansion, from /graph/data?node=…&case=…. Without this file the page lists
   the same links as tables. */
(() => {
  "use strict";
  const root = document.querySelector("[data-graph]");
  const source = document.getElementById("graph-data");
  if (!root || !source) return;
  const svg = root.querySelector(".graph__svg");
  const panel = root.querySelector("[data-graph-panel]");
  const status = root.querySelector("[data-graph-status]");
  const tools = root.querySelector("[data-graph-tools]");
  const kase = root.dataset.case || "";
  const graphdb = root.dataset.graphdb || "http://localhost:7200";
  const repo = root.dataset.repo || "ddx-es";
  const KIND = JSON.parse(root.dataset.kinds || "{}");
  const NS = "http://www.w3.org/2000/svg";
  const MAX_NODES = 400;
  const K = 108;                                  // ideal length of a link, in pixels at zoom 1
  const nodes = new Map();                        // id -> node, with x, y
  const links = new Map();                        // "s p o" -> {s, p, o}
  const view = { x: 0, y: 0, k: 1 };
  let drawn = [];                                 // the lines, one per pair of linked nodes
  let selected = null;

  const caseParam = kase ? `&case=${encodeURIComponent(kase)}` : "";
  const sparqlParam = kase === "mine" ? "&consultation=1" : kase ? `&patient=${encodeURIComponent(kase)}` : "";
  const say = (msg) => { if (status) status.textContent = msg; };
  const short = (s, n = 26) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);
  const local = (p) => (p.includes(":") && !p.startsWith("http") ? p.slice(p.indexOf(":") + 1) : p);
  const PRIORITY = { pathology: 0, rule: 1, evidence: 2, concept: 3, source: 4, case: 5, other: 6, statistic: 7, structure: 8 };
  const size = (n) => (n.focus ? 13 : n.blank ? 5 : n.kind === "statistic" ? 6 : n.kind === "pathology" || n.kind === "rule" ? 9 : 8);
  const radius = (n) => size(n) / Math.max(view.k, 0.45);   // in drawing units: the same size on the screen at any zoom
  const hash = (s) => {                           // FNV-1a, as a number in [0, 1)
    let h = 2166136261;
    for (let i = 0; i < s.length; i += 1) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
    return (h >>> 0) / 4294967296;
  };
  const make = (name, attrs, parent) => {
    const e = document.createElementNS(NS, name);
    for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
    if (parent) parent.appendChild(e);
    return e;
  };

  // ------------------------------------------------------------------------------------------- data
  function merge(data, anchorId) {
    const anchor = anchorId ? nodes.get(anchorId) : null;
    let added = 0;
    for (const n of data.nodes) {
      const old = nodes.get(n.id);
      if (old) { old.attrs = n.attrs; old.types = n.types; continue; }
      if (nodes.size >= MAX_NODES) break;
      const a = 2 * Math.PI * hash(n.id);
      const r = anchor ? 55 + 45 * hash(`${n.id}#r`) : n.focus ? 0 : 160 + 90 * hash(`${n.id}#r`);
      const cx = anchor ? anchor.x : 0;
      const cy = anchor ? anchor.y : 0;
      nodes.set(n.id, { ...n, focus: !anchor && !!n.focus, x: cx + r * Math.cos(a), y: cy + r * Math.sin(a),
                        pinned: !anchor && !!n.focus, expanded: !anchor && !!n.focus });
      added += 1;
    }
    for (const e of data.edges) {
      if (nodes.has(e.s) && nodes.has(e.o)) links.set(`${e.s} ${e.p} ${e.o}`, e);
    }
    return added;
  }

  // ------------------------------------------------------------------------------------------- layout
  function layout(iterations, temperature) {
    const arr = [...nodes.values()];
    const n = arr.length;
    if (n < 2 || iterations <= 0) return;
    const index = new Map(arr.map((d, i) => [d.id, i]));
    const degree = new Float64Array(n);
    const ends = [];
    for (const e of links.values()) {
      const i = index.get(e.s);
      const j = index.get(e.o);
      if (i === undefined || j === undefined || i === j) continue;
      ends.push([i, j]);
      degree[i] += 1;
      degree[j] += 1;
    }
    const springs = ends.map(([i, j]) => {        // a busy end makes the link longer, up to 2.8 times
      const busy = 1 + Math.min(1.8, Math.max(0, Math.max(degree[i], degree[j]) - 8) / 22);
      return [i, j, (arr[i].blank || arr[j].blank ? K * 0.6 : K) * busy];
    });
    const dx = new Float64Array(n);
    const dy = new Float64Array(n);
    for (let it = 0; it < iterations; it += 1) {
      const t = temperature * (1 - it / iterations) + 0.5;
      dx.fill(0);
      dy.fill(0);
      for (let i = 0; i < n; i += 1) {             // repulsion between every pair: k²/d
        const a = arr[i];
        for (let j = i + 1; j < n; j += 1) {
          const b = arr[j];
          let vx = a.x - b.x;
          let vy = a.y - b.y;
          let d = Math.hypot(vx, vy);
          if (d < 0.01) { vx = 0.01 * (i - j); vy = 0.01; d = Math.hypot(vx, vy); }
          if (d > 700) continue;
          const f = (K * K) / d / d;
          dx[i] += vx * f; dy[i] += vy * f; dx[j] -= vx * f; dy[j] -= vy * f;
        }
      }
      for (const [i, j, len] of springs) {         // attraction along a link: d²/k
        const a = arr[i];
        const b = arr[j];
        const vx = a.x - b.x;
        const vy = a.y - b.y;
        const d = Math.hypot(vx, vy) || 0.01;
        const f = d / len;
        dx[i] -= vx * f; dy[i] -= vy * f; dx[j] += vx * f; dy[j] += vy * f;
      }
      for (let i = 0; i < n; i += 1) {             // move, at most by the temperature
        const a = arr[i];
        if (a.pinned) continue;
        const gx = dx[i] - a.x * 0.022;
        const gy = dy[i] - a.y * 0.022;
        const d = Math.hypot(gx, gy);
        if (d > 0) { const s = Math.min(d, t) / d; a.x += gx * s; a.y += gy * s; }
      }
    }
  }

  // ------------------------------------------------------------------------------------------- drawing
  const defs = make("defs", {}, svg);
  const marker = make("marker", { id: "g-arrow", viewBox: "0 0 10 10", refX: "9", refY: "5", markerWidth: "8",
                                  markerHeight: "8", markerUnits: "userSpaceOnUse", orient: "auto-start-reverse" }, defs);
  make("path", { d: "M0,1 L9,5 L0,9 z", class: "gmark" }, marker);
  const port = make("g", { class: "graph__port" }, svg);
  const layerLinks = make("g", {}, port);
  const layerLabels = make("g", {}, port);
  const layerNodes = make("g", {}, port);

  function pairs() {                                // one line per pair of nodes, with every predicate between them
    const by = new Map();
    for (const e of links.values()) {
      if (!nodes.has(e.s) || !nodes.has(e.o)) continue;
      const fwd = e.s < e.o;
      const key = fwd ? `${e.s} ${e.o}` : `${e.o} ${e.s}`;
      if (!by.has(key)) by.set(key, { a: fwd ? e.s : e.o, b: fwd ? e.o : e.s, ab: new Set(), ba: new Set() });
      by.get(key)[fwd ? "ab" : "ba"].add(local(e.p));
    }
    return [...by.values()];
  }

  function render() {
    layerLinks.replaceChildren();
    layerLabels.replaceChildren();
    layerNodes.replaceChildren();
    drawn = pairs();
    const few = drawn.length <= 16;                 // with more links, only those of the selected node are named
    for (const pr of drawn) {
      pr.line = make("line", { class: "glink" }, layerLinks);
      if (pr.ab.size) pr.line.setAttribute("marker-end", "url(#g-arrow)");
      if (pr.ba.size) pr.line.setAttribute("marker-start", "url(#g-arrow)");
      pr.text = make("text", { class: "glabel" }, layerLabels);
      pr.text.textContent = short([...new Set([...pr.ab, ...pr.ba])].join(" · "), 44);
      pr.few = few;
    }
    for (const n of nodes.values()) {
      const cls = `gnode gnode--${n.kind}${n.blank ? " is-blank" : ""}${n.focus ? " is-focus" : ""}`;
      const g = make("g", { class: cls, tabindex: "0", role: "button", "data-id": n.id,
                            "aria-label": `${n.title || n.label}, ${KIND[n.kind] || n.kind}` }, layerNodes);
      n.circle = make("circle", { r: radius(n) }, g);
      n.text = make("text", { x: radius(n) + 4 / view.k, y: 4 / view.k }, g);
      n.text.textContent = short(n.label);
      make("title", {}, g).textContent = `${n.title || n.label} (${KIND[n.kind] || n.kind})`;
      n.el = g;
    }
    lastK = view.k;
    place();
    mark();
  }

  let lastK = 1;
  function place() {
    const rescale = view.k !== lastK;               // zoomed: nodes, arrows and labels keep their size on the screen
    lastK = view.k;
    if (rescale || !marker.dataset.k) {
      marker.setAttribute("markerWidth", (8 / view.k).toFixed(2));
      marker.setAttribute("markerHeight", (8 / view.k).toFixed(2));
      marker.dataset.k = view.k;
    }
    for (const n of nodes.values()) {
      if (!n.el) continue;
      n.el.setAttribute("transform", `translate(${n.x.toFixed(1)},${n.y.toFixed(1)})`);
      if (rescale) {
        n.circle.setAttribute("r", radius(n).toFixed(2));
        n.text.setAttribute("x", (radius(n) + 4 / view.k).toFixed(2));
        n.text.setAttribute("y", (4 / view.k).toFixed(2));
      }
    }
    for (const pr of drawn) {
      const a = nodes.get(pr.a);
      const b = nodes.get(pr.b);
      const vx = b.x - a.x;
      const vy = b.y - a.y;
      const d = Math.hypot(vx, vy) || 1;
      const ra = radius(a) + 2.5;
      const rb = radius(b) + 2.5;
      pr.line.setAttribute("x1", (a.x + (vx / d) * ra).toFixed(1));
      pr.line.setAttribute("y1", (a.y + (vy / d) * ra).toFixed(1));
      pr.line.setAttribute("x2", (b.x - (vx / d) * rb).toFixed(1));
      pr.line.setAttribute("y2", (b.y - (vy / d) * rb).toFixed(1));
      pr.text.setAttribute("x", ((a.x + b.x) / 2).toFixed(1));
      pr.text.setAttribute("y", ((a.y + b.y) / 2 - 4).toFixed(1));
    }
    port.setAttribute("transform", `translate(${view.x.toFixed(1)},${view.y.toFixed(1)}) scale(${view.k.toFixed(3)})`);
    svg.style.setProperty("--gk", Math.max(view.k, 0.2).toFixed(3));   // text keeps its size on the screen
  }

  function declutter() {                            // labels by importance; one that would overlap a placed one is hidden
    const placed = [];
    const order = [...nodes.values()].sort((a, b) =>
      (b.id === selected) - (a.id === selected) || (b.focus ? 1 : 0) - (a.focus ? 1 : 0)
      || (PRIORITY[a.kind] ?? 9) - (PRIORITY[b.kind] ?? 9) || a.label.length - b.label.length);
    const pad = 3 / view.k;
    for (const n of order) {
      if (!n.text) continue;
      n.text.style.display = "";
      const bb = n.text.getBBox();
      const box = [n.x + bb.x - pad, n.y + bb.y - pad, n.x + bb.x + bb.width + pad, n.y + bb.y + bb.height + pad];
      const hit = placed.some((p) => box[0] < p[2] && box[2] > p[0] && box[1] < p[3] && box[3] > p[1]);
      if (hit && !n.focus && n.id !== selected) { n.text.style.display = "none"; continue; }
      placed.push(box);
    }
    for (const pr of drawn) {                       // then the names of the links, which give way to the nodes'
      if (!pr.text.classList.contains("is-shown")) continue;
      pr.text.style.display = "";
      const bb = pr.text.getBBox();
      const box = [bb.x - pad, bb.y - pad, bb.x + bb.width + pad, bb.y + bb.height + pad];
      if (placed.some((p) => box[0] < p[2] && box[2] > p[0] && box[1] < p[3] && box[3] > p[1])) pr.text.style.display = "none";
      else placed.push(box);
    }
  }

  function mark() {                                 // the selected node, its links and, when few, their predicates
    const touching = (pr) => selected !== null && (pr.a === selected || pr.b === selected);
    const named = drawn.filter(touching).length <= 16;
    for (const pr of drawn) {
      const on = touching(pr);
      pr.line.classList.toggle("is-on", on);
      pr.text.classList.toggle("is-shown", (on && named) || pr.few);
    }
    for (const n of nodes.values()) n.el?.classList.toggle("is-selected", n.id === selected);
  }

  function fit() {
    const arr = [...nodes.values()];
    if (!arr.length) return;
    let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity;
    for (const n of arr) { x0 = Math.min(x0, n.x); y0 = Math.min(y0, n.y); x1 = Math.max(x1, n.x); y1 = Math.max(y1, n.y); }
    const w = svg.clientWidth || 800;
    const h = svg.clientHeight || 520;
    const pad = 30;
    const label = Math.min(150, w * 0.3);           // screen room for the labels, which are written to the right
    const low = 34;                                 // and for the status line at the bottom
    const aw = w - 2 * pad - label;
    const ah = h - 2 * pad - low;
    const k = Math.max(0.2, Math.min(1.6, aw / Math.max(1, x1 - x0), ah / Math.max(1, y1 - y0)));
    view.k = k;
    view.x = pad + (aw - k * (x1 - x0)) / 2 - k * x0;
    view.y = pad + (ah - k * (y1 - y0)) / 2 - k * y0;
    place();
    declutter();
  }

  function zoomAt(px, py, factor) {
    const k = Math.max(0.2, Math.min(3, view.k * factor));
    view.x = px - ((px - view.x) * k) / view.k;
    view.y = py - ((py - view.y) * k) / view.k;
    view.k = k;
    place();
    declutter();
  }

  // ------------------------------------------------------------------------------------------- panel
  function el(tag, cls, text, parent) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    if (parent) parent.appendChild(e);
    return e;
  }

  function show(n) {
    panel.replaceChildren();
    const kind = el("p", "graph__kind", null, panel);
    const sw = el("span", `swatch swatch--${n.kind}`, null, kind);
    sw.setAttribute("aria-hidden", "true");
    kind.append(KIND[n.kind] || n.kind);
    el("h2", "graph__name", n.title || n.label, panel);
    if (n.title && n.label !== n.title) el("code", null, n.label, el("p", "graph__code", null, panel));
    el("code", null, n.iri || "A blank node: part of a rule, without a name of its own.", el("p", "graph__iri", null, panel));
    if (n.attrs && n.attrs.length) {
      const dl = el("dl", "kv graph__attrs", null, panel);
      for (const [p, v, lang] of n.attrs) {
        const row = el("div", null, null, dl);
        const dt = el("dt", null, null, row);
        el("code", null, p, dt);
        if (lang) dt.append(` @${lang}`);
        el("dd", null, v, row);
      }
    }
    if (n.types && n.types.length) {
      const p = el("p", "note graph__types", "Types, including entailed ones: ", panel);
      n.types.forEach((t, i) => { el("code", null, t, p); if (i < n.types.length - 1) p.append(", "); });
    }
    if (n.blank) return;
    const acts = el("p", "graph__actions", null, panel);
    if (!n.expanded) {
      const b = el("button", "btn btn--quiet", "Expand", acts);
      b.type = "button";
      b.addEventListener("click", () => expand(n.id));
    }
    if (!n.focus) el("a", "btn btn--quiet", "Focus on it", acts).href = `/graph?node=${encodeURIComponent(n.id)}${caseParam}`;
    el("a", "btn btn--quiet", "Describe in SPARQL", acts).href =
      `/sparql?query=${encodeURIComponent(`DESCRIBE <${n.iri}>`)}${sparqlParam}`;
    const gdb = el("a", "btn btn--quiet", "Open in GraphDB", acts);
    gdb.href = `${graphdb}/graphs-visualizations?uri=${encodeURIComponent(n.iri)}&repositoryId=${encodeURIComponent(repo)}`;
    gdb.target = "_blank";
    gdb.rel = "noopener";
  }

  function select(id) {
    selected = id && nodes.has(id) ? id : null;
    mark();
    declutter();
    if (selected) show(nodes.get(selected));
  }

  async function expand(id) {
    const n = nodes.get(id);
    if (!n || n.blank) return;
    if (nodes.size >= MAX_NODES) { say(`The drawing holds ${MAX_NODES} nodes at most. Focus on a node to start again from it.`); return; }
    say(`Unfolding ${n.label}…`);
    try {
      const r = await fetch(`/graph/data?node=${encodeURIComponent(id)}${caseParam}`, { headers: { Accept: "application/json" } });
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || r.statusText);
      const added = merge(data, id);
      n.expanded = true;
      layout(added ? 200 : 0, 30);
      render();
      const w = svg.clientWidth;
      const h = svg.clientHeight;
      const outside = [...nodes.values()].some((m) => {   // refit only when a node left the visible area
        const sx = m.x * view.k + view.x;
        const sy = m.y * view.k + view.y;
        return sx < 12 || sy < 12 || sx > w - 60 || sy > h - 40;
      });
      if (outside) fit();
      say(added ? `${added} node${added === 1 ? "" : "s"} added around ${n.label}.` : `Every link of ${n.label} is drawn already.`);
      select(id);
    } catch (err) {
      say(`Could not unfold ${n.label}: ${err.message}`);
    }
  }

  // ------------------------------------------------------------------------------------------- input
  let press = null;
  svg.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    const g = e.target.closest(".gnode");
    press = { node: g ? nodes.get(g.dataset.id) : null, x: e.clientX, y: e.clientY, vx: view.x, vy: view.y, moved: false, id: e.pointerId };
  });
  svg.addEventListener("pointermove", (e) => {
    if (!press || e.pointerId !== press.id) return;
    const mx = e.clientX - press.x;
    const my = e.clientY - press.y;
    if (!press.moved) {
      if (Math.hypot(mx, my) < 4) return;
      press.moved = true;
      svg.setPointerCapture(e.pointerId);         // only once it is a drag, so that clicks reach the nodes
    }
    if (press.node) {
      const box = svg.getBoundingClientRect();
      press.node.x = (e.clientX - box.left - view.x) / view.k;
      press.node.y = (e.clientY - box.top - view.y) / view.k;
      press.node.pinned = true;
    } else {
      view.x = press.vx + mx;
      view.y = press.vy + my;
    }
    place();
  });
  const release = () => {
    if (press && !press.moved) select(press.node ? press.node.id : null);
    else if (press && press.moved) declutter();
    press = null;
  };
  svg.addEventListener("pointerup", release);
  svg.addEventListener("pointercancel", () => { press = null; });
  svg.addEventListener("dblclick", (e) => {
    const g = e.target.closest(".gnode");
    if (g) expand(g.dataset.id);
  });
  svg.addEventListener("wheel", (e) => {          // Ctrl + wheel (and a trackpad pinch) zooms; the wheel alone scrolls
    if (!e.ctrlKey) return;
    e.preventDefault();
    const box = svg.getBoundingClientRect();
    zoomAt(e.clientX - box.left, e.clientY - box.top, Math.exp(-e.deltaY * 0.002));
  }, { passive: false });
  svg.addEventListener("keydown", (e) => {
    const g = e.target.closest(".gnode");
    if (!g) return;
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); select(g.dataset.id); }
    if (e.key === "e" || e.key === "+") { e.preventDefault(); expand(g.dataset.id); }
  });
  if (tools) {
    tools.hidden = false;
    tools.addEventListener("click", (e) => {
      const b = e.target.closest("[data-zoom]");
      if (!b) return;
      const w = svg.clientWidth / 2;
      const h = svg.clientHeight / 2;
      if (b.dataset.zoom === "in") zoomAt(w, h, 1.25);
      else if (b.dataset.zoom === "out") zoomAt(w, h, 0.8);
      else fit();
    });
  }

  // ------------------------------------------------------------------------------------------- start
  const data = JSON.parse(source.textContent);
  merge(data, null);
  layout(nodes.size > 150 ? 220 : 320, 70);
  render();
  fit();
  const focus = [...nodes.values()].find((n) => n.focus);
  if (focus) select(focus.id);
  const more = (data.groups || []).reduce((s, g) => s + Math.max(0, g.total - g.shown), 0);
  say(`${nodes.size} nodes${more ? `; ${more} more links are listed by count below` : ""}. Click a node to read it, double-click to unfold it, Ctrl + wheel to zoom.`);
  window.addEventListener("resize", () => fit());
})();
