(function () {
  var page = document.querySelector(".uptime-page");
  if (!page) return;

  function rangeFromQuery() {
    var value = new URLSearchParams(window.location.search).get("range");
    return value === "30d" ? "30d" : "7d";
  }

  function applyRange(range) {
    page.setAttribute("data-range", range);
    page.querySelectorAll(".uptime-range-btn").forEach(function (button) {
      button.classList.toggle("is-active", button.getAttribute("data-range") === range);
    });
    page.querySelectorAll(".uptime-row").forEach(function (row) {
      var pct = row.querySelector("[data-uptime-pct]");
      var raw = row.getAttribute(range === "30d" ? "data-uptime-30d" : "data-uptime-7d");
      if (pct) pct.textContent = raw ? raw + "%" : "—";
    });
    var url = new URL(window.location.href);
    if (range === "7d") url.searchParams.delete("range");
    else url.searchParams.set("range", range);
    window.history.replaceState({}, "", url.pathname + url.search);
  }

  page.querySelectorAll(".uptime-range-btn").forEach(function (button) {
    button.addEventListener("click", function () {
      applyRange(button.getAttribute("data-range") === "30d" ? "30d" : "7d");
    });
  });

  applyRange(rangeFromQuery());
})();
