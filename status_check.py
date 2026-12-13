"""On-demand PSN / Steam status answers for @mentions. No model calls, no cost.

A member who directly @mentions the bot and asks whether PSN/PlayStation or Steam is
down/up gets a fixed-format answer built from a live lookup of free public endpoints:

  PSN   : PlayStation's own status data, https://status.playstation.com/data/statuses/region/SCEA.json (US).
  Steam : there is no official Steam status API, so this is a reachability check of the
          store, the community site, the Steam Web API and the connection-manager directory.
  Xbox  : Microsoft's own status feed, https://xnotify.xboxlive.com/servicestatusv6/US/en-US (XML).
  EA    : EA Help's server-status data, https://help.ea.com/_data/server-status/v1/server-statuses
          (Battlefield 6, Battlefield 2042, Apex Legends, EA app).
  Not covered on purpose: Rockstar (support.rockstargames.com refuses this box's requests, so there is
  no usable lookup), Activision (undocumented, stale-looking feed, can't verify an outage format),
  ARC Raiders / Embark (no official status page or API exists).
  "all": what's down / anything down / server status checks every service above and lists only problems.

Results are cached ~2 minutes. A failed lookup is reported as a failed lookup, never as "up".
The listener runs this BEFORE the AI path and still applies abuse_guard.precheck.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

PSN_URL = "https://status.playstation.com/data/statuses/region/SCEA.json"
PSN_PAGE = "https://status.playstation.com"
XBOX_URL = "https://xnotify.xboxlive.com/servicestatusv6/US/en-US"
XBOX_PAGE = "https://support.xbox.com/en-US/xbox-live-status"
EA_URL = "https://help.ea.com/_data/server-status/v1/server-statuses"
EA_PAGE = "https://help.ea.com/en/server-status/"
EA_TITLES = [("ea-app", "EA app"), ("battlefield-6", "Battlefield 6"), ("battlefield-2042", "Battlefield 2042"),
             ("apex-legends", "Apex Legends")]
ROCKSTAR_PAGE = "https://support.rockstargames.com/servicestatus"
SERVICE_LABELS = {"psn": "PSN", "steam": "Steam", "xbox": "Xbox", "ea": "EA"}
STEAM_CHECKS = [
    ("store", "https://store.steampowered.com/", "html"),
    ("community", "https://steamcommunity.com/", "html"),
    ("Web API", "https://api.steampowered.com/ISteamWebAPIUtil/GetServerInfo/v1/", "api"),
    ("login servers", "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/?cellid=0&maxcount=3", "cm"),
]
CACHE_SECONDS = 120.0
TIMEOUT = 8.0
MAX_QUESTION_CHARS = 160
USER_AGENT = "GamingHQ-status/1.0"

# ---- intent ---------------------------------------------------------------
_MENTION = re.compile(r"<@[!&]?\d+>|<#\d+>")
_PSN = re.compile(r"\b(psn|playstation|play station|ps ?5|ps ?4|ps ?plus)\b")
_STEAM = re.compile(r"\bsteam(?!\s*deck)\b")
_STATUS = re.compile(
    r"\b(down|outage|outages|offline|status|working|broken|maintenance|issues?|problems?|"
    r"servers?|not loading|unavailable|disconnect(?:ed|ing)?)\b"
    r"|\bis\b.{0,30}\bup\b|\bback up\b|\bup (?:right now|and running|rn)\b|\bup\?|\bup$"
)
_HOWTO = re.compile(r"\b(how (?:do|to|can)|guide|tutorial|install|download|refund|price|sale|deal|buy)\b")


_ROCKSTAR = re.compile(r"\b(rockstar|gta online|gta ?v ?online|red dead online|rdo|social club)\b")
_XBOX = re.compile(r"\b(xbox|xbl)\b")
_EA = re.compile(r"\b(battlefield|bf ?6|bf ?2042|ea servers?|ea online|ea app|ea services|apex( legends)?)\b")
_ALL = re.compile(
    r"^(?:(?:hey|yo|hi)\s+)?(?:what'?s|whats|what is|is)\s+(?:currently\s+|everything\s+|anything\s+)?down(?:\s+(?:right now|rn|today))?\s*\??$"
    r"|^(?:is\s+)?anything\s+(?:currently\s+)?(?:down|broken|offline)(?:\s+(?:right now|rn|today))?\s*\??$"
    r"|^(?:are\s+)?(?:any|all)\s+(?:the\s+)?(?:servers?|services|networks?)\s+(?:down|offline)\s*\??$"
    r"|^(?:is\s+)?(?:everything|all (?:the )?(?:servers|services))\s+(?:up|working|ok|okay|online)(?:\s+(?:right now|rn))?\s*\??$"
    r"|^(?:any\s+)?(?:server|servers|service|services|network|gaming)\s+status\s*\??$"
    r"|^(?:any\s+)?(?:outages?|server issues?)\s*(?:right now|today)?\s*\??$"
)


def detect(text: str) -> set[str]:
    """Which services a status question is about: subset of {"psn","steam","xbox","ea"} or {"all"}.
    Empty = not a status question (falls through to the normal path)."""
    cleaned = " ".join(_MENTION.sub(" ", text or "").lower().replace("?", " ? ").split())
    if not cleaned or len(cleaned) > MAX_QUESTION_CHARS:
        return set()
    if _HOWTO.search(cleaned):
        return set()
    flat = cleaned.replace(" ?", "?").strip()
    if len(flat) <= 60 and _ALL.match(flat):
        return {"all"}
    if not _STATUS.search(cleaned):
        return set()
    out = set()
    if _PSN.search(cleaned):
        out.add("psn")
    if _STEAM.search(cleaned):
        out.add("steam")
    if _XBOX.search(cleaned):
        out.add("xbox")
    if _EA.search(cleaned):
        out.add("ea")
    if _ROCKSTAR.search(cleaned):
        out.add("rockstar")
    return out


# ---- lookups --------------------------------------------------------------
def _http_get(url: str, limit: int = 262144) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.status, r.read(limit)


@dataclass
class Result:
    state: str  # "up" | "issues" | "error"
    detail: list[str] = field(default_factory=list)
    checked_at: float = 0.0


def _issue_names(node: dict, name_key: str) -> list[str]:
    return [str(node.get(name_key) or "a service")] if node.get("status") else []


def parse_psn(data: dict) -> Result:
    """US PlayStation status JSON: any non-empty status list at region/country/service/resource level is an incident."""
    country = next((c for c in data.get("countries", []) if c.get("countryCode") == "US"), None)
    if country is None:
        raise ValueError("no US block")
    issues: list[str] = []
    if data.get("status") or country.get("status"):
        issues.append("PlayStation Network")
    for svc in country.get("services", []):
        hit = bool(svc.get("status")) or any(r.get("status") for r in svc.get("resources", []))
        if not hit:
            continue
        name = svc.get("serviceName") or svc.get("serviceId") or "a service"
        bad = [str(r.get("resourceName")) for r in svc.get("resources", []) if r.get("status") and r.get("resourceName")]
        issues.append(name + (" (" + ", ".join(bad[:3]) + ")" if bad else ""))
    return Result("issues" if issues else "up", issues)


def check_psn(get=None) -> Result:
    get = get or _http_get
    last = None
    for _ in range(2):
        try:
            status, body = get(PSN_URL)
            if status != 200:
                raise ValueError(f"http {status}")
            return parse_psn(json.loads(body.decode("utf-8", "replace")))
        except Exception as exc:  # network, JSON or schema problem: say so, never "up"
            last = exc
    return Result("error", [type(last).__name__])


def _steam_one(kind: str, url: str, get) -> bool:
    for _ in range(2):
        try:
            status, body = get(url)
            if not 200 <= status < 400:
                continue
            if kind == "api":
                if "servertime" in json.loads(body.decode("utf-8", "replace")):
                    return True
                continue
            if kind == "cm":
                resp = json.loads(body.decode("utf-8", "replace")).get("response", {})
                if resp.get("success") and resp.get("serverlist"):
                    return True
                continue
            return True
        except Exception:
            continue
    return False


def check_steam(get=None) -> Result:
    get = get or _http_get
    failed = [name for name, url, kind in STEAM_CHECKS if not _steam_one(kind, url, get)]
    if not failed:
        return Result("up")
    if len(failed) == len(STEAM_CHECKS):
        return Result("error", failed)
    return Result("issues", failed)


def _get_text(url: str, get) -> str:
    last = None
    for _ in range(2):
        try:
            status, body = get(url)
            if status != 200:
                raise ValueError(f"http {status}")
            return body.decode("utf-8", "replace")
        except Exception as exc:
            last = exc
    raise last


def parse_xbox(xml_text: str) -> Result:
    """Xbox status XML: Status/Overall/State and each Category's Status/Name. "None" means no incident."""
    root = ET.fromstring(xml_text)
    overall = root.findtext("Status/Overall/State")
    if overall is None:
        raise ValueError("no overall state")
    issues = []
    for cat in list(root.findall("CoreServices/Category")) + list(root.findall("Titles/Category")):
        state = cat.findtext("Status/Name")
        if state is None:
            raise ValueError("category without status")
        if state.strip() != "None":
            issues.append(cat.findtext("Name") or "a service")
    if overall.strip() != "None" and not issues:
        issues.append("Xbox services")
    return Result("issues" if issues else "up", issues)


