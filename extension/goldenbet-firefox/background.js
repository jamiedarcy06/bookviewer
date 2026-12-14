// Bookviewer GoldenBet bridge -- Firefox background script.
//
// GoldenBet888's API sits behind Cloudflare Bot Management that 406s any
// automated client, even a real headless browser making the calls itself
// (see docs/goldenbet.txt). The one thing it can't tell apart from a normal
// user is... a normal user. So this extension does nothing but *observe*: when
// the site's own page fetches its board/prop JSON -- in your real, logged-in,
// past-Cloudflare session -- we read the response body (Firefox's
// webRequest.filterResponseData, which Chrome has no equivalent for) and relay
// a copy to the local Bookviewer app. The bytes still flow through to the page
// untouched, so the site works exactly as normal.
//
// Nothing is spoofed, no token is forged, no extra requests are made to
// GoldenBet: the page decides what to fetch, we just forward what comes back.

const INGEST_URL = "http://127.0.0.1:4000/ingest/goldenbet";

// Only the tennis board + market/prop endpoints carry odds we parse; narrow
// the filter to those so we're not decoding account/race/offering traffic.
const TARGETS = {
  urls: ["*://api.goldenbet888.com.au/punter/sports/*"],
};

browser.webRequest.onBeforeRequest.addListener(
  captureResponse,
  TARGETS,
  ["blocking"]
);

function captureResponse(details) {
  // Only GETs return board/prop JSON; skip CORS preflights etc.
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
    text = await new Blob(chunks).text(); // Blob decodes the UTF-8 body for us
  } catch (e) {
    return;
  }
  let body;
  try {
    body = JSON.parse(text);
  } catch (e) {
    return; // not JSON (or partial) -- nothing to relay
  }
  try {
    await fetch(INGEST_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, body }),
    });
  } catch (e) {
    // App not running / not listening -- silently ignore; the page is unaffected.
  }
}
