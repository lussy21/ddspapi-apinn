"""Lineup Lens — private football lineups and seasonal starts. Independent from SharpVision."""
import json, os, re, secrets, sqlite3, threading, time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from flask import Flask, jsonify, render_template, request, Response
import season_db
import archive_11footy
import archive_daily
import live_matchday
import archive_results
import archive_espn_greece
import archive_espn_belgium
import archive_espn_denmark
import archive_espn_germany2
import archive_espn_norway
import archive_espn_netherlands
import archive_espn_turkey
import archive_espn_scotland
import archive_espn_sweden
import archive_espn_ucl
import archive_espn_uel
import archive_espn_uecl
import archive_espn_pl_delta
import archive_espn_sa_delta
import archive_espn_l1_delta
import archive_espn_bl_delta
import archive_espn_ll_delta

app=Flask(__name__)
BASE="https://api.soccer-data.co/v1"
KEY=os.getenv("SOCCER_DATA_KEY","").strip()
PASS=os.getenv("APP_ACCESS_PASS","")
DB=os.getenv("LINEUP_DB_PATH","/tmp/lineup_lens.sqlite3")
LIMIT=int(os.getenv("MAX_DAY_CALLS","46"))
VERIFY_WINDOW=5  # Small sample on the 50/day free plan
VERIFY_RESERVE=10  # Preserve quota for fixtures and lineups
ID=re.compile(r"^(match|team|player|season|competition)_[A-Za-z0-9]{5,32}$")
lock=threading.Lock()
last_call=0.0
session=requests.Session()

@app.before_request
def authentication():
    if PASS:
        received=request.authorization.password if request.authorization else ""
        if not secrets.compare_digest(received or "",PASS):
            return Response("Login required",401,{"WWW-Authenticate":'Basic realm="Lineup Lens"'})

class Problem(Exception):
    def __init__(self,message,status=400):
        super().__init__(message)
        self.status=status

@app.errorhandler(Problem)
def problem_handler(e):
    return jsonify(error=str(e)),e.status

@contextmanager
def database():
    Path(DB).parent.mkdir(parents=True,exist_ok=True)
    conn=sqlite3.connect(DB,timeout=20)
    conn.row_factory=sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY,value TEXT NOT NULL,expires REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY,calls INTEGER,remaining INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (match_id TEXT PRIMARY KEY,kickoff TEXT,label TEXT,last_check REAL DEFAULT 0,status TEXT DEFAULT 'watching')")
    conn.commit()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def valid(s,kind):
    if not isinstance(s,str) or not ID.fullmatch(s) or not s.startswith(kind+"_"):
        raise Problem("Μη έγκυρο ID.")
    return s

def today():
    return datetime.now(timezone.utc).date().isoformat()

def cache_get(k):
    with database() as c:
        r=c.execute("SELECT value FROM cache WHERE key=? AND expires>?",(k,time.time())).fetchone()
        return json.loads(r["value"]) if r else None

def cache_put(k,v,ttl):
    with database() as c:
        c.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)",(k,json.dumps(v,ensure_ascii=False),time.time()+ttl))

def usage():
    with database() as c:
        r=c.execute("SELECT calls,remaining FROM usage WHERE day=?",(today(),)).fetchone()
    return {"calls":r["calls"] if r else 0,"remote_remaining":r["remaining"] if r else None,"local_limit":LIMIT}

def api(path,params=None,ttl=900,allow404=False):
    global last_call
    k="api:"+json.dumps([path,sorted((params or {}).items())],ensure_ascii=False)
    found=cache_get(k)
    if found is not None:
        return found["data"]
    if not KEY:
        raise Problem("Δεν έχει ρυθμιστεί το Soccer Data API key.",503)
    with lock:
        found=cache_get(k)
        if found is not None: return found["data"]
        u=usage()
        if u["calls"]>=LIMIT:
            raise Problem("Έφτασες στο εσωτερικό όριο ασφαλείας ("+str(u["calls"])+"/"+str(LIMIT)+" κλήσεις σήμερα).",429)
        if u["remote_remaining"]==0:
            raise Problem("Εξαντλήθηκε το ημερήσιο όριο κλήσεων του Soccer Data API.",429)
        wait=max(0,6.2-(time.monotonic()-last_call))
        if wait: time.sleep(wait)
        try:
            r=session.get(BASE+path,params=params,headers={"X-Api-Key":KEY},timeout=16)
        except requests.RequestException:
            raise Problem("Αδυναμία σύνδεσης με Soccer Data.",502)
        last_call=time.monotonic()
        remaining=r.headers.get("X-Daily-Quota-Remaining")
        with database() as c:
            c.execute("INSERT INTO usage (day,calls,remaining) VALUES(?,?,?) ON CONFLICT(day) DO UPDATE SET calls=calls+1,remaining=excluded.remaining",(today(),1,int(remaining) if remaining and remaining.isdigit() else None))
        if r.status_code==429: raise Problem("Ο πάροχος επέστρεψε όριο κλήσεων.",429)
        if r.status_code==404 and allow404:
            cache_put(k,{"data":None},240)
            return None
        if not r.ok: raise Problem("Soccer Data HTTP "+str(r.status_code),502)
        try: data=r.json()["data"]
        except (ValueError,TypeError,KeyError): raise Problem("Μη αναγνωρίσιμη απάντηση από Soccer Data.",502)
        cache_put(k,{"data":data},ttl)
        return data

def match(mid):
    return api("/matches/"+valid(mid,"match"),ttl=18000)

