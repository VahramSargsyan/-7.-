"""Read-only restoration of the immediately preceding TEST workflow artifact.
No repo writes. A missing checkpoint after an earlier run is an error, never a reset.
"""
from __future__ import annotations
import argparse
import io
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote,urlsplit
from urllib.request import Request,build_opener,HTTPRedirectHandler
import zipfile

from news02_v2 import ContractError, MAX_FILE, atomic_json, parse_time, slot_for, validate_state, window

REPO = "VahramSargsyan/-7.-"
WORKFLOW = ".github/workflows/news-02-u10-events.yml"
API = "https://api.github.com"
MAX_API_BODY = 4_000_000
MAX_RUNS = 100
CANONICAL = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def run_title(start:str,stop:str)->str:
    if not CANONICAL.fullmatch(start) or not CANONICAL.fullmatch(stop):
        raise ContractError("workflow dispatch requires canonical UTC start/stop")
    if parse_time(start)!=slot_for(parse_time(start)) or parse_time(stop)!=slot_for(parse_time(stop)):
        raise ContractError("TEST window must begin/end on UTC six-hour slot boundaries")
    return f"NEWS02 V2 TEST {start} / {stop}"

def artifact_name(w:dict)->str:
    return f"news02-v2-{w['id']}"

def choose_prior(runs:list[dict], *, current_id:int, current_number:int, branch:str, title:str) -> dict|None:
    """Only exact same research branch, window and workflow path.
    Latest relevant run must be complete; never search backward past a failed artifact.
    """
    candidates=[r for r in runs if r.get("id")!=current_id and isinstance(r.get("run_number"),int) and r["run_number"]<current_number and r.get("head_branch")==branch and
                r.get("display_title")==title and r.get("path")==WORKFLOW and r.get("event")=="workflow_dispatch"]
    if not candidates:
        return None
    # Created order, not updated time. Rerunning an old checkpoint is forbidden by run_attempt guard.
    latest=max(candidates,key=lambda r:int(r.get("run_number",0)))
    if latest.get("status")!="completed":
        raise ContractError("prior collection still unresolved; do not collect")
    return latest

def select_artifact(artifacts:list[dict], expected:str) -> int:
    matches=[a for a in artifacts if a.get("name")==expected and a.get("expired") is False]
    if len(matches)!=1 or not isinstance(matches[0].get("id"),int):
        raise ContractError("latest prior run checkpoint absent, expired, or ambiguous; do not bootstrap/replay older state")
    return matches[0]["id"]

def read_state_zip(data:bytes, w:dict)->dict:
    if len(data)>MAX_FILE:
        raise ContractError("oversize checkpoint archive")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as f:
            names=f.namelist()
            if names.count("state.json")!=1 or any(x not in ("state.json","report.json") for x in names):
                raise ContractError("invalid checkpoint artifact structure")
            if f.getinfo("state.json").file_size > MAX_FILE:
                raise ContractError("oversize checkpoint state")
            obj=json.loads(f.read("state.json"))
    except (zipfile.BadZipFile,ValueError,OSError) as e:
        raise ContractError("invalid checkpoint archive") from e
    return validate_state(obj,w)

