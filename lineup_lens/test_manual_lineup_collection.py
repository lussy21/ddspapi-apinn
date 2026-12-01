import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import live_matchday as lm

KICK=datetime(2026,12,1,18,tzinfo=timezone.utc)
PRE={"state":"pre","completed":False,"name":"STATUS_SCHEDULED"}
IN={"state":"in","completed":False,"name":"STATUS_IN_PROGRESS"}
FINAL={"state":"post","completed":True,"name":"STATUS_FULL_TIME"}

class Result:
    def __init__(self,value):self.value=value
    def fetchone(self):return self.value

class DB:
    def __init__(self, row, claim=True, save=True):
        self.row=row;self.claim=claim;self.save=save;self.writes=[]
    def execute(self,sql,params=()):
        if "SELECT * FROM lineup_live_fixtures" in sql:return Result(self.row)
        if "SET last_manual_check=now()" in sql:return Result({"last_manual_check":KICK} if self.claim else None)
        if "SET announced=" in sql or "SET late_announced=" in sql:
            self.writes.append((sql,params))
            return Result({"saved":True} if self.save else None)
        if "SELECT announced,late_announced,archived" in sql:return Result(self.row)
        raise AssertionError(sql)

class ManualCollection(unittest.TestCase):
    def row(self,**changes):
        return dict(dict(match_id=901000001,kickoff_utc=KICK,competition_code="TR1",
                         event={"id":"401000001"},archived=False,status="waiting",
                         announced=None,late_announced=None),**changes)
    def collect(self,row,status,checked,claim=True,save=True,parse_error=None):
        db=DB(row,claim,save)
        @contextmanager
        def connect():yield db
        with patch.object(lm.season_db,"db",connect),patch.object(lm,"setup"),patch.object(lm,"now",return_value=checked),patch.object(lm,"mod_for",return_value=(object(),None)),patch.object(lm,"get_summary",return_value=({},status)) as fetch,patch.object(lm,"parse_announced",return_value={"home":{},"away":{}},side_effect=parse_error):
            result=lm.manual_collect(row["match_id"])
        return result,db,fetch.call_count
    def test_pre_match_fresh_request(self):
        r,db,calls=self.collect(self.row(),PRE,KICK-timedelta(minutes=2))
        self.assertEqual((r["status"],calls),("saved",1))
        self.assertIn("kickoff_utc>now()",db.writes[0][0])
        self.assertIn("announced IS NOT DISTINCT FROM",db.writes[0][0])
        self.assertNotIn("checks=",db.writes[0][0])
    def test_late_never_backdated(self):
        r,db,calls=self.collect(self.row(),IN,KICK+timedelta(minutes=1))
        self.assertEqual((r["status"],calls),("late",1))
        self.assertIn("SET late_announced=",db.writes[0][0])
        self.assertIn("announced IS NULL",db.writes[0][0])
    def test_after_kickoff_pre_status_rejected(self):
        r,db,calls=self.collect(self.row(),PRE,KICK)
        self.assertEqual(r["status"],"waiting")
        self.assertEqual(db.writes,[])
    def test_cooldown_no_request(self):
        r,db,calls=self.collect(self.row(),PRE,KICK-timedelta(minutes=2),claim=False)
        self.assertEqual((r["status"],calls),("cooldown",0))
    def test_incomplete_preserves_existing(self):
        r,db,calls=self.collect(self.row(announced={"home":{},"away":{}}),PRE,KICK-timedelta(minutes=2),parse_error=ValueError("incomplete"))
        self.assertEqual(r["status"],"waiting")
        self.assertEqual(db.writes,[])
    def test_archived_no_request(self):
        r,db,calls=self.collect(self.row(archived=True),FINAL,KICK+timedelta(hours=2))
        self.assertEqual((r["status"],calls),("archived",0))
    def test_concurrent_saved_snapshot_preserved(self):
        r,db,calls=self.collect(self.row(announced={"home":{},"away":{}}),PRE,KICK-timedelta(minutes=2),save=False)
        self.assertEqual(r["status"],"available")
    def test_final_status_and_postponement(self):
        self.assertEqual(lm.manual_mode(self.row(),FINAL,KICK+timedelta(hours=2)),"late")
        with self.assertRaises(ValueError):
            lm.manual_mode(self.row(),dict(PRE,name="STATUS_POSTPONED"),KICK-timedelta(minutes=10))

if __name__=="__main__":unittest.main()