def lineup_raw(mid):
    valid(mid,"match")
    return api("/matches/"+mid+"/lineups",ttl=240,allow404=True)

def before_kickoff(m):
    try: return datetime.now(timezone.utc)<datetime.fromisoformat(m["utc_date"].replace("Z","+00:00"))
    except (ValueError,KeyError,TypeError): return False

def team_snap(mid,m,tid):
    valid(tid,"team")
    k="team-snapshot:"+mid+":"+tid
    saved=cache_get(k)
    if saved is not None: return saved.get("played")
    if not before_kickoff(m): return None
    sid=valid(m.get("season_id"),"season")
    d=api("/teams/"+tid+"/stats",{"season_id":sid},ttl=900,allow404=True)
    n=d.get("matches_played") if isinstance(d,dict) else None
    value=n if isinstance(n,int) and n>=0 else None
    cache_put(k,{"played":value},365*86400)
    return value

def player_snap(mid,m,pid):
    valid(pid,"player")
    k="player-snapshot:"+mid+":"+pid
    saved=cache_get(k)
    if saved is not None: return saved
    if not before_kickoff(m): raise Problem("Ο αγώνας έχει ξεκινήσει, δεν δημιουργούμε αναδρομικό snapshot.",409)
    sid=valid(m.get("season_id"),"season")
    cid=valid(m.get("competition_id"),"competition")
    d=api("/players/"+pid+"/stats",{"season_id":sid,"competition_id":cid},ttl=900,allow404=True)
    n=d.get("starts") if isinstance(d,dict) else None
    value=n if isinstance(n,int) and n>=0 else None
    snapshot={"player_id":pid,"starts":value,"source":"Soccer Data"}
    cache_put(k,snapshot,365*86400)
    return snapshot


def verified_team_snap(mid,m,tid):
    """Count starts from prior FINISHED matches' official lineups, not player season totals.
    One fixture-list request plus up to one cached lineup request per prior match.
    """
    valid(mid,"match")
    valid(tid,"team")
    k="verified-v2:"+mid+":"+tid
    cached=cache_get(k)
    if cached is not None:
        return cached
    if not before_kickoff(m):
        raise Problem("Η επαλήθευση αφορά αγώνες πριν τη σέντρα.",409)
    sid=valid(m.get("season_id"),"season")
    cid=valid(m.get("competition_id"),"competition")
    kickoff=datetime.fromisoformat(m["utc_date"].replace("Z","+00:00"))
    listing=api("/matches",{
        "team_id":tid,"competition_id":cid,"season_id":sid,
        "status":"finished","sort":"-utc_date","per_page":100
    },ttl=900)
    if not isinstance(listing,list):
        raise Problem("Μη αναγνωρίσιμη λίστα προηγούμενων αγώνων.",502)
    prior=[]
    for item in listing:
        if not isinstance(item,dict) or not isinstance(item.get("id"),str):
            continue
        try:
            game_time=datetime.fromisoformat(item["utc_date"].replace("Z","+00:00"))
            if item["id"]!=mid and game_time<kickoff and item.get("season_id")==sid and item.get("competition_id")==cid:
                prior.append(item)
        except (KeyError,TypeError,ValueError):
            continue
    prior.sort(key=lambda x:x["utc_date"],reverse=True)
    prior=prior[:VERIFY_WINDOW]
    if not prior:
        raise Problem("Δεν βρέθηκαν ολοκληρωμένοι αγώνες στην ίδια διοργάνωση και σεζόν.",404)
    # Protect the daily call allowance: no partial run when the required uncached
    # official lineups exceed the remaining local or provider quota.
    missing=0
    for item in prior:
        path="/matches/"+valid(item["id"],"match")+"/lineups"
        api_key="api:"+json.dumps([path,[]],ensure_ascii=False)
        if cache_get(api_key) is None:
            missing+=1
    allowance=usage()
    remaining=LIMIT-allowance["calls"]
    if allowance["remote_remaining"] is not None:
        remaining=min(remaining,allowance["remote_remaining"])
    if missing>max(0,remaining-VERIFY_RESERVE):
        raise Problem("Δεν υπάρχουν αρκετές διαθέσιμες κλήσεις για έλεγχο. Χρειάζονται "+str(missing)+" και απομένουν "+str(remaining)+". Κρατάμε "+str(VERIFY_RESERVE)+" για τους σημερινούς αγώνες.",429)
    counts={}
    official=0
    for item in prior:
        historical=api("/matches/"+item["id"]+"/lineups",ttl=30*86400,allow404=True)
        if not isinstance(historical,dict) or historical.get("type") not in ("played","team_sheet") or not historical.get("confirmed"):
            continue
        team=next((historical.get(side) for side in ("home","away")
                  if isinstance(historical.get(side),dict) and historical[side].get("id")==tid),None)
        xi=team.get("starting_xi") if team else None
        if not isinstance(xi,list) or len(xi)!=11:
            continue
        ids=[p.get("id") for p in xi if isinstance(p,dict)]
        if len(ids)!=11 or any(not isinstance(pid,str) or not ID.fullmatch(pid) or not pid.startswith("player_") for pid in ids) or len(set(ids))!=11:
            continue
        official+=1
        for pid in ids:
            counts[pid]=counts.get(pid,0)+1
    if official==0:
        raise Problem("Οι προηγούμενοι αγώνες δεν έχουν διαθέσιμες επίσημες ενδεκάδες.",404)
    report={"starts":counts,"played":official,"eligible":len(prior),"window":"last_5",
            "verified":official==len(prior),"source":"past_official_lineups",
            "unavailable":len(prior)-official}
    cache_put(k,report,3600)
    app.logger.info("Verified lineup sample match=%s team=%s official=%d prior=%d",mid,tid,official,len(prior))
    return report

