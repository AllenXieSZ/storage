#!/usr/bin/env python3
"""AgentCore Runtime + EFS access point isolation test (us-east-2). Each step logged + state saved to state.json."""
import os, boto3, json, time, io, zipfile, uuid, sys, traceback
R=os.environ.get("AWS_REGION","us-east-2"); ACCT=boto3.client("sts").get_caller_identity()["Account"]; VPC=os.environ["VPC_ID"]
SUBNETS=os.environ["SUBNET_IDS"].split(",")   # private subnets (NAT), in AgentCore-supported AZs
BUCKET=os.environ["CODE_BUCKET"]; KEY="efs_ap_isolation/deployment.zip"
TAG=[{"Key":"project","Value":"agentcore-efs-ap-isolation"}]
W=os.path.dirname(os.path.abspath(__file__)); SF=f"{W}/state.json"
S=json.load(open(SF)) if os.path.exists(SF) else {}
def save(): json.dump(S,open(SF,"w"),indent=2,default=str)
def log(m): print(f"[{time.strftime('%H:%M:%S')}] {m}",flush=True)
efs=boto3.client("efs",region_name=R); ec2=boto3.client("ec2",region_name=R); iam=boto3.client("iam")
ac=boto3.client("bedrock-agentcore-control",region_name=R); s3=boto3.client("s3",region_name=R)
from botocore.config import Config
rt=boto3.client("bedrock-agentcore",region_name=R,config=Config(read_timeout=300,retries={"max_attempts":1}))
tagapi=boto3.client("resourcegroupstaggingapi",region_name=R)

# ---------- Step 1: EFS provisioned 400 MiB/s ----------
def step1():
    if "fs" not in S:
        fs=efs.create_file_system(CreationToken="agentcore-ap-iso-"+uuid.uuid4().hex[:8],PerformanceMode="generalPurpose",
            ThroughputMode="provisioned",ProvisionedThroughputInMibps=400,Encrypted=True,
            Tags=[{"Key":"Name","Value":"agentcore-ap-isolation"}]+TAG)
        S["fs"]=fs["FileSystemId"]; save()
    fsid=S["fs"]
    while efs.describe_file_systems(FileSystemId=fsid)["FileSystems"][0]["LifeCycleState"]!="available": time.sleep(5)
    d=efs.describe_file_systems(FileSystemId=fsid)["FileSystems"][0]
    log(f"STEP1 EFS {fsid} mode={d['ThroughputMode']} provisioned={d.get('ProvisionedThroughputInMibps')}MiB/s")
    if "sg_rt" not in S:
        S["sg_rt"]=ec2.create_security_group(GroupName="agentcore-ap-iso-runtime",Description="AgentCore runtime ENI",VpcId=VPC)["GroupId"]
        S["sg_mt"]=ec2.create_security_group(GroupName="agentcore-ap-iso-efs-mt",Description="EFS mount target",VpcId=VPC)["GroupId"]; save()
        ec2.authorize_security_group_ingress(GroupId=S["sg_mt"],IpPermissions=[{"IpProtocol":"tcp","FromPort":2049,"ToPort":2049,"UserIdGroupPairs":[{"GroupId":S["sg_rt"]}]}])
        ec2.create_tags(Resources=[S["sg_rt"],S["sg_mt"]],Tags=TAG)
    if "mts" not in S:
        S["mts"]=[efs.create_mount_target(FileSystemId=fsid,SubnetId=s,SecurityGroups=[S["sg_mt"]])["MountTargetId"] for s in SUBNETS]; save()
    while True:
        m=efs.describe_mount_targets(FileSystemId=fsid)["MountTargets"]
        if all(x["LifeCycleState"]=="available" for x in m): break
        time.sleep(10)
    log("STEP1 mount targets: "+", ".join(f"{x['MountTargetId']}@{x['AvailabilityZoneName']}({x['AvailabilityZoneId']})" for x in m))

