import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import news02_v2 as v
import news02_restore as r
import news02_fetch as f

START="2026-12-21T00:00:00Z"
STOP="2026-12-29T00:00:00Z"
TIME="2026-12-21T03:30:00Z"
W=v.window(START,STOP)
AAVE=next(src for src in v.SOURCES if src[0]=="AAVE")
TRX=next(src for src in v.SOURCES if src[0]=="TRX")
FIL=next(src for src in v.SOURCES if src[0]=="FIL")

def record(src=AAVE,ident="123",title="[ARFC] Example",published="2026-12-21T01:00:00Z",observed=TIME,time_kind="source_publication_or_creation"):
    asset,kind,url=src
    if src==AAVE:
        link=f"https://governance.aave.com/t/example/{ident}"
    elif src==TRX:
        link=f"https://github.com/tronprotocol/java-tron/releases/tag/example-{ident}"
    else:
        link=f"https://status.filecoin.io/incidents/{ident}"
    return {"asset":asset,"kind":kind,"id":ident,"title":title,"url":link,"source_utc":published,
            "source_time_type":time_kind,"observed_utc":observed}

def snapshot(observed=TIME,records=None,success=None):
    if records is None: records={AAVE[2]:[record(observed=observed)]}
    success=set(v.SOURCE_BY_URL) if success is None else set(success)
    out=[]
    for src in v.SOURCES:
        asset,kind,url=src
        rs=records.get(url,[])
        out.append({"asset":asset,"kind":kind,"source":url,"state":("ok" if rs else "empty_or_filtered") if url in success else "error","records":rs if url in success else []})
    return {"schema_version":1,"observed_utc":observed,"sources":out}

def zip_state(state):
    bio=io.BytesIO()
    with zipfile.ZipFile(bio,"w") as z:
        z.writestr("state.json",json.dumps(state))
        z.writestr("report.json","{}")
    return bio.getvalue()

class CoreTests(unittest.TestCase):
    def test_original_source_checks(self):
        f.self_check()
        self.assertEqual(len(v.SOURCES),8)
    def test_window_bounded(self):
        for start,stop in [(START,"2026-12-30T00:00:00Z"),(STOP,START),("bad",STOP)]:
            with self.assertRaises(v.ContractError):v.window(start,stop)
    def test_utc_slot(self):
        self.assertEqual(v.z(v.slot_for(v.parse_time("2026-12-21T09:00:00+04:00"))),START)
        slots=v.expected_slots(v.parse_time("2026-12-21T06:00:00Z"),v.parse_time(STOP))
        self.assertEqual(len(slots),31)
    def test_repeat_across_checkpoint(self):
        state=v.blank_state(W)
        out=v.ingest(state,snapshot(),W)
        self.assertEqual(len(out["fresh_relevant"]),1)
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"state.json"
            v.atomic_json(p,state)
            restored=v.validate_state(v.read_json(p),W)
            later="2026-12-21T06:30:00Z"
            second=v.ingest(restored,snapshot(later),W)
            self.assertFalse(second["fresh_relevant"]);self.assertEqual(second["counts"]["repeated"],1)
            self.assertEqual(len(restored["seen"]),1)
    def test_replay_same_snapshot_rejected(self):
        state=v.blank_state(W);v.ingest(state,snapshot(),W)
        with self.assertRaises(v.ContractError):v.ingest(state,snapshot(),W)
    def test_partial_retry_only_failed(self):
        state=v.blank_state(W);missing=FIL[2]
        v.ingest(state,snapshot(success=set(v.SOURCE_BY_URL)-{missing}),W)
        kind,selected=v.plan_sources(state,W,v.parse_time("2026-12-21T04:00:00Z"))
        self.assertEqual((kind,selected),("retry_failed_sources",[FIL]))
        retry={"schema_version":1,"observed_utc":"2026-12-21T04:00:00Z","sources":[{"asset":FIL[0],"kind":FIL[1],"source":FIL[2],"state":"empty_or_filtered","records":[]}]}
        v.ingest(state,retry,W)
        self.assertEqual(v.plan_sources(state,W,v.parse_time("2026-12-21T05:00:00Z")),("slot_already_complete",[]))
    def test_attempt_cap(self):
        state=v.blank_state(W)
        for n in (1,2,3):
            obs=f"2026-12-21T0{n}:00:00Z"
            v.ingest(state,snapshot(obs,success=set()),W)
        self.assertEqual(v.plan_sources(state,W,v.parse_time("2026-12-21T04:00:00Z")),("attempt_cap",[]))
    def test_lateness_and_backlog(self):
        observed="2026-12-22T01:00:00Z"
        good=record(ident="1",published="2026-12-21T16:00:00Z",observed=observed)
        stale=record(ident="2",published=START,observed=observed)
        old=record(ident="3",published="2026-12-20T20:00:00Z",observed=observed)
        out=v.ingest(v.blank_state(W),snapshot(observed,{AAVE[2]:[good,stale,old]}),W)
        self.assertEqual(len(out["late_relevant"]),1)
        self.assertEqual(out["counts"]["stale_over_24h"],1)
        self.assertEqual(out["counts"]["backlog"],1)
    def test_review_only_and_unknown_timestamp(self):
        uncertain=record(FIL,ident="f1",title="Mainnet update",time_kind="rss_source_time_unqualified")
        research=record(ident="2",title="Ideas from independent researcher")
        future=record(ident="3",published="2026-12-21T04:00:00Z")
        out=v.ingest(v.blank_state(W),snapshot(records={FIL[2]:[uncertain],AAVE[2]:[research,future]}),W)
        self.assertEqual(out["counts"]["review_only"],1)
        self.assertEqual(out["counts"]["unverified_source_time"],1)
        self.assertEqual(out["counts"]["future_source_time"],1)
        self.assertFalse(out["fresh_relevant"])
    def test_primary_release_repo_scope(self):
        bad=record(TRX);bad["url"]="https://github.com/other/repo/releases/tag/test"
        with self.assertRaises(v.ContractError):v.ingest(v.blank_state(W),snapshot(records={TRX[2]:[bad]}),W)
    def test_missing_checkpoint_not_silent_reset(self):
        wrong=v.blank_state(v.window("2026-12-22T00:00:00Z",STOP))
        with self.assertRaises(v.ContractError):v.validate_state(wrong,W)
        with self.assertRaises(v.ContractError):v.validate_state({},W)
    def test_checkpoint_detection_silent_loss(self):
        state=v.blank_state(W)
        v.ingest(state,snapshot(),W)
        state["seen"]={}
        with self.assertRaises(v.ContractError):v.validate_state(state,W)
    def test_status_rss_never_publication(self):
        fake=record(FIL,ident="abc",time_kind="source_publication_or_creation")
        self.assertEqual(v.classify(fake,W)[0],"unverified_source_time")
    def test_window_guard_no_fetch(self):
        with patch.dict(os.environ,{"GITHUB_EVENT_NAME":"workflow_dispatch","GITHUB_RUN_ATTEMPT":"1","GITHUB_REF":"refs/heads/research/news-02-v2-fixture"},clear=False),patch.object(v,"fetch") as fetch:
            with tempfile.TemporaryDirectory() as td:
                v.collect(W,v.blank_state(W),Path(td),now=v.parse_time(STOP))
                fetch.assert_not_called()
                self.assertEqual(v.read_json(Path(td)/"report.json")["reason"],"outside_window")
    def test_wrong_branch_blocked(self):
        with patch.dict(os.environ,{"GITHUB_EVENT_NAME":"workflow_dispatch","GITHUB_RUN_ATTEMPT":"1","GITHUB_REF":"refs/heads/main"},clear=False),patch.object(v,"fetch") as fetch:
            with self.assertRaises(v.ContractError):v.collect(W,v.blank_state(W),Path("/tmp/unused-news02"))
            fetch.assert_not_called()
    def test_coverage_missing_elapsed_only(self):
        state=v.blank_state(W);v.ingest(state,snapshot(),W)
        out=v.coverage(state,v.parse_time("2026-12-21T13:00:00Z"))
        self.assertEqual(out["observed_slots"],1)
        self.assertEqual(out["missing_elapsed_slots"],["2026-12-21T06:00:00Z"])