def sheet(mid):
    m=match(mid)
    s=lineup_raw(mid)
    # Capture newly announced official XI for future seasonal history.
    # A DB outage must never prevent displaying today's lineup.
    if isinstance(s,dict) and s.get("confirmed") and s.get("type") in ("played","team_sheet") and season_db.enabled():
        try: season_db.record_confirmed(m,s,"soccer-data:"+mid)
        except Exception: app.logger.exception("Could not persist official XI for %s",mid)
    if not s or not isinstance(s,dict):
        return {"ready":False,"confirmed":False,"kickoff":m.get("utc_date"),"message":"Δεν έχει ανακοινωθεί ενδεκάδα."}
    out=[]
    for side in ("home","away"):
        part=s.get(side) or {}
        mpart=m.get(side+"_team") or {}
        tid=part.get("id") or mpart.get("id")
        ts=cache_get("team-snapshot:"+mid+":"+str(tid))
        verified=None  # Never mix old five-match cache into whole-season figures
        # Prefer persistent whole-season history over the temporary last-5 sample.
        if season_db.enabled() and tid:
            try:
                season_report=season_db.summary(m,tid)
                if season_report.get("ready"):
                    verified={"starts":season_report["starts"],"played":season_report["played"],
                              "verified":season_report["verified"],"eligible":season_report["official"],
                              "window":"season","official":season_report["official"]}
            except Exception: app.logger.exception("Could not load Neon season summary for %s",tid)
        starts=verified.get("starts",{}) if isinstance(verified,dict) else {}
        players=[]
        for p in part.get("starting_xi") or []:
            players.append({"id":p.get("id"),"name":p.get("name"),"number":p.get("jersey_number"),"position":p.get("position"),"starts":starts.get(p.get("id")) if verified else None})
        out.append({"id":tid,"name":part.get("name") or mpart.get("name") or "Ομάδα","formation":part.get("formation") or "","played":verified.get("played") if verified else (ts.get("played") if isinstance(ts,dict) else None),"verified":verified.get("verified") if verified else None,"eligible":verified.get("eligible") if verified else None,"window":verified.get("window") if verified else None,"starting_xi":players})
    return {"ready":True,"confirmed":bool(s.get("confirmed")) and s.get("type") in ("team_sheet","played"),"type":s.get("type"),"kickoff":m.get("utc_date"),"home":out[0],"away":out[1]}

@app.get("/")
def index(): return render_template("index.html")

@app.get("/health")
def health(): return jsonify(ok=True)

@app.get("/api/status")
def status(): return jsonify(configured=bool(KEY),usage=usage(),verification_window=VERIFY_WINDOW,verification_reserve=VERIFY_RESERVE,scheduler_enabled=os.getenv("ENABLE_SCHEDULER")=="1",season_db_connected=season_db.enabled())

@app.get("/api/archive-status")
def archive_status():
    """Read-only history import progress. Does not call Soccer Data."""
    if not season_db.enabled():
        raise Problem("Το Neon δεν είναι συνδεδεμένο.",503)
    try: return jsonify(archive_11footy.archive_status())
    except Exception:
        app.logger.exception("Could not read historical archive status")
        raise Problem("Το ιστορικό δεν είναι διαθέσιμο.",503)


@app.get("/api/archive-teams")
def archive_teams():
    if not season_db.enabled(): raise Problem("Το Neon δεν είναι συνδεδεμένο.",503)
    league=request.args.get("league","PL")
    try: return jsonify(data=archive_11footy.archive_teams(league))
    except archive_11footy.ArchiveProblem as e: raise Problem(str(e),400)
    except Exception:
        app.logger.exception("Archive team lookup failed")
        raise Problem("Το ιστορικό δεν είναι διαθέσιμο.",503)


@app.get("/api/archive-team")
def archive_team():
    if not season_db.enabled(): raise Problem("Το Neon δεν είναι συνδεδεμένο.",503)
    league=request.args.get("league","PL")
    try:
        tid=int(request.args.get("team_id",""))
        return jsonify(archive_11footy.team_history(league,tid))
    except (ValueError, archive_11footy.ArchiveProblem) as e: raise Problem(str(e),400)
    except Exception:
        app.logger.exception("Archive player history failed")
        raise Problem("Το ιστορικό δεν είναι διαθέσιμο.",503)


@app.get("/api/open-fixtures")
def open_fixtures():
    """Research-only fixture discovery, NO Soccer Data quota used.

    Schedules are not team sheets. Keep them out of the lineup selector until
    a separately validated lineup source exists.
    """
    from open_matchday import fetch_day, FixtureSourceProblem
    day=request.args.get("date","")
    selected=tuple(s.strip() for s in request.args.get("leagues","england,italy").split(",") if s.strip())
    try:
        return jsonify(fetch_day(day,selected))
    except FixtureSourceProblem as e:
        raise Problem(str(e),400)


