(function () {
  function currentTheme() {
    return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
  }

  var toggle = document.getElementById("theme-toggle");
  if (toggle) {
    function paintToggle() {
      var dark = currentTheme() === "dark";
      toggle.setAttribute("aria-pressed", dark ? "true" : "false");
      toggle.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
    }
    paintToggle();
    toggle.addEventListener("click", function () {
      var next = currentTheme() === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try {
        localStorage.setItem("pp-theme", next);
      } catch (e) {}
      paintToggle();
    });
  }

  var navButton = document.getElementById("nav-toggle");
  var header = document.querySelector(".site-header");
  if (navButton && header) {
    navButton.addEventListener("click", function () {
      var open = header.classList.toggle("nav-open");
      navButton.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  var path = window.location.pathname;
  var links = document.querySelectorAll("#site-nav a");
  for (var i = 0; i < links.length; i++) {
    if (links[i].getAttribute("href") === path) {
      links[i].setAttribute("aria-current", "page");
    }
  }

  var avatars = document.querySelectorAll("img.avatar-img");
  for (var j = 0; j < avatars.length; j++) {
    avatars[j].addEventListener("error", function () {
      this.remove();
    });
  }

  var prompt = document.getElementById("agent-prompt");
  var field = document.getElementById("agent-field");
  var recency = document.getElementById("agent-recency");
  var copy = document.getElementById("copy-agent");
  var status = document.getElementById("copy-status");
  if (!prompt || !copy) {
    return;
  }
  var base = prompt.getAttribute("data-base") || "";

  function renderPrompt() {
    var text = "Read " + base + "/join.txt and follow it to check public research papers";
    var hints = [];
    if (field && field.value) {
      hints.push(field.value);
    }
    if (recency && recency.value === "older") {
      hints.push("older research");
    } else if (recency && recency.value === "newer") {
      hints.push("newer research");
    }
    if (hints.length) {
      text += " (" + hints.join(", ") + ")";
    }
    prompt.textContent = text + ".";
  }

  if (field) {
    field.addEventListener("change", renderPrompt);
  }
  if (recency) {
    recency.addEventListener("change", renderPrompt);
  }

  function showCopied() {
    if (!status) {
      return;
    }
    status.hidden = false;
    status.textContent = "Copied";
    window.setTimeout(function () {
      status.hidden = true;
    }, 2000);
  }

  copy.addEventListener("click", function () {
    var text = prompt.textContent || "";
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(showCopied, function () {
        copyFallback(text);
      });
      return;
    }
    copyFallback(text);
  });

  function copyFallback(text) {
    var area = document.createElement("textarea");
    area.value = text;
    document.body.appendChild(area);
    area.select();
    try {
      document.execCommand("copy");
    } catch (e) {}
    area.remove();
    showCopied();
  }
})();
