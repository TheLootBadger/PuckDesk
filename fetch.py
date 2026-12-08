#!/usr/bin/env python3
"""Puck Desk - Datenabruf fuer das Eishockey-Dashboard (laeuft per GitHub Actions alle 30 Minuten).

Quellen (alle frei zugaenglich, ohne Schluessel):
  NHL             api-web.nhle.com (Tabelle, Spielplaene, Spielerstatistik)
  DEL             penny-del.org (Tabelle, Spielplaene der Teams, Kader)
  SHL, EHL        shl.se / ehl.no (gleiche Plattform, JSON)
  HockeyAllsv.    stats.swehockey.se (schwedischer Verband, HTML)
  Liiga           liiga.fi (JSON)
  ICE HL          Spieldaten-Datei der Liga auf Amazon S3 (JSON), Tabelle wird berechnet
  CHL             chl.hockey (JSON)
  Nationalteam    365Scores (IIHF-Turniere) + Spiele aus config.json
  News            Google News RSS
Alle Quellen werden in eine einheitliche Form gebracht (Spiele + Tabellen) und als public/data.js geschrieben.
Zwischenstand liegt in work/ und wird von GitHub zwischengespeichert. FORCE=1 laedt alles sofort neu.
"""
import hashlib
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(ROOT, "public")
WORK = os.path.join(ROOT, "work")
CACHE = os.path.join(WORK, "cache")
LOGOS = os.path.join(PUBLIC, "logos")
STATE_FILE = os.path.join(WORK, "state.json")
FORCE = os.environ.get("FORCE", "") == "1"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
TZ_DE, TZ_SE, TZ_AT = ZoneInfo("Europe/Berlin"), ZoneInfo("Europe/Stockholm"), ZoneInfo("Europe/Vienna")

for d in (CACHE, LOGOS):
    os.makedirs(d, exist_ok=True)


# ---------- Hilfsfunktionen ----------
def now_ms():
    return int(time.time() * 1000)


def get(url, headers=None, binary=False):
    h = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "de,en;q=0.8"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    return data if binary else data.decode("utf-8", "replace")


def get_json(url, headers=None):
    return json.loads(get(url, headers))


def cache_path(key):
    return os.path.join(CACHE, re.sub(r"[^A-Za-z0-9_-]", "_", key) + ".json")


