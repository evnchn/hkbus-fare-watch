#!/usr/bin/env python3
"""Tests for what subscribers receive. Stdlib only: python3 test_feed.py"""

import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile

import farewatch

N = 27                                   # enough stops to overflow the 25 cap
KEY = "X1+1+A+B"
CODES = ["S%d" % i for i in range(N)]
XY = ("836694.05", "819069.80")         # every stop at the HK1980 grid origin
LAT, LNG = farewatch.wgs84(*XY)
DB = {
    "stopList": {c: {"name": {"zh": "站 (%s)" % c}, "location": {"lat": LAT, "lng": LNG}}
                 for c in CODES},
    "routeList": {KEY: {"co": ["kmb"], "route": "X1", "bound": {"kmb": "O"},
                        "serviceType": 1, "stops": {"kmb": CODES},
                        "fares": ["5.0"] * (N - 1)}},
}


def fake_get(url, tries=3):
    if url == farewatch.DB_URL:
        return DB
    # KMB prices every stop at 6.0 where the feed says 5.0
    return {"data": {"routeStops": [{"CName": "站 (%s)" % c, "AirFare": "6.0",
                                     "X": XY[0], "Y": XY[1]} for c in CODES]}}


class Clock:
    """Successive runs must get distinct stamps, or a quiet day looks stable."""

    def __init__(self):
        self.n = 0

    def now(self, tz=None):
        self.n += 1
        return dt.datetime(2026, 1, 1, 0, 0, self.n, tzinfo=dt.timezone.utc)


def run(d, clock, get=fake_get):
    saved = (farewatch.get, farewatch.HERE, farewatch.datetime)
    farewatch.get, farewatch.HERE, farewatch.datetime = get, d, clock
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            farewatch.main()
        return open(os.path.join(d, "feed.xml"), encoding="utf-8").read()
    finally:
        farewatch.get, farewatch.HERE, farewatch.datetime = saved


CASES = []


def case(fn):
    CASES.append(fn)
    return fn


@case
def the_feed_declares_an_author():
    """RFC 4287 4.1.1: a feed MUST carry an author unless every entry does."""
    with tempfile.TemporaryDirectory() as d:
        feed = run(d, Clock())
    assert "<author>" in feed, feed[:400]
    assert "</author>" in feed.split("<entry>")[0], "author must be feed-level"


@case
def a_quiet_day_leaves_the_feed_untouched():
    """Nothing changed, so nothing about the feed should say it did."""
    clock = Clock()
    with tempfile.TemporaryDirectory() as d:
        first = run(d, clock)
        second = run(d, clock)
        stamps = json.load(open(os.path.join(d, "state.json")))["updated"]
    assert stamps.endswith(":02Z"), stamps          # the run really did happen
    def updated(feed):
        return [l for l in feed.split("\n") if "<updated>" in l][0].strip()

    assert first == second, "quiet day rewrote the feed: %s -> %s" % (
        updated(first), updated(second))


@case
def a_state_file_predating_this_key_settles_down():
    """The fallback has to be written, not just read, or it never stops moving."""
    clock = Clock()
    with tempfile.TemporaryDirectory() as d:
        run(d, clock)
        path = os.path.join(d, "state.json")
        state = json.load(open(path))
        del state["published"]                      # a state.json from before
        json.dump(state, open(path, "w"))
        first = run(d, clock)
        second = run(d, clock)
    assert first == second, "legacy state kept moving the feed"


@case
def a_resolved_overflow_does_not_link_to_the_standing_list():
    """report.md lists what currently diverges, so it cannot show a resolution."""
    entry = farewatch.render_entry(
        "T", [], [{"route": "X1", "bound": "O", "seq": i, "stopName": "s",
                   "app": 5.0, "kmb": 6.0} for i in range(26)], [],
        {"stops": 0, "compared": 1})
    assert "and 1 more" in entry
    assert "standing list" not in entry, entry[-300:]


@case
def a_truncated_list_points_at_the_standing_list():
    """26 findings, 25 shown; the rest must be reachable."""
    with tempfile.TemporaryDirectory() as d:
        feed = run(d, Clock())
    assert "and 1 more" in feed, feed[-700:]
    assert farewatch.REPORT_URL.replace("&", "&amp;") in feed, "no link to the report"


def priced(app, kmb):
    """Endpoints where the app and KMB charge these fares, stop by stop."""
    route = dict(DB["routeList"][KEY], fares=["%.1f" % f for f in app[:N - 1]])

    def get(url, tries=3):
        if url == farewatch.DB_URL:
            return dict(DB, routeList={KEY: route})
        return {"data": {"routeStops": [{"CName": "站 (%s)" % c, "AirFare": "%.1f" % f,
                                         "X": XY[0], "Y": XY[1]} for c, f in zip(CODES, kmb)]}}
    return get


def titles(feed):
    return [e.split("<title>")[1].split("</title>")[0] for e in feed.split("<entry>")[1:]]


@case
def a_general_fare_rise_is_one_event_not_thousands_of_findings():
    """KMB charges the new fares days before the app's source carries them."""
    old = [5.0] * N
    wrong = [5.0] * 3 + [6.0] + [5.0] * (N - 4)     # stop S3 already diverges
    risen = [f + 1 for f in wrong]                  # KMB's new S3 is not the app's old one
    risen[7] = 5.0                                  # and one fare KMB left alone
    new = [6.0] * N
    new[7] = 5.0
    new[9] = 6.5                                    # the app's new data has a fresh error
    saved = farewatch.MANY, farewatch.ENOUGH
    farewatch.MANY = 10                             # ENOUGH stays above what this feed holds
    clock = Clock()
    try:
        with tempfile.TemporaryDirectory() as d:
            def report():
                return open(os.path.join(d, "report.md"), encoding="utf-8").read()
            before = titles(run(d, clock, priced(old, wrong)))
            start = titles(run(d, clock, priced(old, risen)))
            paused = report()
            still = titles(run(d, clock, priced(old, risen)))
            blind = titles(run(d, clock, priced(old, wrong)))   # too small to call it over
            farewatch.ENOUGH = 10
            feed = run(d, clock, priced(new, risen))
            resumed = report()
    finally:
        farewatch.MANY, farewatch.ENOUGH = saved
    assert start == ["General fare change: findings paused"] + before, start
    assert "disagree at 25 of 26 compared stops, with KMB higher at 25" in paused, paused
    assert "| X1 | O | 站 (S3) | 5.0 | 6.0 |" in paused, "lost the findings from before"
    assert still == start and blind == start, "announced more than once: %s" % blind
    assert titles(feed) == ["Fare divergence: 1 new",
                            "General fare change over: findings resume"] + start, titles(feed)
    assert "站 (S9): app shows $6.5" in feed.split("</entry>")[0], "hid a fresh error"
    ids = [e.split("<id>")[1].split("</id>")[0] for e in feed.split("<entry>")[1:]]
    assert len(set(ids)) == len(ids), "two entries share an id: %s" % ids
    assert "General" not in resumed and "| X1 | O | 站 (S3) | 6.0 | 7.0 |" in resumed, resumed


def main():
    bad = 0
    for fn in CASES:
        try:
            fn()
        except AssertionError as e:
            bad += 1
            print("FAIL: %s\n      %s" % (fn.__name__, e))
        except Exception as e:
            bad += 1
            print("ERROR: %s\n      %r" % (fn.__name__, e))
        else:
            print("ok:   %s" % fn.__name__)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