@app.get("/api/matches")
def matches():
    d=request.args.get("date","")
    try:
        day=datetime.strptime(d,"%Y-%m-%d")
        off=day.replace(tzinfo=ZoneInfo("Europe/Athens")).utcoffset()
        hours=int(off.total_seconds()//3600)
        tz=("{:+03d}:00".format(hours))
    except (TypeError,ValueError):
        raise Problem("Μη έγκυρη ημερομηνία.")
    data=api("/matches",{"date_from":d,"date_to":d,"utc_offset":tz,"sort":"utc_date","per_page":100},ttl=900)
    return jsonify(data=data or [],note="Πρώτη σελίδα, έως 100 αγώνες.")

@app.get("/api/lineup")
def lineup():
    return jsonify(sheet(valid(request.args.get("match_id"),"match")))

@app.get("/api/season-team")
def season_team():
    if not season_db.enabled(): raise Problem("Η μόνιμη βάση Lineup Lens δεν έχει συνδεθεί.",503)
    mid=valid(request.args.get("match_id"),"match")
    tid=valid(request.args.get("team_id"),"team")
    m=match(mid)
    if tid not in ((m.get("home_team") or {}).get("id"),(m.get("away_team") or {}).get("id")):
        raise Problem("Η ομάδα δεν ανήκει στον αγώνα.",400)
    try: return jsonify(season_db.summary(m,tid))
    except Exception:
        app.logger.exception("Neon season read failed")
        raise Problem("Η βάση ιστορικού δεν είναι διαθέσιμη.",503)


@app.post("/api/season-team")
def collect_season_team():
    """Explicit, conservative on-demand full-season backfill.

    Each click handles at most five historical XIs and preserves a minimum
    reserve of ten provider calls. On Render Free there is no guaranteed
    continuously running worker, so collection resumes on the next click.
    """
    if not season_db.enabled(): raise Problem("Η μόνιμη βάση Lineup Lens δεν έχει συνδεθεί.",503)
    payload=request.get_json(silent=True) or {}
    mid=valid(payload.get("match_id"),"match")
    tid=valid(payload.get("team_id"),"team")
    m=match(mid)
    if tid not in ((m.get("home_team") or {}).get("id"),(m.get("away_team") or {}).get("id")):
        raise Problem("Η ομάδα δεν ανήκει στον αγώνα.",400)
    try:
        scan=season_db.last_scan(m,tid)
        need_scan=scan is None or (datetime.now(timezone.utc)-scan["fixture_list_at"]).total_seconds()>6*3600
        if need_scan:
            sid=valid(m.get("season_id"),"season")
            cid=valid(m.get("competition_id"),"competition")
            listing=api("/matches",{"team_id":tid,"competition_id":cid,"season_id":sid,
                                   "status":"finished","sort":"-utc_date","per_page":100},ttl=6*3600)
            season_db.record_fixture_list(m,tid,listing)
        allowance=usage()
        remaining=max(0,LIMIT-allowance["calls"])
        if allowance["remote_remaining"] is not None:
            remaining=min(remaining,allowance["remote_remaining"])
        batch=min(5,max(0,remaining-VERIFY_RESERVE))
        candidates=season_db.pending_matches(m,tid,batch) if batch else []
        fetched=0
        unavailable=0
        stopped=None
        for item in candidates:
            hid=item["match_id"]
            try:
                raw=api("/matches/"+valid(hid,"match")+"/lineups",ttl=30*86400,allow404=True)
                if not isinstance(raw,dict):
                    season_db.record_missing(hid)
                    unavailable+=1
                    continue
                previous={"id":hid,"season_id":item["season_id"],
                          "competition_id":item["competition_id"],"utc_date":item["kickoff_utc"].isoformat(),
                          "home_team":{"id":item["home_team_id"]},
                          "away_team":{"id":item["away_team_id"]},"status":"finished"}
                try:
                    season_db.record_confirmed(previous,raw,"soccer-data:"+hid)
                    fetched+=1
                except season_db.InvalidXI:
                    season_db.record_missing(hid)
                    unavailable+=1
            except Problem as e:
                stopped=str(e)
                break
        report=season_db.summary(m,tid)
        report.update(imported=fetched,unavailable=unavailable,api_remaining=remaining,
                      stopped=stopped,batch_size=batch)
        return jsonify(report)
    except Problem: raise
    except (ValueError,KeyError,TypeError) as e:
        raise Problem("Αδυναμία συλλογής ιστορικού: "+str(e),422)
    except Exception:
        app.logger.exception("Neon season collection failed")
        raise Problem("Η συλλογή ιστορικού απέτυχε. Τα ήδη αποθηκευμένα στοιχεία παραμένουν.",503)


@app.get("/api/team")
def team():
    mid=valid(request.args.get("match_id"),"match")
    tid=valid(request.args.get("team_id"),"team")
    return jsonify(played=team_snap(mid,match(mid),tid))

@app.get("/api/verified-team")
def verified_team():
    mid=valid(request.args.get("match_id"),"match")
    tid=valid(request.args.get("team_id"),"team")
    return jsonify(verified_team_snap(mid,match(mid),tid))

@app.get("/api/player")
def player():
    mid=valid(request.args.get("match_id"),"match")
    pid=valid(request.args.get("player_id"),"player")
    return jsonify(player_snap(mid,match(mid),pid))

@app.post("/api/watch")
def watch():
    payload=request.get_json(silent=True) or {}
    mid=valid(payload.get("match_id"),"match")
    m=match(mid)
    if not before_kickoff(m): raise Problem("Αυτός ο αγώνας έχει ξεκινήσει.",409)
    ko=m.get("utc_date")
    if not ko: raise Problem("Δεν υπάρχει ώρα έναρξης.")
    label=(m.get("home_team") or {}).get("name","")+" – "+(m.get("away_team") or {}).get("name","")
    with database() as c:
        c.execute("INSERT INTO watch(match_id,kickoff,label,status) VALUES(?,?,?,'watching') ON CONFLICT(match_id) DO UPDATE SET kickoff=excluded.kickoff,label=excluded.label,status='watching'",(mid,ko,label))
    enabled=os.getenv("ENABLE_SCHEDULER")=="1"
    return jsonify(ok=True,enabled=enabled,message="Ο αγώνας μπήκε στη λίστα.")

@app.get("/api/watches")
def watches():
    with database() as c:
        rows=[dict(r) for r in c.execute("SELECT * FROM watch ORDER BY kickoff DESC LIMIT 30").fetchall()]
    return jsonify(data=rows,enabled=os.getenv("ENABLE_SCHEDULER")=="1")

def monitor_tick():
    if not KEY: return
    now=datetime.now(timezone.utc)
    with database() as c:
        rows=[dict(r) for r in c.execute("SELECT * FROM watch WHERE status IN ('watching','fetching')").fetchall()]
    for r in rows:
        mid=r["match_id"]
        try:
            kick=datetime.fromisoformat(r["kickoff"].replace("Z","+00:00"))
            minutes=(kick-now).total_seconds()/60
            if minutes<=0:
                with database() as c: c.execute("UPDATE watch SET status='expired' WHERE match_id=?",(mid,))
                continue
            if minutes>65 or time.time()-r["last_check"]<900: continue
            with database() as c: c.execute("UPDATE watch SET last_check=? WHERE match_id=?",(time.time(),mid))
            s=lineup_raw(mid)
            if not s or s.get("type")!="team_sheet" or not s.get("confirmed"): continue
            if len((s.get("home") or {}).get("starting_xi") or [])!=11 or len((s.get("away") or {}).get("starting_xi") or [])!=11: continue
            with database() as c: c.execute("UPDATE watch SET status='fetching' WHERE match_id=?",(mid,))
            m=match(mid)
            if not before_kickoff(m): continue
            # Do not spend 22 per-player stat calls when the official XI arrives.
            with database() as c: c.execute("UPDATE watch SET status='ready' WHERE match_id=?",(mid,))
        except Problem as e:
            app.logger.warning("Monitor %s: %s",mid,e)
            if e.status==429: break
        except Exception:
            app.logger.exception("Monitor failed for %s",mid)

def monitor():
    while True:
        try: monitor_tick()
        except Exception: app.logger.exception("Monitor loop failed")
        time.sleep(60)

if os.getenv("ENABLE_SCHEDULER")=="1":
    threading.Thread(target=monitor,daemon=True,name="lineup-monitor").start()

def _first_private_archive_import():
    """One-time archive recovery after deploy; never blocks /health or requests."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439817) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Archive backfill is already running in another worker")
                return
            try:
                archive_11footy.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439817)")
    except Exception:
        app.logger.exception("Private 11footy import failed — existing application unaffected")

if os.getenv("LINEUP_ARCHIVE_BACKFILL")=="1" and season_db.enabled():
    threading.Thread(target=_first_private_archive_import,
                     name="private-lineup-history-import",daemon=True).start()

def _one_time_greek_backfill():
    """Read-only ESPN fetch + isolated Neon transaction. Never affects paid provider."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439818) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Greek league history import already running")
                return
            try:
                archive_espn_greece.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439818)")
    except Exception:
        app.logger.exception("Private Greek Super League history import failed")

