#!/usr/bin/env python3
"""Watch for HK bus fares that disagree with the operator's own published fare.

hkbus.app renders the fares in the Transport Department's GTFS feed. When that
feed disagrees with KMB, riders see the wrong price and nothing notices. This
compares the two once a day and publishes an Atom feed of the CHANGES, so the
maintainer can subscribe instead of being told.

Stdlib only. Writes state.json, feed.xml and report.md next to itself.
"""

import json
import math
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
DB_URL = "https://data.hkbus.app/routeFareList.min.json"
KMB_URL = ("https://search.kmb.hk/KMBWebSite/Function/FunctionRequest.ashx"
           "?action=getstops&route={route}&bound={bound}&serviceType={st:02d}")
FEED_URL = "https://evnchn.github.io/hkbus-fare-watch/feed.xml"
REPORT_URL = "https://github.com/evnchn/hkbus-fare-watch/blob/main/report.md"
UA = {"User-Agent": "hkbus-fare-watch (+https://github.com/evnchn/hkbus-fare-watch)"}
BOUND = {"O": 1, "I": 2}
WORKERS = int(os.environ.get("WORKERS", "6"))


def get(url, tries=3):
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as f:
                return json.load(f)
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(2 * (attempt + 1))


def stop_code(name):
    """Trailing "(KT460)" -> KT460."""
    if name.endswith(")") and "(" in name:
        return name[name.rindex("(") + 1:-1]
    return None


# HK1980 Grid (KMB's X/Y) to WGS84. ponytail: a flat projection about the grid
# origin plus the published datum shift, under 1 m at Lands Department's worked
# example 14 km out; use the full inverse Transverse Mercator if NEAR ever tightens.
HK80 = {"lat": math.radians(22 + 18 / 60 + 43.68 / 3600), "e": 836694.05,
        "lon": math.radians(114 + 10 / 60 + 42.80 / 3600), "n": 819069.80}
_E2 = (2 - 1 / 297) / 297                     # International 1924 ellipsoid
_S = 1 - _E2 * math.sin(HK80["lat"]) ** 2
_M, _N = 6378388 * (1 - _E2) / _S ** 1.5, 6378388 / _S ** 0.5
NEAR = 100  # metres; aligned stops sit ~2 m apart, misaligned ones kilometres


def wgs84(x, y):
    return (math.degrees(HK80["lat"] + (float(y) - HK80["n"]) / _M) - 5.5 / 3600,
            math.degrees(HK80["lon"] + (float(x) - HK80["e"]) / (_N * math.cos(HK80["lat"])))
            + 8.8 / 3600)


def metres(a, b):
    return 111320 * math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(math.radians(a[0])))


def stop_id(code, name):
    """What a finding is keyed on: the stop, not its index on the route."""
    return code or stop_code(name) or name


def label(found, fares):
    """Name the shape of one route direction's divergences, without judging a side.

    "section": the same gap at the next or previous stop too, a fare section
    priced differently.
    "earlier"/"later": otherwise, a stop where KMB already (or still) charges the
    app's fare for the next (previous) stop, so the two place a fare step differently.
    """
    def fare(i):
        try:
            return float(fares[i]) if i >= 0 else None
        except (IndexError, TypeError, ValueError):
            return None

    def same(a, b):
        return a is not None and b is not None and abs(a - b) < 0.001
    gap = {d["seq"]: d["app"] - d["kmb"] for d in found.values()}
    for d in found.values():
        i, kmb = d["seq"], d["kmb"]
        if same(gap.get(i - 1), gap[i]) or same(gap.get(i + 1), gap[i]):
            d["pattern"] = "section"
        elif same(fare(i + 1), kmb):
            d["pattern"] = "earlier"
        elif same(fare(i - 1), kmb):
            d["pattern"] = "later"
        else:
            d["pattern"] = "other"