def check_xbox(get=None) -> Result:
    get = get or _http_get
    try:
        return parse_xbox(_get_text(XBOX_URL, get))
    except Exception as exc:
        return Result("error", [type(exc).__name__])


def parse_ea(data: dict) -> Result:
    """EA server-status JSON: {"response": {"battlefield-6": "Online", ...}}. Anything but "Online" is a problem."""
    resp = data.get("response")
    if not isinstance(resp, dict) or not resp:
        raise ValueError("no response block")
    issues, found = [], 0
    for key, label in EA_TITLES:
        val = resp.get(key)
        if val is None:
            issues.append(f"{label} (no status reported)")
            continue
        found += 1
        if str(val) != "Online":
            issues.append(f"{label} ({val})")
    if found == 0:
        raise ValueError("none of the tracked titles present")
    return Result("issues" if issues else "up", issues)


def check_ea(get=None) -> Result:
    get = get or _http_get
    try:
        return parse_ea(json.loads(_get_text(EA_URL, get)))
    except Exception as exc:
        return Result("error", [type(exc).__name__])


class Cache:
    def __init__(self, ttl: float = CACHE_SECONDS, clock=time.time):
        self.ttl, self.clock = ttl, clock
        self.items: dict[str, Result] = {}
        self.lock = threading.Lock()

    def get(self, key: str, fn) -> Result:
        with self.lock:
            hit = self.items.get(key)
            if hit and self.clock() - hit.checked_at < self.ttl:
                return hit
            res = fn()
            res.checked_at = self.clock()
            self.items[key] = res
            return res


