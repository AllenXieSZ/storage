# Per-session EFS access point: the agent mounts the AP tagged sessionid=<own runtimeSessionId> itself (runs as root).
import http.server, json, os, subprocess, time, socket, traceback
import boto3
from botocore.config import Config
CFG = Config(retries={"max_attempts": 15, "mode": "adaptive"})
FS_ID = os.environ["EFS_FS_ID"]; REGION = os.environ.get("AWS_REGION", "us-east-2"); MNT = "/mnt/efs"
STATE = {}
def sh(cmd, t=60):
    p = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True, timeout=t)
    return p.returncode, (p.stdout + p.stderr).strip()
def find_ap(sess, sid, r):
    if os.environ.get("LOOKUP") == "ddb":   # mapping table, IAM-scoped by dynamodb:LeadingKeys = ${aws:AgentCoreRuntimeSourceSid}
        it = sess.client("dynamodb", config=CFG).get_item(TableName=os.environ["MAP_TABLE"], Key={"sid": {"S": sid}}, ConsistentRead=True).get("Item")
        r["lookup_method"] = "DynamoDB GetItem(sid)"
        return it["ap"]["S"] if it else None
    return find_ap_tag(sess, sid, r)
def find_ap_tag(sess, sid, r):
    efs = sess.client("efs", config=CFG)
    if os.environ.get("LOOKUP","tag")=="tag": raise_skip = True
    else: raise_skip = False
    try:
        if raise_skip: raise RuntimeError("skip list-by-fs")   # path 1: list all APs of the FS, filter by tag
        for page in efs.get_paginator("describe_access_points").paginate(FileSystemId=FS_ID):
            for ap in page["AccessPoints"]:
                if {"Key": "sessionid", "Value": sid} in ap.get("Tags", []): r["lookup_method"] = "DescribeAccessPoints(FileSystemId)"; return ap["AccessPointId"]
        return None
    except Exception as e:
        r["list_by_fs_error"] = str(e)[:300]
    # path 2: tagging API -> then DescribeAccessPoints(AccessPointId) which IAM scopes by aws:ResourceTag/sessionid
    res = sess.client("resourcegroupstaggingapi", config=CFG).get_resources(TagFilters=[{"Key": "sessionid", "Values": [sid]}],
                                                              ResourceTypeFilters=["elasticfilesystem:access-point"])["ResourceTagMappingList"]
    if not res: return None
    ap_id = res[0]["ResourceARN"].split("/")[-1]
    efs.describe_access_points(AccessPointId=ap_id); r["lookup_method"] = "tagging API + DescribeAccessPoints(AccessPointId)"
    return ap_id
def write_creds(sess):
    c = sess.get_credentials().get_frozen_credentials(); os.makedirs("/root/.aws", exist_ok=True)
    open("/root/.aws/credentials", "w").write(f"[default]\naws_access_key_id={c.access_key}\naws_secret_access_key={c.secret_key}\naws_session_token={c.token}\n")
def mount(ap_id, sess=None):
    os.makedirs(MNT, exist_ok=True)
    rc, out = sh(["mount", "-t", "efs", "-o", f"tls,iam,region={REGION},accesspoint={ap_id}", f"{FS_ID}:/", MNT], 90)
    if rc != 0 and sess is not None and "credential" in out.lower():
        write_creds(sess); STATE["creds_file"] = True
        rc, out = sh(["mount", "-t", "efs", "-o", f"tls,iam,region={REGION},accesspoint={ap_id}", f"{FS_ID}:/", MNT], 90); out = "[retry with session creds file] " + out
    return rc, out
def listing():
    return [{"name": n, "size": os.path.getsize(os.path.join(MNT, n))} for n in sorted(os.listdir(MNT))]
class H(http.server.BaseHTTPRequestHandler):
    def _send(self, code, o):
        b = json.dumps(o, default=str).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self): self._send(200, {"status": "Healthy", "time_of_last_update": int(time.time())})
    def do_POST(self):
        t_req = time.time()
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        sid = self.headers.get("X-Amzn-Bedrock-AgentCore-Runtime-Session-Id", "")
        r = {"sid": sid, "action": body.get("action"), "uid": os.getuid(), "host": socket.gethostname()}
        try:
            # boto3 session created inside handler so creds carry aws:AgentCoreRuntimeSourceSid (doc: Session context keys)
            sess = boto3.Session(region_name=REGION); efs = sess.client("efs", config=CFG)
            r["caller"] = sess.client("sts").get_caller_identity()["Arn"]; r["creds_file"] = STATE.get("creds_file", False)
            act = body.get("action", "info")
            if act == "describe_all":   # can this session see other sessions' APs?
                try:
                    r["visible"] = [a["AccessPointId"] for a in efs.describe_access_points(FileSystemId=FS_ID)["AccessPoints"]]
                except Exception as e: r["visible_error"] = str(e)[:300]
            if act == "ddb_other":   # negative: read another session's mapping item
                try:
                    it = sess.client("dynamodb", config=CFG).get_item(TableName=os.environ["MAP_TABLE"], Key={"sid": {"S": body["other_sid"]}}).get("Item")
                    r["ddb_other"] = "ALLOWED: " + json.dumps(it)[:120]
                except Exception as e: r["ddb_other"] = "DENIED: " + str(e)[:200]
                self._send(200, r); return
            if act == "describe_other":
                try: efs.describe_access_points(AccessPointId=body["ap_id"]); r["describe_other"] = "ALLOWED"
                except Exception as e: r["describe_other"] = "DENIED: " + str(e)[:200]
                self._send(200, r); return
            if act == "mount_other":   # negative: try to mount a given AP id that is NOT ours
                if os.path.ismount(MNT): sh(["umount", "-f", MNT])
                t = time.time(); rc, out = mount(body["ap_id"], sess); r["mount_other"] = {"rc": rc, "out": out[-600:], "s": round(time.time() - t, 2)}
                if rc == 0: r["other_files"] = listing()[:5]; sh(["umount", "-f", MNT]); STATE.pop("ap", None)
                self._send(200, r); return
            if not os.path.ismount(MNT):
                t0 = time.time(); ap = find_ap(sess, sid, r); t1 = time.time()
                r["lookup"] = {"ap": ap, "s": round(t1 - t0, 3)}
                if not ap: r["error"] = "no AP tagged sessionid=" + sid; self._send(200, r); return
                rc, out = mount(ap, sess); t2 = time.time()
                r["mount"] = {"rc": rc, "s": round(t2 - t1, 3), "out": out[-600:]}
                if rc != 0: self._send(200, r); return
                fn = os.path.join(MNT, ".probe"); open(fn, "wb").write(b"x"); os.remove(fn)
                r["lookup_to_writable_s"] = round(time.time() - t0, 3); STATE["ap"] = ap
            else:
                r["already_mounted"] = STATE.get("ap")
            if act == "write":
                tag = body.get("tag", "w")
                for i in range(1, int(body.get("count", 10)) + 1):
                    with open(f"{MNT}/{sid[:24]}_{tag}_{i:02d}.bin", "wb") as f:
                        f.write(os.urandom(1 << 20)); f.flush(); os.fsync(f.fileno())
            r["mountline"] = sh(f"grep ' {MNT} ' /proc/mounts")[1]
            r["files"] = listing(); r["sha"] = sh(f"cd {MNT} && ls | head -2 | xargs -r sha256sum")[1]
        except Exception: r["exc"] = traceback.format_exc()[-1500:]
        r["handler_s"] = round(time.time() - t_req, 3); self._send(200, r)
    def log_message(self, *a): pass
if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
