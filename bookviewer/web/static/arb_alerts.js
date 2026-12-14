// The header's "Desktop arb alerts" and "Sound" checkboxes, shared by the
// Racing overview and race screens. Both switches live on the server
// (notify.py, saved across restarts), since the alerts come from the racing
// recorder whether or not a page is open -- so this just reads and writes
// /api/settings/arb_alerts and /api/settings/arb_alert_sound.
"use strict";

(function () {
  function bind(id, url) {
    const box = document.getElementById(id);
    if (!box) return;

    fetch(url)
      .then((r) => r.json())
      .then((d) => {
        box.checked = !!d.enabled;
      })
      .catch(() => {});

    box.addEventListener("change", async () => {
      const want = box.checked;
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: want }),
        });
        box.checked = !!(await resp.json()).enabled;
      } catch (_) {
        box.checked = !want; // didn't reach the server: show what's really set
      }
    });
  }

  bind("arb-alerts", "/api/settings/arb_alerts");
  bind("arb-alert-sound", "/api/settings/arb_alert_sound");
})();
