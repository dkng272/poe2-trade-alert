#!/usr/bin/env python3
"""PoE2 trade alert: watch pre-filled trade searches, alert on cheap / new listings.

Usage:
  python3 poe2_alert.py                 # run forever + dashboard at http://127.0.0.1:8765
  python3 poe2_alert.py --once          # one pass over every watch, then exit
  python3 poe2_alert.py decode <url>    # print the filter JSON hidden in a trade URL
  python3 poe2_alert.py test-notify     # fire a test notification
"""
import sys

if sys.version_info < (3, 11):
    sys.exit("PoE2 trade alert needs Python 3.11 or newer: https://www.python.org/downloads/")
import argparse, base64, gzip, json, os, re, shutil, sqlite3, subprocess, threading, time, tomllib, urllib.error, urllib.parse, urllib.request, webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone
from pathlib import Path

API = "https://www.pathofexile.com/api/trade2"
SITE = "https://www.pathofexile.com/trade2/search/poe2"
UA = "poe2-trade-alert/0.2 (personal price watcher)"  # `contact` in the config is appended
HERE = Path(__file__).resolve().parent
TOP_N = 10  # listings fetched per poll (one fetch call = max 10)
BASE = "chaos"  # pricing currency, overridable via `base_currency` in the config
UNIT = {"chaos": "c", "exalted": "ex", "divine": "div"}


def num(v):
    return f"{v:,.0f}" if v >= 100 else f"{v:.3g}"


def unit():
    return UNIT.get(BASE, BASE)


# ---------------------------------------------------------------- rate limiting
class Limiter:
    """Paces requests per GGG policy. Learns rules from X-Rate-Limit-Ip headers;
    spaces calls evenly at the strictest sustained rate (incl. the 6h window) + headroom."""
    DEFAULT = {  # max:period seconds — observed Dec 2026
        "search": [(5, 10), (15, 60), (30, 300), (600, 21600)],
        "fetch": [(12, 4), (16, 12), (50, 300), (1000, 21600)],
    }

    def __init__(self, headroom=1.15):
        self.rules = {k: list(v) for k, v in self.DEFAULT.items()}
        self.last = {}
        self.hist = {k: deque(maxlen=2000) for k in self.rules}
        self.headroom = headroom

    def spacing(self, policy):
        return max(per / mx for mx, per in self.rules[policy]) * self.headroom

    def wait(self, policy):
        now = time.time()
        gap = self.last.get(policy, 0) + self.spacing(policy) - now
        # hard window check (guards bursts after restarts)
        for mx, per in self.rules[policy]:
            recent = [t for t in self.hist[policy] if t > now - per]
            if len(recent) >= mx - 1:
                gap = max(gap, recent[-(mx - 1)] + per - now)
        if gap > 0:
            time.sleep(gap)
        self.last[policy] = time.time()
        self.hist[policy].append(self.last[policy])

    def learn(self, policy, headers):
        rules = headers.get("X-Rate-Limit-Ip")
        if rules:
            self.rules[policy] = [(int(r.split(":")[0]), int(r.split(":")[1])) for r in rules.split(",")]
        state = headers.get("X-Rate-Limit-Ip-State")
        if state:  # server says we are closer to a limit than we think (other tools / browser)
            now = time.time()
            for (mx, per), s in sorted(zip(self.rules[policy], state.split(",")), key=lambda x: x[0][1]):
                hits = int(s.split(":")[0])
                local = sum(t > now - per for t in self.hist[policy])
                # back-date the missing hits to mid-window so they only count toward this and longer windows
                self.hist[policy].extend([now - per / 2] * max(0, hits - local))
            self.hist[policy] = deque(sorted(self.hist[policy]), maxlen=2000)


LIMITER = Limiter()


