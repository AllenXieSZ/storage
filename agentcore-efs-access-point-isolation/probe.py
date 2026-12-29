# Mount-to-writable timing: EFS-AP runtime vs no-FS baseline runtime (same VPC/subnets/SG/role/code), N cold sessions each
import json,time,uuid,sys,io,zipfile,statistics
sys.argv=[sys.argv[0]]
exec(open("run.py").read().split('if __name__=="__main__":')[0])
KEY2="efs_ap_isolation/deployment_probe.zip"
buf=io.BytesIO()
with zipfile.ZipFile(buf,"w",zipfile.ZIP_DEFLATED) as z: z.write(f"{W}/agent_main.py","main.py"); z.writestr("requirements.txt","")
s3.put_object(Bucket=BUCKET,Key=KEY2,Body=buf.getvalue())
P=json.load(open("probe_state.json")) if os.path.exists("probe_state.json") else {}
def mk(name,fs):
    if name in P: return P[name]
    kw=dict(agentRuntimeName=name,roleArn=S["roles"]["enduser1"],platformVersion="V2",
      agentRuntimeArtifact={"codeConfiguration":{"code":{"s3":{"bucket":BUCKET,"prefix":KEY2}},"runtime":"PYTHON_3_12","entryPoint":["main.py"]}},
      networkConfiguration={"networkMode":"VPC","networkModeConfig":{"subnets":SUBNETS,"securityGroups":[S["sg_rt"]]}},
      environmentVariables={"RUNTIME_NAME":name},tags={"project":"agentcore-efs-ap-isolation"})
    if fs: kw["filesystemConfigurations"]=[{"efsAccessPoint":{"accessPointArn":S["aps"]["user1"]["arn"],"mountPath":"/mnt/efs"}}]
    r=ac.create_agent_runtime(**kw); P[name]={"id":r["agentRuntimeId"],"arn":r["agentRuntimeArn"]}; json.dump(P,open("probe_state.json","w"),indent=2); return P[name]
# role policy needs s3:GetObject on new key
iam.put_role_policy(RoleName="agentcore-ap-iso-enduser1-role",PolicyName="probe-code",PolicyDocument=json.dumps({"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":"s3:GetObject","Resource":f"arn:aws:s3:::{BUCKET}/{KEY2}"}]}))
time.sleep(10)
a=mk("mountprobe_efs",True); b=mk("mountprobe_nofs",False)
for x in (a,b): log(f"{x['id']} {wait_ready(x['id'])}")
res={"efs":[],"nofs":[]}
for i in range(5):
    for k,x in (("efs",a),("nofs",b)):
        sid=f"probe-{k}-{i}-{uuid.uuid4()}"
        c=invoke(x["arn"],sid,{"action":"probe" if k=="efs" else "info"})
        w=invoke(x["arn"],sid,{"action":"info"})
        rec={"cold_ms":c["ms"],"warm_ms":w["ms"],"probe":(c.get("body") or {}).get("probe") if c["ok"] else c.get("error")}
        res[k].append(rec); log(f"{k} run{i}: {rec}")
        rt.stop_runtime_session(agentRuntimeArn=x["arn"],runtimeSessionId=sid)
json.dump(res,open("probe_results.json","w"),indent=2)
for k in res:
    c=[r["cold_ms"] for r in res[k]]; w=[r["warm_ms"] for r in res[k]]
    log(f"SUMMARY {k}: cold median={statistics.median(c)} min={min(c)} max={max(c)} | warm median={statistics.median(w)}")
e=[r["probe"]["write_fsync_ms"] for r in res["efs"] if isinstance(r["probe"],dict)]
log(f"SUMMARY first write+fsync on EFS ms: {e}")
