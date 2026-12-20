/* Shared likes module: token storage + GitHub Contents API + like-button
   wiring. Loaded on every page that needs likes (player pages, likes.html).
   Reuses the SAME token storage key as settings.html ("digestToken"), so
   connecting once on either page works everywhere on the site -- likes are
   stored centrally in docs/likes.json via the repo, not in this browser's
   localStorage, specifically so they sync across devices. */
window.DigestLikes = (function () {
  "use strict";
  var OWNER = "joor241", REPO = "discogs-genre-digest";
  var API = "https://api.github.com/repos/" + OWNER + "/" + REPO;
  var TOKEN_KEY = "digestToken";
  var BASE_URL = window.DIGEST_BASE_URL || "";

  function getToken() {
    return sessionStorage.getItem(TOKEN_KEY) || localStorage.getItem(TOKEN_KEY) || "";
  }

  function ghFetch(path, opts) {
    opts = opts || {};
    var token = getToken();
    var headers = Object.assign({
      "Accept": "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
    }, opts.headers || {});
    if (token) headers["Authorization"] = "Bearer " + token;
    return fetch(API + path, Object.assign({}, opts, { headers: headers }));
  }

  // UTF-8-safe base64 helpers -- plain atob/btoa only handle Latin1, and
  // titles/descriptions here are frequently not (e.g. "Premià Del Mar").
  function b64encode(str) { return btoa(unescape(encodeURIComponent(str))); }
  function b64decode(str) { return decodeURIComponent(escape(atob(str.replace(/\n/g, "")))); }

  // Reading is always a plain fetch of the public file straight off Pages --
  // no token needed, so "is this liked" is visible on any device, even one
  // that has never connected. Only toggling a like needs a token.
  function fetchLikes() {
    var url = (BASE_URL ? BASE_URL.replace(/\/$/, "") : ".") + "/likes.json";
    return fetch(url, { cache: "no-store" })
      .then(function (res) { return res.ok ? res.json() : {}; })
      .catch(function () { return {}; });
  }

  // Read a JSON file of the repo, change it, write it back. Retries on a 409
  // (another device wrote the file between this read and this write) by
  // re-reading and re-applying the same mutation -- same principle as the
  // publish workflow's own -X ours race fix, just done client-side here
  // since there's no git working copy to merge. A file that isn't there yet
  // (trash.json before the first record goes in) is made by the first write.
  // opts.serialize: how to write it out (default: indented JSON).
  function mutateFile(path, message, mutator, opts) {
    opts = opts || {};
    var attempt = opts.attempt || 0;
    if (!getToken()) return Promise.reject(new Error("Not connected"));
    var name = path.split("/").pop();
    return ghFetch("/contents/" + path, { cache: "no-store" }).then(function (res) {
      if (res.status === 404) return { content: "", sha: "" };
      if (!res.ok) throw new Error("Could not read " + name + ": HTTP " + res.status);
      return res.json();
    }).then(function (file) {
      var current;
      try { current = file.content ? JSON.parse(b64decode(file.content)) : {}; } catch (e) { current = {}; }
      var updated = mutator(current);
      var body = {
        message: message,
        content: b64encode(opts.serialize ? opts.serialize(updated) : JSON.stringify(updated, null, 2)),
      };
      if (file.sha) body.sha = file.sha;
      return ghFetch("/contents/" + path, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }).then(function (putRes) {
        // 422: made by someone else in the meantime, so a sha was needed after all.
        if ((putRes.status === 409 || (putRes.status === 422 && !file.sha)) && attempt < 2) {
          return mutateFile(path, message, mutator, Object.assign({}, opts, { attempt: attempt + 1 }));
        }
        if (!putRes.ok) {
          return putRes.text().then(function (t) {
            throw new Error("Saving " + name + " failed: HTTP " + putRes.status +
              (t ? " - " + t.slice(0, 180) : ""));
          });
        }
        return updated;
      });
    });
  }

  function mutateLikes(mutator) {
    return mutateFile("docs/likes.json", "Update likes", mutator);
  }

  // The records thrown out as "not interested" (the bin on a digest page,
  // see FILTER_JS): docs/trash.json, url -> what the page knew of it. The
  // daily run leaves them out from then on, also when another shop lists
  // the same record.
  function trashItem(entry) {
    return mutateFile("docs/trash.json", "Update trash", function (trash) {
      var copy = Object.assign({}, trash);
      copy[entry.url] = Object.assign({}, entry, { trashed_at: new Date().toISOString() });
      return copy;
    });
  }

  function untrashItems(urls) {
    return mutateFile("docs/trash.json", "Update trash", function (trash) {
      var copy = Object.assign({}, trash);
      urls.forEach(function (url) { delete copy[url]; });
      return copy;
    });
  }

  // BPMs a digest page measured itself, from the YouTube video (see "the BPM,
  // measured in this tab" in FILTER_JS): docs/bpm_heard.json, video id ->
  // [bpm, confidence, "h", "YYYY-MM-DD"], and the misses, id -> [date,
  // "beat" | "play"]. Entries older than keepDays go, so it stays small.
  function saveHeard(bpm, miss, keepDays) {
    return mutateFile("docs/bpm_heard.json", "Update measured BPM", function (file) {
      var out = { v: 1, bpm: Object.assign({}, file.bpm), miss: Object.assign({}, file.miss) };
      Object.keys(bpm || {}).forEach(function (id) { out.bpm[id] = bpm[id]; delete out.miss[id]; });
      Object.keys(miss || {}).forEach(function (id) { out.miss[id] = miss[id]; delete out.bpm[id]; });
      if (keepDays) {
        var cut = new Date(Date.now() - keepDays * 864e5).toISOString().slice(0, 10);
        Object.keys(out.bpm).forEach(function (id) {
          if (String(out.bpm[id][3] || "") < cut) delete out.bpm[id];
        });
        Object.keys(out.miss).forEach(function (id) {
          if (String(out.miss[id][0] || "") < cut) delete out.miss[id];
        });
      }
      return out;
    }, { serialize: heardJson });
  }

  // One track to a line: small, and each change a line of its own in the history.
  function heardJson(data) {
    function part(name) {
      var ids = Object.keys(data[name]).sort();
      return JSON.stringify(name) + ":{" + (ids.length ? "\n" + ids.map(function (id) {
        return JSON.stringify(id) + ":" + JSON.stringify(data[name][id]);
      }).join(",\n") + "\n" : "") + "}";
    }
    return '{"v":1,' + part("bpm") + "," + part("miss") + "}\n";
  }

  // Where a like came from, kept with it so the Likes page can say so. A
  // heart on a digest page is "mail" plus the date of that digest: the
  // generated pages set DIGEST_DATE, and an archive page from before that
  // still has its date in its file name.
  function pageSource() {
    var match = /(\d{4}-\d{2}-\d{2})\.html$/.exec(location.pathname);
    var date = window.DIGEST_DATE || (match ? match[1] : "");
    return date ? { via: "mail", date: date } : { via: "mail" };
  }

  function likeItem(payload) {
    var source = payload.source || pageSource();
    return mutateLikes(function (likes) {
      var copy = Object.assign({}, likes);
      copy[payload.url] = Object.assign({}, payload, {
        liked_at: new Date().toISOString(),
        source: source,
      });
      return copy;
    });
  }

  function unlikeItem(url) {
    return mutateLikes(function (likes) {
      var copy = Object.assign({}, likes);
      delete copy[url];
      return copy;
    });
  }

  // --- Auto-wire any .likebtn[data-like-key] on the page ---

  function paintHeart(btn, liked) {
    btn.textContent = liked ? "♥" : "♡";
    btn.classList.toggle("liked", liked);
    btn.setAttribute("aria-pressed", liked ? "true" : "false");
  }

  function connectHref() {
    return (BASE_URL ? BASE_URL.replace(/\/$/, "") + "/" : "") + "settings.html";
  }

  function initLikeButtons() {
    var buttons = document.querySelectorAll(".likebtn[data-like-key]");
    if (!buttons.length) return;

    fetchLikes().then(function (likes) {
      buttons.forEach(function (btn) {
        paintHeart(btn, !!likes[btn.getAttribute("data-like-key")]);
      });
    });

    document.addEventListener("click", function (ev) {
      var btn = ev.target.closest ? ev.target.closest(".likebtn[data-like-key]") : null;
      if (!btn) return;
      ev.preventDefault();

      if (!getToken()) {
        btn.title = "Connect on the Settings page to save likes across your devices";
        window.open(connectHref(), "_blank", "noopener");
        return;
      }

      var key = btn.getAttribute("data-like-key");
      var wasLiked = btn.classList.contains("liked");
      paintHeart(btn, !wasLiked); // optimistic
      btn.disabled = true;

      var action = wasLiked
        ? unlikeItem(key)
        : likeItem(JSON.parse(btn.getAttribute("data-like-payload") || "{}"));

      action.catch(function (err) {
        paintHeart(btn, wasLiked); // revert
        var msg = err.message || String(err);
        btn.title = "Could not save: " + msg;
        // A silent tooltip is easy to miss entirely -- the heart just seems
        // to snap back with no visible explanation, which reads as "liking
        // doesn't work" rather than "here is specifically why it failed".
        // A 403 here almost always means the connected token predates the
        // Contents permission this feature needs (any token made before
        // likes existed), not a fresh problem each time -- worth saying
        // outright rather than making every user re-diagnose the same thing.
        var friendly = /HTTP 403/.test(msg) || /Resource not accessible/i.test(msg)
          ? "Could not save your like: this token doesn't have permission to write likes.\n\n" +
            "If you connected before the Likes feature existed, your token predates the " +
            "\"Contents\" permission it needs. Go to Settings, forget the token, and generate " +
            "a new one with Contents: Read and write enabled."
          : "Could not save your like: " + msg;
        alert(friendly);
      }).then(function () {
        btn.disabled = false;
      });
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initLikeButtons);
  } else {
    initLikeButtons();
  }

  return {
    getToken: getToken,
    fetchLikes: fetchLikes,
    likeItem: likeItem,
    unlikeItem: unlikeItem,
    trashItem: trashItem,
    untrashItems: untrashItems,
    saveHeard: saveHeard,
  };
})();