class RestoreTests(unittest.TestCase):
    branch="research/news-02-v2-fixture"
    def run_row(self,id,number,**kw):
        return dict(id=id,run_number=number,head_branch=self.branch,display_title=r.run_title(START,STOP),path=r.WORKFLOW,event="workflow_dispatch",status="completed",**kw)
    def test_prior_identity_current_excluded(self):
        rows=[self.run_row(1,1),self.run_row(2,2),self.run_row(3,3),self.run_row(4,4)]
        rows[3]["status"]="queued"
        rows[1]["head_branch"]="main"
        self.assertEqual(r.choose_prior(rows,current_id=3,current_number=3,branch=self.branch,title=r.run_title(START,STOP))["id"],1)
    def test_latest_prior_unresolved_fail_closed(self):
        rows=[self.run_row(1,1),self.run_row(2,2)]
        rows[1]["status"]="in_progress"
        with self.assertRaises(v.ContractError):
            r.choose_prior(rows,current_id=3,current_number=3,branch=self.branch,title=r.run_title(START,STOP))
    def test_artifact_not_optional(self):
        for rows in ([],[{"name":r.artifact_name(W),"expired":True,"id":1}],
                     [{"name":r.artifact_name(W),"expired":False,"id":1},{"name":r.artifact_name(W),"expired":False,"id":2}]):
            with self.assertRaises(v.ContractError):r.select_artifact(rows,r.artifact_name(W))
    def test_archive_corrupt_and_window_mismatch(self):
        with self.assertRaises(v.ContractError):r.read_state_zip(b"bad",W)
        with self.assertRaises(v.ContractError):r.read_state_zip(zip_state(v.blank_state(v.window("2026-12-22T00:00:00Z",STOP))),W)
    def test_mock_restore_immediate_and_explicit_bootstrap(self):
        class Fake:
            def __init__(self,runs,artifacts):self.runs,self.artifacts=runs,artifacts
            def json(self,path):
                if "workflows/" in path:return {"workflow_runs":self.runs,"total_count":len(self.runs)}
                return {"artifacts":self.artifacts,"total_count":len(self.artifacts)}
            def zip(self,id):return zip_state(v.blank_state(W))
        with tempfile.TemporaryDirectory() as td:
            base=Path(td)
            args=dict(branch=self.branch,run_id=3,current_number=3,start=START,stop=STOP,output=base)
            with self.assertRaises(v.ContractError):r.restore(Fake([],[]),bootstrap=False,**args)
            self.assertEqual(r.restore(Fake([],[]),bootstrap=True,**args),"bootstrap")
            rows=[self.run_row(1,1),self.run_row(2,2)]
            with self.assertRaises(v.ContractError):r.restore(Fake(rows,[]),bootstrap=True,**args)
            with self.assertRaises(v.ContractError):r.restore(Fake(rows,[]),bootstrap=False,**args)
            a=[{"id":999,"name":r.artifact_name(W),"expired":False}]
            self.assertEqual(r.restore(Fake(rows,a),bootstrap=False,**args),"checkpoint")
            self.assertEqual(v.read_json(base/"restore.json")["prior_run"],2)

if __name__=="__main__":
    unittest.main()
