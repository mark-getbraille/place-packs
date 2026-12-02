"""One slow or unreachable server never sinks the whole run (the 2 December 2026 plan spent its two hours on Canada's
map servers, region after region): a source's retries stop before its time limit, a source or server that did not
answer is not asked again in the same run, the plan has an overall budget, and a source not checked does not count as
changed. Offline: made-up servers only."""

import os
import sys
import time
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from placepacks import catalogue, fetch, manifest  # noqa: E402

AK = catalogue.regions()["us-alaska"]


def test_retries_stop_at_the_sources_give_up_time(monkeypatch):
    tries, slept = [], []

    def busy(*a, **k):
        tries.append(1)
        raise urllib.error.HTTPError("https://maps.example/MapServer/9/query", 504, "Gateway Time-out", {}, None)
    monkeypatch.setattr(fetch, "request", busy)
    monkeypatch.setattr(fetch, "_GIVE_UP_AT", time.time() + 60)     # time for the 30 s wait, not the 60 s one
    try:
        fetch.post_json("https://maps.example/MapServer/9/query", {"f": "json"}, sleep=slept.append)
    except urllib.error.HTTPError as e:
        assert e.code == 504                                         # ends with the server's own error
    else:
        raise AssertionError("a server that keeps answering 504 must end in an error")
    assert slept == [30] and len(tries) == 2
    # Without a give-up time (the prepare job) every wait is still tried.
    monkeypatch.setattr(fetch, "_GIVE_UP_AT", None)
    tries.clear(), slept.clear()
    try:
        fetch.post_json("https://maps.example/q", {}, sleep=slept.append)
    except urllib.error.HTTPError:
        pass
    assert slept == list(fetch.RETRY_WAITS)


def unreachable(entry, region, values, work, national, fingerprint=False):
    """A made-up fetch_source: hosts named "down" time out, the others answer."""
    if "down" in entry["fetch"]["url"]:
        raise urllib.error.URLError(TimeoutError(110, "Connection timed out"))
    return {"ok": True, "version": "v1", "path": ""}


def test_a_server_that_does_not_answer_is_not_asked_again_in_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "fetch_source", unreachable)
    cat = catalogue.load()
    entries = [{"id": f"ca-layer-{i}", "fetch": {"method": "arcgis", "url": f"https://down.example/MapServer/{i}"}}
               for i in range(5)] + [{"id": "fine", "fetch": {"method": "http", "url": "https://up.example/f"}}]
    strikes = fetch.Strikes()
    asked = []
    for region in range(3):                                         # the plan: one Strikes for every region
        got = {e["id"]: r for e, r in fetch.run_parallel(entries, AK, cat, str(tmp_path), None, True, 1, strikes)}
        asked.append(sum(1 for r in got.values() if r.get("status") == "failed"))
        assert got["fine"]["ok"]
    assert asked[0] == fetch.HOST_STRIKES                           # then the server's other layers are skipped
    assert asked[1] == asked[2] == 0
    skipped = got["ca-layer-4"]
    assert skipped["status"] == "skipped" and skipped["reason"].startswith("not checked")
    # A source not checked is left out of the fingerprint, so its region is not rebuilt for it.
    prints = manifest.fingerprint(got)
    assert "ca-layer-4" not in prints and prints["fine"] == "v1"
    assert not manifest.changed({"fine": {"version": "v1"}, "ca-layer-4": {"version": "old"}}, prints)


def test_one_source_that_only_takes_too_long_does_not_stop_its_server():
    s = fetch.Strikes()
    big = {"id": "padus"}
    for _ in range(5):
        s.record(big, "services.example", {"ok": False, "status": "failed", "reason": "took longer than 5 min"})
    assert s.skip({"id": "other"}, "services.example") == ""        # the server's other layers are still asked
    assert s.skip(big, "services.example").startswith("not checked")
    s.record(big, "services.example", {"ok": True})                 # an answer clears it
    assert s.skip(big, "services.example") == ""
    s.record(big, "x", {"ok": False, "status": "failed", "reason": "KeyError: 'objectIds'"})
    assert s.skip(big, "x") == ""                                   # an ordinary error is not "no answer"


def test_the_plan_budget_stops_starting_new_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "fetch_source", unreachable)
    entries = [{"id": f"s{i}", "fetch": {"method": "http", "url": f"https://up{i}.example/f"}} for i in range(3)]
    got = {e["id"]: r for e, r in fetch.run_parallel(entries, AK, catalogue.load(), str(tmp_path), None, True, 2,
                                                     None, time.time() - 1)}
    assert all(r["status"] == "skipped" and "time budget" in r["reason"] for r in got.values())
    assert fetch.PLAN_BUDGET_MIN + fetch.FINGERPRINT_LIMIT_MIN + 20 <= 180    # well under the plan job's limit
    with open(os.path.join(ROOT, ".github", "workflows", "build-packs.yml"), encoding="utf-8") as fh:
        workflow = fh.read()
    plan = workflow.split("\n  plan:\n", 1)[1].split("\n  chain-plan:", 1)[0]
    assert "timeout-minutes: 180" in plan