if os.getenv("LINEUP_GREEK_BACKFILL")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_greek_backfill,
                     name="private-greek-superleague-import",daemon=True).start()


def _one_time_belgium_backfill():
    """Confirmed Belgian starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439819) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Belgian league history import already running")
                return
            try:
                archive_espn_belgium.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439819)")
    except Exception:
        app.logger.exception("Private Belgian Pro League history import failed")

if os.getenv("LINEUP_BELGIUM_BACKFILL")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_belgium_backfill,
                     name="private-belgian-proleague-import",daemon=True).start()


def _one_time_denmark_backfill():
    """Confirmed Danish starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439820) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Danish league history import already running")
                return
            try:
                archive_espn_denmark.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439820)")
    except Exception:
        app.logger.exception("Private Danish Superliga history import failed")

if os.getenv("LINEUP_DENMARK_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_denmark_backfill,
                     name="private-danish-superliga-import",daemon=True).start()


def _one_time_germany2_backfill():
    """Confirmed German starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439821) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("German league history import already running")
                return
            try:
                archive_espn_germany2.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439821)")
    except Exception:
        app.logger.exception("Private German 2. Bundesliga history import failed")

if os.getenv("LINEUP_GERMANY2_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_germany2_backfill,
                     name="private-german-bundesliga2-import",daemon=True).start()


def _one_time_norway_backfill():
    """Confirmed Norwegian starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439822) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Norwegian league history import already running")
                return
            try:
                archive_espn_norway.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439822)")
    except Exception:
        app.logger.exception("Private Norwegian Eliteserien history import failed")

if os.getenv("LINEUP_NORWAY_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_norway_backfill,
                     name="private-norwegian-eliteserien-import",daemon=True).start()


def _one_time_netherlands_backfill():
    """Confirmed Dutch starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439823) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Dutch league history import already running")
                return
            try:
                archive_espn_netherlands.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439823)")
    except Exception:
        app.logger.exception("Private Dutch Eredivisie history import failed")

if os.getenv("LINEUP_NETHERLANDS_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_netherlands_backfill,
                     name="private-dutch-eredivisie-import",daemon=True).start()


def _one_time_turkey_backfill():
    """Confirmed Turkish starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439824) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Turkish league history import already running")
                return
            try:
                archive_espn_turkey.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439824)")
    except Exception:
        app.logger.exception("Private Turkish Super Lig history import failed")