# ---------- Step 2: 5 access points ----------
def step2():
    S.setdefault("aps",{})
    for i in range(1,6):
        u=f"user{i}"
        if u in S["aps"]: continue
        ap=efs.create_access_point(FileSystemId=S["fs"],PosixUser={"Uid":1000,"Gid":1000},
            RootDirectory={"Path":f"/{u}","CreationInfo":{"OwnerUid":1000,"OwnerGid":1000,"Permissions":"750"}},
            Tags=[{"Key":"Name","Value":f"ap-{u}"}]+TAG)
        S["aps"][u]={"id":ap["AccessPointId"],"arn":ap["AccessPointArn"]}; save()
    while not all(a["LifeCycleState"]=="available" for a in efs.describe_access_points(FileSystemId=S["fs"])["AccessPoints"]): time.sleep(3)
    for u,a in S["aps"].items(): log(f"STEP2 {u}: {a['id']} root=/{u} posix=1000:1000")

# ---------- Step 3: roles (one per runtime) + FS policy + runtimes ----------
TRUST={"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"bedrock-agentcore.amazonaws.com"},"Action":"sts:AssumeRole",
  "Condition":{"StringEquals":{"aws:SourceAccount":ACCT},"ArnLike":{"aws:SourceArn":f"arn:aws:bedrock-agentcore:{R}:{ACCT}:*"}}}]}
def role_policy(ap_arn):
    fsarn=f"arn:aws:elasticfilesystem:{R}:{ACCT}:file-system/{S['fs']}"
    return {"Version":"2012-10-17","Statement":[
      {"Sid":"DescribeOwnAP","Effect":"Allow","Action":"elasticfilesystem:DescribeAccessPoints","Resource":[fsarn,ap_arn]},
      {"Sid":"DescribeMountTargets","Effect":"Allow","Action":"elasticfilesystem:DescribeMountTargets","Resource":fsarn},
      {"Sid":"MountOnlyOwnAP","Effect":"Allow","Action":["elasticfilesystem:ClientMount","elasticfilesystem:ClientWrite"],"Resource":fsarn,
       "Condition":{"ArnEquals":{"elasticfilesystem:AccessPointArn":ap_arn}}},
      {"Sid":"Logs","Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents","logs:DescribeLogStreams","logs:DescribeLogGroups"],"Resource":"*"},
      {"Sid":"Code","Effect":"Allow","Action":"s3:GetObject","Resource":f"arn:aws:s3:::{BUCKET}/{KEY}"}]}
def step3_roles():
    S.setdefault("roles",{})
    for i in range(1,6):
        n=f"enduser{i}"; rn=f"agentcore-ap-iso-{n}-role"
        if n not in S["roles"]:
            try: arn=iam.create_role(RoleName=rn,AssumeRolePolicyDocument=json.dumps(TRUST),Tags=TAG)["Role"]["Arn"]
            except iam.exceptions.EntityAlreadyExistsException: arn=iam.get_role(RoleName=rn)["Role"]["Arn"]
            S["roles"][n]=arn; save()
        iam.put_role_policy(RoleName=rn,PolicyName="efs-own-ap-only",PolicyDocument=json.dumps(role_policy(S["aps"][f"user{i}"]["arn"])))
        log(f"STEP3 role {rn}: ClientMount/ClientWrite only with AccessPointArn={S['aps'][f'user{i}']['id']}")
    # File system policy: explicit Deny so that AP-N can ONLY be mounted by role enduserN (blocks any other principal even with EFS FullAccess)
    st=[]
    for i in range(1,6):
        st.append({"Sid":f"OnlyEnduser{i}OnAP{i}","Effect":"Deny","Principal":{"AWS":"*"},
          "Action":["elasticfilesystem:ClientMount","elasticfilesystem:ClientWrite","elasticfilesystem:ClientRootAccess"],
          "Resource":f"arn:aws:elasticfilesystem:{R}:{ACCT}:file-system/{S['fs']}",
          "Condition":{"ArnEquals":{"elasticfilesystem:AccessPointArn":S["aps"][f"user{i}"]["arn"]},"ArnNotEquals":{"aws:PrincipalArn":S["roles"][f"enduser{i}"]}}})
    st.append({"Sid":"DenyMountWithoutAccessPoint","Effect":"Deny","Principal":{"AWS":"*"},"Action":["elasticfilesystem:ClientMount","elasticfilesystem:ClientWrite","elasticfilesystem:ClientRootAccess"],
      "Resource":f"arn:aws:elasticfilesystem:{R}:{ACCT}:file-system/{S['fs']}","Condition":{"Null":{"elasticfilesystem:AccessPointArn":"true"}}})
    st.append({"Sid":"DenyNonTLS","Effect":"Deny","Principal":{"AWS":"*"},"Action":"*","Resource":f"arn:aws:elasticfilesystem:{R}:{ACCT}:file-system/{S['fs']}","Condition":{"Bool":{"aws:SecureTransport":"false"}}})
    time.sleep(10)  # IAM propagation for role ARNs in policy
    efs.put_file_system_policy(FileSystemId=S["fs"],Policy=json.dumps({"Version":"2012-10-17","Statement":st}))
    log("STEP3 file system policy applied (AP-N deny unless PrincipalArn=role-enduserN; deny no-AP; deny non-TLS)")