CACHE = Cache()


# ---- wording --------------------------------------------------------------
def _join(items: list[str]) -> str:
    items = items[:3]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def psn_text(res: Result) -> str:
    if res.state == "up":
        return f"PSN looks up right now, no reported issues on PlayStation's status page. <{PSN_PAGE}>"
    if res.state == "issues":
        return f"PlayStation is reporting issues right now: {_join(res.detail)}. Details: <{PSN_PAGE}>"
    return f"Couldn't reach the PSN status page right now, so I can't say if it's up. Try {PSN_PAGE}."


def steam_text(res: Result) -> str:
    if res.state == "up":
        return ("Steam looks up right now: the store, community, Web API and login servers are all responding "
                "(there's no official Steam status feed, so this is a reachability check).")
    if res.state == "issues":
        return (f"Steam looks shaky: {_join(res.detail)} not responding right now while the rest of Steam is. "
                "(Reachability check, since there's no official Steam status feed.)")
    return ("Couldn't reach Steam's store, community or API from here right now, so I can't tell if it's down "
            "or just my connection.")


def xbox_text(res: Result) -> str:
    if res.state == "up":
        return f"Xbox Live looks up right now, no reported issues on Xbox's status page. <{XBOX_PAGE}>"
    if res.state == "issues":
        return f"Xbox is reporting issues right now: {_join(res.detail)}. Details: <{XBOX_PAGE}>"
    return f"Couldn't reach Xbox's status data right now, so I can't say if it's up. Try <{XBOX_PAGE}>."


