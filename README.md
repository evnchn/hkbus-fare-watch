# hkbus fare divergence watch

[hkbus.app](https://hkbus.app) shows the per-stop fares published in the Transport
Department's GTFS feed. When that feed disagrees with the operator's own published
fare, riders see the wrong price and nothing notices.

This compares the two once a day and publishes the **changes** as an Atom feed.

- **Feed:** [`feed.xml`](feed.xml) — subscribe in any reader
- **Standing list:** [`report.md`](report.md) — everything currently diverging, first
  one row per route direction naming the shape (a fare section priced differently, or a
  fare step one stop earlier or later at KMB), then every stop

An entry is only published when something moves: a stop starts diverging, stops
diverging, or the amount changes. A quiet day publishes nothing.

After a general fare rise KMB charges the new fares days before the feed carries them,
so nearly every stop differs. When 5% or more of the compared stops (and at least 300) disagree, the feed
says so once and pauses separate findings until the two sides agree again.

## What it does and does not claim

The app renders the TD feed faithfully. Where this feed reports a divergence, it is
the **data sources disagreeing** — usually the GTFS carrying a stale sectional fare
after a service change. Which one is right is not decided here; KMB's own published
figure is simply the more likely candidate.

Routes KMB runs jointly with Citybus are included, checked against KMB's figure
only; CTB publishes its own and that is not compared here.

Comparison only runs where a route's stop count matches on both sides and every
stop sits within 100 m of its counterpart, so a stop-ordering defect is skipped
rather than misreported as a fare defect. Position is used rather than the stop
code in the name, because the feed's KMB stop names stopped carrying codes between
the 2026-11-10 and 11-11 runs. A route with a stop missing its location is skipped
rather than passed unchecked. Stops KMB publishes no fare for (`AirFare` 0) are skipped. `report.md` states what was
skipped rather than implying full coverage.

Fares come from `search.kmb.hk`, the KMB website's own endpoint, at roughly 1,500
requests once a day. That is why this lives here rather than in the crawler: it is
not part of the government open-data set the crawler is built on.
