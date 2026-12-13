"""Tests for the on-demand PSN/Steam status check. No network, no model calls.

Standalone for this repo: the private bot's listener and abuse-guard integration
(abuse_guard, assistant, test_assistant) are not included here.
"""
import json
from pathlib import Path

import status_check as sc

PSN_UP = {"regionName": "SCEA", "status": [], "countries": [
    {"countryCode": "US", "status": [], "services": [
        {"serviceName": "Account Management", "status": [], "resources": [{"resourceName": "Sign In", "status": []}]},
        {"serviceName": "PlayStation Store", "status": [], "resources": []}]},
    {"countryCode": "CA", "status": [{"x": 1}], "services": []}]}


def psn_down():
    d = json.loads(json.dumps(PSN_UP))
    d["countries"][0]["services"][0]["resources"][0]["status"] = [{"statusType": "outage"}]
    return d


def test_intent_positive():
    for t in ["<@123> is psn down?", "<@123> is PlayStation down right now", "<@123> psn status", "<@123> is steam down",
              "<@123> steam servers working?", "<@123> is the ps5 network offline", "<@123> is psn up?",
              "<@123> is steam up", "<@123> psn or steam down?", "<@123> is playstation network back up"]:
        assert sc.detect(t), t
    assert sc.detect("<@1> psn or steam down?") == {"psn", "steam"}
    assert sc.detect("<@1> is steam down") == {"steam"}
    assert sc.detect("<@1> is the ps5 down") == {"psn"}


def test_intent_negative():
    for t in ["<@1> where is the safe in arc raiders", "<@1> how do I install steam", "<@1> is steam deck any good",
              "<@1> set up my ps5 controller", "<@1> steam sale prices?", "<@1> what is psn", "<@1> hello",
              "<@1> " + "is psn down " * 30, "<@1> best loadout for ps5", ""]:
        assert not sc.detect(t), t


def test_parse_psn():
    assert sc.parse_psn(PSN_UP).state == "up"  # CA incident ignored, US only
    r = sc.parse_psn(psn_down())
    assert r.state == "issues" and "Account Management (Sign In)" in r.detail[0]
    try:
        sc.parse_psn({"countries": []})
        assert False
    except ValueError:
        pass


def fake_get(psn=None, fail=()):
    calls = []
    def get(url, limit=0):
        calls.append(url)
        if any(f in url for f in fail):
            raise OSError("down")
        if "playstation" in url:
            return 200, json.dumps(psn or PSN_UP).encode()
        if "GetServerInfo" in url:
            return 200, b'{"servertime": 1}'
        if "GetCMList" in url:
            return 200, b'{"response": {"success": true, "serverlist": [{"endpoint": "x"}]}}'
        return 200, b"<html></html>"
    get.calls = calls
    return get


def test_psn_check_results_and_error_never_up():
    assert sc.check_psn(fake_get()).state == "up"
    assert sc.check_psn(fake_get(psn=psn_down())).state == "issues"
    r = sc.check_psn(fake_get(fail=("playstation",)))
    assert r.state == "error"
    text = sc.psn_text(r)
    assert text.startswith("Couldn't reach the PSN status page right now") and "looks up" not in text
    assert "up right now" not in text
    bad = lambda url, limit=0: (200, b"not json")
    assert sc.check_psn(bad).state == "error"
    assert sc.check_psn(lambda url, limit=0: (503, b"")).state == "error"


def test_steam_check_states():
    assert sc.check_steam(fake_get()).state == "up"
    r = sc.check_steam(fake_get(fail=("store.steampowered",)))
    assert r.state == "issues" and r.detail == ["store"]
    assert sc.check_steam(fake_get(fail=("steampowered", "steamcommunity"))).state == "error"
    empty = lambda url, limit=0: (200, b'{"response": {"success": false, "serverlist": []}}' if "GetCMList" in url else fake_get()(url)[1])
    assert sc.check_steam(empty).detail == ["login servers"]
    assert "looks up" in sc.steam_text(sc.Result("up")) and "reachability" in sc.steam_text(sc.Result("up"))
    assert "can't tell" in sc.steam_text(sc.Result("error"))


def test_wording_one_link_and_short():
    up = sc.psn_text(sc.Result("up"))
    assert up.startswith("PSN looks up right now, no reported issues") and up.count("http") == 1
    both = sc.answer({"psn", "steam"}, sc.Cache(), psn=lambda: sc.Result("up"), steam=lambda: sc.Result("up"))
    assert both.count("http") == 1 and len(both.split("\n")) == 2


def test_cache_two_minutes():
    t = {"now": 1000.0}
    cache = sc.Cache(clock=lambda: t["now"])
    n = {"n": 0}
    def fn():
        n["n"] += 1
        return sc.Result("up")
    cache.get("psn", fn); cache.get("psn", fn)
    assert n["n"] == 1
    t["now"] += 119; cache.get("psn", fn); assert n["n"] == 1
    t["now"] += 2; cache.get("psn", fn); assert n["n"] == 2


def test_no_ai_imports():
    src = (Path(__file__).parent / "status_check.py").read_text()
    assert "xai" not in src.lower() and "XAI_API_KEY" not in src