if os.getenv("LINEUP_TURKEY_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_turkey_backfill,
                     name="private-turkish-superlig-import",daemon=True).start()


def _one_time_scotland_backfill():
    """Confirmed Scottish starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439825) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Scottish league history import already running")
                return
            try:
                archive_espn_scotland.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439825)")
    except Exception:
        app.logger.exception("Private Scottish Premiership history import failed")

if os.getenv("LINEUP_SCOTLAND_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_scotland_backfill,
                     name="private-scottish-premiership-import",daemon=True).start()


def _one_time_sweden_backfill():
    """Confirmed Swedish starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439826) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Swedish league history import already running")
                return
            try:
                archive_espn_sweden.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439826)")
    except Exception:
        app.logger.exception("Private Swedish Allsvenskan history import failed")

if os.getenv("LINEUP_SWEDEN_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_sweden_backfill,
                     name="private-swedish-allsvenskan-import",daemon=True).start()


def _one_time_ucl_backfill():
    """Confirmed Champions League starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439827) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Champions League league history import already running")
                return
            try:
                archive_espn_ucl.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439827)")
    except Exception:
        app.logger.exception("Private UEFA Champions League history import failed")

if os.getenv("LINEUP_UCL_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_ucl_backfill,
                     name="private-uefa-champions-league-import",daemon=True).start()


def _one_time_uel_backfill():
    """Confirmed Europa League starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439828) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Europa League league history import already running")
                return
            try:
                archive_espn_uel.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439828)")
    except Exception:
        app.logger.exception("Private UEFA Europa League history import failed")

if os.getenv("LINEUP_UEL_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_uel_backfill,
                     name="private-uefa-europa-league-import",daemon=True).start()


def _one_time_uecl_backfill():
    """Confirmed Conference League starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439829) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Conference League league history import already running")
                return
            try:
                archive_espn_uecl.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439829)")
    except Exception:
        app.logger.exception("Private UEFA Conference League history import failed")

if os.getenv("LINEUP_UECL_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_uecl_backfill,
                     name="private-uefa-conference-league-import",daemon=True).start()


def _one_time_pl_delta_backfill():
    """Confirmed Premier League delta starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439830) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Premier League delta league history import already running")
                return
            try:
                archive_espn_pl_delta.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439830)")
    except Exception:
        app.logger.exception("Private UEFA Premier League delta history import failed")

if os.getenv("LINEUP_PL_DELTA_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_pl_delta_backfill,
                     name="private-premier-league-delta-import",daemon=True).start()


def _one_time_sa_delta_backfill():
    """Confirmed Serie A delta starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439831) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Serie A delta league history import already running")
                return
            try:
                archive_espn_sa_delta.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439831)")
    except Exception:
        app.logger.exception("Private UEFA Serie A delta history import failed")

if os.getenv("LINEUP_SA_DELTA_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_sa_delta_backfill,
                     name="private-serie-a-delta-import",daemon=True).start()


def _one_time_ll_delta_backfill():
    """Confirmed Spanish La Liga delta starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439832) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("Spanish La Liga delta league history import already running")
                return
            try:
                archive_espn_ll_delta.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439832)")
    except Exception:
        app.logger.exception("Private UEFA Spanish La Liga delta history import failed")

if os.getenv("LINEUP_LL_DELTA_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_ll_delta_backfill,
                     name="private-ll-delta-import",daemon=True).start()


