#!/usr/bin/env python3
"""10,000 sessions x 10,000 EFS access points (one per session, tag sessionid=<sid>), agent self-mounts (plan 2).
Phases: fs -> aps (create 10k AP) -> runtime -> invoke (10k sessions, rolling, then stop) -> resume (sample) . Resumable via state."""
import boto3, json, time, uuid, sys, os, threading, statistics, traceback, random
from concurrent.futures import ThreadPoolExecutor, as_completed
from botocore.config import Config
R=os.environ.get("AWS_REGION","us-east-2"); ACCT=boto3.client("sts").get_caller_identity()["Account"]; N=int(os.environ.get("N","10000"))
OLD=json.load(open(os.path.expanduser("~/.openclaw/workspace/agentcore-efs-ap-isolation/state.json")))
PS=json.load(open(os.path.expanduser("~/.openclaw/workspace/agentcore-efs-per-session/state.json")))
SG_RT=OLD["sg_rt"]; SG_MT=OLD["sg_mt"]; SUBNETS=["<subnet>","<subnet>"]
W=os.path.dirname(os.path.abspath(__file__)); SF=f"{W}/state.json"; APF=f"{W}/aps.jsonl"; INVF=f"{W}/invokes.jsonl"
S=json.load(open(SF)) if os.path.exists(SF) else {}
lock=threading.Lock()
def save():
    with lock: json.dump(S,open(SF,"w"),indent=2,default=str)
def log(m): print(f"[{time.strftime('%m-%d %H:%M:%S')}] {m}",flush=True)
cfg=Config(retries={"max_attempts":10,"mode":"adaptive"},max_pool_connections=200)
efs=boto3.client("efs",region_name=R,config=cfg); ac=boto3.client("bedrock-agentcore-control",region_name=R)
rt=boto3.client("bedrock-agentcore",region_name=R,config=Config(read_timeout=300,retries={"max_attempts":0},max_pool_connections=300))

def fs():
    if "fs" not in S:
        S["fs"]=efs.create_file_system(CreationToken="ps10k-"+uuid.uuid4().hex[:8],PerformanceMode="generalPurpose",ThroughputMode="elastic",Encrypted=True,
            Tags=[{"Key":"Name","Value":"agentcore-ps-10k"},{"Key":"project","Value":"agentcore-efs-per-session-10k"}])["FileSystemId"]; save()
    while efs.describe_file_systems(FileSystemId=S["fs"])["FileSystems"][0]["LifeCycleState"]!="available": time.sleep(5)
    if "mts" not in S:
        S["mts"]=[efs.create_mount_target(FileSystemId=S["fs"],SubnetId=s,SecurityGroups=[SG_MT])["MountTargetId"] for s in SUBNETS]; save()
    while not all(m["LifeCycleState"]=="available" for m in efs.describe_mount_targets(FileSystemId=S["fs"])["MountTargets"]): time.sleep(10)
    log(f"FS {S['fs']} (elastic) mount targets ready")

def load_aps():
    d={}
    if os.path.exists(APF):
        for l in open(APF):
            try: x=json.loads(l); d[x["i"]]=x
            except Exception: pass
    return d

def aps():
    have=load_aps(); todo=[i for i in range(N) if i not in have]
    log(f"APs existing={len(have)} todo={len(todo)}")
    f=open(APF,"a"); t0=time.time(); done=[0]; thr=[0]
    def one(i):
        sid=f"s10k-{i:05d}-{uuid.uuid4()}"
        for a in range(30):
            try:
                ts=time.time()
                ap=efs.create_access_point(ClientToken=f"ps10k-{i}",FileSystemId=S["fs"],PosixUser={"Uid":1000,"Gid":1000},
                    RootDirectory={"Path":f"/sessions/{sid}","CreationInfo":{"OwnerUid":1000,"OwnerGid":1000,"Permissions":"750"}},
                    Tags=[{"Key":"sessionid","Value":sid}])
                rec={"i":i,"sid":sid,"ap":ap["AccessPointId"],"ms":round((time.time()-ts)*1000)}
                with lock: f.write(json.dumps(rec)+"\n"); f.flush(); done[0]+=1
                return rec
            except efs.exceptions.AccessPointLimitExceeded as e: log(f"AP LIMIT at i={i}: {e}"); return None
            except Exception as e:
                if "ThrottlingException" in str(e) or "TooManyRequests" in str(e): 
                    with lock: thr[0]+=1
                elif "IncorrectFileSystemLifeCycleState" not in str(e): log(f"ap {i} err {str(e)[:200]}")
                time.sleep(min(30,2**min(a,5))*random.random()+1)
        return None
    with ThreadPoolExecutor(4) as ex:
        futs=[ex.submit(one,i) for i in todo]
        last=time.time()
        for _ in as_completed(futs):
            if time.time()-last>60:
                last=time.time(); el=time.time()-t0
                log(f"APs +{done[0]} in {el:.0f}s ({done[0]/el:.2f}/s) throttled={thr[0]} total={len(have)+done[0]}")
    el=time.time()-t0; S["ap_phase"]={"created":done[0],"s":round(el),"tps":round(done[0]/max(el,1),2),"throttled":thr[0]}; save()
    n=sum(1 for _ in efs.get_paginator("describe_access_points").paginate(FileSystemId=S["fs"]).search("AccessPoints[]"))
    log(f"AP phase done: {S['ap_phase']}  DescribeAccessPoints count={n}")