# ---- extended services: Xbox, EA, all-services, Rockstar pointer ----
XBOX_XML = """<?xml version="1.0"?><ServiceStatus><Status><Overall><State>%s</State></Overall></Status>
<CoreServices><Category><Id>1</Id><Name>Account &amp; profile</Name><Status><Name>None</Name></Status></Category>
<Category><Id>2</Id><Name>Multiplayer gaming</Name><Status><Name>%s</Name></Status></Category></CoreServices>
<Titles><Category><Id>3</Id><Name>Games &amp; gaming</Name><Status><Name>None</Name></Status></Category></Titles></ServiceStatus>"""
EA_OK = {"response": {"ea-app": "Online", "battlefield-6": "Online", "battlefield-2042": "Online", "apex-legends": "Online", "fc-26": "Server Outage"}, "timestamp": "x"}


def test_intent_extended():
    assert sc.detect("<@1> is xbox live down") == {"xbox"}
    assert sc.detect("<@1> xbox status?") == {"xbox"}
    assert sc.detect("<@1> is battlefield 6 down") == {"ea"}
    assert sc.detect("<@1> bf6 servers down?") == {"ea"}
    assert sc.detect("<@1> ea servers down") == {"ea"}
    assert sc.detect("<@1> is apex down") == {"ea"}
    assert sc.detect("<@1> psn or xbox down?") == {"psn", "xbox"}
    for t in ["what's down?", "whats down", "anything down?", "is anything down right now", "server status", "servers status?",
              "any outages?", "is everything up?", "are all the servers down"]:
        assert sc.detect("<@1> " + t) == {"all"}, t
    for t in ["what's down in arc raiders", "where is the safe", "how do I fix xbox down error", "best battlefield loadout",
              "what is down syndrome", "server status for my game is weird and long " * 3]:
        assert not sc.detect("<@1> " + t), t
    assert sc.detect("<@1> gta online down") == {"rockstar"}
    assert sc.detect("<@1> rockstar down?") == {"rockstar"}
    assert sc.detect("<@1> red dead online down") == {"rockstar"}


def test_parse_xbox():
    assert sc.parse_xbox(XBOX_XML % ("None", "None")).state == "up"
    r = sc.parse_xbox(XBOX_XML % ("Alert", "Degraded"))
    assert r.state == "issues" and r.detail == ["Multiplayer gaming"]
    assert sc.parse_xbox(XBOX_XML % ("Alert", "None")).detail == ["Xbox services"]
    for bad in ["not xml", "<ServiceStatus></ServiceStatus>"]:
        try:
            sc.parse_xbox(bad)
            assert False
        except Exception:
            pass


def test_xbox_and_ea_checks_never_up_on_failure():
    ok = lambda url, limit=0: (200, (XBOX_XML % ("None", "None")).encode())
    assert sc.check_xbox(ok).state == "up"
    for bad in (lambda u, limit=0: (503, b""), lambda u, limit=0: (200, b"garbage")):
        assert sc.check_xbox(bad).state == "error" and sc.check_ea(bad).state == "error"
    assert "Couldn't reach Xbox's status data" in sc.xbox_text(sc.Result("error"))
    assert "Couldn't reach EA's server status page" in sc.ea_text(sc.Result("error"))
    assert "looks up" not in sc.xbox_text(sc.Result("error")) + sc.ea_text(sc.Result("error"))
    ea_ok = lambda url, limit=0: (200, json.dumps(EA_OK).encode())
    assert sc.check_ea(ea_ok).state == "up"  # FC 26 outage is not one of the tracked titles


def test_parse_ea():
    assert sc.parse_ea(EA_OK).state == "up"
    d = json.loads(json.dumps(EA_OK)); d["response"]["battlefield-6"] = "Some Issues"
    r = sc.parse_ea(d)
    assert r.state == "issues" and r.detail == ["Battlefield 6 (Some Issues)"]
    d["response"].pop("apex-legends")
    assert any("no status reported" in x for x in sc.parse_ea(d).detail)
    for bad in ({}, {"response": {}}, {"response": {"fc-26": "Online"}}):
        try:
            sc.parse_ea(bad)
            assert False
        except ValueError:
            pass


def test_all_services_lists_only_problems():
    up = lambda: sc.Result("up")
    out = sc.answer({"all"}, sc.Cache(), psn=up, steam=up, xbox=up, ea=up)
    assert out == "All checked services (PSN, Steam, Xbox, EA) look up right now." and "http" not in out
    out = sc.answer({"all"}, sc.Cache(), psn=up, steam=up, xbox=lambda: sc.Result("issues", ["Multiplayer gaming"]), ea=lambda: sc.Result("error", ["x"]))
    assert "Problems reported: Xbox (Multiplayer gaming)." in out and "Couldn't check: EA." in out and "PSN, Steam look up." in out
    assert "http" not in out and len(out) < 200


def test_rockstar_pointer_never_claims_status_and_one_link():
    t = sc.answer({"rockstar"}, sc.Cache())
    assert t.count("http") == 1 and "Can't check Rockstar's live status" in t and "looks up" not in t
    both = sc.answer({"rockstar", "psn"}, sc.Cache(), psn=lambda: sc.Result("up"))
    assert both.count("http") == 1


def test_multi_service_one_link():
    up = lambda: sc.Result("up")
    out = sc.answer({"psn", "steam", "xbox", "ea"}, sc.Cache(), psn=up, steam=up, xbox=up, ea=up)
    assert out.count("http") == 1 and len(out.splitlines()) == 4


if __name__ == "__main__":
    import sys, traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
        except Exception:
            failed += 1
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
