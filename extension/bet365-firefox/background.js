// Bookviewer bet365 bridge -- Firefox background script.
//
// bet365's /contentdata/* odds endpoints require a per-request token minted
// client-side by an obfuscated bundle (see docs/bet365.txt section 2); no
// HTTP client can reproduce it, and a whole day spent driving a real,
// stealth-patched automated browser to mint it via simulated clicks turned
// out to be unreliable under sustained use (docs/bet365.txt sections 11-13).
// The one thing that reliably has a valid token is... a normal user's own
// browser, browsing normally. So this extension does nothing but *observe*:
// when the site's own page fetches its board JSON -- in your real session,
// past whatever gate is in the way -- we read the response body (Firefox's
// webRequest.filterResponseData, which Chrome has no equivalent for) and
// relay a copy to the local Bookviewer app. The bytes still flow through to
// the page untouched, so bet365 works exactly as normal.
//
// Nothing is spoofed, no token is forged, no extra requests are made to
// bet365: the page decides what to fetch, we just forward what comes back.

const INGEST_URL = "http://127.0.0.1:4000/ingest/bet365";

// Only the tour-wide "upcomingmatches" board responses carry odds this
// client currently parses (see bookies/bet365.py's "PASSIVE COVERAGE" note
// -- the per-match coupon endpoint is a documented, deliberate phase-2).
// Narrowed to /contentdata/matchmarketscontentapi/ so we're not decoding
// unrelated site traffic (footer/nav/analytics content also lives under
// /contentdata/*, e.g. splashcontentapi/footerapi).
const TARGETS = {
  urls: ["*://www.bet365.com.au/contentdata/matchmarketscontentapi/*"],
};

browser.webRequest.onBeforeRequest.addListener(
  captureResponse,
  TARGETS,
  ["blocking"]
);

function captureResponse(details) {
  // Only GETs return board JSON; skip anything else.
  if (details.method !== "GET") return {};

  const filter = browser.webRequest.filterResponseData(details.requestId);
  const chunks = [];

  filter.ondata = (event) => {
    // Buffer a copy, then pass the original bytes straight through so the
    // page's own fetch resolves normally -- we are a tap, not a gate.
    chunks.push(event.data);
    filter.write(event.data);
  };

  filter.onstop = () => {
    filter.disconnect();
    decodeAndForward(details.url, chunks);
  };

  filter.onerror = () => {
    // If the stream errors we've already written nothing extra; just drop it.
  };

  return {};
}

async function decodeAndForward(url, chunks) {
  let text;
  try {
    // bet365's response body is a flat pipe/semicolon text format, NOT
    // JSON (see bookies/bet365.py) -- forward the decoded string as-is,
    // no JSON.parse.
    text = await new Blob(chunks).text();
  } catch (e) {
    return;
  }
  if (!text) return;
  try {
    await fetch(INGEST_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, body: text }),
    });
  } catch (e) {
    // App not running / not listening -- silently ignore; the page is unaffected.
  }
}