def runtime():
    if "rt" not in S:
        r=ac.create_agent_runtime(agentRuntimeName="ps_efs_10k",roleArn=PS["role"],platformVersion="V2",
          agentRuntimeArtifact={"containerConfiguration":{"containerUri":PS["image"]}},
          networkConfiguration={"networkMode":"VPC","networkModeConfig":{"subnets":SUBNETS,"securityGroups":[SG_RT]}},
          environmentVariables={"EFS_FS_ID":S["fs"],"AWS_REGION":R},
          lifecycleConfiguration={"idleRuntimeSessionTimeout":900,"maxLifetime":3600})
        S["rt"]={"id":r["agentRuntimeId"],"arn":r["agentRuntimeArn"]}; save()
    while (st:=ac.get_agent_runtime(agentRuntimeId=S["rt"]["id"])["status"]) not in ("READY",) and "FAIL" not in st: time.sleep(10)
    log(f"runtime {S['rt']['id']} {st}")

_rl=threading.Lock(); _last=[0.0]; RATE=float(os.environ.get("RATE","20"))
def ratelimit():
    with _rl:
        w=_last[0]+1.0/RATE-time.time()
        if w>0: time.sleep(w)
        _last[0]=time.time()
def inv(sid,payload):
    t=time.time()
    try:
        r=rt.invoke_agent_runtime(agentRuntimeArn=S["rt"]["arn"],runtimeSessionId=sid,payload=json.dumps(payload).encode(),contentType="application/json",accept="application/json")
        b=json.loads(r["response"].read().decode()); return True,round((time.time()-t)*1000),b,None
    except Exception as e: return False,round((time.time()-t)*1000),None,str(e)[:300]

def invoke():
    A=load_aps(); done=set()
    if os.path.exists(INVF):
        for l in open(INVF):
            try:
                x=json.loads(l)
                if x.get("ok_mount") and x.get("run")==os.environ.get("RUN","r1"): done.add(x["i"])
            except Exception: pass
    todo=[A[i] for i in sorted(A) if i not in done]; C=int(os.environ.get("C","100"))
    log(f"invoke: {len(todo)} sessions, concurrency {C}")
    f=open(INVF,"a"); t0=time.time(); st={"ok":0,"fail":0,"thr":0}
    def one(x):
        for a in range(8):
            ratelimit(); ok,ms,b,err=inv(x["sid"],{"action":"write","count":1,"tag":"10k"})
            if ok or not err or not any(k in err for k in ("Throttl","TooManyRequests","ServiceQuota","503","ServiceUnavailable","limit")): break
            with lock: st["thr"]+=1
            time.sleep(2**a*random.random()+1)
        rec={"run":os.environ.get("RUN","r1"),"i":x["i"],"sid":x["sid"],"ap":x["ap"],"t":round(time.time(),1),"invoke_ms":ms,"ok":ok,"err":err,"retries":a}
        if ok and isinstance(b,dict):
            rec.update({"lookup_s":(b.get("lookup") or {}).get("s"),"mount_s":(b.get("mount") or {}).get("s"),"mount_rc":(b.get("mount") or {}).get("rc"),
                        "to_writable_s":b.get("lookup_to_writable_s"),"found_ap":(b.get("lookup") or {}).get("ap"),"files":len(b.get("files",[])),
                        "agent_err":b.get("error") or (b.get("exc") or "")[-200:] or None})
            rec["ok_mount"]=rec["mount_rc"]==0 and rec["found_ap"]==x["ap"] and rec["files"]>=1
            if not rec["ok_mount"]: rec["mount_out"]=(b.get("mount") or {}).get("out")
        if os.environ.get("STOP","1")=="1":
            try: rt.stop_runtime_session(agentRuntimeArn=S["rt"]["arn"],runtimeSessionId=x["sid"])
            except Exception as e: rec["stop_err"]=str(e)[:150]
        with lock:
            f.write(json.dumps(rec)+"\n"); f.flush(); st["ok" if rec.get("ok_mount") else "fail"]+=1
    with ThreadPoolExecutor(C) as ex:
        futs=[ex.submit(one,x) for x in todo]; last=time.time()
        for _ in as_completed(futs):
            if time.time()-last>60:
                last=time.time(); el=time.time()-t0; log(f"invoke progress ok={st['ok']} fail={st['fail']} throttle_retries={st['thr']} {el:.0f}s ({(st['ok']+st['fail'])/el:.1f}/s)")
    el=time.time()-t0; S["invoke_phase"]={**st,"s":round(el)}; save(); log(f"invoke phase done {S['invoke_phase']}")