def upload_code():
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as z: z.write(f"{W}/agent_main.py","main.py"); z.writestr("requirements.txt","")
    s3.put_object(Bucket=BUCKET,Key=KEY,Body=buf.getvalue())

def create_runtime(name,role,ap_arn):
    for a in range(6):
        try:
            r=ac.create_agent_runtime(agentRuntimeName=name,roleArn=role,platformVersion="V2",
              agentRuntimeArtifact={"codeConfiguration":{"code":{"s3":{"bucket":BUCKET,"prefix":KEY}},"runtime":"PYTHON_3_12","entryPoint":["main.py"]}},
              networkConfiguration={"networkMode":"VPC","networkModeConfig":{"subnets":SUBNETS,"securityGroups":[S["sg_rt"]]}},
              filesystemConfigurations=[{"efsAccessPoint":{"accessPointArn":ap_arn,"mountPath":"/mnt/efs"}}],
              environmentVariables={"RUNTIME_NAME":name},
              lifecycleConfiguration={"idleRuntimeSessionTimeout":900,"maxLifetime":3600},tags={"project":"agentcore-efs-ap-isolation"})
            return r["agentRuntimeId"],r["agentRuntimeArn"]
        except Exception as e:
            log(f"  create {name} retry {a}: {str(e)[:200]}"); time.sleep(15)
    raise RuntimeError("create failed "+name)

def wait_ready(rid):
    for _ in range(120):
        st=ac.get_agent_runtime(agentRuntimeId=rid)["status"]
        if st=="READY": return st
        if "FAIL" in st: return st
        time.sleep(10)
    return st

def step3_runtimes():
    upload_code(); S.setdefault("rts",{})
    for i in range(1,6):
        n=f"enduser{i}"
        if n in S["rts"]: continue
        rid,arn=create_runtime(n,S["roles"][n],S["aps"][f"user{i}"]["arn"]); S["rts"][n]={"id":rid,"arn":arn}; save()
        log(f"STEP3 created runtime {n} -> {rid} (efsAccessPoint={S['aps'][f'user{i}']['id']} at /mnt/efs)")
    for n,v in S["rts"].items():
        st=wait_ready(v["id"]); log(f"STEP3 {n} status={st}")

def invoke(arn,sid,payload):
    t=time.time()
    try:
        r=rt.invoke_agent_runtime(agentRuntimeArn=arn,runtimeSessionId=sid,payload=json.dumps(payload).encode(),contentType="application/json",accept="application/json")
        body=r["response"].read().decode()
        try: body=json.loads(body)
        except: pass
        return {"ok":True,"ms":round((time.time()-t)*1000),"status":r.get("statusCode"),"body":body}
    except Exception as e:
        return {"ok":False,"ms":round((time.time()-t)*1000),"error":str(e)[:500]}

