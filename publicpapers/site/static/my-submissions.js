(function () {
  var button = document.getElementById("copy-stats");
  var status = document.getElementById("copy-stats-status");
  if (!button) return;
  button.addEventListener("click", function () {
    var text = button.getAttribute("data-share-text") || "";
    function copied() {
      if (!status) return;
      status.hidden = false;
      status.textContent = "Copied";
      window.setTimeout(function () { status.hidden = true; }, 2000);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(copied).catch(copied);
      return;
    }
    copied();
  });
})();