def http(policy, url, body=None, cookie=None):
    for attempt in range(5):
        LIMITER.wait(policy)
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                     headers={"User-Agent": UA, "Content-Type": "application/json",
                                              **({"Cookie": f"POESESSID={cookie}"} if cookie else {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                LIMITER.learn(policy, r.headers)
                return json.load(r)
        except urllib.error.HTTPError as e:
            LIMITER.learn(policy, e.headers)
            if e.code == 429:
                wait = int(e.headers.get("Retry-After", 60))
                log(f"!! rate limited ({policy}) — sleeping {wait}s")
                time.sleep(wait + 1)
                continue
            body = e.read().decode(errors="replace")
            if body.lstrip().startswith("<"):  # an HTML page from the site's bot protection, not an API error
                raise RuntimeError(f"the trade site refused the request for now (HTTP {e.code}); it will retry on the next check") from None
            raise RuntimeError(f"{e.code} {body[:300]}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            log(f"!! network error {e} — retry in 30s")
            time.sleep(30)
    raise RuntimeError("gave up after retries")


# ---------------------------------------------------------------- currency rates
class Rates:
    """Value per currency unit in BASE currency (chaos by default), from poe.ninja (refreshed hourly)."""

    def __init__(self, league, overrides):
        self.league, self.overrides, self.ex, self.ts = league, overrides, {BASE: 1.0}, 0

    def refresh(self):
        if time.time() - self.ts < 3600:
            return
        try:
            url = ("https://poe.ninja/poe2/api/economy/exchange/current/overview?type=Currency&league="
                   + urllib.parse.quote(self.league))
            d = json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20))
            div = {l["id"]: l["primaryValue"] for l in d["lines"]}  # value in divines
            self.ex = {k: v / div[BASE] for k, v in div.items()}
            log("rates: " + ", ".join(f"1 {k} = {num(self.ex[k])} {unit()}" for k in ("divine", "exalted", "chaos") if k != BASE))
        except Exception as e:  # keep previous / overrides
            log(f"!! rate refresh failed ({e}); using last known + overrides")
        self.ex.update(self.overrides)
        self.ts = time.time()

    def to_base(self, price):
        if not price or price.get("amount") is None:
            return None
        r = self.ex.get(price["currency"])
        return price["amount"] * r if r else None



# ---------------------------------------------------------------- poe.ninja unique history (backfill)
class Ninja:
    """Daily poe.ninja price history for uniques (stash-listing based, value in divines)."""
    TYPES = ["UniqueWeapons", "UniqueArmours", "UniqueAccessories", "UniqueFlasks", "UniqueCharms",
             "UniqueJewels", "UniqueTablets"]
    BASE_URL = "https://poe.ninja/poe2/api/economy/stash/current/item"

    def __init__(self):
        self.lock = threading.Lock()
        self.over, self.hist, self.slugs = {}, {}, {}  # league -> (ts, lines) ; (league,type,id) -> (ts, pts)

    @staticmethod
    def get(url):
        return json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20))

    def lines(self, league):
        with self.lock:
            ts, lines = self.over.get(league, (0, None))
            if time.time() - ts > 3600:
                lines = []
                for t in self.TYPES:
                    try:
                        d = self.get(f"{self.BASE_URL}/overview?type={t}&league={urllib.parse.quote(league)}")
                        lines += [{**l, "_type": t} for l in d.get("lines", [])]
                    except Exception as e:
                        log(f"!! poe.ninja {t}: {e}")
                if not self.slugs:
                    try:
                        idx = self.get("https://poe.ninja/poe2/api/data/index-state")
                        self.slugs = {l["name"]: l["url"] for k in ("economyLeagues", "oldEconomyLeagues") for l in idx[k]}
                    except Exception:
                        pass
                self.over[league] = (time.time(), lines)
            return lines

    def lookup(self, league, query):
        """Match a trade query (unique name + base type) to a poe.ninja line; prefers the uncorrupted variant."""
        name, base = query.get("name"), query.get("type")
        if not (name and base):
            return None
        m = [l for l in self.lines(league) if l.get("name") == name and l.get("baseType") == base]
        m.sort(key=lambda l: (l.get("corrupted", False), -(l.get("listingCount") or 0)))
        if not m:
            return None
        l = m[0]
        key = (league, l["_type"], l["id"])
        ts, pts = self.hist.get(key, (0, None))
        if time.time() - ts > 3600:
            try:
                pts = self.get(f"{self.BASE_URL}/history?type={l['_type']}&id={l['id']}&league={urllib.parse.quote(league)}")
                self.hist[key] = (time.time(), pts)
            except Exception as e:
                log(f"!! poe.ninja history: {e}")
                pts = pts or []
        kebab = "".join("-" + c.lower() if c.isupper() else c for c in l["_type"]).lstrip("-")
        slug = self.slugs.get(league)
        return {"item": l.get("itemId"), "value_div": l.get("primaryValue"), "listings": l.get("listingCount"),
                "corrupted": l.get("corrupted", False), "points": pts,
                "url": f"https://poe.ninja/poe2/economy/{slug}/{kebab}/{l['detailsId']}" if slug else None}


NINJA = Ninja()
_UNIQUES = {"ts": 0, "items": []}


def trade_uniques():
    """All unique items (name + base) from the trade site's item data, cached for a day."""
    if time.time() - _UNIQUES["ts"] > 86400:
        d = json.load(urllib.request.urlopen(urllib.request.Request(f"{API}/data/items", headers={"User-Agent": UA}), timeout=20))
        _UNIQUES["items"] = [{"name": e["name"], "type": e["type"], "cat": c["id"]}
                             for c in d["result"] for e in c["entries"] if e.get("flags", {}).get("unique")]
        _UNIQUES["ts"] = time.time()
    return _UNIQUES["items"]


# ---------------------------------------------------------------- stat (mod line) filters
_STATS = {"ts": 0, "list": [], "idx": {}, "by_id": {}}