def hold():
    """All sessions still alive: warm-invoke each (mount must still be there), then probe extra sessions beyond quota, then stop all."""
    A=load_aps(); L=[x for x in (json.loads(l) for l in open(INVF)) if x.get("run")==os.environ.get("RUN","r1")]; okset={x["i"] for x in L if x.get("ok_mount")}
    t0=time.time(); res=[]
    def warm(i):
        ok,ms,b,err=inv(A[i]["sid"],{"action":"info"}); b=b if isinstance(b,dict) else {}
        return {"i":i,"ok":ok,"ms":ms,"err":err,"already":b.get("already_mounted"),"files":len(b.get("files",[]))}
    with ThreadPoolExecutor(100) as ex: res=list(ex.map(warm,sorted(okset)))
    still=[r for r in res if r["ok"] and r["already"]==A[r["i"]]["ap"] and r["files"]>=1]
    ms=[r["ms"] for r in still]
    S["hold_phase"]={"alive_checked":len(res),"still_mounted_same_microvm":len(still),"warm_ms_p50":statistics.median(ms) if ms else None,
                     "warm_ms_max":max(ms) if ms else None,"s":round(time.time()-t0),"fail_examples":[r for r in res if r not in still][:5]}
    save(); log(f"HOLD {S['hold_phase']}")
    # beyond-quota probe: 30 brand-new sessions while 2500 are active
    over=[]
    for k in range(30):
        ratelimit(); ok,ms,b,err=inv(f"over-quota-{k}-{uuid.uuid4()}",{"action":"info"}); over.append({"ok":ok,"ms":ms,"err":err})
    S["over_quota_probe"]={"ok":sum(o["ok"] for o in over),"errors":list({o["err"] for o in over if o["err"]})[:5]}; save()
    log(f"OVER-QUOTA probe: {S['over_quota_probe']}")
    def stop(i):
        try: rt.stop_runtime_session(agentRuntimeArn=S["rt"]["arn"],runtimeSessionId=A[i]["sid"]); return 1
        except Exception: return 0
    with ThreadPoolExecutor(50) as ex: n=sum(ex.map(stop,sorted(A)))
    log(f"stopped {n} sessions"); time.sleep(30)

def resume():
    A=load_aps(); sample=sorted(A) if os.environ.get("RESUME_ALL")=="1" else random.Random(1).sample(sorted(A),min(200,len(A))); res=[]
    def one(i):
        x=A[i]; ratelimit(); ok,ms,b,err=inv(x["sid"],{"action":"info"})
        r={"i":i,"ok":ok,"ms":ms,"err":err,"files":[f["name"] for f in (b or {}).get("files",[])],"found":((b or {}).get("lookup") or {}).get("ap")}
        r["data_ok"]=ok and r["found"]==x["ap"] and any("10k" in n for n in r["files"])
        try: rt.stop_runtime_session(agentRuntimeArn=S["rt"]["arn"],runtimeSessionId=x["sid"])
        except Exception: pass
        return r
    with ThreadPoolExecutor(50) as ex: res=list(ex.map(one,sample))
    S["resume_phase"]={"sampled":len(res),"data_ok":sum(r["data_ok"] for r in res),"fail_examples":[r for r in res if not r["data_ok"]][:5],
                       "ms_median":statistics.median([r["ms"] for r in res])}; save(); log(f"resume phase {S['resume_phase']}")

def report():
    L=[x for x in (json.loads(l) for l in open(INVF)) if x.get("run")==os.environ.get("RUN","r1")]; okl=[x for x in L if x.get("ok_mount")]
    def q(v,p): v=sorted(v); return v[min(len(v)-1,int(len(v)*p))] if v else None
    out={"invocations_logged":len(L),"ok":len(okl),"unique_ok_sessions":len({x["i"] for x in okl})}
    for k in ("invoke_ms","lookup_s","mount_s","to_writable_s"):
        v=[x[k] for x in okl if x.get(k) is not None]
        if v: out[k]={"p50":q(v,.5),"p90":q(v,.9),"p99":q(v,.99),"max":max(v),"min":min(v)}
    errs={}
    for x in L:
        if not x.get("ok_mount"): e=(x.get("err") or x.get("agent_err") or x.get("mount_out") or "?")[:120]; errs[e]=errs.get(e,0)+1
    out["errors"]=errs; S["report"]=out; save(); log("REPORT "+json.dumps(out,ensure_ascii=False))

if __name__=="__main__":
    for st in (sys.argv[1:] or ["fs","aps","runtime","invoke","hold","resume","report"]):
        log(f"===== {st}")
        try: globals()[st]()
        except Exception: log(traceback.format_exc()); save(); sys.exit(1)
    log("ALL DONE")
