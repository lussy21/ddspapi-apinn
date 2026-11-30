"""Automatic source coverage and disagreement audit. Never changes source rows.
One snapshot per completed fixture; disagreements are not silently resolved.
"""
import time
import season_db
LOCK=614439874
REQUIRED=("lineup_private_match_stats","lineup_private_sub_stats","lineup_espn_player_metrics","lineup_espn_stats_state","soccer_stats_verified_match_players","lineup_fpl_played_metrics")
def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS lineup_data_quality (
      match_id integer PRIMARY KEY, competition_code text NOT NULL,
      best_starters integer NOT NULL, sources integer NOT NULL, compared_players integer NOT NULL,
      conflicts integer NOT NULL, checked_at timestamptz NOT NULL DEFAULT now())""")
    db.execute("""CREATE TABLE IF NOT EXISTS lineup_data_quality_conflicts (
      match_id integer NOT NULL,team_id integer NOT NULL,player_id integer NOT NULL,
      PRIMARY KEY(match_id,team_id,player_id))""")
    db.execute("""CREATE INDEX IF NOT EXISTS lineup_quality_conflict_player_idx
      ON lineup_data_quality_conflicts(team_id,player_id)""")
def run():
    with season_db.db() as db:
        setup(db)
        if not db.execute("SELECT pg_try_advisory_xact_lock(%s) ok",(LOCK,)).fetchone()["ok"]:return
        for table in REQUIRED:
            if not db.execute("SELECT to_regclass(%s) t",("public."+table,)).fetchone()["t"]:
                raise ValueError("Source table unavailable: "+table)
        db.execute("""CREATE TEMP TABLE quality_valid ON COMMIT DROP AS
          WITH raw AS (
          SELECT '11footy' src,p.match_id,p.team_id,p.player_id,(p.metrics->>'goals')::numeric goals,
          (p.metrics->>'assists')::numeric assists,(p.metrics->>'minutes_played')::numeric mins
          FROM lineup_private_match_stats p WHERE p.source='11footy' AND p.release_name='11footy-2026-11-10'
          UNION ALL SELECT '11footy',p.match_id,p.team_id,p.player_id,(p.metrics->>'goals')::numeric,
          (p.metrics->>'assists')::numeric,(p.metrics->>'minutes_played')::numeric
          FROM lineup_private_sub_stats p WHERE p.release_name='11footy-2026-11-10'
          UNION ALL SELECT 'espn',p.match_id,p.team_id,p.player_id,(p.metrics->>'goals')::numeric,
          (p.metrics->>'assists')::numeric,p.minutes FROM lineup_espn_player_metrics p
          JOIN lineup_espn_stats_state z USING(match_id) WHERE z.status='complete'
          UNION ALL SELECT 'soccer_data',p.match_id,p.team_id,p.canonical_player_id,p.goals,p.assists,p.minutes
          FROM soccer_stats_verified_match_players p WHERE p.season_year=2026 AND (p.started OR p.minutes>0)
          UNION ALL SELECT 'fpl_elo',p.match_id,p.team_id,p.player_id,(p.metrics->>'goals')::numeric,
          (p.metrics->>'assists')::numeric,p.minutes FROM lineup_fpl_played_metrics p)
          SELECT src,p.match_id,p.team_id,p.player_id,max(goals) goals,max(assists) assists,max(mins) mins
          FROM raw p JOIN archive_matches a USING(match_id) JOIN archive_match_results r USING(match_id)
          WHERE a.season_year=2026 AND a.kickoff_utc<now() AND r.home_goals IS NOT NULL AND r.away_goals IS NOT NULL
          AND p.team_id IN(a.home_team_id,a.away_team_id) AND p.player_id IS NOT NULL AND goals>=0 AND assists>=0 AND mins BETWEEN 0 AND 150
          GROUP BY 1,2,3,4 HAVING count(*)=1""")
        db.execute("""CREATE TEMP TABLE quality_compare ON COMMIT DROP AS
          SELECT match_id,team_id,player_id,(count(DISTINCT goals)>1 OR count(DISTINCT assists)>1) conflict
          FROM quality_valid GROUP BY 1,2,3 HAVING count(DISTINCT src)>1""")
        db.execute("DELETE FROM lineup_data_quality_conflicts")
        db.execute("""INSERT INTO lineup_data_quality_conflicts SELECT match_id,team_id,player_id
          FROM quality_compare WHERE conflict""")
        db.execute("""WITH cover AS (
          SELECT v.match_id,v.src,count(*)::int n FROM quality_valid v JOIN archive_starters s
          ON s.match_id=v.match_id AND s.team_id=v.team_id AND s.player_id=v.player_id GROUP BY 1,2
          ), c AS (SELECT match_id,max(n) best,count(*)::int sources FROM cover GROUP BY 1),
          x AS (SELECT match_id,count(*)::int compared,count(*) FILTER(WHERE conflict)::int conflicts
          FROM quality_compare GROUP BY 1)
          INSERT INTO lineup_data_quality(match_id,competition_code,best_starters,sources,compared_players,conflicts,checked_at)
          SELECT a.match_id,a.competition_code,coalesce(c.best,0),coalesce(c.sources,0),coalesce(x.compared,0),coalesce(x.conflicts,0),now()
          FROM archive_matches a JOIN archive_match_results r USING(match_id)
          LEFT JOIN c USING(match_id) LEFT JOIN x USING(match_id)
          WHERE a.season_year=2026 AND a.kickoff_utc<now() AND r.home_goals IS NOT NULL AND r.away_goals IS NOT NULL
          ON CONFLICT(match_id) DO UPDATE SET competition_code=excluded.competition_code,best_starters=excluded.best_starters,
          sources=excluded.sources,compared_players=excluded.compared_players,conflicts=excluded.conflicts,checked_at=excluded.checked_at""")
        db.execute("""DELETE FROM lineup_data_quality q WHERE NOT EXISTS (SELECT 1 FROM archive_matches a
          JOIN archive_match_results r USING(match_id) WHERE a.match_id=q.match_id AND a.season_year=2026
          AND a.kickoff_utc<now() AND r.home_goals IS NOT NULL AND r.away_goals IS NOT NULL)""")
        summary=db.execute("""SELECT count(*) n,count(*) FILTER(WHERE best_starters=22) covered,
          coalesce(sum(conflicts),0) conflicts FROM lineup_data_quality""").fetchone()
        print("Data quality audit",dict(summary),flush=True)
def summary():
    with season_db.db() as db:
        if not db.execute("SELECT to_regclass('public.lineup_data_quality') t").fetchone()["t"]:return {"ready":False}
        rows=db.execute("""SELECT competition_code,count(*)::int matches,
          count(*) FILTER(WHERE best_starters=22)::int covered,
          count(*) FILTER(WHERE best_starters<>22)::int gaps,
          coalesce(sum(compared_players),0)::int compared,coalesce(sum(conflicts),0)::int conflicts,
          min(checked_at) checked_at FROM lineup_data_quality GROUP BY 1 ORDER BY 1""").fetchall()
        if not rows:return {"ready":False}
        checked=min(r["checked_at"] for r in rows)
        return {"ready":True,"checked_at":checked.isoformat(),"leagues":[dict(r,checked_at=r["checked_at"].isoformat()) for r in rows]}
def team_quality(db,code,tid,cutoff):
    if not db.execute("SELECT to_regclass('public.lineup_data_quality') t").fetchone()["t"]:return None
    return db.execute("""SELECT count(*)::int matches,
      count(*) FILTER(WHERE q.best_starters=22)::int covered,
      count(*) FILTER(WHERE q.match_id IS NULL)::int pending,
      coalesce(sum(q.conflicts),0)::int conflicts
      FROM archive_matches a JOIN archive_match_results r USING(match_id)
      LEFT JOIN lineup_data_quality q USING(match_id)
      WHERE a.season_year=2026 AND a.competition_code=%s AND %s IN(a.home_team_id,a.away_team_id)
      AND a.kickoff_utc<%s AND r.home_goals IS NOT NULL AND r.away_goals IS NOT NULL""",(code,tid,cutoff)).fetchone()
def loop():
    time.sleep(20)
    while True:
        try:run()
        except Exception as exc:print("Data quality audit held",type(exc).__name__,str(exc)[:180],flush=True)
        time.sleep(600)