class Github:
    def __init__(self,token:str):
        if not token:
            raise ContractError("read-only workflow token unavailable")
        self.token=token
        self.opener=build_opener(NoRedirect())
    def request(self,path:str):
        if not path.startswith("/repos/"+REPO+"/actions/"):
            raise ContractError("unexpected API path")
        req=Request(API+path,headers={"Accept":"application/vnd.github+json","X-GitHub-Api-Version":"2022-11-28","User-Agent":"NEWS-02 V2 TEST"})
        req.add_unredirected_header("Authorization","Bearer "+self.token)
        return req
    def json(self,path:str)->Any:
        try:
            with self.opener.open(self.request(path),timeout=15) as res:
                b=res.read(MAX_API_BODY+1)
            if len(b)>MAX_API_BODY:
                raise ContractError("oversize API results")
            return json.loads(b)
        except HTTPError as e:
            raise ContractError(f"checkpoint metadata HTTP {e.code}") from None
    def zip(self,id:int)->bytes:
        req=self.request(f"/repos/{REPO}/actions/artifacts/{id}/zip")
        try:
            with self.opener.open(req,timeout=15) as res:
                data=res.read(MAX_FILE+1)
        except HTTPError as e:
            if e.code not in (301,302,303,307,308):
                raise ContractError(f"checkpoint artifact HTTP {e.code}") from None
            target=e.headers.get("Location","")
            u=urlsplit(target)
            # The signed storage URL is supplied by official Github API. Never forward bearer token.
            host=u.hostname or ""
            if u.scheme!="https" or u.username or u.password or not (host.endswith(".blob.core.windows.net") or host.endswith(".actions.githubusercontent.com")):
                raise ContractError("unexpected artifact storage redirect")
            try:
                with self.opener.open(Request(target,headers={"User-Agent":"NEWS-02 V2 TEST"}),timeout=20) as res:
                    data=res.read(MAX_FILE+1)
            except HTTPError as storage_error:
                raise ContractError(f"checkpoint storage HTTP {storage_error.code}") from None
        if len(data)>MAX_FILE:
            raise ContractError("oversize checkpoint artifact")
        return data

def restore(api:Github, *, branch:str, run_id:int, current_number:int, start:str, stop:str, bootstrap:bool, output:Path)->str:
    w=window(start,stop)
    title=run_title(start,stop)
    payload=api.json(f"/repos/{REPO}/actions/workflows/news-02-u10-events.yml/runs?branch={quote(branch,safe='')}&event=workflow_dispatch&per_page={MAX_RUNS}")
    runs=payload.get("workflow_runs") if isinstance(payload,dict) else None
    if not isinstance(runs,list) or payload.get("total_count",MAX_RUNS+1)>MAX_RUNS:
        raise ContractError("workflow run history incomplete; cannot prove immediately preceding state")
    prior=choose_prior(runs,current_id=run_id,current_number=current_number,branch=branch,title=title)
    if prior is None:
        if not bootstrap:
            raise ContractError("first bounded pilot requires explicit bootstrap")
        atomic_json(output/"restore.json",{"mode":"bootstrap","window":w})
        return "bootstrap"
    if bootstrap:
        raise ContractError("bootstrap refused: earlier same-pilot run exists")
    data=api.json(f"/repos/{REPO}/actions/runs/{int(prior['id'])}/artifacts?per_page=100")
    if not isinstance(data,dict) or data.get("total_count",101)>100 or not isinstance(data.get("artifacts"),list):
        raise ContractError("artifact listing incomplete")
    aid=select_artifact(data["artifacts"],artifact_name(w))
    state=read_state_zip(api.zip(aid),w)
    atomic_json(output/"checkpoint.json",state)
    atomic_json(output/"restore.json",{"mode":"checkpoint","window":w,"prior_run":prior["id"],"artifact_id":aid})
    return "checkpoint"

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--start",required=True);p.add_argument("--stop",required=True)
    p.add_argument("--bootstrap",action="store_true");p.add_argument("--out",type=Path,required=True)
    a=p.parse_args()
    branch=os.environ.get("GITHUB_REF","").removeprefix("refs/heads/")
    if (os.environ.get("GITHUB_EVENT_NAME")!="workflow_dispatch" or os.environ.get("GITHUB_RUN_ATTEMPT")!="1" or
        os.environ.get("GITHUB_REPOSITORY")!=REPO or not branch.startswith("research/news-02-v2-")):
        raise ContractError("restore is allowed only for first run attempt on the dedicated TEST branch")
    mode=restore(Github(os.environ.get("NEWS02_GITHUB_TOKEN","")),branch=branch,run_id=int(os.environ["GITHUB_RUN_ID"]),current_number=int(os.environ["GITHUB_RUN_NUMBER"]),
                 start=a.start,stop=a.stop,bootstrap=a.bootstrap,output=a.out)
    print("NEWS02_RESTORE_MODE="+mode)

if __name__=="__main__":
    main()
