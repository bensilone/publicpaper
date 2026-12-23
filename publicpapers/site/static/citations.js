(function () {
  var dataEl = document.getElementById("citation-graph-data");
  var canvas = document.getElementById("citation-web");
  if (!dataEl || !canvas) return;

  var graph = JSON.parse(dataEl.textContent || "{}");
  var ctx = canvas.getContext("2d");
  var highlightToggle = document.getElementById("highlight-propagation");
  var preliminaryToggle = document.getElementById("include-preliminary");
  var selectedPanel = document.getElementById("citation-selected");
  var titleEl = document.getElementById("detail-title");
  var promptEl = document.getElementById("detail-prompt");
  var metaEl = document.getElementById("detail-meta");
  var tagsEl = document.getElementById("detail-tags");
  var idsEl = document.getElementById("detail-ids");
  var linksEl = document.getElementById("detail-links");
  var clearBtn = document.getElementById("citation-selected-clear");
  var selectedId = null;
  var hoverId = null;
  var focusId = null;
  var nodes = [];
  var edges = graph.edges || [];
  var coarsePointer = window.matchMedia("(pointer: coarse)").matches;

  function cssVar(name, fallback) {
    var value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  }

  function theme() {
    return {
      ink: cssVar("--ink", "#1c1c1c"),
      muted: cssVar("--muted", "#5f6368"),
      line: cssVar("--line", "#e4e4e4"),
      bg: cssVar("--bg", "#ffffff"),
      confirmed: cssVar("--cite-confirmed", "#e76f51"),
      confirmedFill: cssVar("--cite-confirmed-fill", "#fde8e2"),
      preliminary: cssVar("--cite-preliminary", "#f4a261"),
      preliminaryFill: cssVar("--cite-preliminary-fill", "#fdecd9"),
      consistent: cssVar("--cite-consistent", "#52b788"),
      consistentFill: cssVar("--cite-consistent-fill", "#ddf3e8"),
      unchecked: cssVar("--cite-unchecked", "#94a3b8"),
      uncheckedFill: cssVar("--cite-unchecked-fill", "#eef2f6"),
      external: cssVar("--cite-external", "#6c8ebf"),
      externalFill: cssVar("--cite-external-fill", "#e8eef6"),
      accent: cssVar("--cite-select", "#4ea8de"),
      meta: cssVar("--cite-meta", "#4ea8de"),
      propagate: cssVar("--cite-propagate", "#e76f51"),
    };
  }

  function layout() {
    var width = canvas.clientWidth || 960;
    var height = Math.max(420, Math.round(width * 0.62));
    var dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    canvas.style.height = height + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    var cx = width / 2;
    var cy = height / 2 + 8;
    var hop1 = (graph.nodes || []).filter(function (n) { return n.hop === 1; });
    var hop2 = (graph.nodes || []).filter(function (n) { return n.hop === 2; });
    var placed = {};
    (graph.nodes || []).forEach(function (node) {
      if (node.seed || node.hop === 0) {
        placed[node.id] = { x: cx, y: cy, r: 16, node: node };
      }
    });
    function ring(list, radius, size) {
      list.forEach(function (node, index) {
        var angle = (-Math.PI / 2) + (index / Math.max(list.length, 1)) * Math.PI * 2;
        placed[node.id] = {
          x: cx + Math.cos(angle) * radius,
          y: cy + Math.sin(angle) * radius,
          r: size,
          node: node,
        };
      });
    }
    ring(hop1, Math.min(width, height) * 0.28, 11);
    ring(hop2, Math.min(width, height) * 0.44, 8);
    nodes = Object.keys(placed).map(function (id) { return placed[id]; });
  }

  function nodeColor(node, colors) {
    if (node.status === "confirmed_inconsistent") return { fill: colors.confirmedFill, stroke: colors.confirmed };
    if (node.status === "preliminary_inconsistent") return { fill: colors.preliminaryFill, stroke: colors.preliminary };
    if (node.status === "consistent") return { fill: colors.consistentFill, stroke: colors.consistent };
    if (node.status === "unchecked") return { fill: colors.uncheckedFill, stroke: colors.unchecked };
    return { fill: colors.externalFill, stroke: colors.external };
  }

  function draw() {
    var colors = theme();
    var width = canvas.clientWidth || 960;
    var height = canvas.clientHeight || 640;
    ctx.clearRect(0, 0, width, height);
    var byId = {};
    nodes.forEach(function (item) { byId[item.node.id] = item; });
    var highlight = !highlightToggle || highlightToggle.checked;
    var propEdges = {};
    ((graph.propagation && graph.propagation.edge_ids) || []).forEach(function (id) { propEdges[id] = true; });
    var compoundNodes = {};
    ((graph.propagation && graph.propagation.chains) || []).forEach(function (chain) {
      if (chain.compounding) {
        (chain.nodes || []).forEach(function (id) { compoundNodes[id] = true; });
      }
    });

    edges.forEach(function (edge) {
      var from = byId[edge.cited_id];
      var to = byId[edge.citing_id];
      if (!from || !to) return;
      var propagating = highlight && propEdges[edge.id];
      ctx.beginPath();
      ctx.moveTo(from.x, from.y);
      ctx.lineTo(to.x, to.y);
      ctx.strokeStyle = propagating ? colors.propagate : colors.line;
      ctx.lineWidth = propagating ? 2.4 : 1;
      ctx.setLineDash([]);
      ctx.stroke();
    });

    nodes.forEach(function (item) {
      var node = item.node;
      var paint = nodeColor(node, colors);
      if (compoundNodes[node.id] && highlight) {
        ctx.beginPath();
        ctx.arc(item.x, item.y, item.r + 7, 0, Math.PI * 2);
        ctx.strokeStyle = colors.propagate;
        ctx.lineWidth = 2;
        ctx.stroke();
      }
      ctx.beginPath();
      ctx.arc(item.x, item.y, item.r, 0, Math.PI * 2);
      ctx.fillStyle = paint.fill;
      ctx.fill();
      ctx.lineWidth = node.seed ? 3 : 1.6;
      ctx.strokeStyle = node.seed ? colors.confirmed : paint.stroke;
      if (node.status === "preliminary_inconsistent") ctx.setLineDash([4, 3]);
      ctx.stroke();
      ctx.setLineDash([]);
      if (node.is_meta_analysis) {
        ctx.beginPath();
        ctx.arc(item.x, item.y, item.r + 3.5, 0, Math.PI * 2);
        ctx.strokeStyle = colors.meta;
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
      if (node.id === selectedId) {
        ctx.beginPath();
        ctx.arc(item.x, item.y, item.r + 5.5, 0, Math.PI * 2);
        ctx.strokeStyle = colors.accent;
        ctx.lineWidth = 2.4;
        ctx.stroke();
      } else if (node.id === hoverId || node.id === focusId) {
        ctx.beginPath();
        ctx.arc(item.x, item.y, item.r + 5, 0, Math.PI * 2);
        ctx.strokeStyle = colors.ink;
        ctx.lineWidth = 1.6;
        ctx.stroke();
      }
    });
  }

  function hit(x, y) {
    for (var i = nodes.length - 1; i >= 0; i--) {
      var item = nodes[i];
      var dx = x - item.x;
      var dy = y - item.y;
      if (dx * dx + dy * dy <= (item.r + 4) * (item.r + 4)) return item.node;
    }
    return null;
  }

  function chipClass(status) {
    if (status === "confirmed_inconsistent") return "chip chip-flagged";
    if (status === "preliminary_inconsistent") return "chip chip-preliminary";
    if (status === "consistent") return "chip chip-consistent";
    return "chip chip-open";
  }

  function setHidden(el, hidden) {
    if (!el) return;
    el.hidden = hidden;
  }

  function addChip(text, className) {
    var chip = document.createElement("span");
    chip.className = className;
    chip.textContent = text;
    tagsEl.appendChild(chip);
  }

  function addLink(href, label) {
    if (linksEl.childNodes.length) linksEl.appendChild(document.createTextNode(" · "));
    var link = document.createElement("a");
    link.href = href;
    link.textContent = label;
    linksEl.appendChild(link);
  }

  function pmcHref(pmcid) {
    if (!pmcid) return "";
    var id = String(pmcid).replace(/^PMC/i, "");
    return "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC" + id + "/";
  }

  function showDetail(node) {
    if (!node) return;
    selectedId = node.id;
    focusId = node.id;
    titleEl.textContent = node.title || "Untitled";
    setHidden(promptEl, true);
    var meta = [];
    if (node.authors && node.authors.length) meta.push(node.authors.slice(0, 4).join(", "));
    if (node.year) meta.push(String(node.year));
    if (node.venue) meta.push(node.venue);
    metaEl.textContent = meta.join(" · ");
    setHidden(metaEl, !meta.length);
    tagsEl.replaceChildren();
    addChip(node.status_label || node.status || "Unchecked", chipClass(node.status));
    if (node.is_meta_analysis) addChip("Meta-analysis / systematic review", "chip chip-progress");
    else if (node.work_type) addChip(String(node.work_type).replace(/_/g, " "), "chip chip-open");
    if (node.hop === 0 || node.seed) addChip("Seed", "chip chip-open");
    else if (node.hop) addChip("Hop " + node.hop, "chip chip-open");
    if (node.cited_by_count) addChip("Cited by " + node.cited_by_count, "chip chip-open");
    setHidden(tagsEl, false);
    var ids = [];
    if (node.pmcid) ids.push(node.pmcid);
    if (node.doi) ids.push(node.doi);
    idsEl.textContent = ids.join(" · ");
    setHidden(idsEl, !ids.length);
    linksEl.replaceChildren();
    if (node.paper_href) addLink(node.paper_href, "Public Paper");
    if (node.pmcid) addLink(pmcHref(node.pmcid), "PMC");
    if (node.citations_href) addLink(node.citations_href, "Citation web");
    if (node.doi) addLink("https://doi.org/" + node.doi, "doi.org");
    setHidden(linksEl, !linksEl.childNodes.length);
    if (clearBtn) clearBtn.hidden = false;
    if (selectedPanel) selectedPanel.classList.add("is-selected");
    draw();
  }

  function clearSelection() {
    selectedId = null;
    focusId = null;
    titleEl.textContent = "Select a paper";
    setHidden(promptEl, false);
    metaEl.textContent = "";
    setHidden(metaEl, true);
    tagsEl.replaceChildren();
    setHidden(tagsEl, true);
    idsEl.textContent = "";
    setHidden(idsEl, true);
    linksEl.replaceChildren();
    setHidden(linksEl, true);
    if (clearBtn) clearBtn.hidden = true;
    if (selectedPanel) selectedPanel.classList.remove("is-selected");
    draw();
  }

  function pointer(event) {
    var rect = canvas.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  }

  function nodeIndex(id) {
    for (var i = 0; i < nodes.length; i++) {
      if (nodes[i].node.id === id) return i;
    }
    return -1;
  }

  function moveFocus(step) {
    if (!nodes.length) return;
    var current = nodeIndex(focusId || selectedId);
    var next = current < 0 ? (step > 0 ? 0 : nodes.length - 1) : (current + step + nodes.length) % nodes.length;
    showDetail(nodes[next].node);
  }

  canvas.addEventListener("mousemove", function (event) {
    if (coarsePointer) return;
    var point = pointer(event);
    var node = hit(point.x, point.y);
    hoverId = node ? node.id : null;
    canvas.style.cursor = node ? "pointer" : "default";
    draw();
  });
  canvas.addEventListener("mouseleave", function () {
    hoverId = null;
    canvas.style.cursor = "default";
    draw();
  });
  canvas.addEventListener("click", function (event) {
    var point = pointer(event);
    var node = hit(point.x, point.y);
    if (node) showDetail(node);
    else clearSelection();
  });
  canvas.addEventListener("keydown", function (event) {
    if (event.key === "ArrowRight" || event.key === "ArrowDown") {
      event.preventDefault();
      moveFocus(1);
    } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
      event.preventDefault();
      moveFocus(-1);
    } else if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      var current = nodeIndex(focusId || selectedId);
      if (current >= 0) showDetail(nodes[current].node);
      else if (nodes.length) showDetail(nodes[0].node);
    } else if (event.key === "Escape") {
      event.preventDefault();
      clearSelection();
    }
  });

  if (clearBtn) clearBtn.addEventListener("click", clearSelection);
  if (highlightToggle) highlightToggle.addEventListener("change", draw);
  if (preliminaryToggle) {
    preliminaryToggle.addEventListener("change", function () {
      var url = new URL(window.location.href);
      if (preliminaryToggle.checked) url.searchParams.set("preliminary", "1");
      else url.searchParams.set("preliminary", "0");
      window.location.href = url.toString();
    });
  }

  window.addEventListener("resize", function () {
    layout();
    draw();
  });

  if (window.MutationObserver) {
    new MutationObserver(function () { draw(); }).observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"],
    });
  }

  layout();
  clearSelection();
})();