PATTERN = {"earlier": "KMB changes fare one stop earlier than the app",
           "later": "KMB changes fare one stop later than the app",
           "section": "section: app $%.1f %s KMB", "other": "app $%.1f %s KMB"}


def summary(divergences):
    """One row per route direction: what an upstream fix would actually touch."""
    groups = {}
    for d in divergences.values():
        groups.setdefault(order(d)[:3], []).append(d)
    rows = []
    for ds in groups.values():
        bits = {}
        for d in ds:
            text = PATTERN.get(d.get("pattern"), PATTERN["other"])
            gap = d["app"] - d["kmb"]
            if "%" in text:
                text %= (abs(gap), "above" if gap > 0 else "below")
            bits[text] = bits.get(text, 0) + 1
        rows.append((len(ds), ds[0], "; ".join(
            "%s at %d stop%s" % (t, n, "" if n == 1 else "s")
            for t, n in sorted(bits.items(), key=lambda b: -b[1]))))
    rows.sort(key=lambda r: (-r[0], order(r[1])))
    return rows


def sweep():
    """Return {key: divergence} plus coverage counters."""
    db = get(DB_URL)
    route_list, stop_list = db["routeList"], db["stopList"]

    targets = []
    for key, route in route_list.items():
        if "kmb" not in (route.get("co") or []) or not route.get("fares"):
            continue
        bound = route.get("bound", {}).get("kmb")
        if bound in BOUND:
            targets.append((key, route, bound))

    def check(item):
        key, route, bound = item
        url = KMB_URL.format(route=route["route"], bound=BOUND[bound],
                             st=int(route.get("serviceType", 1)))
        try:
            rows = get(url)["data"]["routeStops"]
        except Exception as e:
            return ("failed", key, repr(e)[:100], set())

        stops = route["stops"]["kmb"]
        if not rows or len(rows) != len(stops):  # no stops: nothing to align
            return ("skipped", key, "stop count", set())
        try:  # same stop at each index: names lost their codes 2026-11-10/11
            apart = [metres(wgs84(r["X"], r["Y"]), (stop_list[s]["location"]["lat"],
                                                    stop_list[s]["location"]["lng"]))
                     for r, s in zip(rows, stops)]
        except (KeyError, TypeError, ValueError):
            return ("skipped", key, "no stop location", set())
        if not all(d <= NEAR for d in apart):  # also false for NaN
            return ("skipped", key, "stop location", set())
        theirs = [stop_code(r["CName"]) for r in rows]

        idents = [stop_id(c, stop_list[s]["name"]["zh"]) for c, s in zip(theirs, stops)]
        # a stop the route serves again is told apart by visit, not by index
        idents = ["%s|%s" % (key, x) + ("|%d" % n if n else "")
                  for x, n in ((x, idents[:i].count(x)) for i, x in enumerate(idents))]
        found, seen = {}, set()
        for i in range(min(len(route["fares"]), len(rows) - 1)):
            try:
                mine = float(route["fares"][i])
                kmb = float(rows[i]["AirFare"])
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(mine) and math.isfinite(kmb)):
                continue  # float("NaN") parses, and compares false against all
            if kmb == 0:  # KMB publishes no fare for that boarding stop
                continue
            seen.add(idents[i])
            if abs(mine - kmb) > 0.001:
                found[idents[i]] = {
                    "route": route["route"], "bound": bound,
                    "serviceType": route.get("serviceType"), "seq": i,
                    "stop": theirs[i], "stopName": stop_list[stops[i]]["name"]["zh"],
                    "app": mine, "kmb": kmb,
                }
        label(found, route["fares"])
        return ("ok", key, (found, idents), seen)

    divergences, skipped, failed, compared = {}, {}, [], 0
    seen, unobserved, present = set(), set(), {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for kind, key, detail, looked_at in pool.map(check, targets):
            seen |= looked_at
            if kind == "ok":
                compared += 1
                divergences.update(detail[0])
                present[key] = detail[1]
                continue
            unobserved.add(key)
            if kind == "skipped":
                skipped[detail] = skipped.get(detail, 0) + 1
            else:
                failed.append((key, detail))
    coverage = {"targets": len(targets), "compared": compared,
                "skipped": skipped, "failed": len(failed),
                "unobserved": sorted(unobserved)}
    return divergences, coverage, {"seen": seen, "routes": set(route_list),
                                   "present": present}


def carry_forward(old, new, evidence):
    """Keep findings this run did not actually look at.

    A finding leaves `new` for two very different reasons: the fare was compared
    and now agrees, or nothing ever looked at it — the request failed, a skip
    guard fired, the route lost its fares, KMB published 0 for that stop. Only
    the first is agreement. Without this, the second announces stops that "now
    agree" on the strength of a comparison that never happened, and drops them
    from state so they return as "new" tomorrow.

    A route that has left the feed entirely is gone rather than unobserved, and
    is allowed to resolve, and so is a stop that has left a route compared this run.
    """
    def gone(k):
        route = k.split("|", 1)[0]
        if route not in evidence["routes"]:
            return True
        if route not in evidence["present"]:  # not compared this run
            return False
        now = evidence["present"][route]
        if k.split("|", 1)[1].isdigit():  # a legacy key migrate() could not place
            stop = [route, stop_id(old[k]["stop"], old[k]["stopName"])]
            visits = [x for x in now if x.split("|")[:2] == stop]
            if visits and all(x in evidence["seen"] and x not in new for x in visits):
                evidence["seen"].add(k)  # every visit it could be was compared and agrees
                return True
            return not visits
        return k not in now
    carried = [k for k in old
               if k not in new and k not in evidence["seen"] and not gone(k)]
    for k in carried:
        new[k] = old[k]
    return carried


def migrate(state, evidence):
    """Re-key findings stored as "<route>|<index>" the way sweep() keys them now."""
    renamed = {}
    for k, d in sorted(state["divergences"].items(), key=lambda kv: kv[1]["seq"]):
        route_key, rest = k.split("|", 1)
        if rest == str(d["seq"]):
            stop = [route_key, stop_id(d["stop"], d["stopName"])]
            now = evidence["present"].get(route_key, [])
            same = [x for x in now if x.split("|")[:2] == stop]
            if d["seq"] < len(now) and now[d["seq"]] in same:
                renamed[k] = now[d["seq"]]    # this run saw the same stop there
            elif len(same) == 1:
                renamed[k] = same[0]          # it moved along the route
            # otherwise keep the old key until a run can tell which visit it was
    state["divergences"] = {renamed.get(k, k): d for k, d in state["divergences"].items()}
    state["unchecked"] = sorted(renamed.get(k, k) for k in state.get("unchecked", []))


def diff(old, new):
    appeared = [new[k] for k in new if k not in old]
    resolved = [old[k] for k in old if k not in new]
    changed = [dict(new[k], wasApp=old[k]["app"], wasKmb=old[k]["kmb"])
               for k in new if k in old and
               (new[k]["app"] != old[k]["app"] or new[k]["kmb"] != old[k]["kmb"])]
    return appeared, resolved, changed


# The most on any ordinary day so far is 266 of about 32,000 stops, 0.8%.
GENERAL, MANY = 0.05, 300
ENOUGH = 1000  # compared stops; a run that saw fewer cannot say it is over


def general_change(was, divergences, seen, stamp):
    """Describe a fare change across the network, or None on an ordinary day.

    After a general fare rise one side carries the new fares days before the
    other, so nearly every stop differs. That is one event, not 32,000 findings.
    """
    if len(divergences) < max(MANY, GENERAL * len(seen)):
        return was if len(seen) < ENOUGH else None
    return {"since": was["since"] if was else stamp,
            "differ": len(divergences), "compared": len(seen),
            "higher": sum(d["kmb"] > d["app"] for d in divergences.values())}


def describe_general(g):
    return ("The app and KMB disagree at %d of %d compared stops, with KMB higher at %d. "
            "That many at once is most likely a general fare change that only one side "
            "has published so far. Separate findings are paused until the two agree again."
            % (g["differ"], g["compared"], g["higher"]))


def variant(d):
    st = str(d.get("serviceType") or 1)
    return "" if st == "1" else " (service type %s)" % st


def order(d):
    """Keep each service type's stops together; they share a route and bound."""
    return d["route"], d["bound"], str(d.get("serviceType") or 1), d["seq"]


def describe(d, past=False, stale=False):
    where = "%s %sbound%s at %s" % (
        d["route"], "out" if d["bound"] == "O" else "in", variant(d), d["stopName"])
    if stale:
        return "%s: last seen at $%.1f against KMB's $%.1f, not verified this run" % (
            where, d["app"], d["kmb"])
    if past:
        return "%s: was $%.1f against KMB's $%.1f, %s" % (
            where, d["app"], d["kmb"],
            "no longer on the route" if d.get("gone") else "now agrees")
    return "%s: app shows $%.1f, KMB publishes $%.1f" % (where, d["app"], d["kmb"])


def render_entry(stamp, appeared, resolved, changed, totals, unchecked=()):
    bits = []
    if appeared:
        bits.append("%d new" % len(appeared))
    if resolved:
        bits.append("%d resolved" % len(resolved))
    if changed:
        bits.append("%d changed" % len(changed))
    if unchecked:
        bits.append("%d not checked" % len(unchecked))
    title = "Fare divergence: " + ", ".join(bits)

    lines = []
    for label, group, past, stale in (
            ("Now diverging", appeared, False, False),
            ("No longer diverging", resolved, True, False),
            ("Amount changed", changed, False, False),
            ("Not checked this run", unchecked, False, True)):
        if not group:
            continue
        lines.append("<h3>%s</h3><ul>" % label)
        ordered = sorted(group, key=order)
        for d in ordered[:25]:
            lines.append("<li>%s</li>" % escape(describe(d, past, stale)))
        if len(ordered) > 25 and past:
            lines.append("<li>and %d more</li>" % (len(ordered) - 25))
        elif len(ordered) > 25:
            lines.append('<li>and %d more, in the <a href="%s">standing list</a>'
                         "</li>" % (len(ordered) - 25, REPORT_URL))
        lines.append("</ul>")
    note = (", %d of them not verified this run" % len(unchecked)) if unchecked else ""
    lines.append("<p>%d standing findings%s, across %d compared "
                 "route directions.</p>" % (totals["stops"], note, totals["compared"]))
    body = "".join(lines)

    return entry(stamp, stamp, title, body)


def entry(ident, stamp, title, body):
    return ("  <entry>\n"
            "    <title>%s</title>\n"
            "    <id>tag:evnchn.github.io,2026:hkbus-fare-watch/%s</id>\n"
            "    <updated>%s</updated>\n"
            "    <content type=\"html\">%s</content>\n"
            "  </entry>\n" % (escape(title), ident, stamp, escape(body)))


def main():
    state_path = os.path.join(HERE, "state.json")
    feed_path = os.path.join(HERE, "feed.xml")

    try:
        state = json.load(open(state_path, encoding="utf-8"))
    except FileNotFoundError:
        state = {"divergences": {}, "entries": []}

    divergences, coverage, evidence = sweep()
    migrate(state, evidence)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    was = state.get("general")
    general = general_change(was, divergences, evidence["seen"], stamp)
    if bool(general) != bool(was):
        title, body = (("General fare change: findings paused", describe_general(general))
                       if general else
                       ("General fare change over: findings resume",
                        "The app and KMB agree again at most stops. The two disagreed "
                        "from %s to %s." % (was["since"][:10], stamp[:10])))
        state["entries"].insert(0, entry(stamp + "/general", stamp, title,
                                         "<p>%s</p>" % escape(body)))
        state["entries"] = state["entries"][:50]
        state["published"] = stamp
        print(title)
    if general:  # hold the findings from before it, to compare against afterwards
        divergences = dict(state["divergences"])
    carried = carry_forward(state["divergences"], divergences, evidence)
    coverage["carried"] = len(carried)
    for k, d in state["divergences"].items():
        if k not in divergences and k not in evidence["seen"]:
            d["gone"] = True  # resolved by leaving, not by a compared agreement
    appeared, resolved, changed = diff(state["divergences"], divergences)
    if was and not general:
        changed = []  # every amount moved with the fare change

    totals = {"stops": len(divergences), "compared": coverage["compared"]}
    # Announce carried findings when the set CHANGES. A route that stays skipped
    # is still unverified, but repeating it daily would bury the real changes.
    newly_unchecked = sorted(carried) != state.get("unchecked", [])
    unchecked = [divergences[k] for k in carried] if newly_unchecked else []
    if appeared or resolved or changed or unchecked:
        state["entries"].insert(0, render_entry(stamp, appeared, resolved,
                                                changed, totals, unchecked))
        state["entries"] = state["entries"][:50]
        state["published"] = stamp
        print("changes: %d new, %d resolved, %d changed, %d not checked"
              % (len(appeared), len(resolved), len(changed), len(unchecked)))
    elif not state["entries"]:
        # first ever run: publish the standing backlog so the feed is not empty
        state["entries"].insert(0, render_entry(stamp, list(divergences.values()),
                                                [], [], totals))
        state["published"] = stamp
        print("first run: %d standing divergences" % len(divergences))
    else:
        print("no change")

    state["general"] = general
    state["divergences"] = divergences
    if not general:
        state["unchecked"] = sorted(carried)
    state["coverage"] = coverage
    state["updated"] = stamp
    state.setdefault("published", stamp)
    json.dump(state, open(state_path, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2, sort_keys=True)

    with open(feed_path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="utf-8"?>\n'
                '<feed xmlns="http://www.w3.org/2005/Atom">\n'
                '  <title>hkbus fare divergence watch</title>\n'
                '  <link href="%s" rel="self"/>\n'
                '  <id>tag:evnchn.github.io,2026:hkbus-fare-watch</id>\n'
                '  <author><name>hkbus fare divergence watch</name>'
                '<uri>https://github.com/evnchn/hkbus-fare-watch</uri></author>\n'
                '  <updated>%s</updated>\n'
                % (FEED_URL, state.get("published", stamp)))
        f.write("".join(state["entries"]))
        f.write("</feed>\n")

    with open(os.path.join(HERE, "report.md"), "w", encoding="utf-8") as f:
        f.write("# Standing fare divergences\n\n")
        f.write("Updated %s. %d stops across %d compared route directions "
                "(%d skipped, %d failed).\n\n"
                % (stamp, len(divergences), coverage["compared"],
                   sum(coverage["skipped"].values()), coverage["failed"]))
        if general:
            f.write("**General fare change since %s.** %s The list below is from before "
                    "it.\n\n" % (general["since"][:10], describe_general(general)))
        rows = summary(divergences)
        f.write("## By route direction\n\n%d route directions.\n\n"
                "| route | dir | stops | pattern |\n|---|---|---:|---|\n" % len(rows))
        for n, d, text in rows:
            f.write("| %s%s | %s | %d | %s |\n" % (d["route"], variant(d), d["bound"], n, text))
        f.write("\n## By stop\n\n")
        f.write("| route | dir | stop | app | KMB |\n|---|---|---|---:|---:|\n")
        for d in sorted(divergences.values(), key=order):
            f.write("| %s%s | %s | %s | %.1f | %.1f |\n"
                    % (d["route"], variant(d), d["bound"], d["stopName"],
                       d["app"], d["kmb"]))


if __name__ == "__main__":
    main()