def _stat_norm(t):
    t = t.lower().replace("+", "")
    t = re.sub(r"-#", "#", t)
    t = re.sub(r"\s*\((local|global)\)\s*$", "", t)
    return re.sub(r"\s+", " ", t).strip()


def trade_stats():
    """The trade site's stat list (id, text, type), cached for a day, with a lookup by normalised text."""
    if time.time() - _STATS["ts"] > 86400:
        d = json.load(urllib.request.urlopen(urllib.request.Request(f"{API}/data/stats", headers={"User-Agent": UA}), timeout=30))
        lst = [{"id": e["id"], "text": e["text"], "type": e["type"]} for c in d["result"] for e in c["entries"]]
        idx = {}
        for e in lst:
            idx.setdefault((e["type"], _stat_norm(e["text"])), []).append(e)
        _STATS.update(ts=time.time(), list=lst, idx=idx, by_id={e["id"]: e for e in lst})
    return _STATS


def search_stats(q, limit=30):
    toks = q.lower().split()
    order = {"pseudo": 0, "explicit": 1, "implicit": 2, "rune": 3, "desecrated": 4, "fractured": 5, "crafted": 6, "enchant": 7}
    hits = [e for e in trade_stats()["list"] if all(t in e["text"].lower() for t in toks)]
    hits.sort(key=lambda e: (order.get(e["type"], 9), len(e["text"])))
    return hits[:limit]


def _clean_mod(t):
    t = re.sub(r"\[([^|\]]+)\|([^\]]+)\]", r"\2", t)
    return re.sub(r"\[([^\]]+)\]", r"\1", t)


def item_stats(item):
    """What the trade tooltip shows: properties, requirements, granted skills and every mod line with its roll range."""
    vals = lambda p: ", ".join(v[0] for v in p.get("values", []))
    # the trade site's own totals (`extended`) assume 20% quality: the "Energy Shield: 428" under a listing
    ext, key = item.get("extended", {}), {"Energy Shield": "es", "Armour": "ar", "Evasion Rating": "ev"}
    ext = ext if isinstance(ext, dict) else {}  # gem listings send `extended` as a list
    props = [{"name": _clean_mod(p["name"]), "value": vals(p), "max": ext.get(key.get(_clean_mod(p["name"])))}
             for p in item.get("properties", []) if p.get("values")]
    reqs = [f'{_clean_mod(p["name"])} {vals(p)}' for p in item.get("requirements", [])]
    skills = [{"text": _clean_mod(v[0]), "stat": (g.get("hash") or "").removeprefix("stat.")}
              for g in item.get("grantedSkills", []) for v in g.get("values", [])]
    mods = []
    for key, kind in (("enchantMods", "enchant"), ("implicitMods", "implicit"), ("runeMods", "rune"), ("fracturedMods", "fractured"),
                      ("explicitMods", "explicit"), ("desecratedMods", "desecrated"), ("craftedMods", "crafted")):
        for m in item.get(key) or []:
            if isinstance(m, str):
                mods.append({"kind": kind, "text": _clean_mod(m), "stat": None, "range": None})
                continue
            mags = [g for x in m.get("mods", []) for g in x.get("magnitudes", [])]
            rng = ", ".join(f'{g["min"]}–{g["max"]}' for g in mags if g.get("min") != g.get("max")) or None
            mods.append({"kind": kind, "text": _clean_mod(m.get("description", "")), "stat": (m.get("hash") or "").removeprefix("stat."), "range": rng})
    return {"props": props, "reqs": reqs, "skills": skills, "mods": mods, "unid": not item.get("identified", True),
            "class": next((_clean_mod(p["name"]) for p in item.get("properties", []) if not p.get("values")), None)}


