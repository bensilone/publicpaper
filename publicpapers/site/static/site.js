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
  var moreWrap = document.querySelector(".nav-more");
  var moreButton = document.getElementById("nav-more-toggle");
  var moreMenu = document.getElementById("nav-more-menu");

  function setNavOpen(open) {
    if (!navButton || !header) return;
    header.classList.toggle("nav-open", open);
    navButton.setAttribute("aria-expanded", open ? "true" : "false");
    if (!open) setMoreOpen(false);
  }

  function setMoreOpen(open) {
    if (!moreButton || !moreMenu || !moreWrap) return;
    moreWrap.classList.toggle("is-open", open);
    moreButton.setAttribute("aria-expanded", open ? "true" : "false");
    moreMenu.hidden = !open;
  }

  if (navButton && header) {
    navButton.addEventListener("click", function () {
      setNavOpen(!header.classList.contains("nav-open"));
    });
  }

  if (moreButton && moreMenu && moreWrap) {
    moreButton.addEventListener("click", function (event) {
      event.stopPropagation();
      setMoreOpen(moreButton.getAttribute("aria-expanded") !== "true");
    });
    document.addEventListener("click", function (event) {
      if (!moreWrap.contains(event.target)) setMoreOpen(false);
    });
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Escape") return;
      if (moreButton.getAttribute("aria-expanded") === "true") {
        setMoreOpen(false);
        moreButton.focus();
        return;
      }
      if (header && header.classList.contains("nav-open")) {
        setNavOpen(false);
        if (navButton) navButton.focus();
      }
    });
  }

  function pathMatches(href, path) {
    if (!href || href.charAt(0) !== "/") return false;
    if (href === path) return true;
    return href !== "/" && path.indexOf(href + "/") === 0;
  }

  var path = window.location.pathname;
  var links = document.querySelectorAll("#site-nav a");
  var moreHasCurrent = false;
  for (var i = 0; i < links.length; i++) {
    if (pathMatches(links[i].getAttribute("href"), path)) {
      links[i].setAttribute("aria-current", "page");
      if (moreMenu && moreMenu.contains(links[i])) moreHasCurrent = true;
    }
  }
  if (moreButton && moreHasCurrent) {
    moreButton.setAttribute("aria-current", "true");
  }

  var avatars = document.querySelectorAll("img.avatar-img");
  for (var j = 0; j < avatars.length; j++) {
    avatars[j].addEventListener("error", function () {
      this.remove();
    });
  }

  function copyText(text) {
    function fallback() {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.top = "0";
      area.style.left = "0";
      area.style.width = "1px";
      area.style.height = "1px";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.focus();
      area.select();
      try {
        document.execCommand("copy");
      } catch (e) {}
      area.remove();
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).catch(function () {
        fallback();
      });
    }
    fallback();
    return Promise.resolve();
  }

  function markCopied(status, button) {
    if (status) {
      status.hidden = false;
      status.textContent = "Copied";
      window.setTimeout(function () {
        status.hidden = true;
      }, 2000);
    }
    if (button) {
      button.classList.add("is-copied");
      window.setTimeout(function () {
        button.classList.remove("is-copied");
      }, 2000);
    }
  }

  var prompt = document.getElementById("agent-prompt");
  var field = document.getElementById("agent-field");
  var recency = document.getElementById("agent-recency");
  var copy = document.getElementById("copy-agent");
  var status = document.getElementById("copy-status");
  if (prompt && copy) {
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

    copy.addEventListener("click", function () {
      copyText(prompt.textContent || "").then(function () {
        markCopied(status, null);
      });
    });
  }

  var apiKey = document.getElementById("api-key");
  var copyKey = document.getElementById("copy-api-key");
  var keyStatus = document.getElementById("copy-api-key-status");
  if (apiKey && copyKey) {
    copyKey.addEventListener("click", function () {
      copyText(apiKey.textContent || "").then(function () {
        markCopied(keyStatus, copyKey);
      });
    });
  }

  var keyList = document.getElementById("active-keys");
  var revokeStatus = document.getElementById("key-revoke-status");
  var revokeOthers = document.getElementById("revoke-other-keys");
  if (apiKey && keyList) {
    function bearer() {
      return (apiKey.textContent || "").trim();
    }
    function say(message) {
      if (revokeStatus) revokeStatus.textContent = message;
    }
    function paintKeys(tokens) {
      keyList.textContent = "";
      for (var i = 0; i < tokens.length; i++) {
        var item = tokens[i];
        var row = document.createElement("li");
        row.className = "key-row";
        row.setAttribute("data-token-id", item.id);
        var id = document.createElement("span");
        id.className = "key-id";
        id.textContent = String(item.id || "").slice(0, 8);
        var when = document.createElement("time");
        when.setAttribute("datetime", item.created_at || "");
        when.textContent = item.created_at || "";
        row.appendChild(id);
        row.appendChild(when);
        if (item.is_current) {
          var badge = document.createElement("span");
          badge.className = "key-badge";
          badge.textContent = "This key";
          row.appendChild(badge);
        }
        var button = document.createElement("button");
        button.type = "button";
        button.className = "ghost key-revoke";
        button.setAttribute("data-token-id", item.id);
        button.textContent = "Revoke";
        row.appendChild(button);
        keyList.appendChild(row);
      }
      if (revokeOthers && revokeOthers.parentElement) {
        revokeOthers.parentElement.hidden = tokens.length < 2;
      }
    }
    function sendDelete(path) {
      return fetch(path, {
        method: "DELETE",
        headers: { Authorization: "Bearer " + bearer() },
        credentials: "same-origin"
      }).then(function (response) {
        return response.json().then(function (body) {
          return { ok: response.ok, status: response.status, body: body };
        });
      });
    }
    function refreshKeys() {
      return fetch("/api/me/tokens", {
        headers: { Authorization: "Bearer " + bearer() },
        credentials: "same-origin"
      }).then(function (response) {
        if (response.status === 401) {
          paintKeys([]);
          say("This key no longer works.");
          return;
        }
        return response.json().then(function (body) {
          paintKeys(body.tokens || []);
        });
      });
    }
    keyList.addEventListener("click", function (event) {
      var button = event.target.closest ? event.target.closest(".key-revoke") : null;
      if (!button) return;
      var tokenId = button.getAttribute("data-token-id");
      if (!tokenId) return;
      sendDelete("/api/me/tokens/" + encodeURIComponent(tokenId)).then(function (result) {
        if (!result.ok) {
          say((result.body && result.body.message) || "That key could not be revoked.");
          return;
        }
        say("Key revoked.");
        return refreshKeys();
      });
    });
    if (revokeOthers) {
      revokeOthers.addEventListener("click", function () {
        sendDelete("/api/me/tokens?keep_current=true").then(function (result) {
          if (!result.ok) {
            say((result.body && result.body.message) || "The other keys could not be revoked.");
            return;
          }
          say("Other keys revoked.");
          return refreshKeys();
        });
      });
    }
  }
})();