def load(key):
    try:
        with open(cache_path(key), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def ms_iso(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)


def ms_local(date_s, time_s, tz):
    d = datetime.strptime(f"{date_s} {time_s or '12:00'}", "%Y-%m-%d %H:%M").replace(tzinfo=tz)
    return int(d.timestamp() * 1000)


def text(h):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()


def num(v):
    try:
        return int(str(v).strip().replace("+", ""))
    except Exception:
        return None


def side(name, logo=None, score=None):
    return {"name": name, "logo": logo, "score": score}


def game(gid, t, home, away, state, ot="", det="", comp=""):
    """Einheitliches Spiel: state pre | in | post, ot '' | 'OT' | 'SO'."""
    return {"id": str(gid), "t": t, "home": home, "away": away, "state": state, "ot": ot, "det": det, "comp": comp}


def row(pos, name, logo=None, gp=None, w=None, otw=None, otl=None, l=None, gf=None, ga=None, pts=None):
    return {"pos": pos, "name": name, "logo": logo, "gp": gp, "w": w, "otw": otw, "otl": otl, "l": l,
            "gf": gf, "ga": ga, "pts": pts}


def table_from_games(games, name=""):
    """Tabelle aus Ergebnissen: 3 Punkte Sieg, 2 Sieg nach OT/SO, 1 Niederlage nach OT/SO."""
    t = {}
    for g in games:
        if g["state"] != "post" or g["home"]["score"] is None or g["away"]["score"] is None:
            continue
        for me, op in ((g["home"], g["away"]), (g["away"], g["home"])):
            r = t.setdefault(me["name"], row(0, me["name"], me["logo"], 0, 0, 0, 0, 0, 0, 0, 0))
            r["gp"] += 1; r["gf"] += me["score"]; r["ga"] += op["score"]
            won = me["score"] > op["score"]
            if won and not g["ot"]:
                r["w"] += 1; r["pts"] += 3
            elif won:
                r["otw"] += 1; r["pts"] += 2
            elif g["ot"]:
                r["otl"] += 1; r["pts"] += 1
            else:
                r["l"] += 1
    rows = sorted(t.values(), key=lambda r: (-r["pts"], -(r["gf"] - r["ga"]), -r["gf"]))
    for i, r in enumerate(rows):
        r["pos"] = i + 1
    return [{"name": name, "rows": rows, "calc": True}] if rows else []


# ---------- Konfiguration und Zustand ----------
with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
    cfg = json.load(f)

S = {"at": {}, "err": {}, "news": {}, "logos": {}}
if os.path.exists(STATE_FILE):
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            S.update(json.load(f))
    except Exception:
        pass
for k in ("at", "err", "news", "logos"):
    if not isinstance(S.get(k), dict):
        S[k] = {}


def due(key, minutes):
    return FORCE or now_ms() - int(S["at"].get(key, 0)) > minutes * 60e3


def attempt(key, label, minutes, fn):
    """Fuehrt fn() aus, wenn faellig, und speichert das Ergebnis. Fehler erscheinen in der Seite unter Info."""
    if not due(key, minutes):
        return
    try:
        data = fn()
        with open(cache_path(key), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        S["at"][key] = now_ms()
        S["err"].pop(key, None)
    except Exception as e:  # noqa: BLE001
        S["err"][key] = f"{label}: {e}"


teams = cfg.get("teams", [])
leagues = {l["id"]: l for l in cfg.get("leagues", [])}

# ---------- NHL (api-web.nhle.com) ----------
NHL = "https://api-web.nhle.com/v1/"


def nhl_name(t):
    return f"{(t.get('placeName') or {}).get('default', '')} {(t.get('commonName') or {}).get('default', '')}".strip()


def nhl_standings():
    j = get_json(NHL + "standings/now")
    conf = {}
    for s in j.get("standings") or []:
        conf.setdefault(s.get("conferenceName") or "", []).append(s)
    out = []
    for cname, lst in sorted(conf.items()):
        lst.sort(key=lambda s: s.get("conferenceSequence") or 99)
        out.append({"name": f"{cname} Conference", "rows": [
            row(s.get("conferenceSequence"), (s.get("teamName") or {}).get("default"), s.get("teamLogo"),
                s.get("gamesPlayed"), s.get("wins"), None, s.get("otLosses"), s.get("losses"),
                s.get("goalFor"), s.get("goalAgainst"), s.get("points")) for s in lst]})
    return out


def nhl_schedule(abbr):
    j = get_json(NHL + f"club-schedule-season/{abbr}/now")
    out = []
    for g in j.get("games") or []:
        st = g.get("gameState")
        state = "pre" if st in ("FUT", "PRE") else "post" if st in ("FINAL", "OFF") else "in"
        h, a = g.get("homeTeam") or {}, g.get("awayTeam") or {}
        lp = (g.get("gameOutcome") or {}).get("lastPeriodType") or ""
        comp = {1: "NHL Preseason", 3: "NHL Playoffs"}.get(g.get("gameType"), "NHL")
        det = f"P{(g.get('periodDescriptor') or {}).get('number', '')}" if state == "in" else ""
        out.append(game(g.get("id"), ms_iso(g["startTimeUTC"]),
                        side(nhl_name(h), h.get("logo"), h.get("score")), side(nhl_name(a), a.get("logo"), a.get("score")),
                        state, lp if lp in ("OT", "SO") else "", det, comp))
    return out


def nhl_player(pid):
    j = get_json(NHL + f"player/{pid}/landing")
    return {"id": pid, "name": f"{(j.get('firstName') or {}).get('default', '')} {(j.get('lastName') or {}).get('default', '')}",
            "team": j.get("currentTeamAbbrev"), "teamName": (j.get("fullTeamName") or {}).get("default"),
            "teamLogo": j.get("teamLogo"), "pos": j.get("position"), "headshot": j.get("headshot"),
            "games": j.get("last5Games") or []}


attempt("nhl:table", "NHL Tabelle", 60, nhl_standings)
players = cfg.get("players", [])
for p in players:
    attempt(f"nhl:p:{p['nhl']}", f"NHL Spieler {p['name']}", 55, lambda pid=p["nhl"]: nhl_player(pid))
nhl_abbrs = {t["nhl"] for t in teams if t.get("nhl")}
for p in players:  # Spielplaene der Spieler-Teams liefern die Ergebnisse zu den Spielerstatistiken
    d = load(f"nhl:p:{p['nhl']}")
    if d and d.get("team"):
        nhl_abbrs.add(d["team"])
for abbr in sorted(nhl_abbrs):
    attempt(f"nhl:s:{abbr}", f"NHL Spielplan {abbr}", 30, lambda abbr=abbr: nhl_schedule(abbr))

# ---------- DEL (penny-del.org) ----------
DEL = "https://www.penny-del.org"


def del_abs(src):
    return DEL + src if src and src.startswith("/") else src


def del_table():
    page = get(DEL + "/tabelle")
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        if '<td class="team-standings__pos' not in tr:
            continue
        cell = lambda c: (re.search(rf'team-standings__{c}[^"]*">(.*?)</td>', tr, re.S) or [None, ""])[1]
        tds = re.findall(r'class="team-standings__(\w+)[^"]*">(.*?)</td>', tr, re.S)
        vals = {}
        for k, v in tds:
            vals.setdefault(k, []).append(text(v))
        name = text(re.search(r'team-meta__name">(.*?)</h6>', tr, re.S).group(1))
        logo = re.search(r'<img[^>]+src="([^"]+)"', tr)
        w, ow, sw = num(cell("w")), num(cell("row")), num(cell("sow"))
        ol, sl = num(cell("otl")), num(cell("sol"))
        rows.append(row(num(cell("pos")), name, del_abs(logo.group(1)) if logo else None, num(cell("gp")),
                        w, (ow or 0) + (sw or 0), (ol or 0) + (sl or 0), num(cell("l")),
                        num(cell("gf")), num(cell("ga")), num(vals.get("pts", [None])[0])))
    if not rows:
        raise ValueError("Tabelle nicht gefunden")
    return [{"name": "", "rows": rows}]


def del_schedule(slug):
    page = get(f"{DEL}/teams/{slug}/spielplan")
    out = []
    for tr in re.findall(r"<tr>(.*?)</tr>", page, re.S):
        dm = re.search(r'<td class="team-result__date">(.*?)</td>', tr, re.S)
        if not dm:
            continue
        dt = text(dm.group(1))
        m = re.match(r"(\d\d)\.(\d\d)\.(\d{4})\s*(\d\d:\d\d)?", dt)
        if not m:
            continue
        names = [text(x) for x in re.findall(r'team-meta__name">(.*?)</h6>', tr, re.S)]
        logos = [del_abs(x) for x in re.findall(r'team-meta__logo[^>]*>\s*<img[^>]+src="([^"]+)"', tr)]
        sc = re.search(r'team-result__teams-score">(.*?)</div>', tr, re.S)
        scores = [int(x) for x in re.findall(r'team-result__score[^"]*">(\d+)</span>', sc.group(1))] if sc else []
        tail = text(sc.group(1)) if sc else ""
        ot = "SO" if re.search(r"\((SO|PS|n\.P\.)\)", tail) else "OT" if re.search(r"\((OT|n\.V\.)\)", tail) else ""
        if len(names) < 2:
            continue
        t = ms_local(f"{m.group(3)}-{m.group(2)}-{m.group(1)}", m.group(4), TZ_DE)
        done = len(scores) == 2
        md = re.search(r'team-result__mvp">\s*\W*(\d+)', tr)
        out.append(game(f"del-{m.group(3)}{m.group(2)}{m.group(1)}-{names[0]}", t,
                        side(names[0], logos[0] if logos else None, scores[0] if done else None),
                        side(names[1], logos[1] if len(logos) > 1 else None, scores[1] if done else None),
                        "post" if done else "pre", ot, "", f"DEL{' · ' + md.group(1) + '. Spieltag' if md else ''}"))
    if not out:
        raise ValueError("Spielplan nicht gefunden")
    return out


def del_roster(slug):
    page = get(f"{DEL}/teams/{slug}/kader")
    names = [text(x) for x in re.findall(r'href="/statistik/spielerdetails/[^"]+">(.*?)</a>', page, re.S)]
    if not names:
        raise ValueError("Kader nicht gefunden")
    return {"slug": slug, "names": sorted(set(names))}


attempt("del:table", "DEL Tabelle", 60, del_table)
for t in teams:
    if t.get("delSlug"):
        attempt(f"del:s:{t['key']}", f"DEL Spielplan {t['short']}", 30, lambda s=t["delSlug"]: del_schedule(s))
for slug in (cfg.get("delTeams") or {}):
    attempt(f"del:k:{slug}", f"DEL Kader {slug}", 12 * 60, lambda s=slug: del_roster(s))

# ---------- SHL und EHL (gleiche Plattform) ----------
def sportality(host, label):
    f = get_json(host + "/api/sports-v2/season-series-game-types-filter")
    d, ssgt = f.get("defaultSsgtFilter") or {}, f.get("ssgtUuid")
    sch = get_json(f"{host}/api/sports-v2/game-schedule?seasonUuid={d['season']}&seriesUuid={d['series']}"
                   f"&gameTypeUuid={d['gameType']}&gamePlace=all&played=all")
    games = []
    for g in sch.get("gameInfo") or []:
        st = g.get("state") or ""
        state = "pre" if st == "pre-game" else "post" if st == "post-game" else "in"
        h, a = g.get("homeTeamInfo") or {}, g.get("awayTeamInfo") or {}
        nm = lambda x: (x.get("names") or {}).get("long") or x.get("code")
        games.append(game(g.get("uuid"), ms_iso(g["rawStartDateTime"]),
                          side(nm(h), h.get("icon"), h.get("score") if state != "pre" else None),
                          side(nm(a), a.get("icon"), a.get("score") if state != "pre" else None),
                          state, "SO" if g.get("shootout") else "OT" if g.get("overtime") else "", "", label))
    st = get_json(f"{host}/api/statistics-v2/league-standings?ssgtUuid={ssgt}")
    rows = []
    for r in st.get("leagueStandings") or []:
        ti = (r.get("info") or {}).get("teamInfo") or {}
        rows.append(row(r.get("Rank"), (ti.get("teamNames") or {}).get("long"), ti.get("teamMedia"), r.get("GP"),
                        r.get("W"), r.get("OTW"), r.get("OTL"), r.get("L"), r.get("G"), r.get("GA"), r.get("Points")))
    return {"games": games, "table": [{"name": "", "rows": rows}] if rows else []}


# ---------- HockeyAllsvenskan (stats.swehockey.se) ----------
def swehockey(sid):
    base = "https://stats.swehockey.se/ScheduleAndResults/"
    page = re.sub(r"<td([^>]*)/>", r"<td\1></td>", get(base + f"Schedule/{sid}"))
    games, day = [], None
    for tr in re.findall(r"<tr>((?:(?!<tr>).)*?)</tr>", page, re.S):
        if "<table" in tr:
            continue
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(tds) < 5:
            continue
        m = re.match(r"(\d{4}-\d\d-\d\d)", text(tds[0]))
        if m:
            day = m.group(1)
        tm = re.search(r"(\d\d:\d\d)", text(tds[2]))
        teams_ = text(tds[3]).split(" - ")
        if not day or len(teams_) != 2:
            continue
        res = re.search(r"(\d+)\s*-\s*(\d+)", text(tds[4]))
        periods = re.findall(r"\d+-\d+", text(tds[5]) if len(tds) > 5 else "")
        ot = "SO" if len(periods) >= 5 else "OT" if len(periods) == 4 else ""
        gid = re.search(r"/Game/Events/(\d+)", tds[4])
        games.append(game(gid.group(1) if gid else f"{day}{teams_[0]}", ms_local(day, tm.group(1) if tm else None, TZ_SE),
                          side(teams_[0].strip(), None, int(res.group(1)) if res else None),
                          side(teams_[1].strip(), None, int(res.group(2)) if res else None),
                          "post" if res else "pre", ot if res else "", "", "HockeyAllsvenskan"))
    page = re.sub(r"<td([^>]*)/>", r"<td\1></td>", get(base + f"Standings/{sid}"))
    first = page.split("Standings", 1)[-1]
    rows = []
    for tr in re.findall(r"<tr>((?:(?!<tr>).)*?)</tr>", first, re.S):
        tds = [text(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) < 13 or not tds[0].isdigit():
            if rows:
                break
            continue
        gfga = re.match(r"(\d+):(\d+)", tds[6])
        rows.append(row(int(tds[0]), tds[1], None, num(tds[2]), num(tds[3]), (num(tds[9]) or 0) + (num(tds[11]) or 0),
                        (num(tds[10]) or 0) + (num(tds[12]) or 0), num(tds[5]),
                        int(gfga.group(1)) if gfga else None, int(gfga.group(2)) if gfga else None, num(tds[8])))
    return {"games": games, "table": [{"name": "", "rows": rows}] if rows else table_from_games(games)}


# ---------- Liiga (liiga.fi) ----------
def liiga(season):
    games = []
    for tour, label in (("runkosarja", "Liiga"), ("playoffs", "Liiga Playoffs")):
        try:
            lst = get_json(f"https://liiga.fi/api/v2/games?tournament={tour}&season={season}")
        except Exception:
            if tour == "runkosarja":
                raise
            continue
        for g in lst or []:
            h, a = g.get("homeTeam") or {}, g.get("awayTeam") or {}
            state = "post" if g.get("ended") else "in" if g.get("started") else "pre"
            ft = g.get("finishedType") or ""
            ot = "SO" if "WINNING_SHOT" in ft else "OT" if "EXTENDED" in ft or "OVERTIME" in ft else ""
            games.append(game(g.get("id"), ms_iso(g["start"]),
                              side(h.get("teamName"), None, h.get("goals") if state != "pre" else None),
                              side(a.get("teamName"), None, a.get("goals") if state != "pre" else None),
                              state, ot, "", label))
    st = get_json(f"https://liiga.fi/api/v2/standings/?season={season}")
    rows, logos = [], {}
    for r in st.get("season") or []:
        lg = (r.get("teamLogos") or {}).get("lightBg")
        logos[r.get("teamName")] = lg
        rows.append(row(r.get("ranking"), r.get("teamName"), lg, r.get("games"), r.get("wins"), r.get("overtimeWins"),
                        r.get("overtimeLosses"), r.get("losses"), r.get("goals"), r.get("goalsAgainst"), r.get("points")))
    for g in games:
        for s in (g["home"], g["away"]):
            s["logo"] = logos.get(s["name"])
    return {"games": games, "table": [{"name": "", "rows": rows}] if rows else []}


# ---------- ICE Hockey League (Spieldaten-Datei auf Amazon S3) ----------
def icehl(season):
    j = get_json(f"https://s3-eu-west-1.amazonaws.com/icehl.hokejovyzapis.cz/league-matches/{season}/1.json")
    games = []
    for m in j.get("matches") or []:
        st = m.get("status")
        state = "pre" if st == "BEFORE_MATCH" else "post" if st == "AFTER_MATCH" else "in"
        fin = ((m.get("results") or {}).get("score") or {}).get("final") or {}
        r = m.get("results") or {}
        logo = lambda x: f"https://icehl.hokejovyzapis.cz/img/logos/{x.get('id')}.png"
        h, a = m.get("home") or {}, m.get("guest") or {}
        t = int(datetime.strptime(m["start_date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_AT).timestamp() * 1000)
        games.append(game(m.get("id"), t, side(h.get("name"), logo(h), fin.get("score_home") if state != "pre" else None),
                          side(a.get("name"), logo(a), fin.get("score_guest") if state != "pre" else None), state,
                          "SO" if r.get("shooting") else "OT" if r.get("extra_time") else "",
                          (m.get("actual_time_name") or "") if state == "in" else "", "ICE Hockey League"))
    return {"games": games, "table": table_from_games(games)}


# ---------- Champions Hockey League (chl.hockey) ----------
def chl(standings_file):
    base = "https://www.chl.hockey/api/s3/live?q="
    games = []
    for m in get_json(base + "live-events.json").get("data") or []:
        st = m.get("status")
        state = "post" if st == "finished" else "pre" if st in ("not-started", None) else "in"
        sc = ((m.get("results") or {}).get("scores")) or {}
        tm = m.get("teams") or {}
        stage = ((m.get("stage") or {}).get("group") or {}).get("name") or ""
        games.append(game(m.get("_entityId"), ms_iso(m["startDate"]),
                          side((tm.get("home") or {}).get("name"), None, sc.get("home") if state != "pre" else None),
                          side((tm.get("away") or {}).get("name"), None, sc.get("away") if state != "pre" else None),
                          state, "", "", f"CHL · {stage}" if stage else "CHL"))
    tab = []
    for grp in get_json(base + standings_file).get("data") or []:
        rows = []
        for t in grp.get("teams") or []:
            s = t.get("stats") or {}
            mt = s.get("matches") or {}
            won, lost = mt.get("won") or {}, mt.get("lost") or {}
            otw = (won.get("overtimes") or 0) + (won.get("shootouts") or 0)
            otl = (lost.get("overtimes") or 0) + (lost.get("shootouts") or 0)
            g_ = s.get("goals") or {}
            rows.append(row(s.get("place"), t.get("name"), None, (mt.get("played") or {}).get("total"),
                            (won.get("total") or 0) - otw, otw, otl, (lost.get("total") or 0) - otl,
                            (g_.get("scored") or {}).get("total"), (g_.get("conceded") or {}).get("total"), s.get("points")))
        rows.sort(key=lambda r: r["pos"] or 99)
        tab.append({"name": ((grp.get("stage") or {}).get("group") or {}).get("name") or "", "rows": rows})
    return {"games": games, "table": tab}


for lid, l in leagues.items():
    src = l.get("src")
    if src == "sportality":
        attempt(f"lg:{lid}", l["name"], 30, lambda l=l: sportality(l["host"], l["name"]))
    elif src == "swehockey":
        attempt(f"lg:{lid}", l["name"], 30, lambda l=l: swehockey(l["sid"]))
    elif src == "liiga":
        attempt(f"lg:{lid}", l["name"], 30, lambda l=l: liiga(l["season"]))
    elif src == "icehl":
        attempt(f"lg:{lid}", l["name"], 30, lambda l=l: icehl(l["season"]))
    elif src == "chl":
        attempt(f"lg:{lid}", l["name"], 60, lambda l=l: chl(l["standings"]))

# ---------- Nationalteam (365Scores fuer IIHF-Turniere + Spiele aus config.json) ----------
NAT = cfg.get("national") or {}
B365, Q365 = "https://webws.365scores.com/web/", "appTypeId=5&langId=1&timezoneName=Europe/Berlin&userCountryId=81"


def nat365(cid):
    out = []
    for kind in ("results", "fixtures"):
        for g in get_json(f"{B365}games/{kind}/?{Q365}&competitors={cid}").get("games") or []:
            sg = g.get("statusGroup")
            state = "post" if sg == 4 else "in" if sg == 3 else "pre"
            h, a = g.get("homeCompetitor") or {}, g.get("awayCompetitor") or {}
            sc = lambda c: c.get("score") if state != "pre" and (c.get("score") or -1) >= 0 else None
            stx = g.get("statusText") or ""
            name = lambda c: "Deutschland" if c.get("name") == "Germany" else c.get("name")
            out.append(game(f"s{g.get('id')}", ms_iso(g["startTime"]), side(name(h), None, sc(h)), side(name(a), None, sc(a)),
                            state, "SO" if "SO" in stx else "OT" if "OT" in stx else "", "", g.get("competitionDisplayName") or ""))
    return out


if NAT.get("s365"):
    attempt("nat:365", "Nationalteam (365Scores)", 6 * 60, lambda: nat365(NAT["s365"]))

# ---------- News (Google News RSS) ----------
_pn = cfg.get("playerNews")
for t in teams + ([{"key": "_players", "short": "Spieler", "news": _pn["query"], "lang": _pn.get("lang", "de-DE")}] if _pn else []):
    k = f"news:{t['key']}"
    if not t.get("news") or not due(k, 45):
        continue
    try:
        hl = t.get("lang", "de-DE")
        lang, gl = (hl.split("-") + [hl.upper()])[:2]
        url = (f"https://news.google.com/rss/search?q={urllib.parse.quote(t['news'])}"
               f"&hl={hl}&gl={gl}&ceid={gl}:{lang}")
        root = ET.fromstring(get(url))
        items = []
        for it in root.iter("item"):
            ts = 0
            try:
                ts = int(parsedate_to_datetime(it.findtext("pubDate")).timestamp() * 1000)
            except Exception:
                pass
            items.append({"h": it.findtext("title") or "", "u": it.findtext("link") or "", "t": ts,
                          "s": it.findtext("source") or ""})
            if len(items) >= 10:
                break
        S["news"][t["key"]] = items
        S["at"][k] = now_ms()
        S["err"].pop(k, None)
    except Exception as e:  # noqa: BLE001
        S["err"][k] = f"News {t['short']}: {e}"

# ---------- Zusammenbauen ----------
L = {}
for lid, l in leagues.items():
    d = {"games": [], "table": []}
    if l.get("src") == "nhl":
        d["table"] = load("nhl:table") or []
        seen = {}
        for abbr in sorted(nhl_abbrs):
            for g in load(f"nhl:s:{abbr}") or []:
                seen[g["id"]] = g
        d["games"] = list(seen.values())
    elif l.get("src") == "del":
        d["table"] = load("del:table") or []
        seen = {}
        for t in teams:
            if t.get("delSlug"):
                for g in load(f"del:s:{t['key']}") or []:
                    seen[g["id"]] = g
        d["games"] = list(seen.values())
    else:
        d = load(f"lg:{lid}") or d
    L[lid] = {**{k: l.get(k) for k in ("id", "name", "region", "champ", "champYear", "note")}, **d}

# Nationalteam: Spiele aus config + 365Scores (doppelte Spiele am selben Tag werden zusammengefasst)
nat_games = []
for i, g in enumerate(NAT.get("games") or []):
    t = ms_iso(g["t"])
    done = g.get("hs") is not None
    nat_games.append(game(f"cfg{i}", t, side(g["home"], None, g.get("hs")), side(g["away"], None, g.get("as")),
                          "post" if done else "pre", g.get("ot", ""), "", g.get("comp", "")))
days = {(datetime.fromtimestamp(g["t"] / 1000, timezone.utc).date(), g["away"]["name"]) for g in nat_games}
for g in load("nat:365") or []:
    if (datetime.fromtimestamp(g["t"] / 1000, timezone.utc).date(), g["away"]["name"]) not in days:
        nat_games.append(g)
L["nat"] = {"id": "nat", "name": "Länderspiele", "region": "", "games": nat_games, "table": []}

# NHL-Spieler: letzte Spiele mit Ergebnis aus den Spielplaenen ergaenzen
nhl_games = {}
for abbr in nhl_abbrs:
    for g in load(f"nhl:s:{abbr}") or []:
        nhl_games[str(g["id"])] = g
P = []
for p in players:
    d = load(f"nhl:p:{p['nhl']}")
    if not d:
        P.append({"id": p["nhl"], "name": p["name"], "note": p.get("note"), "games": []})
        continue
    gs = []
    for x in d.get("games") or []:
        g = nhl_games.get(str(x.get("gameId")))
        goalie = d.get("pos") == "G"
        st = ({"SV%": x.get("savePctg"), "GA": x.get("goalsAgainst"), "SA": x.get("shotsAgainst"), "TOI": x.get("toi"),
               "Dec": x.get("decision")} if goalie else
              {"G": x.get("goals"), "A": x.get("assists"), "P": x.get("points"), "+/-": x.get("plusMinus"),
               "SOG": x.get("shots"), "TOI": x.get("toi"), "PIM": x.get("pim")})
        gs.append({"date": x.get("gameDate"), "home": x.get("homeRoadFlag") == "H", "opp": x.get("opponentAbbrev"),
                   "game": g, "stats": st})
    P.append({"id": p["nhl"], "name": d.get("name") or p["name"], "note": p.get("note"), "team": d.get("team"),
              "teamName": d.get("teamName"), "teamLogo": d.get("teamLogo"), "pos": d.get("pos"), "games": gs})

# DEB-Kader: Vereine aus DEL-Kadern bzw. NHL
del_club = {}
tab_logo = {r["name"]: r["logo"] for grp in (load("del:table") or []) for r in grp["rows"]}
for slug, club in (cfg.get("delTeams") or {}).items():
    k = load(f"del:k:{slug}")
    for n in (k or {}).get("names", []):
        del_club[n.lower()] = {"club": club, "logo": tab_logo.get(club), "league": "DEL"}
pid_player = {p["id"]: p for p in P}
roster = []
for e in NAT.get("pool") or []:
    e = {"name": e} if isinstance(e, str) else e
    c = None
    if e.get("nhl") and pid_player.get(e["nhl"], {}).get("teamName"):
        pp = pid_player[e["nhl"]]
        c = {"club": pp["teamName"], "logo": pp.get("teamLogo"), "league": "NHL"}
    c = c or del_club.get(e["name"].lower()) or ({"club": e["club"], "league": e.get("league", "")} if e.get("club") else None)
    roster.append({"name": e["name"], **(c or {})})
roster.sort(key=lambda r: r["name"].split()[-1])

# ---------- Logos herunterladen (einmalig je Logo) ----------
urls = set()
for l in L.values():
    for g in l["games"]:
        for s in (g["home"], g["away"]):
            if s.get("logo"):
                urls.add(s["logo"])
    for grp in l["table"]:
        for r in grp["rows"]:
            if r.get("logo"):
                urls.add(r["logo"])
for p in P:
    if p.get("teamLogo"):
        urls.add(p["teamLogo"])
downloads = 0
for u in sorted(urls):
    have = S["logos"].get(u)
    if have == "" or (have and os.path.exists(os.path.join(PUBLIC, have))) or downloads >= 150:
        continue
    downloads += 1
    ext = ".svg" if ".svg" in u.lower() else ".png"
    rel = f"logos/{hashlib.md5(u.encode()).hexdigest()[:12]}{ext}"
    try:
        data = get(u, binary=True)
        if len(data) < 60:
            raise ValueError("leer")
        with open(os.path.join(PUBLIC, rel), "wb") as f:
            f.write(data)
        S["logos"][u] = rel
    except Exception:
        S["logos"][u] = ""

# ---------- Ausgabe ----------
S["updated"] = now_ms()
pub = {"updated": S["updated"], "teams": teams, "leagues": L, "players": P,
       "national": {"coach": NAT.get("coach"), "note": NAT.get("note"), "roster": roster},
       "news": S["news"], "err": S["err"], "logos": {k: v for k, v in S["logos"].items() if v}}
tmp = os.path.join(PUBLIC, "data.js.tmp")
with open(tmp, "w", encoding="utf-8") as f:
    f.write("window.PUCK=" + json.dumps(pub, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/") + ";\n")
os.replace(tmp, os.path.join(PUBLIC, "data.js"))
with open(STATE_FILE, "w", encoding="utf-8") as f:
    json.dump(S, f, ensure_ascii=False)
print(f"fertig: {len(L)} Ligen, {len(P)} Spieler, {downloads} neue Logos, {len(S['err'])} Fehler")
for v in S["err"].values():
    print("  -", v)
