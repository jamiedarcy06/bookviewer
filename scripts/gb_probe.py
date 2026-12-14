"""Diagnostic probe for goldenbet888's anti-bot (x-bc-attn) attestation.

Goal: find out whether a REAL browser we drive (Playwright + Chrome) can even
reach the /punter odds API -- and if so, capture a fresh x-bc-attn token + the
odds the browser received.

Run it yourself:
    python scripts/gb_probe.py            # headful (default) -- watch the window
    HEADLESS=1 python scripts/gb_probe.py # headless

It prints EVERY request/response to api.goldenbet888.com.au (method, status,
whether the token was attached), the final page title/url (so a Cloudflare / bot
challenge is obvious), and any page errors. If /punter calls come back 200, it
saves the freshest token+request to gb_fresh.json and the board JSON to
gb_board.json. If they come back 406 even here, automation is being blocked at
the browser too.
"""
import json
import os
import time

from playwright.sync_api import sync_playwright

API = "api.goldenbet888.com.au"
requests_seen: list[dict] = []
responses_seen: list[dict] = []
captured: list[dict] = []
board_json: list[dict] = []


def main() -> None:
    headless = os.environ.get("HEADLESS") == "1"
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=headless)
        ctx = browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="en-AU",
            timezone_id="Australia/Sydney",
        )
        page = ctx.new_page()

        def on_request(req):
            if API in req.url:
                try:
                    headers = req.all_headers()
                except Exception:
                    headers = req.headers
                has_tok = "x-bc-attn" in {k.lower() for k in headers}
                requests_seen.append({"method": req.method, "url": req.url, "tok": has_tok})
                if has_tok and "/punter" in req.url:
                    captured.append({"url": req.url, "headers": headers})

        def on_response(resp):
            if API in resp.url:
                responses_seen.append({"status": resp.status, "url": resp.url})
                if "upcoming-matches-by-time" in resp.url and resp.status == 200:
                    try:
                        board_json.append(resp.json())
                    except Exception:
                        pass

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("pageerror", lambda e: print("PAGEERROR:", str(e)[:160]))

        print("loading homepage...")
        try:
            page.goto("https://goldenbet888.com.au/", wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            print("goto homepage err:", exc)
        time.sleep(5)
        print("after homepage -> title:", repr(page.title()[:80]), "url:", page.url)

        print("navigating to tennis...")
        try:
            page.goto(
                "https://goldenbet888.com.au/sports/tennis",
                wait_until="domcontentloaded",
                timeout=45000,
            )
        except Exception as exc:
            print("goto tennis err:", exc)
        time.sleep(10)
        print("after tennis -> title:", repr(page.title()[:80]), "url:", page.url)

        browser.close()

    print("\n=== api.goldenbet888.com.au requests seen:", len(requests_seen))
    for r in requests_seen[:40]:
        print(f"  {r['method']:4} tok={int(r['tok'])} {r['url'][:95]}")
    print("\n=== responses (status counts):")
    from collections import Counter
    by_path = Counter()
    for r in responses_seen:
        path = r["url"].split(API, 1)[-1].split("?")[0]
        by_path[(path, r["status"])] += 1
    for (path, status), n in sorted(by_path.items()):
        print(f"  {status}  x{n}  {path}")

    print("\n=== tokened /punter requests:", len(captured))
    if captured:
        first = next(
            (c for c in captured if any(k in c["url"] for k in ("upcoming-matches-by-time", "offerings", "competitions"))),
            captured[0],
        )
        json.dump(first, open("gb_fresh.json", "w"))
        print("saved gb_fresh.json for:", first["url"][:90], "| token len:", len(_tok(first["headers"])))
    if board_json:
        json.dump(board_json[0], open("gb_board.json", "w"))
        print("saved gb_board.json | items:", len(board_json[0].get("items", [])))


def _tok(headers: dict) -> str:
    for k, v in headers.items():
        if k.lower() == "x-bc-attn":
            return v
    return ""


if __name__ == "__main__":
    main()