def ea_text(res: Result) -> str:
    if res.state == "up":
        return ("EA's online services look up right now: Battlefield 6, Battlefield 2042, Apex and the EA app "
                f"all show Online on EA's server status page. <{EA_PAGE}>")
    if res.state == "issues":
        return f"EA is reporting problems right now: {_join(res.detail)}. Details: <{EA_PAGE}>"
    return f"Couldn't reach EA's server status page right now, so I can't say if it's up. Try <{EA_PAGE}>."


def rockstar_text(link: bool = True) -> str:
    # No lookup on purpose: Rockstar's status page does not answer this box's requests, so we
    # never claim up or down. Point at the official page instead.
    if not link:
        return "Can't check Rockstar's live status from here, so no read on GTA Online or Red Dead Online."
    return ("Can't check Rockstar's live status from here (their status page doesn't answer my lookups), "
            f"so check it directly: <{ROCKSTAR_PAGE}>")


CHECKS = {"psn": check_psn, "steam": check_steam, "xbox": check_xbox, "ea": check_ea}
TEXTS = {"psn": psn_text, "steam": steam_text, "xbox": xbox_text, "ea": ea_text}
ORDER = ["psn", "steam", "xbox", "ea"]
_LINK = re.compile(r"\s*(?:Details: |Try )?<https?://[^>]+>")


def _issue_summary(key: str, res: Result) -> str:
    label = SERVICE_LABELS[key]
    return f"{label} ({_join(res.detail)})" if res.detail else label


def all_text(results: dict[str, Result]) -> str:
    problems = [_issue_summary(k, results[k]) for k in ORDER if results[k].state == "issues"]
    failed = [SERVICE_LABELS[k] for k in ORDER if results[k].state == "error"]
    if not problems and not failed:
        names = ", ".join(SERVICE_LABELS[k] for k in ORDER)
        return f"All checked services ({names}) look up right now."
    parts = []
    if problems:
        parts.append("Problems reported: " + "; ".join(problems) + ".")
    if failed:
        parts.append("Couldn't check: " + ", ".join(failed) + ".")
    ok = [SERVICE_LABELS[k] for k in ORDER if results[k].state == "up"]
    if ok:
        parts.append(f"{', '.join(ok)} look up.")
    return " ".join(parts)


def answer(services: set[str], cache: Cache | None = None, **overrides) -> str:
    """overrides: psn=/steam=/xbox=/ea= zero-arg callables returning Result (tests)."""
    cache = cache or CACHE
    if "all" in services:
        def one(k):
            return k, cache.get(k, overrides.get(k) or CHECKS[k])
        with ThreadPoolExecutor(max_workers=4) as pool:
            return all_text(dict(pool.map(one, ORDER)))
    parts = []
    for key in ORDER:
        if key in services:
            parts.append(TEXTS[key](cache.get(key, overrides.get(key) or CHECKS[key])))
    if "rockstar" in services:
        parts.append(rockstar_text(link=not parts))
    # At most one link per reply: only the first service line keeps its link.
    out = [line if i == 0 else _LINK.sub("", line) for i, line in enumerate(parts)]
    return "\n".join(out)


# ---- listener glue --------------------------------------------------------
def handle(incoming, store, guard, *, paused: bool = False, cache: Cache | None = None, **overrides):
    """None if this is not a direct-mention status question (fall through to the normal path).
    Otherwise (outcome, reply_text_or_None). Applies abuse_guard exactly like a normal question."""
    if not getattr(incoming, "mentions_bot", False) or incoming.from_bot or incoming.from_webhook:
        return None
    if not incoming.guild_id or paused:
        return None
    services = detect(incoming.text)
    if not services:
        return None
    if store.seen(incoming.message_id):
        return "duplicate", None
    if guard is not None:
        kind = guard.precheck(incoming)
        if kind:
            store.record(incoming, "status", "guard_" + kind)
            text = guard.notice_text(kind) if guard.notice_allowed(incoming.author_id, kind) else None
            return "guard_" + kind, text
    store.record(incoming, "status", "status_check")
    return "status_check", answer(services, cache, **overrides)
