(function () {
  var dataEl = document.getElementById("citation-graph-data");
  var canvas = document.getElementById("citation-web");
  if (!dataEl || !canvas) return;

  var graph = JSON.parse(dataEl.textContent || "{}");
  var ctx = canvas.getContext("2d");
  var highlightToggle = document.getElementById("highlight-propagation");
  var preliminaryToggle = document.getElementById("include-preliminary");
  var selectedId = graph.seed ? graph.seed.id : null;
  var hoverId = null;
  var nodes = [];
  var edges = graph.edges || [];
  var pulse = 0;
  var reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function theme() {
    var dark = document.documentElement.getAttribute("data-theme") === "dark";
    return {
      ink: dark ? "#e8eaed" : "#1c1c1c",
      muted: dark ? "#9aa0a6" : "#5f6368",
      line: dark ? "#3c4043" : "#e4e4e4",
      bg: dark ? "#121212" : "#ffffff",
      confirmed: dark ? "#e2b657" : "#7a4e00",
      confirmedFill: dark ? "#3c3010" : "#fef7e0",
      preliminary: dark ? "#e2b657" : "#7a4e00",
      consistent: dark ? "#5eead4" : "#0f766e",
      consistentFill: dark ? "#132e2a" : "#e6f4f1",
      unchecked: dark ? "#9aa0a6" : "#5f6368",
      uncheckedFill: dark ? "#2a2a2a" : "#f1f3f4",
      external: dark ? "#5f6368" : "#8a8d92",
      accent: dark ? "#8ab4f8" : "#0b57d0",
      propagate: dark ? "#f0c36a" : "#9a3412",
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
    if (node.status === "preliminary_inconsistent") return { fill: colors.confirmedFill, stroke: colors.preliminary };
    if (node.status === "consistent") return { fill: colors.consistentFill, stroke: colors.consistent };
    if (node.status === "unchecked") return { fill: colors.uncheckedFill, stroke: colors.unchecked };
    return { fill: colors.bg, stroke: colors.external };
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
      ctx.lineWidth = propagating ? 2.6 : 1;
      if (propagating && !reduceMotion) {
        ctx.setLineDash([7, 5]);
        ctx.lineDashOffset = -pulse;
      } else {
        ctx.setLineDash([]);
      }
      ctx.stroke();
      ctx.setLineDash([]);
    });

    nodes.forEach(function (item) {
      var node = item.node;
      var paint = nodeColor(node, colors);
      if (compoundNodes[node.id] && highlight) {
        ctx.beginPath();
        ctx.arc(item.x, item.y, item.r + 7 + (reduceMotion ? 0 : Math.sin(pulse / 8) * 1.4), 0, Math.PI * 2);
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
        ctx.strokeStyle = colors.accent;
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }
      if (node.id === selectedId || node.id === hoverId) {
        ctx.fillStyle = colors.ink;
        ctx.font = "12px Inter, sans-serif";
        ctx.textAlign = "center";
        var label = (node.title || "").slice(0, 34);
        var labelY = item.y + item.r + 16;
        if (labelY > height - 8) labelY = item.y - item.r - 8;
        ctx.fillText(label, item.x, labelY);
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

  function showDetail(node) {
    if (!node) return;
    selectedId = node.id;
    document.getElementById("detail-title").textContent = node.title || "Untitled";
    var meta = [];
    if (node.authors && node.authors.length) meta.push(node.authors.slice(0, 4).join(", "));
    if (node.year) meta.push(String(node.year));
    if (node.venue) meta.push(node.venue);
    document.getElementById("detail-meta").textContent = meta.join(" · ");
    var status = node.status_label || node.status;
    if (node.is_meta_analysis) status += " · Meta-analysis / systematic review";
    status += " · hop " + node.hop;
    if (node.cited_by_count) status += " · cited by " + node.cited_by_count;
    document.getElementById("detail-status").textContent = status;
    var ids = [];
    if (node.pmcid) ids.push(node.pmcid);
    if (node.doi) ids.push(node.doi);
    document.getElementById("detail-ids").textContent = ids.join(" · ");
    var links = [];
    if (node.paper_href) links.push('<a href="' + node.paper_href + '">Public Paper record</a>');
    if (node.citations_href) links.push('<a href="' + node.citations_href + '">Citation web</a>');
    if (node.doi) links.push('<a href="https://doi.org/' + node.doi + '">doi.org</a>');
    document.getElementById("detail-links").innerHTML = links.join(" · ");
    draw();
    if (window.matchMedia("(max-width: 800px)").matches) {
      var panel = document.getElementById("citation-detail");
      if (panel && selectedId) panel.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  }

  function pointer(event) {
    var rect = canvas.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  }

  canvas.addEventListener("mousemove", function (event) {
    var point = pointer(event);
    var node = hit(point.x, point.y);
    hoverId = node ? node.id : null;
    canvas.style.cursor = node ? "pointer" : "default";
    if (node) showDetail(node);
    else draw();
  });
  canvas.addEventListener("click", function (event) {
    var point = pointer(event);
    var node = hit(point.x, point.y);
    if (node) showDetail(node);
  });
  canvas.addEventListener("touchstart", function (event) {
    if (!event.touches.length) return;
    var rect = canvas.getBoundingClientRect();
    var node = hit(event.touches[0].clientX - rect.left, event.touches[0].clientY - rect.top);
    if (node) showDetail(node);
  }, { passive: true });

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

  function tick() {
    pulse += 0.6;
    if (!reduceMotion) draw();
    window.requestAnimationFrame(tick);
  }

  layout();
  if (graph.seed) showDetail(graph.seed);
  else draw();
  if (!reduceMotion) window.requestAnimationFrame(tick);
})();
