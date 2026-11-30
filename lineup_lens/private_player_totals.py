"""Read-only, source-separated player totals as of selected fixture.
Never uses later matches or counts missing metrics as zero.
11footy data: CC BY-NC 4.0, private noncommercial use only.
"""
import season_db
METRICS={
    "espn":{k:k for k in ("minutes","goals","assists","shots","shots_on_target","saves","goals_conceded")},
    "11footy":{"minutes":"minutes_played","goals":"goals","assists":"assists","shots":"shots","shots_on_target":"shots_on_target","key_passes":"key_passes","saves":"saves"},
    "soccer_data":{k:k for k in ("minutes","goals","assists","shots","xg","xa","key_passes","tackles","interceptions","clearances","recoveries","duels_won","saves","passes","accurate_passes")},
    "fpl_elo":{k:k for k in ("minutes","goals","assists","shots","shots_on_target","xg","xa","chances_created","interceptions","clearances","recoveries","duels_won","saves","accurate_passes")}
}
def totals(rows,source,scope="played"):
    out={}
    for label,key in METRICS[source].items():
        values=[r.get(key) for r in rows if r.get(key) is not None]
        out[label]={"value":sum(values) if values else None,"matches":len(values)}
    return {"source":source,"matches":len(rows),"metrics":out,"scope":scope}
def get_stats(mode,mid,tid,pid):
    if mode not in ("live","archive") or any(type(x) is not int or not 0<x<2147483648 for x in (mid,tid,pid)):
        raise ValueError("Μη έγκυρα στοιχεία αγώνα ή παίκτη.")
    with season_db.db() as db:
        table="lineup_live_fixtures" if mode=="live" else "archive_matches"
        context=db.execute(f"SELECT competition_code,kickoff_utc FROM {table} WHERE match_id=%s",(mid,)).fetchone()
        if not context:raise ValueError("Ο αγώνας δεν βρέθηκε.")
        code=context["competition_code"];cutoff=context["kickoff_utc"]
        op="<" if mode=="live" else "<="
        args=(code,tid,pid,cutoff)
        n=db.execute(f"""SELECT count(*)::int n FROM archive_starters s JOIN archive_matches a USING(match_id)
          WHERE a.season_year=2026 AND a.competition_code=%s AND s.team_id=%s AND s.player_id=%s AND a.kickoff_utc{op}%s""",args).fetchone()["n"]
        sources=[]
        if db.execute("SELECT to_regclass('public.lineup_private_match_stats') AS t").fetchone()["t"]:
            rows=db.execute(f"""SELECT DISTINCT ON (p.match_id) p.match_id,p.metrics
              FROM lineup_private_match_stats p JOIN archive_matches a USING(match_id)
              WHERE p.source='11footy' AND a.season_year=2026 AND a.competition_code=%s
              AND p.team_id=%s AND p.player_id=%s AND a.kickoff_utc{op}%s
              ORDER BY p.match_id,p.imported_at DESC,p.release_name DESC""",args).fetchall()
            # Keep each match once, including verified substitute appearances.
            if db.execute("SELECT to_regclass('public.lineup_private_sub_stats') AS t").fetchone()["t"]:
                subs=db.execute(f"""SELECT DISTINCT ON (p.match_id) p.match_id,p.metrics
                  FROM lineup_private_sub_stats p JOIN archive_matches a USING(match_id)
                  WHERE p.release_name='11footy-2026-11-10' AND a.season_year=2026 AND a.competition_code=%s
                  AND p.team_id=%s AND p.player_id=%s AND a.kickoff_utc{op}%s
                  ORDER BY p.match_id,p.provider_player_id""",args).fetchall()
                seen={r["match_id"] for r in rows}
                rows=list(rows)+[r for r in subs if r["match_id"] not in seen]
            if rows:sources.append(totals([r["metrics"] for r in rows],"11footy"))
        if db.execute("SELECT to_regclass('public.soccer_stats_verified_match_players') AS t").fetchone()["t"]:
            rows=db.execute(f"""SELECT DISTINCT ON (match_id) minutes,goals,assists,shots,xg,xa,key_passes,tackles,interceptions,clearances,recoveries,duels_won,saves,passes,accurate_passes
              FROM soccer_stats_verified_match_players WHERE season_year=2026 AND competition_code=%s
              AND team_id=%s AND canonical_player_id=%s AND kickoff_utc{op}%s AND (started OR minutes>0)
              ORDER BY match_id,provider_player_id""",args).fetchall()
            if rows:sources.append(totals(rows,"soccer_data"))
        if (db.execute("SELECT to_regclass('public.lineup_espn_player_metrics') AS t").fetchone()["t"]
                and db.execute("SELECT to_regclass('public.lineup_espn_stats_state') AS t").fetchone()["t"]):
            rows=db.execute(f"""SELECT p.minutes,p.metrics
              FROM lineup_espn_player_metrics p JOIN archive_matches a USING(match_id)
              JOIN lineup_espn_stats_state z USING(match_id)
              WHERE z.status='complete' AND a.season_year=2026 AND a.competition_code=%s
              AND p.team_id=%s AND p.player_id=%s AND a.kickoff_utc{op}%s""",args).fetchall()
            if rows:sources.append(totals([dict(r["metrics"],minutes=r["minutes"]) for r in rows],"espn"))
        # This repository explicitly permits use of its dataset with attribution.
        # Only the existing validated FPL research rows, not the Serie A report data.
        if code=="PL" and db.execute("SELECT to_regclass('public.lineup_fpl_played_metrics') AS t").fetchone()["t"]:
            rows=db.execute(f"""SELECT p.minutes,p.metrics FROM lineup_fpl_played_metrics p JOIN archive_matches a USING(match_id)
              WHERE a.season_year=2026 AND a.competition_code=%s AND p.team_id=%s AND p.player_id=%s AND a.kickoff_utc{op}%s""",args).fetchall()
            if rows:sources.append(totals([dict(r["metrics"],minutes=r["minutes"]) for r in rows],"fpl_elo"))
        elif code=="PL" and db.execute("SELECT to_regclass('public.lineup_research_verified_player_stats') AS t").fetchone()["t"]:
            rows=db.execute(f"""SELECT minutes,goals,assists,shots,shots_on_target,xg,xa,chances_created,interceptions,clearances,recoveries,duels_won,saves,accurate_passes
              FROM lineup_research_verified_player_stats
              WHERE source='fpl_elo' AND season_year=2026 AND competition_code=%s
              AND team_id=%s AND canonical_player_id=%s AND kickoff_utc{op}%s""",args).fetchall()
            if rows:sources.append(totals(rows,"fpl_elo",scope="starts"))
        sources.sort(key=lambda src:(min(src["metrics"].get(k,{}).get("matches",0) for k in ("minutes","goals","assists")),src["matches"]),reverse=True)
        quality=None
        if db.execute("SELECT to_regclass('public.lineup_data_quality_conflicts') t").fetchone()["t"]:
            quality=db.execute(f"""SELECT count(*)::int conflicts FROM lineup_data_quality_conflicts q
              JOIN archive_matches a USING(match_id) WHERE a.season_year=2026 AND a.competition_code=%s
              AND q.team_id=%s AND q.player_id=%s AND a.kickoff_utc{op}%s""",args).fetchone()
        return {"quality":quality,"competition":code,"starts":n,"cutoff":cutoff.isoformat(),"inclusive":mode=="archive","sources":sources,
                "note":"Καταγεγραμμένες συμμετοχές στην ίδια ομάδα/διοργάνωση. Οι πηγές δεν αθροίζονται."}