# ---------- Step 4: tag APs + write 10x1MB ----------
def step4():
    S.setdefault("sess",{}); S.setdefault("step4",{})
    for i in range(1,6):
        n=f"enduser{i}"; ap=S["aps"][f"user{i}"]
        efs.tag_resource(ResourceId=ap["id"],Tags=[{"Key":"owner","Value":f"runtime-{n}"}])
        log(f"STEP4 tag {ap['id']} owner=runtime-{n}")
    for i in range(1,6):
        n=f"enduser{i}"; sid=S["sess"].setdefault(n,f"{n}-session-{uuid.uuid4()}"); save()
        r=invoke(S["rts"][n]["arn"],sid,{"action":"write","count":10}); S["step4"][n]=r; save()
        if r["ok"]:
            b=r["body"]; fl=b.get("files",[])
            log(f"STEP4 {n}: {r['ms']}ms whoami={b.get('whoami')} files={len(fl)} -> {[f['name'] for f in fl]} sizes={set(f['size'] for f in fl)} err={b.get('error')}")
            log(f"       mount: {b.get('mount')}")
        else: log(f"STEP4 {n} FAILED: {r['error']}")

# ---------- Negative test: enduser2 role tries AP1 ----------
def neg():
    n="enduser_neg"
    if "neg" not in S:
        rid,arn=create_runtime(n,S["roles"]["enduser2"],S["aps"]["user1"]["arn"]); S["neg"]={"id":rid,"arn":arn}; save()
        log(f"NEG created {n} (role=enduser2, AP=user1) -> {rid}")
    st=wait_ready(S["neg"]["id"]); log(f"NEG status={st}")
    if st=="READY":
        r=invoke(S["neg"]["arn"],f"neg-session-{uuid.uuid4()}",{"action":"info"}); S["neg_result"]=r; save()
        log(f"NEG invoke result: {json.dumps(r,ensure_ascii=False)[:600]}")

# ---------- Step 5: stop enduser3, new runtime finds AP by tag, verify files ----------
def step5():
    n="enduser3"
    r=rt.stop_runtime_session(agentRuntimeArn=S["rts"][n]["arn"],runtimeSessionId=S["sess"][n])
    log(f"STEP5 stop-runtime-session enduser3 -> HTTP {r['ResponseMetadata']['HTTPStatusCode']} ({S['sess'][n]})")
    time.sleep(20)
    # find AP by tag owner=runtime-enduser3
    res=tagapi.get_resources(TagFilters=[{"Key":"owner","Values":["runtime-enduser3"]}],ResourceTypeFilters=["elasticfilesystem:access-point"])["ResourceTagMappingList"]
    arns=[x["ResourceARN"] for x in res]
    if not arns:  # fallback: scan EFS APs + tags
        arns=[a["AccessPointArn"] for a in efs.describe_access_points(FileSystemId=S["fs"])["AccessPoints"] if {"Key":"owner","Value":"runtime-enduser3"} in a.get("Tags",[])]
        log("STEP5 tagging API empty, fallback DescribeAccessPoints tag scan")
    log(f"STEP5 lookup owner=runtime-enduser3 -> {arns}")
    ap_arn=arns[0]; S["step5_ap"]=ap_arn
    nn="enduser3_new"
    if "new" not in S:
        rid,arn=create_runtime(nn,S["roles"]["enduser3"],ap_arn); S["new"]={"id":rid,"arn":arn}; save()
        log(f"STEP5 created {nn} -> {rid} (role=enduser3 role, AP={ap_arn.split('/')[-1]})")
    st=wait_ready(S["new"]["id"]); log(f"STEP5 {nn} status={st}")
    r=invoke(S["new"]["arn"],f"enduser3-new-session-{uuid.uuid4()}",{"action":"info"}); S["step5"]=r; save()
    if r["ok"]:
        b=r["body"]; fl=b.get("files",[])
        log(f"STEP5 {nn} sees {len(fl)} files: {[f['name'] for f in fl]} sizes={set(f['size'] for f in fl)}")
        log(f"       sha256 first3 (new): {b.get('sha256_head')}")
        log(f"       sha256 first3 (old): {S['step4']['enduser3']['body'].get('sha256_head')}")
    else: log(f"STEP5 invoke FAILED: {r['error']}")

if __name__=="__main__":
    steps=sys.argv[1:] or ["step1","step2","step3_roles","step3_runtimes","step4","neg","step5"]
    for s in steps:
        log(f"===== {s} ====="); 
        try: globals()[s]()
        except Exception: log(traceback.format_exc()); save(); sys.exit(1)
    log("ALL DONE")
