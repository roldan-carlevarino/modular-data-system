/* Read-only workspace graph explorer. */
(() => {
  const TYPES = {
    project:    { label: "Projects", singular: "Project", color: "#e5b775" },
    collection: { label: "Collections", singular: "Collection", color: "#8daaf0" },
    concept:    { label: "Concepts", singular: "Concept", color: "#eb8e9c" },
    block:      { label: "Notes", singular: "Note", color: "#87c9df" },
    item:       { label: "Library items", singular: "Library item", color: "#c5a5e8" },
    attachment: { label: "Attachments", singular: "Attachment", color: "#a7c783" },
  };
  const RELATIONS = {
    subproject: ["Subproject", "Parent project"],
    has_collection: ["Collection", "Project"],
    subcollection: ["Subcollection", "Parent collection"],
    contains: ["Contains", "In collection"],
    has_attachment: ["Attachment", "Project"],
    subconcept: ["Subconcept", "Parent concept"],
    has_concept: ["Concept", "Project"],
    in_concept: ["Note", "Concept"],
    depends_on: ["Depends on", "Required by"],
    has_block: ["Note", "Project"],
  };
  const $ = (id) => document.getElementById(id);
  const state = {
    loaded: false, loading: false, graph: null, cy: null, nodes: new Map(), neighbors: new Map(),
    enabled: new Set(["project", "collection", "concept"]), selected: null, focus: null, layout: "fcose",
    resultLimit: 40, connectionLimit: 60, loadVersion: 0,
  };
  let cytoscapeReady = null;

  function ensureCytoscape() {
    if (!cytoscapeReady) {
      cytoscapeReady = loadScripts(
        "https://unpkg.com/cytoscape@3.30.0/dist/cytoscape.min.js",
        "https://unpkg.com/layout-base@2.0.1/layout-base.js",
        "https://unpkg.com/cose-base@2.2.0/cose-base.js",
        "https://unpkg.com/cytoscape-fcose@2.2.0/cytoscape-fcose.js"
      ).then(() => {
        if (!window.cytoscape || !window.cytoscapeFcose) throw new Error("Graph library unavailable");
        window.cytoscape.use(window.cytoscapeFcose);
      }).catch((err) => {
        cytoscapeReady = null;
        throw err;
      });
    }
    return cytoscapeReady;
  }

  function status(text, error = false) {
    $("mapStatus").textContent = text;
    $("mapStatus").classList.toggle("is-error", error);
  }

  function typeOf(node) {
    return TYPES[node.type] || { label: node.type, singular: node.type, color: "#a7aaa6" };
  }

  function labelOf(node) {
    return String(node.label || node.id).replace(/\s+/g, " ").trim();
  }

  function normalize(value) {
    return value.normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  }

  function indexGraph(graph) {
    state.nodes = new Map(graph.nodes.map((node) => [node.id, node]));
    state.neighbors = new Map(graph.nodes.map((node) => [node.id, []]));
    graph.edges.forEach((edge) => {
      if (!state.nodes.has(edge.source) || !state.nodes.has(edge.target)) return;
      state.neighbors.get(edge.source).push({ id: edge.target, kind: edge.kind, outgoing: true });
      state.neighbors.get(edge.target).push({ id: edge.source, kind: edge.kind, outgoing: false });
    });
  }

  function buildFilters() {
    const counts = {};
    state.graph.nodes.forEach((node) => { counts[node.type] = (counts[node.type] || 0) + 1; });
    $("mapFilters").innerHTML = Object.entries(TYPES).map(([type, info]) => `
      <label class="map-filter">
        <input type="checkbox" data-map-type="${type}" ${state.enabled.has(type) ? "checked" : ""}>
        <span class="map-dot" style="--node-color:${info.color}"></span>
        <span>${info.label}</span><span class="map-filter__count">${counts[type] || 0}</span>
      </label>`).join("");
  }

  function visibleGraph() {
    let allowed = null;
    if (state.focus && state.nodes.has(state.focus)) {
      allowed = new Set([state.focus, ...state.neighbors.get(state.focus).map((edge) => edge.id)]);
    }
    const nodes = state.graph.nodes.filter((node) => state.enabled.has(node.type) && (!allowed || allowed.has(node.id)));
    const ids = new Set(nodes.map((node) => node.id));
    const edges = state.graph.edges.filter((edge) => ids.has(edge.source) && ids.has(edge.target));
    return { nodes, edges };
  }

  function renderResults() {
    if (!state.graph) return;
    const query = normalize($("mapSearch").value.trim());
    const visible = new Set(visibleGraph().nodes.map((node) => node.id));
    const results = state.graph.nodes.filter((node) => query
      ? normalize(`${labelOf(node)} ${typeOf(node).singular}`).includes(query)
      : visible.has(node.id));
    results.sort((a, b) => {
      if (!query) {
        const degree = state.neighbors.get(b.id).length - state.neighbors.get(a.id).length;
        if (degree) return degree;
      }
      return labelOf(a).localeCompare(labelOf(b), undefined, { sensitivity: "base" });
    });
    const shown = results.slice(0, state.resultLimit);
    $("mapResultCount").textContent = results.length > shown.length ? `${shown.length} of ${results.length}` : `${results.length}`;
    $("mapResults").innerHTML = shown.length ? shown.map((node) => {
      const type = typeOf(node);
      const count = state.neighbors.get(node.id).length;
      return `<button type="button" class="map-result${state.selected === node.id ? " is-selected" : ""}" data-node-id="${escapeHtml(node.id)}">
        <span class="map-dot" style="--node-color:${type.color}"></span>
        <span class="map-result__body"><span class="map-result__title">${escapeHtml(labelOf(node))}</span>
        <span class="map-result__meta">${escapeHtml(type.singular)} · ${count} connection${count === 1 ? "" : "s"}${visible.has(node.id) ? "" : " · hidden"}</span></span>
      </button>`;
    }).join("") + (shown.length < results.length
      ? `<button type="button" class="map-more" data-map-action="more-results">Show more results</button>` : "")
      : `<p class="map-results__empty">${query ? "No matches. Try another name." : "No visible nodes. Select a type above."}</p>`;
  }

  function connectionLabel(link) {
    const names = RELATIONS[link.kind];
    return names ? names[link.outgoing ? 0 : 1] : link.kind.replace(/_/g, " ");
  }

  function renderInfo() {
    const node = state.nodes.get(state.selected);
    if (!node) {
      $("mapInfo").innerHTML = `<div class="map-inspector__empty"><span class="map-inspector__icon">✳</span><strong>Follow a connection</strong><p>Select a node or search for something to see how it fits into your workspace.</p></div>`;
      return;
    }
    const type = typeOf(node);
    const links = [...state.neighbors.get(node.id)].sort((a, b) =>
      connectionLabel(a).localeCompare(connectionLabel(b)) ||
      labelOf(state.nodes.get(a.id)).localeCompare(labelOf(state.nodes.get(b.id))));
    const meta = [node.status && `Status: ${node.status}`, node.project_type && `Type: ${node.project_type}`,
      node.subtype && `Type: ${node.subtype}`].filter(Boolean);
    const canOpenIntel = node.type === "concept" || (node.type === "block" && node.concept_id);
    const openButton = canOpenIntel ? `<button type="button" class="map-button" data-map-action="intel">Open concept in Intel</button>`
      : node.type === "item" ? `<button type="button" class="map-button" data-map-action="library">Open in Library</button>` : "";
    $("mapInfo").innerHTML = `
      <div class="map-inspector__type"><span class="map-dot" style="--node-color:${type.color}"></span>${escapeHtml(type.singular)}</div>
      <h3 class="map-inspector__title">${escapeHtml(labelOf(node))}</h3>
      <p class="map-inspector__meta">${links.length} connection${links.length === 1 ? "" : "s"}</p>
      ${meta.map((text) => `<p class="map-inspector__meta">${escapeHtml(text)}</p>`).join("")}
      <div class="map-inspector__actions">
        <button type="button" class="map-button map-button--accent" data-map-action="focus">Focus here</button>${openButton}
      </div>
      <div class="map-inspector__connections"><div class="map-section-heading"><span class="map-label">CONNECTIONS</span><span class="map-hint">${links.length}</span></div>
        ${links.length ? links.slice(0, state.connectionLimit).map((link) => {
          const target = state.nodes.get(link.id);
          const relation = connectionLabel(link);
          const targetType = typeOf(target).singular;
          return `<button type="button" class="map-connection" data-node-id="${escapeHtml(link.id)}">
            <span class="map-dot" style="--node-color:${typeOf(target).color}"></span>
            <span class="map-connection__body"><span class="map-connection__title">${escapeHtml(labelOf(target))}</span>
            <span class="map-connection__meta">${escapeHtml(relation)}${relation === targetType ? "" : ` · ${escapeHtml(targetType)}`}</span></span>
          </button>`;
        }).join("") + (links.length > state.connectionLimit
          ? `<button type="button" class="map-more" data-map-action="more-connections">Show more connections</button>` : "")
          : `<p class="map-hint">No recorded connections yet.</p>`}
      </div>`;
  }

  function graphStyle() {
    return [
      { selector: "node", style: {
        "background-color": (node) => typeOf(node.data("meta")).color,
        "width": (node) => 11 + Math.min(20, Math.sqrt(node.degree()) * 3),
        "height": (node) => 11 + Math.min(20, Math.sqrt(node.degree()) * 3),
        "border-width": 1, "border-color": "#ffffff", "border-opacity": .17,
        "label": "data(label)", "font-size": 10, "font-weight": 500, "color": "#e4e3df",
        "text-wrap": "ellipsis", "text-max-width": "130px", "text-valign": "bottom", "text-margin-y": 6,
        "text-background-color": "#17191c", "text-background-opacity": .8, "text-background-padding": 3,
        "text-opacity": 0, "min-zoomed-font-size": 7,
      }},
      { selector: "node[degree >= 3], node.show-label, node:selected, node.hover", style: { "text-opacity": 1 } },
      { selector: "node:selected", style: { "border-width": 3, "border-color": "#fff", "border-opacity": .9 } },
      { selector: "edge", style: { "width": 1, "line-color": "#77808a", "opacity": .42, "curve-style": "straight" } },
      { selector: "edge.highlight", style: { "line-color": "#e2d5bf", "opacity": .9, "width": 2, "target-arrow-shape": "triangle", "target-arrow-color": "#e2d5bf", "arrow-scale": .7 } },
      { selector: ".faded", style: { "opacity": .14, "text-opacity": 0 } },
    ];
  }

  function highlight(node) {
    const cy = state.cy;
    cy.batch(() => {
      cy.elements().removeClass("faded highlight");
      if (!node || !node.length) return;
      cy.elements().addClass("faded");
      node.closedNeighborhood().removeClass("faded");
      node.connectedEdges().addClass("highlight");
    });
  }

  function layoutOptions(count) {
    const common = { name: state.layout, animate: false, fit: true, padding: 45 };
    if (state.layout === "fcose") return { ...common, quality: "default", randomize: true,
      nodeRepulsion: 8000, idealEdgeLength: 85, gravity: .25, numIter: count > 350 ? 1000 : 1800,
      tile: true, nodeSeparation: 60 };
    if (state.layout === "concentric") return { ...common, minNodeSpacing: 30,
      concentric: (node) => node.degree(), levelWidth: () => 2 };
    return common;
  }

  function renderGraph(centerSelected = false) {
    if (!state.graph || !window.cytoscape) return;
    const filtered = visibleGraph();
    const degrees = new Map(filtered.nodes.map((node) => [node.id, 0]));
    filtered.edges.forEach((edge) => {
      degrees.set(edge.source, degrees.get(edge.source) + 1);
      degrees.set(edge.target, degrees.get(edge.target) + 1);
    });
    const elements = [
      ...filtered.nodes.map((node) => ({ data: { id: node.id, label: labelOf(node), degree: degrees.get(node.id), meta: node } })),
      ...filtered.edges.map((edge, index) => ({ data: { id: `edge:${index}`, source: edge.source, target: edge.target, kind: edge.kind } })),
    ];
    if (state.cy) state.cy.destroy();
    state.cy = window.cytoscape({
      container: $("mapCanvas"), elements, style: graphStyle(), minZoom: .08, maxZoom: 4,
      layout: layoutOptions(filtered.nodes.length),
    });
    const cy = state.cy;
    cy.on("tap", "node", (event) => selectNode(event.target.id()));
    cy.on("tap", (event) => {
      if (event.target === cy) { state.selected = null; highlight(null); renderInfo(); renderResults(); }
    });
    cy.on("mouseover", "node", (event) => event.target.addClass("hover"));
    cy.on("mouseout", "node", (event) => event.target.removeClass("hover"));
    cy.on("zoom", () => cy.nodes().toggleClass("show-label", cy.zoom() > 1.25));
    const selected = state.selected && cy.getElementById(state.selected);
    if (selected && selected.length) {
      selected.select();
      highlight(selected);
      if (centerSelected) cy.animate({ center: { eles: selected }, zoom: Math.max(cy.zoom(), 1) }, { duration: 250 });
    }
    $("mapEmpty").hidden = filtered.nodes.length > 0;
    $("mapEmpty").textContent = state.graph.nodes.length ? "No nodes match these filters." : "Your map is empty. Add notes or projects to get started.";
    $("mapClearFocus").hidden = !state.focus;
    status(`${filtered.nodes.length} of ${state.graph.nodes.length} nodes · ${filtered.edges.length} connections`);
    renderResults();
    renderInfo();
  }

  function selectNode(id) {
    const node = state.nodes.get(id);
    if (!node) return;
    let rebuild = false;
    if (!state.enabled.has(node.type)) { state.enabled.add(node.type); buildFilters(); rebuild = true; }
    if (state.focus && state.focus !== id && !state.neighbors.get(state.focus).some((link) => link.id === id)) {
      state.focus = null;
      rebuild = true;
    }
    if (state.selected !== id) state.connectionLimit = 60;
    state.selected = id;
    if (rebuild) return renderGraph(true);
    const selected = state.cy && state.cy.getElementById(id);
    if (selected && selected.length) {
      state.cy.nodes().unselect();
      selected.select();
      highlight(selected);
      state.cy.animate({ center: { eles: selected }, zoom: Math.max(state.cy.zoom(), 1) }, { duration: 250 });
    }
    renderResults();
    renderInfo();
  }

  async function load() {
    const version = ++state.loadVersion;
    state.loading = true;
    status("Loading map…");
    try {
      const [graph] = await Promise.all([api.get("/graph"), ensureCytoscape()]);
      if (version !== state.loadVersion) return;
      if (!graph || !Array.isArray(graph.nodes) || !Array.isArray(graph.edges)) throw new Error("Invalid graph response");
      state.graph = graph;
      indexGraph(graph);
      if (!state.nodes.has(state.selected)) state.selected = null;
      if (!state.nodes.has(state.focus)) state.focus = null;
      $("mapWarnings").hidden = !graph.warnings || !graph.warnings.length;
      $("mapWarnings").textContent = graph.warnings && graph.warnings.length
        ? `Some data could not be loaded: ${graph.warnings.join(", ")}.` : "";
      state.loaded = true;
      buildFilters();
      renderGraph();
    } catch (err) {
      if (version !== state.loadVersion) return;
      console.error("[map] load failed", err);
      state.loaded = false;
      status(`Could not load map: ${err.message || err}. Use Refresh to retry.`, true);
    } finally {
      if (version === state.loadVersion) state.loading = false;
    }
  }

  function init() {
    $("mapFilters").addEventListener("change", (event) => {
      const type = event.target.dataset.mapType;
      if (!type) return;
      if (event.target.checked) state.enabled.add(type);
      else state.enabled.delete(type);
      renderGraph();
    });
    $("mapShowAll").addEventListener("click", () => {
      Object.keys(TYPES).forEach((type) => state.enabled.add(type));
      buildFilters();
      renderGraph();
    });
    $("mapSearch").addEventListener("input", () => { state.resultLimit = 40; renderResults(); });
    $("mapResults").addEventListener("click", (event) => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.dataset.nodeId) selectNode(button.dataset.nodeId);
      else if (button.dataset.mapAction === "more-results") { state.resultLimit += 40; renderResults(); }
    });
    $("mapInfo").addEventListener("click", (event) => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.dataset.nodeId) return selectNode(button.dataset.nodeId);
      const node = state.nodes.get(state.selected);
      if (!node) return;
      if (button.dataset.mapAction === "more-connections") { state.connectionLimit += 60; renderInfo(); return; }
      if (button.dataset.mapAction === "focus") {
        state.neighbors.get(node.id).forEach((link) => state.enabled.add(state.nodes.get(link.id).type));
        state.focus = node.id;
        buildFilters();
        renderGraph();
      }
      if (button.dataset.mapAction === "intel") {
        if (!window.AgentUI || typeof window.AgentUI.openConcept !== "function") {
          return status("Intel navigation is unavailable. Reload the dashboard and try again.", true);
        }
        Promise.resolve(window.AgentUI.openConcept(node.type === "concept" ? Number(node.id.split(":")[1]) : node.concept_id))
          .catch((err) => { console.error("[map] Intel navigation failed", err); status("Could not open Intel.", true); });
      }
      if (button.dataset.mapAction === "library") {
        if (typeof window.openLibraryItem !== "function") {
          return status("Library navigation is unavailable. Reload the dashboard and try again.", true);
        }
        Promise.resolve(window.openLibraryItem(Number(node.id.split(":")[1])))
          .catch((err) => { console.error("[map] Library navigation failed", err); status("Could not open Library.", true); });
      }
    });
    $("mapClearFocus").addEventListener("click", () => { state.focus = null; renderGraph(); });
    $("mapFitBtn").addEventListener("click", () => {
      if (state.cy && state.cy.nodes().length) state.cy.animate({ fit: { eles: state.cy.elements(), padding: 45 } }, { duration: 250 });
    });
    $("mapLayoutSelect").addEventListener("change", (event) => {
      state.layout = event.target.value;
      if (state.cy) state.cy.layout(layoutOptions(state.cy.nodes().length)).run();
    });
    $("mapReloadBtn").addEventListener("click", load);
    const tab = $("tab14");
    const activate = () => {
      if (!tab.checked) return;
      if (!state.loaded && !state.loading) load();
      else if (state.cy) { state.cy.resize(); state.cy.fit(undefined, 45); }
    };
    tab.addEventListener("change", activate);
    window.addEventListener("pageshow", activate);
    activate();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
