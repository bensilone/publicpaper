(function () {
  var input = document.getElementById("q");
  var list = document.getElementById("explorer-suggest");
  if (!input || !list) return;
  var timer = 0;
  input.addEventListener("input", function () {
    var q = input.value.trim();
    window.clearTimeout(timer);
    if (q.length < 2) {
      list.innerHTML = "";
      return;
    }
    timer = window.setTimeout(function () {
      fetch("/api/findings/suggest?q=" + encodeURIComponent(q))
        .then(function (response) { return response.ok ? response.json() : { suggestions: [] }; })
        .then(function (payload) {
          list.innerHTML = "";
          (payload.suggestions || []).forEach(function (row) {
            var option = document.createElement("option");
            option.value = row.label;
            list.appendChild(option);
          });
        })
        .catch(function () {});
    }, 180);
  });
})();
