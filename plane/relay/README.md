# Plane tracker relay

The public flight feeds (adsb.lol, adsb.fi) don't let web pages on other sites read
them directly. `worker.js` is a tiny free Cloudflare Worker that fetches them for the
page, adds the header browsers need, and caches each answer for a few seconds so lots
of viewers only cost one request to the feeds.

## One-time setup (about 10 minutes)

1. Sign up for a free account at https://dash.cloudflare.com/sign-up (no card needed).
2. In the dashboard, go to **Compute (Workers) > Workers & Pages > Create > Create Worker**.
3. Name it `plane-relay` and click **Deploy**.
4. Click **Edit code**, delete what's there, paste in the whole of `worker.js`, and click **Deploy**.
5. Copy the worker's address, something like `https://plane-relay.<your-name>.workers.dev`.
6. Check it works: open `https://plane-relay.<your-name>.workers.dev/live?hex=407986`.
   You should see `{"source":...,"ac":[...]}` (`ac` is empty when the plane isn't flying).
7. Put that address in `plane/config.js` as `relayUrl`, for example
   `relayUrl: "https://plane-relay.<your-name>.workers.dev",` and publish the site.

The free plan allows 100,000 requests a day. Each viewer makes one request every
5 seconds, so that's roughly 140 hours of watching per day.
