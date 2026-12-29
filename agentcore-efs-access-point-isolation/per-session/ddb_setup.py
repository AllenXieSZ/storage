import os,boto3,json,time,base64,subprocess
from concurrent.futures import ThreadPoolExecutor
from botocore.config import Config
R=os.environ.get("AWS_REGION","us-east-2");ACCT=boto3.client("sts").get_caller_identity()["Account"];T="agentcore-session-ap-map"
S=json.load(open('state.json'));PS=json.load(open('../agentcore-efs-per-session/state.json'))
def log(m): print(time.strftime('[%H:%M:%S] ')+m,flush=True)
ddb=boto3.client('dynamodb',region_name=R)
try: ddb.create_table(TableName=T,AttributeDefinitions=[{"AttributeName":"sid","AttributeType":"S"}],KeySchema=[{"AttributeName":"sid","KeyType":"HASH"}],BillingMode="PAY_PER_REQUEST")
except ddb.exceptions.ResourceInUseException: pass
ddb.get_waiter('table_exists').wait(TableName=T)
A=[json.loads(l) for l in open('aps.jsonl')]
t0=time.time()
for i in range(0,len(A),25):
    ddb.batch_write_item(RequestItems={T:[{"PutRequest":{"Item":{"sid":{"S":x["sid"]},"ap":{"S":x["ap"]},"fs":{"S":S["fs"]}}}} for x in A[i:i+25]]})
log(f"DDB {T}: {len(A)} items written in {time.time()-t0:.1f}s")
iam=boto3.client('iam')
iam.put_role_policy(RoleName='agentcore-ps-efs-role',PolicyName='ddb-own-session-item',PolicyDocument=json.dumps({"Version":"2012-10-17","Statement":[
 {"Sid":"ReadOnlyOwnSessionMapping","Effect":"Allow","Action":"dynamodb:GetItem","Resource":f"arn:aws:dynamodb:{R}:{ACCT}:table/{T}",
  "Condition":{"ForAllValues:StringEquals":{"dynamodb:LeadingKeys":["${aws:AgentCoreRuntimeSourceSid}"]}}}]}))
log("role policy ddb-own-session-item added")
ecr=boto3.client('ecr',region_name=R);tok=ecr.get_authorization_token()["authorizationData"][0]
u,p=base64.b64decode(tok["authorizationToken"]).decode().split(":");reg=tok["proxyEndpoint"].replace("https://","");img=f"{reg}/agentcore-efs-per-session:v3"
subprocess.run(["docker","login","-u",u,"--password-stdin",reg],input=p.encode(),check=True,capture_output=True)
subprocess.run(["docker","build","-q","--platform","linux/arm64","-t",img,"/home/ubuntu/.openclaw/workspace/agentcore-efs-per-session/img"],check=True)
subprocess.run(["docker","push","-q",img],check=True); log(img)
# stop r2 sessions
rt=boto3.client('bedrock-agentcore',region_name=R,config=Config(max_pool_connections=60,retries={'max_attempts':5,'mode':'adaptive'}))
def stop(x):
    try: rt.stop_runtime_session(agentRuntimeArn=S['rt']['arn'],runtimeSessionId=x['sid']); return 1
    except Exception: return 0
with ThreadPoolExecutor(20) as ex: log(f"stopped r2 sessions: {sum(ex.map(stop,A))}")
ac=boto3.client('bedrock-agentcore-control',region_name=R)
g=ac.get_agent_runtime(agentRuntimeId=S['rt']['id']); nc=g['networkConfiguration']; nc['networkModeConfig'].pop('requireServiceS3Endpoint',None)
ac.update_agent_runtime(agentRuntimeId=S['rt']['id'],roleArn=g['roleArn'],platformVersion='V2',agentRuntimeArtifact={"containerConfiguration":{"containerUri":img}},
  networkConfiguration=nc,environmentVariables={**g['environmentVariables'],"LOOKUP":"ddb","MAP_TABLE":T},lifecycleConfiguration=g['lifecycleConfiguration'])
while ac.get_agent_runtime(agentRuntimeId=S['rt']['id'])['status']!='READY': time.sleep(10)
log("runtime READY v"+ac.get_agent_runtime(agentRuntimeId=S['rt']['id'])['agentRuntimeVersion'])