def _one_time_bl_delta_backfill():
    """Confirmed German Bundesliga delta starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439833) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("German Bundesliga delta league history import already running")
                return
            try:
                archive_espn_bl_delta.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439833)")
    except Exception:
        app.logger.exception("Private UEFA German Bundesliga delta history import failed")

if os.getenv("LINEUP_BL_DELTA_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_bl_delta_backfill,
                     name="private-bl-delta-import",daemon=True).start()


def _one_time_l1_delta_backfill():
    """Confirmed French Ligue 1 delta starters, ESPN read-only fetch, isolated Neon write."""
    try:
        with season_db.db() as conn:
            granted=conn.execute("SELECT pg_try_advisory_lock(614439834) AS acquired").fetchone()
            if not granted or not granted["acquired"]:
                app.logger.info("French Ligue 1 delta league history import already running")
                return
            try:
                archive_espn_l1_delta.import_all(log=app.logger.info)
            finally:
                conn.execute("SELECT pg_advisory_unlock(614439834)")
    except Exception:
        app.logger.exception("Private UEFA French Ligue 1 delta history import failed")

if os.getenv("LINEUP_L1_DELTA_BACKFILL","1")=="1" and season_db.enabled():
    threading.Thread(target=_one_time_l1_delta_backfill,
                     name="private-l1-delta-import",daemon=True).start()


@app.get("/api/archive-daily-status")
def archive_daily_status():
    if not season_db.enabled():raise Problem("Το Neon δεν είναι συνδεδεμένο.",503)
    return jsonify(enabled=os.getenv("LINEUP_DAILY_ARCHIVE","1")=="1",data=archive_daily.status(),
                   note="11:00 Europe/Athens, catch-up on wake; historical completed matches only.")

if os.getenv("LINEUP_DAILY_ARCHIVE","1")=="1" and season_db.enabled():
    threading.Thread(target=archive_daily.loop,daemon=True,name="private-daily-archive").start()


@app.get("/api/live-fixtures")
def live_fixtures():
    if not season_db.enabled():raise Problem("Neon μη διαθέσιμη",503)
    try:day=datetime.strptime(request.args.get("date",""),"%Y-%m-%d").date()
    except ValueError:raise Problem("Μη έγκυρη ημερομηνία")
    return jsonify(live_matchday.fixtures(day))

@app.post("/api/live-lineup/collect")
def collect_live_lineup():
    if not PASS or not season_db.enabled():raise Problem("Μη διαθέσιμη χειροκίνητη συλλογή.",503)
    if not request.is_json or request.headers.get("Sec-Fetch-Site")=="cross-site":
        raise Problem("Μη έγκυρο αίτημα.",400)
    body=request.get_json(silent=True)
    mid=body.get("match_id") if isinstance(body,dict) else None
    if isinstance(mid,bool) or not isinstance(mid,(str,int)) or not str(mid).isdigit():
        raise Problem("Μη έγκυρος αγώνας.")
    mid=int(mid)
    if not 500000000<mid<1000000000:raise Problem("Μη έγκυρος αγώνας.")
    try:response=jsonify(live_matchday.manual_collect(mid))
    except ValueError as exc:raise Problem(str(exc))
    response.headers["Cache-Control"]="no-store, private"
    return response

@app.get("/api/live-lineup")
def live_lineup():
    try:
        mid=int(request.args.get("match_id",""))
        if not 500000000<mid<1000000000:raise ValueError("Μη έγκυρος αγώνας")
        response=jsonify(live_matchday.lineup(mid))
        response.headers['Cache-Control']='no-store, max-age=0'
        return response
    except ValueError as exc:raise Problem(str(exc))

if season_db.enabled() and os.getenv("LINEUP_LIVE_ESPN","1")=="1":
    threading.Thread(target=live_matchday.loop,daemon=True,name="espn-live-matchday").start()

if season_db.enabled() and os.getenv("LINEUP_RESULTS","1")=="1":
    threading.Thread(target=archive_results.loop,daemon=True,name="espn-archive-results").start()

# One-off research check; no recurring API polling or change to the live lineup source.
if season_db.enabled():
    import soccer_data_probe
    threading.Thread(target=soccer_data_probe.run,args=(api,bool(KEY),usage),daemon=True,name="soccer-data-oneoff-probe").start()

# Independent player statistics archive. No change to SharpVision or ESPN lineups.
if KEY and season_db.enabled() and os.getenv("LINEUP_SOCCER_STATS","1")=="1":
    import soccer_stats_archive
    threading.Thread(target=soccer_stats_archive.loop,args=(api,usage),daemon=True,name="soccer-stats-pl-pilot").start()

# Independent ESPN historical player stats. All supported leagues, persistent checkpoints,
# no Soccer Data calls and no changes to the confirmed lineup archive.
if season_db.enabled() and PASS and os.getenv("LINEUP_ESPN_PLAYER_STATS","1")=="1":
    import espn_player_metrics
    threading.Thread(target=espn_player_metrics.loop,daemon=True,name="private-espn-player-metrics").start()

# Independent data coverage monitoring; refreshes while the service is awake.
if season_db.enabled() and PASS:
    import data_quality
    threading.Thread(target=data_quality.loop,daemon=True,name="private-data-quality").start()

@app.get("/api/data-quality")
def data_quality_status():
    if not PASS or not season_db.enabled():raise Problem("Μη διαθέσιμος έλεγχος.",503)
    import data_quality
    response=jsonify(data_quality.summary())
    response.headers["Cache-Control"]="no-store, private"
    return response

# Private, non-commercial 11footy stats backfill. Separate storage; no API calls.
def _private_11footy_stats_backfill():
    time.sleep(20)
    try:
        import private_11footy_stats
        private_11footy_stats.run(log=app.logger.info)
    except Exception as exc:
        app.logger.warning("Private stats backfill paused: %s",type(exc).__name__)

if season_db.enabled() and PASS and os.getenv("LINEUP_PRIVATE_STATS_IMPORT","1")=="1":
    threading.Thread(target=_private_11footy_stats_backfill,daemon=True,name="private-11footy-stats").start()

@app.get("/api/private-player-totals")
def private_player_totals():
    if not PASS or not season_db.enabled():raise Problem("Μη διαθέσιμα ιδιωτικά στατιστικά.",503)
    import private_player_totals as player_totals
    try:
        data=player_totals.get_stats(request.args.get("mode",""),int(request.args.get("match_id","")),int(request.args.get("team_id","")),int(request.args.get("player_id","")))
    except ValueError as exc:raise Problem(str(exc),400)
    response=jsonify(data)
    response.headers["Cache-Control"]="no-store, private"
    return response

# Private pilot: no new external API calls for evaluation.
@app.get("/api/lineup-footprint")
def lineup_footprint():
    if not PASS or not season_db.enabled():raise Problem("Μη διαθέσιμη ανάλυση.",503)
    import lineup_footprint as footprint
    try:
        mid=int(request.args.get("match_id",""))
        if not 500000000<mid<1000000000:raise ValueError("Μη έγκυρος αγώνας")
        response=jsonify(footprint.for_match(mid))
    except ValueError as exc:raise Problem(str(exc),400)
    response.headers["Cache-Control"]="no-store, private"
    return response

def _private_sub_stats_backfill():
    time.sleep(20)
    try:
        import private_11footy_subs
        private_11footy_subs.run()
    except Exception as exc:
        app.logger.warning("Private substitutes backfill paused: %s",type(exc).__name__)

if season_db.enabled() and PASS and os.getenv("LINEUP_PRIVATE_SUB_STATS","1")=="1":
    threading.Thread(target=_private_sub_stats_backfill,daemon=True,name="private-11footy-subs").start()

# One-time per-version private coverage audit. No external API requests.
def _footprint_historical_audit():
    time.sleep(8)
    try:
        import footprint_audit
        footprint_audit.run()
    except Exception as exc:
        app.logger.warning("Footprint audit held: %s",type(exc).__name__)

if season_db.enabled() and PASS and os.getenv("LINEUP_FOOTPRINT_AUDIT","1")=="1":
    threading.Thread(target=_footprint_historical_audit,daemon=True,name="private-footprint-audit").start()

# Private end-to-end startup smoke check. No external API requests.
# Exercise the real authenticated JSON route using recent confirmed fixtures.
def _summary_smoke_check():
    time.sleep(8)
    version="2026-11-27-summary-v1"
    try:
        from psycopg.types.json import Jsonb
        with season_db.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS lineup_summary_smoke(
                version text NOT NULL, match_id integer NOT NULL,
                http_status integer NOT NULL, result jsonb NOT NULL,
                checked_at timestamptz NOT NULL DEFAULT now(),
                PRIMARY KEY(version,match_id))""")
            rows=db.execute("""SELECT f.match_id FROM lineup_live_fixtures f
                WHERE f.announced IS NOT NULL AND f.kickoff_utc>=now()-interval '30 hours'
                AND f.kickoff_utc<=now()+interval '3 hours'
                AND NOT EXISTS(SELECT 1 FROM lineup_summary_smoke s
                    WHERE s.version=%s AND s.match_id=f.match_id AND s.http_status=200)
                ORDER BY f.kickoff_utc DESC LIMIT 16""",(version,)).fetchall()
        for row in rows:
            mid=row["match_id"]
            try:
                with app.test_client() as client:
                    response=client.get("/api/lineup-footprint",query_string={"match_id":str(mid)},auth=("smoke",PASS))
                    data=response.get_json(silent=True) or {}
                    status=response.status_code
                    if status==200 and (not data.get("ready") or len(data.get("teams",[]))!=2 or
                        not all(t.get("findings") and len(t.get("lines",[]))==4 for t in data["teams"])):
                        status=422
                    result={"ready":bool(data.get("ready")),"teams":[{"name":t.get("name"),"findings":t.get("findings",[])}
                        for t in data.get("teams",[])]} if status==200 else {"error":"summary validation failed"}
                with season_db.db() as db:
                    db.execute("""INSERT INTO lineup_summary_smoke(version,match_id,http_status,result)
                        VALUES(%s,%s,%s,%s) ON CONFLICT(version,match_id) DO UPDATE SET
                        http_status=excluded.http_status,result=excluded.result,checked_at=now()""",(version,mid,status,Jsonb(result)))
            except Exception as exc:
                app.logger.warning("Summary smoke held %s: %s",mid,type(exc).__name__)
        app.logger.info("Private summary smoke checked %s fixtures",len(rows))
    except Exception as exc:
        app.logger.warning("Summary smoke held: %s",type(exc).__name__)

