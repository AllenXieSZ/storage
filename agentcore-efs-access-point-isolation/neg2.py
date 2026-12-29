# Negative test v2: role with broad EFS perms (Describe on all + ClientMount/Write no condition) mounting AP1 -> only FS policy should block
import json,time,uuid,sys
sys.argv=[sys.argv[0],"_noop"]
exec(open("run.py").read().split('if __name__=="__main__":')[0])
rn="agentcore-ap-iso-neg-role"
try: arn=iam.create_role(RoleName=rn,AssumeRolePolicyDocument=json.dumps(TRUST),Tags=TAG)["Role"]["Arn"]
except iam.exceptions.EntityAlreadyExistsException: arn=iam.get_role(RoleName=rn)["Role"]["Arn"]
fsarn=f"arn:aws:elasticfilesystem:{R}:{ACCT}:file-system/{S['fs']}"
iam.put_role_policy(RoleName=rn,PolicyName="broad-efs",PolicyDocument=json.dumps({"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["elasticfilesystem:DescribeAccessPoints","elasticfilesystem:DescribeMountTargets","elasticfilesystem:ClientMount","elasticfilesystem:ClientWrite"],"Resource":"*"},
 {"Effect":"Allow","Action":["logs:*"],"Resource":"*"},{"Effect":"Allow","Action":"s3:GetObject","Resource":f"arn:aws:s3:::{BUCKET}/{KEY}"}]}))
log(f"NEG2 role {rn} (broad EFS ClientMount, no AP condition)"); time.sleep(15)
rid,rarn=create_runtime("enduser_neg",arn,S["aps"]["user1"]["arn"])
S2={"neg_role":arn,"id":rid,"arn":rarn}; json.dump(S2,open("neg_state.json","w"))
log(f"NEG2 created enduser_neg -> {rid}"); st=wait_ready(rid); log(f"NEG2 status={st}")
r=invoke(rarn,f"neg-session-{uuid.uuid4()}",{"action":"info"}); S2["result"]=r; json.dump(S2,open("neg_state.json","w"),default=str)
log("NEG2 invoke: "+json.dumps(r,ensure_ascii=False,default=str)[:1500])
