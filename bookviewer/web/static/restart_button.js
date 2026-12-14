// The header's Restart button, shared by the Racing and Overview screens: the
// same as `scripts\racing.ps1 restart` (pick up new code; history is kept).
// The server exits and the supervisor relaunches it, so this polls /api/server
// until a NEW pid answers, then reloads the page onto the new code. Without
// the supervisor the server refuses (it would just die) and the button says so.
"use strict";

(function () {
  const btn = document.getElementById("restart-server");
  if (!btn) return;
  const label = btn.textContent;

  function done(text, err) {
    btn.textContent = text;
    btn.classList.toggle("restart-err", !!err);
    setTimeout(() => {
      btn.textContent = label;
      btn.classList.remove("restart-err");
      btn.disabled = false;
    }, 6000);
  }

  // Two clicks: the first arms it, so a stray click can't drop the board.
  let armed = null;
  btn.addEventListener("click", async () => {
    if (!armed) {
      btn.textContent = "Click again to restart";
      armed = setTimeout(() => { armed = null; btn.textContent = label; }, 3000);
      return;
    }
    clearTimeout(armed);
    armed = null;
    btn.disabled = true;
    btn.textContent = "Restarting…";
    let oldPid;
    try {
      const resp = await fetch("/api/restart", { method: "POST" });
      const body = await resp.json();
      if (!resp.ok) return done(body.error || "Restart failed", true);
      oldPid = body.pid;
    } catch (_) {
      return done("Restart failed", true);
    }
    const t0 = Date.now();
    const poll = async () => {
      try {
        const resp = await fetch("/api/server", { cache: "no-store" });
        const body = await resp.json();
        if (body.pid !== oldPid) return location.reload();
      } catch (_) {
        /* down mid-restart -- keep waiting */
      }
      if (Date.now() - t0 > 90000) return done("Still down — check racing.ps1 status", true);
      btn.textContent = "Restarting… " + Math.round((Date.now() - t0) / 1000) + "s";
      setTimeout(poll, 1000);
    };
    setTimeout(poll, 1500);
  });
})();