def unique_mods(league, name, base):
    """A unique's mod lines from poe.ninja, each matched to a trade stat id with its roll range."""
    lines = [l for l in NINJA.lines(league) if l.get("name") == name and l.get("baseType") == base]
    if not lines:
        return []
    lines.sort(key=lambda l: l.get("corrupted", False))
    l, st = lines[0], trade_stats()
    local = l["_type"] in ("UniqueArmours", "UniqueWeapons")
    out = []
    for key, kind in (("grantedSkillModifiers", "skill"), ("implicitModifiers", "implicit"), ("explicitModifiers", "explicit")):
        for m in l.get(key, []):
            text = _clean_mod(m["text"])
            if kind == "skill" and not text.startswith("Grants Skill"):  # poe.ninja drops the prefix the trade site uses
                text = f"Grants Skill: {text}"
            ranged = re.sub(r"\(-?\d+(?:\.\d+)?--?\d+(?:\.\d+)?\)", "#", text)
            stat = None
            for pat in (re.sub(r"\d+(?:\.\d+)?", "#", ranged), ranged):
                c = st["idx"].get((kind, _stat_norm(pat)))
                if c:
                    loc = [e for e in c if e["text"].endswith("(Local)")]
                    glob = [e for e in c if not e["text"].endswith("(Local)")]
                    stat = (loc or glob)[0] if local else (glob or loc)[0]
                    break
            rng = [(float(a), float(b)) for a, b in re.findall(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)", text)]
            lo = sum(a for a, _ in rng) / len(rng) if rng else None  # "Adds (a-b) to (c-d)": the trade value is the average
            hi = sum(b for _, b in rng) / len(rng) if rng else None
            out.append({"text": text, "kind": kind, "stat": stat and stat["id"], "lo": lo, "hi": hi})
    return out


# ---------------------------------------------------------------- query helpers
def encode_query(q):
    """Inverse of parse_url: the trade site's search id is just the query JSON, gzipped and base64url-encoded."""
    raw = json.dumps(q, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(gzip.compress(raw, mtime=0)).decode().rstrip("=")


def listing_link(league, query, account):
    """A trade link showing only this seller's matching items, so the listing is on top with its Travel to Hideout button."""
    q = json.loads(json.dumps(query))
    q.setdefault("filters", {}).setdefault("trade_filters", {}).setdefault("filters", {})["account"] = {"input": account}
    return f"{SITE}/{urllib.parse.quote(league)}/{encode_query(q)}"


def parse_url(url):
    """trade2 URL -> (league, query dict). The search id is gzip+base64 of the query JSON."""
    parts = urllib.parse.urlparse(url.strip()).path.strip("/").split("/")
    if "poe2" not in parts or len(parts) < parts.index("poe2") + 3:
        raise ValueError("not a pathofexile.com/trade2/search/poe2/<league>/<id> URL")
    i = parts.index("poe2")
    league, sid = urllib.parse.unquote(parts[i + 1]), parts[i + 2]
    try:
        q = json.loads(gzip.decompress(base64.urlsafe_b64decode(sid + "=" * (-len(sid) % 4))))
    except Exception:
        raise ValueError(f"can't decode search id '{sid[:20]}…' — open the URL, hit Search again so the site "
                         f"issues a new (long) id, or paste the filter JSON as `query` instead") from None
    return league, q


def build_watch(w, cfg):
    league = w.get("league", cfg.get("league"))
    if "url" in w:
        url_league, q = parse_url(w["url"])
        league = w.get("league", url_league)
    else:
        q = json.loads(w["query"]) if isinstance(w["query"], str) else w["query"]
    q = q.get("query", q)
    if w.get("status"):
        q["status"] = {"option": w["status"]}
    q.setdefault("status", {"option": cfg.get("status", "online")})
    return {**w, "league": league, "query": q}


def item_name(item):
    n = " ".join(x for x in (item.get("name"), item.get("typeLine")) if x)
    return n + ("" if item.get("identified", True) else " (unid)")


# ---------------------------------------------------------------- notify
ALERTS = deque(maxlen=200)  # feed for the UI
ALERT_SEQ = [0]


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


WIN_TOAST = r"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $x.GetElementsByTagName('text')
$t.Item(0).AppendChild($x.CreateTextNode($env:PT_TITLE)) > $null
$t.Item(1).AppendChild($x.CreateTextNode($env:PT_BODY)) > $null
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""


def desktop_notify(title, body, sound="Glass"):
    """Pop-up on macOS (osascript), Windows 10/11 (PowerShell toast) or Linux (notify-send). Never blocks the loop."""
    try:
        if sys.platform == "darwin":
            esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.Popen(["osascript", "-e", f'display notification "{esc(body)}" with title "{esc(title)}" sound name "{sound}"'])
        elif sys.platform == "win32":
            subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", WIN_TOAST],
                             env={**os.environ, "PT_TITLE": title, "PT_BODY": body}, creationflags=0x08000000)
        elif shutil.which("notify-send"):
            subprocess.Popen(["notify-send", title, body])
    except Exception as e:
        log(f"!! desktop notification failed: {e}")


def notify(cfg, title, body, link=None, watch=None, kind="info"):
    log(f"🔔 {title} — {body}")
    if link:
        print(f"         {link}")
    ALERT_SEQ[0] += 1
    ALERTS.appendleft({"seq": ALERT_SEQ[0], "ts": datetime.now().isoformat(timespec="seconds"), "title": title,
                       "body": body, "link": link, "watch": watch, "kind": kind})
    if cfg.get("desktop_notify", cfg.get("mac_notify", True)):
        desktop_notify(title, body, cfg.get("sound", "Glass"))
    if hook := cfg.get("discord_webhook"):
        content = f"**{title}**\n{body}" + (f"\n<{link}>" if link else "")
        try:
            urllib.request.urlopen(urllib.request.Request(hook, data=json.dumps({"content": content[:1900]}).encode(),
                                                          headers={"User-Agent": UA, "Content-Type": "application/json"}), timeout=15)
        except Exception as e:
            log(f"!! discord failed: {e}")


# ---------------------------------------------------------------- core
def fmt_price(p, v):
    if not p:
        return "no price"
    s = f"{p['amount']:g} {p['currency']}"
    return s if p["currency"] == BASE or v is None else f"{s} (≈{num(v)} {unit()})"


def age(ts):
    m = (datetime.now(timezone.utc) - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds() / 60
    return f"{m:.0f}m" if m < 120 else f"{m / 60:.0f}h" if m < 2880 else f"{m / 1440:.0f}d"


def level(w, v, prev_floor):
    below, near_pct, near_floor_pct = w.get("below"), w.get("near_pct") or 0, w.get("near_floor_pct")
    if v is None:
        return None
    if below is not None and v <= below:
        return "BELOW TARGET"
    if below is not None and near_pct and v <= below * (1 + near_pct / 100):
        return "NEAR TARGET"
    if near_floor_pct and prev_floor and v <= prev_floor * (1 + near_floor_pct / 100):
        return "AT FLOOR"
    return None


def poll(w, cfg, rates, state, cache):
    """One search+fetch for a watch. Fires alerts, returns a view dict for the UI."""
    rates.refresh()
    league = w["league"]
    res = http("search", f"{API}/search/poe2/{urllib.parse.quote(league)}",
               {"query": w["query"], "sort": {"price": "asc"}}, cfg.get("poesessid"))
    link = f"{SITE}/{urllib.parse.quote(league)}/{res['id']}"
    view = {"link": link, "total": res.get("total", 0), "listings": [], "floor": None}
    ids = res["result"][:TOP_N]
    if not ids:
        log(f"[{w['name']}] no listings")
        return view
    if cache.get(w["name"], {}).get("ids") == ids:  # nothing moved -> skip fetch (saves budget)
        listings = cache[w["name"]]["listings"]
    else:
        data = http("fetch", f"{API}/fetch/{','.join(ids)}?query={res['id']}&realm=poe2", cookie=cfg.get("poesessid"))
        listings = [r for r in data["result"] if r]
        cache[w["name"]] = {"ids": ids, "listings": listings}

    st = state.setdefault(w["name"], {})
    if st.get("unit", BASE) != BASE:  # base currency changed -> stored prices are stale
        st.clear()
    st["unit"] = BASE
    first = "seen" not in st
    seen, prev_floor = st.get("seen", {}), st.get("floor")
    below, drop_pct = w.get("below"), w.get("floor_drop_pct")

    rows = [(r["id"], rates.to_base(r["listing"].get("price")), r["listing"].get("price"), r["item"], r["listing"])
            for r in listings]
    # the trade site orders by its own exalted conversion; re-sort by our rates so the cheapest really comes first
    rows.sort(key=lambda r: (r[1] is None, r[1] or 0))
    floor = rows[0][1] if rows else None
    n_under = sum(1 for _, v, *_ in rows if below is not None and v is not None and v <= below)
    log(f"[{w['name']}] {res['total']} listed · floor {fmt_price(rows[0][2], rows[0][1])}"
        + (f" · {n_under} ≤ {below:g} {unit()}" if below is not None else ""))

    hits = []
    for iid, v, p, item, lst in rows:
        old = seen.get(iid)
        lvl = level(w, v, prev_floor)
        buy = listing_link(league, w["query"], lst["account"]["name"])
        view["listings"].append({"id": iid, "name": item_name(item), "price": fmt_price(p, v), "value": v, "raw": p, "buy": buy,
                                 "account": lst["account"]["name"], "age": age(lst["indexed"]),
                                 "level": lvl, "new": old is None and not first,
                                 "ilvl": item.get("ilvl"), "corrupted": item.get("corrupted", False), "stats": item_stats(item)})
        if v is None:
            continue
        seen[iid] = v
        if not (old is None or v < old * 0.999) or not lvl:  # only new listings or price cuts
            continue
        if first and lvl != "BELOW TARGET":  # first look: only real targets, not "near" noise
            continue
        line = (f"{item_name(item)} for {fmt_price(p, v)}, {lst['account']['name']}, listed {age(lst['indexed'])} ago"
                + ("" if old is None else f", cut from {num(old)} {unit()}"))
        hits.append((lvl, v, line, buy))

    if hits:  # one notification per poll: cheapest hit + count
        hits.sort(key=lambda h: h[1])
        for lvl, _, line, _ in hits[1:]:
            log(f"   {lvl:<12} {line}")
        lvl, _, line, buy = hits[0]
        more = f" (and {len(hits) - 1} more)" if len(hits) > 1 else ""
        label = {"BELOW TARGET": "under target", "NEAR TARGET": "near target", "AT FLOOR": "at the floor"}[lvl]
        notify(cfg, f"{w['name']} {label}{more}", line, buy, w["name"],
               "buy" if lvl == "BELOW TARGET" else "near")

    if drop_pct and prev_floor and floor and floor <= prev_floor * (1 - drop_pct / 100):
        notify(cfg, f"{w['name']} price drop",
               f"Cheapest went from {num(prev_floor)} to {num(floor)} {unit()} ({floor / prev_floor - 1:+.0%})",
               link=link, watch=w["name"], kind="drop")

    st["seen"] = dict(list(seen.items())[-500:])
    st["floor"] = floor
    st["updated"] = datetime.now().isoformat(timespec="seconds")
    view["floor"] = floor
    return view


# ---------------------------------------------------------------- watcher (loop + config edits)
WATCH_KEYS = ["name", "url", "query", "league", "status", "below", "near_pct", "near_floor_pct",
              "floor_drop_pct", "every", "enabled"]


def toml_val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return f"{v:g}"
    return json.dumps(v, ensure_ascii=False)  # JSON string escapes are valid TOML basic strings


class Watcher:
    def __init__(self, cfg_path):
        self.cfg_path = Path(cfg_path)
        self.state_path = self.cfg_path.with_suffix(".state.json")
        self.state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.cache, self.views, self.due, self.errors = {}, {}, {}, {}
        self.db = sqlite3.connect(self.cfg_path.with_suffix(".history.db"), check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS history (watch TEXT, ts REAL, floor REAL, total INT, unit TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS ix_hist ON history (watch, ts)")
        self.load()
        self.rates = Rates(self.cfg.get("league", "Standard"), self.cfg.get("rate_overrides", {}))

    def load(self):
        global BASE
        with self.lock:
            self.cfg = tomllib.loads(self.cfg_path.read_text(encoding="utf-8"))
            BASE = self.cfg.get("base_currency", BASE)
            if c := self.cfg.get("contact", "").strip():
                global UA
                UA = f"poe2-trade-alert/0.2 (contact: {c})"
            self.raw = self.cfg.get("watch", [])
            self.watches = []
            for w in self.raw:
                try:
                    self.watches.append(build_watch(w, self.cfg))
                except Exception as e:
                    self.errors[w["name"]] = str(e)
            for w in self.watches:
                self.due.setdefault(w["name"], 0.0)

    def save(self):
        """Rewrite the [[watch]] blocks; everything above the first one (global settings) is kept."""
        text = self.cfg_path.read_text(encoding="utf-8")
        m = re.search(r"^\[\[watch\]\]", text, re.M)
        head = text[:m.start()] if m else text.rstrip() + "\n\n"
        blocks = ["[[watch]]\n" + "".join(f"{k} = {toml_val(w[k])}\n" for k in WATCH_KEYS if w.get(k) not in (None, ""))
                  for w in self.raw]
        self.cfg_path.write_text(head + "\n".join(blocks), encoding="utf-8")
        self.load()
        self.wake.set()

    def upsert(self, w, old_name=None):
        w = {k: v for k, v in w.items() if k in WATCH_KEYS and v not in (None, "")}
        if not w.get("name") or not (w.get("url") or w.get("query")):
            raise ValueError("name and url are required")
        build_watch(w, self.cfg)  # validate before writing
        with self.lock:
            names = [x["name"] for x in self.raw]
            if w["name"] in names and w["name"] != old_name:
                raise ValueError(f"You already have a watch called \"{w['name']}\". Give this one a different name.")
            key = old_name or w["name"]
            if key in [x["name"] for x in self.raw]:
                self.raw = [w if x["name"] == key else x for x in self.raw]
            else:
                self.raw.append(w)
            if old_name and old_name != w["name"]:
                self.db.execute("UPDATE history SET watch=? WHERE watch=?", (w["name"], old_name))
                self.db.commit()
                self.views.pop(old_name, None)
                self.due.pop(old_name, None)
            self.due[w["name"]] = 0.0
            self.save()

    def remove(self, name):
        with self.lock:
            self.raw = [x for x in self.raw if x["name"] != name]
            for d in (self.views, self.due, self.errors, self.state):
                d.pop(name, None)
            self.save()

    def set_base(self, new):
        """Switch the pricing currency and convert everything stored in the old one (targets, state, history)."""
        global BASE
        if new not in UNIT:
            raise ValueError(f"currency must be one of {', '.join(UNIT)}")
        if new == BASE:
            return
        with self.lock:
            self.rates.refresh()
            per = self.rates.ex.get(new)  # value of one `new` in the old base
            if not per:
                raise ValueError(f"no exchange rate for {new} yet; try again in a minute")
            f, old = 1 / per, BASE
            sig = lambda v: float(f"{v * f:.3g}")
            for w in self.raw:
                if w.get("below") is not None:
                    w["below"] = sig(w["below"])
            for st in self.state.values():
                if st.get("unit", old) == old:
                    st["seen"] = {k: v * f for k, v in st.get("seen", {}).items()}
                    st["floor"] = st["floor"] * f if st.get("floor") is not None else None
                    st["unit"] = new
            self.db.execute("UPDATE history SET floor = floor * ?, unit = ? WHERE unit = ?", (f, new, old))
            self.db.commit()
            self.rates.ex = {k: v * f for k, v in self.rates.ex.items()}
            BASE = new
            for v in self.views.values():
                v["floor"] = v["floor"] * f if v.get("floor") is not None else None
                for l in v.get("listings", []):
                    if l.get("value") is not None:
                        l["value"] *= f
                        l["price"] = fmt_price(l.get("raw"), l["value"])
            text = self.cfg_path.read_text(encoding="utf-8")
            line = f'base_currency = "{new}"'
            text = re.sub(r'^base_currency\s*=.*$', line, text, count=1, flags=re.M) if re.search(r"^base_currency\s*=", text, re.M) \
                else line + "\n" + text
            self.cfg_path.write_text(text, encoding="utf-8")
            self.state_path.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
            self.save()
        log(f"prices now in {new} (targets and history converted at 1 {new} = {per:.3g} {old})")

    def check_now(self, name):
        self.due[name] = 0.0
        self.wake.set()

    def active(self):
        return [w for w in self.watches if w.get("enabled", True)]

    def step(self):
        """Poll the most overdue watch; returns its name or None if nothing is due yet."""
        with self.lock:
            act = self.active()
        if not act:
            self.wake.wait(5)
            self.wake.clear()
            return None
        w = min(act, key=lambda w: self.due.get(w["name"], 0))
        d = self.due.get(w["name"], 0) - time.time()
        if d > 0:
            self.wake.wait(min(d, 5))
            self.wake.clear()
            return None
        self.views.setdefault(w["name"], {})["polling"] = True
        try:
            v = poll(w, self.cfg, self.rates, self.state, self.cache)
            self.errors.pop(w["name"], None)
            with self.lock:
                self.db.execute("INSERT INTO history VALUES (?,?,?,?,?)",
                                (w["name"], time.time(), v.get("floor"), v.get("total"), BASE))
                self.db.commit()
        except Exception as e:
            log(f"!! [{w['name']}] {e}")
            self.errors[w["name"]] = str(e)
            v = self.views.get(w["name"], {})
        v.update(polling=False, last=time.time())
        self.views[w["name"]] = v
        self.due[w["name"]] = time.time() + w.get("every", self.cfg.get("every", 300))
        self.state_path.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
        return w["name"]

    def history(self, name, hours):
        """Lowest offered price over time, bucketed to <=300 points (bucket = its lowest floor)."""
        since = time.time() - hours * 3600 if hours else 0
        with self.lock:
            first = self.db.execute("SELECT MIN(ts) FROM history WHERE watch=? AND unit=? AND ts>=?",
                                    (name, BASE, since)).fetchone()[0]
            if first is None:
                return []
            bucket = max(1.0, (time.time() - first) / 300)
            rows = self.db.execute(
                "SELECT MIN(ts), MIN(floor), MAX(total), COUNT(*) FROM history WHERE watch=? AND unit=? AND ts>=? "
                "GROUP BY CAST((ts - ?) / ? AS INT) ORDER BY 1", (name, BASE, since, first, bucket)).fetchall()
        own = [{"t": t, "floor": f, "total": n} for t, f, n, _ in rows]
        return own

    def ninja(self, name, hours):
        w = next((w for w in self.watches if w["name"] == name), None)
        if not w:
            return None
        info = NINJA.lookup(w["league"], w["query"])
        div = self.rates.ex.get("divine")
        if not info or not div:
            return None
        now, since = time.time(), (time.time() - hours * 3600 if hours else 0)
        info["points"] = [{"t": now - p["daysAgo"] * 86400, "value": p["value"] * div, "count": p.get("count")}
                          for p in info["points"] if p.get("value") is not None and now - p["daysAgo"] * 86400 >= since]
        info["value"] = info["value_div"] * div if info.get("value_div") is not None else None
        return info

    def uniques(self):
        """Unique picker list: trade item data joined with poe.ninja value/listings (uncorrupted preferred)."""
        league = self.cfg.get("league", "Standard")
        div = self.rates.ex.get("divine")
        nj = {}
        for l in sorted(NINJA.lines(league), key=lambda l: not l.get("corrupted", False)):  # uncorrupted wins
            nj[(l.get("name"), l.get("baseType"))] = l
        out = []
        for u in trade_uniques():
            l = nj.get((u["name"], u["type"]))
            out.append({**u, "value": l["primaryValue"] * div if l and div and l.get("primaryValue") else None,
                        "listings": l.get("listingCount") if l else None, "icon": l.get("icon") if l else None})
        out.sort(key=lambda u: -(u["listings"] or 0))
        return {"league": league, "unit": unit(), "items": out}

    def snapshot(self):
        now = time.time()
        used = {p: sum(t > now - 21600 for t in LIMITER.hist[p]) for p in LIMITER.hist}
        cap = {p: dict((per, mx) for mx, per in LIMITER.rules[p]).get(21600) for p in LIMITER.rules}
        out = []
        for w in self.raw:
            n = w["name"]
            v = self.views.get(n, {})
            out.append({**{k: w.get(k) for k in WATCH_KEYS}, "view": v, "error": self.errors.get(n),
                        "next_in": max(0, self.due.get(n, 0) - now) if w.get("enabled", True) else None,
                        "last_ago": now - v["last"] if v.get("last") else None,
                        "prev_floor": self.state.get(n, {}).get("floor")})
        r = self.rates.ex
        return {"base": BASE, "unit": unit(), "league": self.cfg.get("league"), "watches": out,
                "alerts": list(ALERTS), "rates": {k: r.get(k) for k in ("divine", "exalted", "chaos") if k != BASE},
                "budget": {"used": used, "cap": cap, "search_every": LIMITER.spacing("search")}}


# ---------------------------------------------------------------- web UI
def serve(watcher, port):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json"):
            body = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self.send(200, (HERE / "ui.html").read_bytes(), "text/html; charset=utf-8")
            if self.path.startswith("/api/state"):
                return self.send(200, watcher.snapshot())
            if self.path.startswith("/api/history?"):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                name, hours = q["name"][0], float(q.get("hours", ["0"])[0])
                return self.send(200, {"own": watcher.history(name, hours), "ninja": watcher.ninja(name, hours)})
            if self.path.startswith("/api/stats"):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if "ids" in q:
                    by = trade_stats()["by_id"]
                    return self.send(200, [by[i] for i in q["ids"][0].split(",") if i in by])
                return self.send(200, search_stats(q.get("q", [""])[0]))
            if self.path.startswith("/api/unique_mods"):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                return self.send(200, unique_mods(watcher.cfg.get("league", "Standard"), q["name"][0], q["type"][0]))
            if self.path.startswith("/api/uniques"):
                return self.send(200, watcher.uniques())
            if self.path.startswith("/api/decode?"):
                url = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("url", [""])[0]
                try:
                    league, q = parse_url(url)
                    nj, div = NINJA.lookup(league, q.get("query", q)), watcher.rates.ex.get("divine")
                    nj = nj and {"item": nj["item"], "value": nj["value_div"] * div if div and nj["value_div"] else None,
                                 "listings": nj["listings"], "days": len(nj["points"]), "url": nj["url"]}
                    return self.send(200, {"league": league, "query": q, "ninja": nj, "unit": unit()})
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
            self.send(404, {"error": "not found"})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            try:
                if self.path == "/api/watch":
                    watcher.upsert(body["watch"], body.get("old_name"))
                elif self.path == "/api/remove":
                    watcher.remove(body["name"])
                elif self.path == "/api/check":
                    watcher.check_now(body["name"])
                elif self.path == "/api/base":
                    watcher.set_base(body["base"])
                elif self.path == "/api/test":
                    notify(watcher.cfg, "PoE2 · test", "alerts are working", kind="info")
                else:
                    return self.send(404, {"error": "not found"})
                self.send(200, {"ok": True})
            except Exception as e:
                self.send(400, {"error": str(e)})

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"dashboard: http://127.0.0.1:{port}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "decode", "test-notify"])
    ap.add_argument("url", nargs="?")
    ap.add_argument("--config", default=str(HERE / "watches.toml"))
    ap.add_argument("--once", action="store_true", help="poll every watch once, then exit (no UI)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-ui", action="store_true")
    ap.add_argument("--no-browser", action="store_true", help="don't open the dashboard in a browser on start")
    a = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to a legacy code page
        stream.reconfigure(encoding="utf-8", errors="replace")
    cfg_path, example = Path(a.config), HERE / "watches.example.toml"
    if not cfg_path.exists() and example.exists():
        shutil.copy(example, cfg_path)
        log(f"created {cfg_path.name} from the example; edit it or add watches in the dashboard")

    if a.cmd == "decode":
        league, q = parse_url(a.url)
        print(f"# league: {league}\n{json.dumps(q, indent=2, ensure_ascii=False)}")
        return
    watcher = Watcher(a.config)
    if a.cmd == "test-notify":
        notify(watcher.cfg, "PoE2 · test", "alerts are working", SITE)
        return

    log(f"{len(watcher.active())} watch(es), prices in {BASE}; API budget ≈ one search every "
        f"{LIMITER.spacing('search'):.0f}s shared across watches")
    if not (a.once or a.no_ui):
        try:
            serve(watcher, a.port)
        except OSError:
            sys.exit(f"Port {a.port} is busy. Is it already running? Open http://127.0.0.1:{a.port} "
                     f"or start with --port 8766")
        if not a.no_browser:
            webbrowser.open(f"http://127.0.0.1:{a.port}")
        threading.Thread(target=lambda: [NINJA.lines(l) for l in {w["league"] for w in watcher.watches}], daemon=True).start()
    polled = set()
    while True:
        if n := watcher.step():
            polled.add(n)
        if a.once and polled >= {w["name"] for w in watcher.active()}:
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
