#!/usr/bin/env python3
"""Plan 2: one EFS access point per AgentCore session, tag sessionid=<runtimeSessionId>, agent mounts itself in container."""
import boto3, json, time, uuid, sys, os, subprocess, base64, traceback, statistics
from botocore.config import Config
R=os.environ.get("AWS_REGION","us-east-2"); ACCT=boto3.client("sts").get_caller_identity()["Account"]
FS=os.environ["EFS_FS_ID"]; SG=os.environ["RUNTIME_SG"]; SUBNETS=os.environ["SUBNET_IDS"].split(",")
REPO="agentcore-efs-per-session"; RT_NAME="ps_efs_selfmount"; ROLE="agentcore-ps-efs-role"
W=os.path.dirname(os.path.abspath(__file__)); SF=f"{W}/state.json"
S=json.load(open(SF)) if os.path.exists(SF) else {}
def save(): json.dump(S,open(SF,"w"),indent=2,default=str)
def log(m): print(f"[{time.strftime('%H:%M:%S')}] {m}",flush=True)
efs=boto3.client("efs",region_name=R); iam=boto3.client("iam"); ecr=boto3.client("ecr",region_name=R)
ac=boto3.client("bedrock-agentcore-control",region_name=R)
rt=boto3.client("bedrock-agentcore",region_name=R,config=Config(read_timeout=300,retries={"max_attempts":1}))
FSARN=f"arn:aws:elasticfilesystem:{R}:{ACCT}:file-system/{FS}"

def build():
    if "image" in S: return
    try: ecr.create_repository(repositoryName=REPO)
    except ecr.exceptions.RepositoryAlreadyExistsException: pass
    tok=ecr.get_authorization_token()["authorizationData"][0]; u,p=base64.b64decode(tok["authorizationToken"]).decode().split(":")
    reg=tok["proxyEndpoint"].replace("https://",""); img=f"{reg}/{REPO}:v1"
    subprocess.run(["docker","login","-u",u,"--password-stdin",reg],input=p.encode(),check=True,capture_output=True)
    subprocess.run(["docker","build","--platform","linux/arm64","-t",img,f"{W}/img"],check=True)
    subprocess.run(["docker","push",img],check=True)
    S["image"]=img; save(); log(f"image {img}")

def role():
    trust={"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"bedrock-agentcore.amazonaws.com"},"Action":"sts:AssumeRole",
        "Condition":{"StringEquals":{"aws:SourceAccount":ACCT},"ArnLike":{"aws:SourceArn":f"arn:aws:bedrock-agentcore:{R}:{ACCT}:*"}}}]}
    try: S["role"]=iam.create_role(RoleName=ROLE,AssumeRolePolicyDocument=json.dumps(trust))["Role"]["Arn"]
    except iam.exceptions.EntityAlreadyExistsException: S["role"]=iam.get_role(RoleName=ROLE)["Role"]["Arn"]
    pol={"Version":"2012-10-17","Statement":[
      {"Sid":"DescribeOnlyOwnSessionAP","Effect":"Allow","Action":"elasticfilesystem:DescribeAccessPoints",
       "Resource":f"arn:aws:elasticfilesystem:{R}:{ACCT}:access-point/*",
       "Condition":{"StringEquals":{"aws:ResourceTag/sessionid":"${aws:AgentCoreRuntimeSourceSid}"}}},
      {"Sid":"FindByTag","Effect":"Allow","Action":"tag:GetResources","Resource":"*"},
      {"Sid":"MountTargets","Effect":"Allow","Action":["elasticfilesystem:DescribeMountTargets","elasticfilesystem:DescribeFileSystems"],"Resource":FSARN},
      {"Sid":"MountViaAnyAPOnly","Effect":"Allow","Action":["elasticfilesystem:ClientMount","elasticfilesystem:ClientWrite"],"Resource":FSARN,
       "Condition":{"StringLike":{"elasticfilesystem:AccessPointArn":f"arn:aws:elasticfilesystem:{R}:{ACCT}:access-point/*"}}},
      {"Sid":"Ecr","Effect":"Allow","Action":["ecr:GetAuthorizationToken","ecr:BatchGetImage","ecr:GetDownloadUrlForLayer","ecr:BatchCheckLayerAvailability"],"Resource":"*"},
      {"Sid":"Logs","Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents","logs:DescribeLogStreams","logs:DescribeLogGroups"],"Resource":"*"}]}
    iam.put_role_policy(RoleName=ROLE,PolicyName="per-session-efs",PolicyDocument=json.dumps(pol)); save()
    log("role policy:\n"+json.dumps(pol,indent=1)); time.sleep(10)

def new_ap(label):
    sid=f"{label}-{uuid.uuid4()}"
    ap=efs.create_access_point(FileSystemId=FS,PosixUser={"Uid":1000,"Gid":1000},
        RootDirectory={"Path":f"/sessions/{sid}","CreationInfo":{"OwnerUid":1000,"OwnerGid":1000,"Permissions":"750"}},
        Tags=[{"Key":"sessionid","Value":sid},{"Key":"project","Value":"agentcore-efs-per-session"}])
    S.setdefault("aps",{})[sid]=ap["AccessPointId"]; save(); return sid,ap["AccessPointId"]

