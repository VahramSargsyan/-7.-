import datetime as dt
import email.utils as eu
import json
import os
import re
import urllib.error as ue
import urllib.parse as up
import urllib.request as ur
import xml.etree.ElementTree as et

SOURCES = [
    ("FIL", "status_rss", "https://status.filecoin.io/history.rss"),
    ("HBAR", "status_json", "https://status.hedera.com/api/v2/incidents.json"),
    ("AVAX", "status_rss", "https://status.avax.network/history.rss"),
    ("AAVE", "governance", "https://governance.aave.com/latest.rss"),
    ("BNB", "release", "https://api.github.com/repos/bnb-chain/bsc/releases?per_page=8"),
    ("TRX", "release", "https://api.github.com/repos/tronprotocol/java-tron/releases?per_page=8"),
    ("ALGO", "release", "https://api.github.com/repos/algorand/go-algorand/releases?per_page=8"),
    ("XRP", "release", "https://api.github.com/repos/XRPLF/xrpld/releases?per_page=8"),
]
UTC = dt.timezone.utc
def now(): return dt.datetime.now(UTC)
def stamp(value):
    if not value: return None
    try: d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        try: d = eu.parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError): return None
    return d.astimezone(UTC).isoformat() if d.tzinfo else None

def normalize(asset, kind, src, observed, title, link, date, ident=None, updated=None, status=None):
    title = " ".join((title or "").split())[:280]
    if not title or not link: return None
    try: u=up.urlsplit(link)
    except ValueError: return None
    host=up.urlsplit(src).hostname
    allowed=({"github.com"} if kind == "release" else
             {"status.hedera.com","stspg.io"} if kind == "status_json" else {host})
    if u.scheme != "https" or u.hostname not in allowed or u.username or u.password: return None
    if kind.startswith("status") and re.search(r"test.?net|calibration|fuji|previewnet|devnet",title,re.I): return None
    time=stamp(date)
    c=up.urlunsplit((u.scheme,u.netloc,u.path.rstrip("/"),"",""))
    if kind=="governance":
        m=re.match(r"/t/(?:[^/]+/)?(\d+)(?:/|$)",u.path)
        if not m: return None
        ident=m.group(1)
    scope = ("mainnet" if re.search(r"main.?net|primary network",title,re.I) else "unspecified") if kind.startswith("status") else None
    time_type = ("future_source_time" if time and dt.datetime.fromisoformat(time)>dt.datetime.fromisoformat(observed) else
                 "rss_source_time_unqualified" if kind=="status_rss" else
                 "source_publication_or_creation" if time else "missing")
    return {"asset":asset,"kind":kind,"id":str(ident or c),"title":title,"url":c,
            "source_utc":time,"source_time_type":time_type,"observed_utc":observed,
            "updated_utc":stamp(updated),"reported_status":status,"scope":scope}

def fetch(source):
    asset,kind,url=source
    report={"asset":asset,"kind":kind,"source":url,"requested_utc":now().isoformat(),"records":[]}
    try:
        req=ur.Request(url,headers={"User-Agent":"NEWS-02 public event pilot/2.0","Accept":"application/json,application/rss+xml,application/xml,text/xml"})
        if kind == "release" and up.urlsplit(url).hostname == "api.github.com":
            token = os.environ.get("NEWS02_GITHUB_TOKEN")
            if token: req.add_unredirected_header("Authorization", "Bearer " + token)
        with ur.urlopen(req,timeout=12) as res:
            report["http"]=res.status
            if up.urlsplit(res.url).hostname!=up.urlsplit(url).hostname or up.urlsplit(res.url).scheme!="https":
                raise ValueError("unexpected redirect")
            body=res.read(1_500_001)
        if len(body)>1_500_000: raise ValueError("oversize response")
        observed=now().isoformat()
        if kind=="release":
            items=json.loads(body)
            rows=[(x.get("name") or x["tag_name"],x["html_url"],x.get("published_at"),x["id"]) for x in items if not x["draft"] and not x["prerelease"]]
        elif kind=="status_json":
            items=json.loads(body)["incidents"]
            rows=[(x.get("name"),x.get("shortlink") or "https://status.hedera.com/incidents/"+x["id"],x.get("created_at"),x["id"],x.get("updated_at"),x.get("status")) for x in items]
        else:
            if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)",body,re.I): raise ValueError("unsafe XML declaration")
            root=et.fromstring(body)
            if root.tag!="rss" or root.find("./channel") is None: raise ValueError("unexpected format")
            items=root.findall("./channel/item")
            rows=[(x.findtext("title"),x.findtext("link"),x.findtext("pubDate")) for x in items]
        seen={}
        for row in rows:
            x=normalize(asset,kind,url,observed,*row)
            if x and x["id"] not in seen: seen[x["id"]]=x
        report.update(observed_utc=observed, state=("ok" if seen else "empty_or_filtered"), input_items=len(items),records=list(seen.values()))
    except Exception as e:
        report.update(state="error", error=type(e).__name__, http=getattr(e,"code",report.get("http")))
        if isinstance(e,ue.HTTPError): report["rate_remaining"] = e.headers.get("X-RateLimit-Remaining")
    return report

def self_check():
    current="2026-12-21T09:00:00+00:00"
    args=("FIL","status_rss",SOURCES[0][2],current)
    assert normalize(*args,"CalibrationNet", "https://status.filecoin.io/incidents/example", None) is None
    assert normalize(*args,"Mainnet","https://example.com/no",None) is None
    f=normalize(*args,"Mainnet maintenance", "https://status.filecoin.io/incidents/example","Mon, 28 Dec 2026 00:00:00 +0000")
    assert f["scope"]=="mainnet" and f["source_time_type"]=="future_source_time"
    g=normalize("AAVE","governance",SOURCES[3][2],current,"Vote","https://governance.aave.com/t/example/123/4","2026-12-20T20:00:00Z")
    assert g["id"]=="123"