if season_db.enabled() and PASS and os.getenv("LINEUP_SUMMARY_SMOKE","1")=="1":
    threading.Thread(target=_summary_smoke_check,daemon=True,name="private-summary-smoke").start()

# Verified FPL played-player data and private post-import smoke check.
# No provider API requests. Audit results are recomputed, not a locked forecast.
def _private_fpl_played_backfill():
    time.sleep(20)
    try:
        import private_fpl_played
        private_fpl_played.run()
        import lineup_footprint
        for mid in (901879225,901888240,901915521,901882791):
            try:
                result=lineup_footprint.for_match(mid)
                with season_db.db() as db:
                    db.execute("""CREATE TABLE IF NOT EXISTS lineup_footprint_smoke (
                        version text NOT NULL,match_id integer NOT NULL,
                        result jsonb NOT NULL,checked_at timestamptz NOT NULL DEFAULT now(),
                        PRIMARY KEY(version,match_id))""")
                    db.execute("""INSERT INTO lineup_footprint_smoke(version,match_id,result)
                        VALUES(%s,%s,%s::jsonb) ON CONFLICT(version,match_id)
                        DO UPDATE SET result=excluded.result,checked_at=now()""",
                        ("goal-context-v1",mid,json.dumps(result,ensure_ascii=False,allow_nan=False)))
            except Exception as exc:
                app.logger.warning("Footprint smoke held %s: %s",mid,type(exc).__name__)
    except Exception as exc:
        app.logger.warning("FPL played import held: %s",type(exc).__name__)

if season_db.enabled() and PASS and os.getenv("LINEUP_FPL_PLAYED","1")=="1":
    threading.Thread(target=_private_fpl_played_backfill,daemon=True,name="private-fpl-played").start()

def _shrinkage_historical_audit():
    time.sleep(20)
    try:
        import lineup_shrinkage_audit
        lineup_shrinkage_audit.run()
    except Exception as exc:
        app.logger.warning("Shrinkage historical audit held: %s",type(exc).__name__)

if season_db.enabled() and PASS and os.getenv("LINEUP_SHRINKAGE_AUDIT","1")=="1":
    threading.Thread(target=_shrinkage_historical_audit,daemon=True,name="private-shrinkage-audit").start()

if __name__=="__main__":
    from waitress import serve
    serve(app,host="0.0.0.0",port=int(os.getenv("PORT","8000")),threads=4)