def runtime():
    if "rt" not in S:
        for a in range(6):
            try:
                r=ac.create_agent_runtime(agentRuntimeName=RT_NAME,roleArn=S["role"],platformVersion="V2",
                  agentRuntimeArtifact={"containerConfiguration":{"containerUri":S["image"]}},
                  networkConfiguration={"networkMode":"VPC","networkModeConfig":{"subnets":SUBNETS,"securityGroups":[SG]}},
                  environmentVariables={"EFS_FS_ID":FS,"AWS_REGION":R},
                  lifecycleConfiguration={"idleRuntimeSessionTimeout":900,"maxLifetime":3600})
                S["rt"]={"id":r["agentRuntimeId"],"arn":r["agentRuntimeArn"],"t":time.time()}; save(); break
            except Exception as e: log(f"create retry {a}: {str(e)[:300]}"); time.sleep(15)
    while True:
        st=ac.get_agent_runtime(agentRuntimeId=S["rt"]["id"])["status"]
        if st=="READY" or "FAIL" in st: break
        time.sleep(10)
    log(f"runtime {S['rt']['id']} {st} ({time.time()-S['rt']['t']:.0f}s)")

def inv(sid,payload):
    t=time.time()
    try:
        r=rt.invoke_agent_runtime(agentRuntimeArn=S["rt"]["arn"],runtimeSessionId=sid,payload=json.dumps(payload).encode(),contentType="application/json",accept="application/json")
        b=r["response"].read().decode()
        try: b=json.loads(b)
        except Exception: pass
        return {"ok":True,"ms":round((time.time()-t)*1000),"body":b}
    except Exception as e: return {"ok":False,"ms":round((time.time()-t)*1000),"error":str(e)[:600]}

def short(r):
    if not r["ok"]: return f"FAIL {r['ms']}ms {r['error']}"
    b=r["body"] if isinstance(r["body"],dict) else {"raw":str(r["body"])[:300]}
    keep={k:b.get(k) for k in ["uid","lookup","lookup_method","list_by_fs_error","mount","lookup_to_writable_s","already_mounted","creds_file","handler_s","error","exc","caller","visible","visible_error","describe_other","mount_other","other_files","sha"] if b.get(k) is not None}
    keep["files"]=[f["name"] for f in b.get("files",[])]
    return f"{r['ms']}ms "+json.dumps(keep,ensure_ascii=False)[:1800]

def test():
    res=S.setdefault("res",{})
    sids=[new_ap(l) for l in ("sessA","sessB","sessC")]
    time.sleep(5)
    for sid,ap in sids:
        log(f"AP {ap} tag sessionid={sid}")
        r=inv(sid,{"action":"write","count":10,"tag":"w1"}); res[f"cold_write {sid}"]=r; log(f"COLD+WRITE {sid[:5]}: {short(r)}")
        r=inv(sid,{"action":"info"}); res[f"warm {sid}"]=r; log(f"WARM {sid[:5]}: {short(r)}")
    save()
    A,apA=sids[0]; B,apB=sids[1]
    r=rt.stop_runtime_session(agentRuntimeArn=S["rt"]["arn"],runtimeSessionId=A); log(f"STOP sessA -> {r['ResponseMetadata']['HTTPStatusCode']}")
    time.sleep(10)
    r=inv(A,{"action":"info"}); res["resume A"]=r; log(f"RESUME sessA same sid: {short(r)}")
    # negatives from session B (already mounted own AP)
    r=inv(B,{"action":"describe_all"}); res["B describe_all"]=r; log(f"NEG B list all APs: {short(r)}")
    r=inv(B,{"action":"describe_other","ap_id":apA}); res["B describe A"]=r; log(f"NEG B DescribeAccessPoints(A's AP): {short(r)}")
    r=inv(B,{"action":"mount_other","ap_id":apA}); res["B mount A"]=r; log(f"NEG B mount A's AP: {short(r)}")
    # session with no tagged AP
    r=inv(f"sessX-{uuid.uuid4()}",{"action":"info"}); res["no AP"]=r; log(f"NO-AP session: {short(r)}")
    save()
    # cold mount timing: 5 fresh sessions
    tm=[]
    for i in range(5):
        sid,ap=new_ap(f"sessT{i}"); time.sleep(3)
        r=inv(sid,{"action":"write","count":1,"tag":"t"}); res[f"timing {sid}"]=r
        b=r.get("body") if r["ok"] else {}
        b=b if isinstance(b,dict) else {}
        tm.append({"invoke_ms":r["ms"],"lookup_s":(b.get("lookup") or {}).get("s"),"mount_s":(b.get("mount") or {}).get("s"),"to_writable_s":b.get("lookup_to_writable_s")})
        log(f"TIMING {i}: {tm[-1]}")
        rt.stop_runtime_session(agentRuntimeArn=S["rt"]["arn"],runtimeSessionId=sid)
    S["timing"]=tm; save()
    def med(k): 
        v=[x[k] for x in tm if x[k] is not None]; return (statistics.median(v),min(v),max(v)) if v else None
    log(f"SUMMARY invoke_ms={med('invoke_ms')} lookup_s={med('lookup_s')} mount_s={med('mount_s')} to_writable_s={med('to_writable_s')}")

if __name__=="__main__":
    for st in (sys.argv[1:] or ["build","role","runtime","test"]):
        log(f"===== {st}")
        try: globals()[st]()
        except Exception: log(traceback.format_exc()); save(); sys.exit(1)
    log("ALL DONE")
