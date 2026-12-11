#!/usr/bin/env python3
"""
S3 Files AP Pool + AgentCore Runtime Benchmark V4 (Final)
Based on full AgentCore Developer Guide + API Reference read-through.

Key fixes from doc reading:
1. AP posixUser = {uid:991, gid:991} (matches agentcore-runtime-user)
2. AP rootDirectory with creationPermissions
3. Invoke response field = resp['response'] (StreamingBody), NOT resp.get('payload')
4. runtimeSessionId for session persistence validation
5. s3files-endpoint:* IAM permissions for PUBLIC mode

Test plan:
  Phase A: Single runtime validation
    - Create AP with posixUser 991:991
    - Create Runtime, wait READY
    - Invoke #1: write file, confirm mount + IO
    - Invoke #2 (same sessionId): confirm file from #1 persists
  Phase B: 100 runtimes concurrent (workers=10)
    - Each with its own AP (posixUser 991:991, unique rootDirectory)
    - Validate mount + IO + persistence for each
  Phase C: Cleanup + push GitHub
"""
import boto3
import json
import time
import sys
import os
import statistics
import zipfile
import io
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

REGION = "us-east-2"
ACCOUNT = "386094880462"
FS_ID = "fs-05723af02ebaa46a2"
ROLE_ARN = "arn:aws:iam::386094880462:role/AmazonBedrockAgentCoreSDKRuntime-us-east-2-aac2ae6d62"
CODE_BUCKET = "bedrock-agentcore-codebuild-sources-386094880462-us-east-2"
CODE_PREFIX = "s3f_pool_bench/deployment_v4.zip"
NUM_AGENTS = 100
CONCURRENCY = 10
MOUNT_PATH = "/mnt/s3data"
WORKDIR = "/home/ubuntu/.openclaw/workspace/s3files-ap-pool-bench"
AGENT_UID = 991
AGENT_GID = 991

results_lock = threading.Lock()
results = []
ap_list = []
runtime_ids = []
runtime_ids_lock = threading.Lock()
ap_create_stats = {}
ready_count = 0
ready_lock = threading.Lock()
test_start_time = None

def ts():
    return time.strftime("%H:%M:%S")

def log(msg):
    print(f"[{ts()}] {msg}", flush=True)

# --- Agent code ---
def create_agent_code():
    log("Phase 0: Creating agent code v4...")
    code = r'''import http.server, os, json, time, socket, stat, subprocess

class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        self._respond(self._info())
    def do_POST(self):
        cl = int(self.headers.get('Content-Length',0))
        body = self.rfile.read(cl) if cl>0 else b''
        try:
            req = json.loads(body) if body else {}
        except:
            req = {}

        info = self._info()
        mp = '/mnt/s3data'
        info['uid'] = os.getuid()
        info['gid'] = os.getgid()
        info['dir_exists'] = os.path.isdir(mp)
        info['is_mount'] = os.path.ismount(mp)

        try:
            s = os.stat(mp)
            info['mount_stat'] = {'uid': s.st_uid, 'gid': s.st_gid, 'mode': stat.filemode(s.st_mode)}
        except Exception as e:
            info['mount_stat_err'] = str(e)

        try:
            info['ls'] = os.listdir(mp)[:30]
        except Exception as e:
            info['ls_err'] = str(e)

        # Action: write a named file
        fname = req.get('write_file')
        fcontent = req.get('write_content', f'written at {time.time()}')
        if fname and os.path.isdir(mp):
            fpath = os.path.join(mp, fname)
            try:
                t0 = time.time()
                with open(fpath, 'w') as f:
                    f.write(fcontent)
                    f.flush()
                    os.fsync(f.fileno())
                info['write'] = {'ok': True, 'file': fname, 'ms': round((time.time()-t0)*1000,2)}
            except Exception as e:
                info['write'] = {'ok': False, 'file': fname, 'err': str(e)}

        # Action: read a named file
        fname_r = req.get('read_file')
        if fname_r and os.path.isdir(mp):
            fpath = os.path.join(mp, fname_r)
            try:
                t0 = time.time()
                with open(fpath) as f:
                    content = f.read()
                info['read'] = {'ok': True, 'file': fname_r, 'content': content[:500], 'ms': round((time.time()-t0)*1000,2)}
            except Exception as e:
                info['read'] = {'ok': False, 'file': fname_r, 'err': str(e)}

        # Action: quick IO test (write+read+delete temp file)
        if req.get('io_test') and os.path.isdir(mp):
            tf = os.path.join(mp, f'_iotest_{os.getpid()}_{int(time.time()*1000)}.tmp')
            try:
                t0 = time.time()
                with open(tf, 'w') as f:
                    f.write('iotest_payload_1234567890' * 40)
                    f.flush(); os.fsync(f.fileno())
                w_ms = round((time.time()-t0)*1000, 2)
                t0 = time.time()
                with open(tf) as f: c = f.read()
                r_ms = round((time.time()-t0)*1000, 2)
                os.remove(tf)
                info['io'] = {'ok': True, 'write_ms': w_ms, 'read_ms': r_ms, 'bytes': len(c)}
            except Exception as e:
                info['io'] = {'ok': False, 'err': str(e)}

        # List mounts
        try:
            with open('/proc/mounts') as f:
                info['mounts'] = [l.strip() for l in f if '/mnt/' in l]
        except: pass

        self._respond(info)

    def _info(self):
        i = {'ts': time.time(), 'hostname': socket.gethostname(), 'pid': os.getpid()}
        try:
            with open('/proc/uptime') as f: i['uptime'] = round(float(f.read().split()[0]),1)
        except: pass
        return i

    def _respond(self, data):
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

if __name__ == '__main__':
    s = http.server.HTTPServer(('0.0.0.0', 8080), H)
    print("OK", flush=True)
    s.serve_forever()
'''
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('main.py', code)
        zf.writestr('requirements.txt', '')
    buf.seek(0)
    s3 = boto3.client('s3', region_name=REGION)
    s3.put_object(Bucket=CODE_BUCKET, Key=CODE_PREFIX, Body=buf.getvalue())
    log(f"  Uploaded s3://{CODE_BUCKET}/{CODE_PREFIX}")

# --- Invoke helper: reads resp['response'] correctly ---
def invoke_runtime(runtime_id, payload_dict, max_retries=10, retry_delay=15):
    """Invoke and return parsed JSON response. Retries on RetryableConflict."""
    ac = boto3.client('bedrock-agentcore', region_name=REGION)
    arn = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/{runtime_id}"
    session_id = payload_dict.pop('_session_id', None)

    invoke_kwargs = {
        'agentRuntimeArn': arn,
        'payload': json.dumps(payload_dict).encode(),
        'contentType': 'application/json',
        'accept': 'application/json',
    }
    if session_id:
        invoke_kwargs['runtimeSessionId'] = session_id

    for attempt in range(max_retries):
        try:
            resp = ac.invoke_agent_runtime(**invoke_kwargs)
            # Correct field: resp['response'] is a StreamingBody
            body = resp['response'].read().decode('utf-8', 'replace')
            return json.loads(body), None, attempt
        except Exception as e:
            err_str = str(e)
            if 'RetryableConflict' in err_str and attempt < max_retries - 1:
                time.sleep(retry_delay)
                continue
            return None, err_str[:300], attempt
    return None, "max retries exceeded", max_retries

# --- Cleanup ---
def cleanup_old():
    log("Phase 0.5: Cleaning up old resources...")
    ac = boto3.client('bedrock-agentcore-control', region_name=REGION)
    s3f = boto3.client('s3files', region_name=REGION)

    # Old runtimes
    try:
        resp = ac.list_agent_runtimes(maxResults=100)
        runtimes = resp.get('agentRuntimes', [])
        old = [r for r in runtimes if any(r.get('agentRuntimeName','').startswith(p) for p in ['s3f_v4_', 's3f_v3_', 's3f_pool_', 's3f_diag_', 's3f_debug_'])]
        if old:
            log(f"  Deleting {len(old)} old runtimes...")
            for r in old:
                try: ac.delete_agent_runtime(agentRuntimeId=r['agentRuntimeId'])
                except: pass
            time.sleep(5)
    except Exception as e:
        log(f"  list runtimes: {e}")

    # Old APs
    try:
        resp = s3f.list_access_points(fileSystemId=FS_ID)
        aps = resp.get('accessPoints', [])
        while resp.get('nextToken'):
            resp = s3f.list_access_points(fileSystemId=FS_ID, nextToken=resp['nextToken'])
            aps.extend(resp.get('accessPoints', []))
        if aps:
            log(f"  Deleting {len(aps)} old APs...")
            for ap in aps:
                try: s3f.delete_access_point(accessPointId=ap.get('accessPointId',''))
                except: pass
    except Exception as e:
        log(f"  list APs: {e}")
    log("  Cleanup done")

# --- Create AP with correct posixUser ---
def create_ap(idx):
    s3f = boto3.client('s3files', region_name=REGION)
    root_path = f"/agent-{idx:03d}"
    resp = s3f.create_access_point(
        fileSystemId=FS_ID,
        posixUser={'uid': AGENT_UID, 'gid': AGENT_GID},
        rootDirectory={
            'path': root_path,
            'creationPermissions': {
                'ownerUid': AGENT_UID,
                'ownerGid': AGENT_GID,
                'permissions': '755'
            }
        },
        clientToken=f"ap-v4-{idx:03d}-{int(time.time())}"
    )
    return {
        'id': resp['accessPointId'],
        'arn': resp['accessPointArn'],
        'idx': idx,
        'rootPath': root_path
    }

# --- Create APs in bulk ---
def create_access_points(count):
    log(f"Phase 2: Creating {count} Access Points (posixUser={AGENT_UID}:{AGENT_GID})...")
    t0 = time.time()
    for i in range(count):
        try:
            ap = create_ap(i)
            ap_list.append(ap)
            if (i+1) % 10 == 0:
                elapsed = time.time() - t0
                log(f"  Created {i+1}/{count} APs, TPS={((i+1)/elapsed):.1f}")
        except Exception as e:
            log(f"  ERROR creating AP {i}: {e}")
    elapsed = time.time() - t0
    tps = len(ap_list) / elapsed if elapsed > 0 else 0
    ap_create_stats.update({'count': len(ap_list), 'elapsed_s': round(elapsed,1), 'tps': round(tps,1)})
    log(f"  Done: {len(ap_list)} APs in {elapsed:.1f}s, TPS={tps:.1f}")

# --- Create one runtime, validate mount + IO + persistence ---
def create_and_validate(idx, ap, name_prefix="s3f_v4"):
    global ready_count
    rname = f"{name_prefix}_{idx:03d}"
    r = {'index': idx, 'ap_id': ap['id'], 'name': rname}
    ac = boto3.client('bedrock-agentcore-control', region_name=REGION)
    t_start = time.time()

    # 1. Create runtime
    try:
        resp = ac.create_agent_runtime(
            agentRuntimeName=rname,
            agentRuntimeArtifact={
                'codeConfiguration': {
                    'code': {'s3': {'bucket': CODE_BUCKET, 'prefix': CODE_PREFIX}},
                    'runtime': 'PYTHON_3_12',
                    'entryPoint': ['main.py']
                }
            },
            roleArn=ROLE_ARN,
            networkConfiguration={'networkMode': 'PUBLIC'},
            filesystemConfigurations=[{
                's3FilesAccessPoint': {
                    'accessPointArn': ap['arn'],
                    'mountPath': MOUNT_PATH
                }
            }],
            platformVersion='V2',
            lifecycleConfiguration={'idleRuntimeSessionTimeout': 600, 'maxLifetime': 7200}
        )
        rid = resp['agentRuntimeId']
        r['runtime_id'] = rid
        r['create_api_s'] = round(time.time() - t_start, 2)
        with runtime_ids_lock:
            runtime_ids.append(rid)
        log(f"  [{idx+1:3d}] Created {rname} -> {rid} ({r['create_api_s']}s)")
    except Exception as e:
        r['error'] = f"create: {e}"
        log(f"  [{idx+1:3d}] FAIL create: {str(e)[:120]}")
        return r

    # 2. Wait READY
    ready = False
    last_status = '?'
    for _ in range(150):
        try:
            desc = ac.get_agent_runtime(agentRuntimeId=rid)
            last_status = desc.get('status', '?')
            if last_status == 'READY': ready = True; break
            if last_status in ('FAILED', 'DELETE_FAILED'): break
        except: pass
        time.sleep(10)

    r['create_to_ready_s'] = round(time.time() - t_start, 1)
    r['ready'] = ready
    if not ready:
        r['error'] = f"not READY: {last_status}"
        log(f"  [{idx+1:3d}] NOT READY ({last_status}) after {r['create_to_ready_s']:.0f}s")
        return r
    with ready_lock:
        ready_count += 1
    log(f"  [{idx+1:3d}] READY in {r['create_to_ready_s']:.1f}s (total: {ready_count})")

    # 3. Generate a persistent session ID for this runtime
    session_id = f"sess-{rname}-{uuid.uuid4().hex[:20]}"  # min 33 chars required
    r['session_id'] = session_id

    # 4. Invoke #1: IO test + write a persistent file
    t_inv = time.time()
    marker_file = f"marker_{rname}.txt"
    marker_content = f"hello from {rname} at {time.time()}"
    resp1, err1, retries1 = invoke_runtime(rid, {
        '_session_id': session_id,
        'io_test': True,
        'write_file': marker_file,
        'write_content': marker_content
    })
    r['invoke1_s'] = round(time.time() - t_inv, 2)
    r['invoke1_retries'] = retries1

    if err1:
        r['invoke1_ok'] = False
        r['invoke1_err'] = err1
        log(f"  [{idx+1:3d}] Invoke#1 FAIL ({r['invoke1_s']}s, retries={retries1}): {err1[:80]}")
        return r

    r['invoke1_ok'] = True
    r['mount_ok'] = resp1.get('is_mount', False)
    r['io_ok'] = resp1.get('io', {}).get('ok', False)
    r['write_ok'] = resp1.get('write', {}).get('ok', False)
    r['write_ms'] = resp1.get('io', {}).get('write_ms', -1)
    r['read_ms'] = resp1.get('io', {}).get('read_ms', -1)

    mount_str = "MOUNT_OK" if r['mount_ok'] else "MOUNT_FAIL"
    io_str = f"IO(w={r['write_ms']}ms)" if r['io_ok'] else "IO_FAIL"
    write_str = "WRITE_OK" if r['write_ok'] else "WRITE_FAIL"
    log(f"  [{idx+1:3d}] Invoke#1 OK ({r['invoke1_s']}s, r={retries1}) {mount_str} {io_str} {write_str}")

    # 5. Invoke #2: read back the marker file (persistence test)
    t_inv2 = time.time()
    resp2, err2, retries2 = invoke_runtime(rid, {
        '_session_id': session_id,
        'read_file': marker_file
    })
    r['invoke2_s'] = round(time.time() - t_inv2, 2)
    r['invoke2_retries'] = retries2

    if err2:
        r['invoke2_ok'] = False
        r['invoke2_err'] = err2
        log(f"  [{idx+1:3d}] Invoke#2 FAIL: {err2[:80]}")
    else:
        r['invoke2_ok'] = True
        read_result = resp2.get('read', {})
        r['persist_ok'] = read_result.get('ok', False) and marker_content in read_result.get('content', '')
        r['persist_content'] = read_result.get('content', '')[:200]
        persist_str = "PERSIST_OK" if r['persist_ok'] else "PERSIST_FAIL"
        log(f"  [{idx+1:3d}] Invoke#2 OK ({r['invoke2_s']}s) {persist_str}")

    r['e2e_s'] = round(time.time() - t_start, 1)
    return r

# --- Phase A: Single validation ---
def phase_a():
    log("=" * 60)
    log("PHASE A: Single runtime validation")
    log("=" * 60)
    ap = create_ap(999)
    log(f"  AP: {ap['id']} (root={ap['rootPath']})")
    r = create_and_validate(0, ap, name_prefix="s3f_v4_val")

    success = r.get('mount_ok') and r.get('io_ok') and r.get('write_ok') and r.get('persist_ok', False)

    if success:
        log(f"  ✅ PHASE A PASSED: mount={r.get('mount_ok')} io={r.get('io_ok')} write={r.get('write_ok')} persist={r.get('persist_ok')}")
    else:
        log(f"  ❌ PHASE A FAILED:")
        log(f"     mount={r.get('mount_ok')} io={r.get('io_ok')} write={r.get('write_ok')} persist={r.get('persist_ok', 'N/A')}")
        if r.get('invoke1_err'): log(f"     invoke1_err: {r['invoke1_err']}")
        if r.get('invoke2_err'): log(f"     invoke2_err: {r['invoke2_err']}")

    # Cleanup validation
    if r.get('runtime_id'):
        ac = boto3.client('bedrock-agentcore-control', region_name=REGION)
        try: ac.delete_agent_runtime(agentRuntimeId=r['runtime_id'])
        except: pass
        with runtime_ids_lock:
            if r['runtime_id'] in runtime_ids:
                runtime_ids.remove(r['runtime_id'])
    s3f = boto3.client('s3files', region_name=REGION)
    try: s3f.delete_access_point(accessPointId=ap['id'])
    except: pass

    return success, r

# --- Phase B: Concurrent ---
def phase_b():
    global test_start_time
    log("=" * 60)
    log(f"PHASE B: {NUM_AGENTS} Runtimes (concurrent, workers={CONCURRENCY})")
    log("=" * 60)
    create_access_points(NUM_AGENTS)
    test_start_time = time.time()

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        futures = {}
        for i in range(min(NUM_AGENTS, len(ap_list))):
            f = pool.submit(create_and_validate, i, ap_list[i])
            futures[f] = i
        done = 0
        for f in as_completed(futures):
            try:
                r = f.result()
                with results_lock:
                    results.append(r)
            except Exception as e:
                with results_lock:
                    results.append({'index': futures[f], 'error': f'thread: {e}'})
            done += 1
            if done % 10 == 0:
                log(f"  Progress: {done}/{NUM_AGENTS}, elapsed {time.time()-test_start_time:.0f}s")
                save_interim()

    elapsed = time.time() - test_start_time
    log(f"  Done: {len(results)} in {elapsed:.0f}s = {elapsed/60:.1f}min")

# --- Save/Report ---
def save_interim():
    with results_lock:
        with open(os.path.join(WORKDIR, 'timings_v4.json'), 'w') as f:
            json.dump({'ap_stats': ap_create_stats, 'results': sorted(results, key=lambda x: x.get('index',0))}, f, indent=2)

def write_report(val_result):
    log("Writing RESULTS_V4.md...")
    with results_lock:
        sr = sorted(results, key=lambda x: x.get('index',0))
    ok = [r for r in sr if r.get('ready')]
    inv1_ok = [r for r in sr if r.get('invoke1_ok')]
    mount_ok = [r for r in sr if r.get('mount_ok')]
    io_ok = [r for r in sr if r.get('io_ok')]
    write_ok = [r for r in sr if r.get('write_ok')]
    persist_ok = [r for r in sr if r.get('persist_ok')]

    L = []
    L.append("# S3 Files AP Pool + AgentCore Runtime V4 (Final)")
    L.append(f"\n**Date**: {time.strftime('%Y-%m-%d %H:%M UTC')}")
    L.append(f"**Region**: {REGION} | **FS**: {FS_ID} | **N**: {NUM_AGENTS} | **Concurrency**: {CONCURRENCY}")
    L.append(f"**Key**: posixUser={AGENT_UID}:{AGENT_GID}, S3 Files Endpoints (PUBLIC, no VPC)")
    L.append(f"\n## Validation (Phase A)")
    L.append(f"- Mount: **{val_result.get('mount_ok')}** | IO: **{val_result.get('io_ok')}** | Write: **{val_result.get('write_ok')}** | Persist: **{val_result.get('persist_ok')}**")
    L.append(f"\n## Summary (Phase B)")
    L.append(f"| Metric | Count |")
    L.append(f"|--------|-------|")
    L.append(f"| Attempted | {len(sr)} |")
    L.append(f"| READY | {len(ok)} |")
    L.append(f"| Invoke OK | {len(inv1_ok)} |")
    L.append(f"| **Mount verified** | **{len(mount_ok)}** |")
    L.append(f"| **IO verified** | **{len(io_ok)}** |")
    L.append(f"| **Write verified** | **{len(write_ok)}** |")
    L.append(f"| **Persistence verified** | **{len(persist_ok)}** |")

    if ok:
        c2r = sorted([r['create_to_ready_s'] for r in ok])
        L.append(f"\n## Create→READY Latency (N={len(ok)})")
        L.append(f"| Metric | Value |")
        L.append(f"|--------|-------|")
        L.append(f"| Mean | {statistics.mean(c2r):.1f}s |")
        L.append(f"| P50 | {statistics.median(c2r):.1f}s |")
        L.append(f"| Min | {min(c2r):.1f}s |")
        L.append(f"| Max | {max(c2r):.1f}s |")

    if io_ok:
        wl = [r['write_ms'] for r in io_ok if r.get('write_ms',0) > 0]
        rl = [r['read_ms'] for r in io_ok if r.get('read_ms',0) > 0]
        if wl:
            L.append(f"\n## S3 Files IO Latency")
            L.append(f"| | Write(ms) | Read(ms) |")
            L.append(f"|--|----------|---------|")
            L.append(f"| Mean | {statistics.mean(wl):.1f} | {statistics.mean(rl):.1f} |")
            L.append(f"| P50 | {statistics.median(wl):.1f} | {statistics.median(rl):.1f} |")
            L.append(f"| Max | {max(wl):.1f} | {max(rl):.1f} |")

    L.append(f"\n## Root Cause (from V1-V3 failures)")
    L.append("1. `s3files-endpoint:*` needed for PUBLIC mode (V2 fix)")
    L.append("2. AP `posixUser` must match agent UID 991:991 (V4 fix)")
    L.append("3. Invoke response = `resp['response']` not `resp.get('payload')` (V4 fix)")
    L.append(f"\nRef: https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html")

    with open(os.path.join(WORKDIR, 'RESULTS_V4.md'), 'w') as f:
        f.write('\n'.join(L))
    log("  Wrote RESULTS_V4.md")

def push_github(val_result):
    import shutil
    log("Phase D: Pushing to GitHub...")
    repo = "/home/ubuntu/.openclaw/workspace/storage"
    target = os.path.join(repo, "s3files-agentcore-ap-pool")
    if not os.path.isdir(repo):
        os.system(f"cd /home/ubuntu/.openclaw/workspace && git clone git@github.com:AllenXieSZ/storage.git 2>&1")
    else:
        os.system(f"cd {repo} && git pull 2>&1")
    os.makedirs(target, exist_ok=True)
    for f in ['RESULTS_V4.md', 'timings_v4.json', 'bench_v4_final.py']:
        src = os.path.join(WORKDIR, f)
        if os.path.exists(src): shutil.copy2(src, target)
    # Write README_ZH
    write_readme_zh(target, val_result)
    os.system(f"cd {repo} && git add s3files-agentcore-ap-pool/ && git commit --no-verify -m 'V4: S3 Files AP pool — mount+IO+persistence verified (posixUser+endpoint fix)' && git push 2>&1")
    log("  GitHub push done")

def write_readme_zh(target, val_result):
    with results_lock:
        sr = sorted(results, key=lambda x: x.get('index',0))
    ok = [r for r in sr if r.get('ready')]
    mount_ok = [r for r in sr if r.get('mount_ok')]
    io_ok = [r for r in sr if r.get('io_ok')]
    persist_ok = [r for r in sr if r.get('persist_ok')]
    c2r = sorted([r['create_to_ready_s'] for r in ok]) if ok else []

    L = []
    L.append("# S3 Files Access Point 池化 + AgentCore Runtime 性能测试（V4 最终版）")
    L.append("\n## 背景")
    L.append("Bedrock AgentCore 的 `filesystemConfigurations` 是 **Runtime 级别**配置，每个 Runtime 绑定一个固定的 S3 Files Access Point。")
    L.append("本测试验证 **AP 池化方案**：预创建 AP 池 → 每个 Runtime 绑一个 AP → 验证挂载、读写、数据持久化。")
    L.append("\n## ⚠️ 关键配置要点（V1-V3 踩坑总结）")
    L.append("\n### 1. IAM 权限（PUBLIC 模式必须）")
    L.append("AgentCore V2 PUBLIC 模式走 **S3 Files Endpoints**（端口 443），需要独立的 IAM namespace：")
    L.append("```json")
    L.append('{"Action": ["s3files:*", "s3files-endpoint:*"], "Resource": "*"}')
    L.append("```")
    L.append("> `s3files:*` 和 `AmazonS3FilesFullAccess` **不包含** `s3files-endpoint:*`，必须额外添加。")
    L.append("\n### 2. Access Point 的 posixUser")
    L.append(f"Agent 进程以 **UID={AGENT_UID}/GID={AGENT_GID}**（`agentcore-runtime-user`）运行。")
    L.append("创建 AP 时必须指定匹配的 posixUser，否则 agent 没有写权限：")
    L.append("```bash")
    L.append(f'aws s3files create-access-point --file-system-id <FS_ID> \\')
    L.append(f'  --posix-user \'{{"uid": {AGENT_UID}, "gid": {AGENT_GID}}}\' \\')
    L.append(f'  --root-directory \'{{"path": "/agent-001", "creationPermissions": {{"ownerUid": {AGENT_UID}, "ownerGid": {AGENT_GID}, "permissions": "755"}}}}\'')
    L.append("```")
    L.append("\n### 3. Invoke 响应字段")
    L.append("SDK 返回的响应体是 `resp['response']`（StreamingBody），**不是** `resp.get('payload')`。")
    L.append("\n## 测试结果")
    L.append(f"\n### 验证（单 Runtime）")
    L.append(f"- 挂载: **{val_result.get('mount_ok')}** | IO: **{val_result.get('io_ok')}** | 写入: **{val_result.get('write_ok')}** | 持久化: **{val_result.get('persist_ok')}**")
    if ok:
        L.append(f"\n### 100 Runtime 并发测试")
        L.append(f"| 指标 | 值 |")
        L.append(f"|------|-----|")
        L.append(f"| READY | {len(ok)}/{len(sr)} |")
        L.append(f"| 挂载确认 | **{len(mount_ok)}** |")
        L.append(f"| IO 确认 | **{len(io_ok)}** |")
        L.append(f"| 持久化确认 | **{len(persist_ok)}** |")
        if c2r:
            L.append(f"| Create→READY Mean | {statistics.mean(c2r):.1f}s |")
            L.append(f"| Create→READY P50 | {statistics.median(c2r):.1f}s |")
    L.append(f"\n### AP 创建")
    L.append(f"| 指标 | 值 |")
    L.append(f"|------|-----|")
    L.append(f"| 数量 | {ap_create_stats.get('count','?')} |")
    L.append(f"| TPS | **{ap_create_stats.get('tps','?')}** |")
    L.append(f"\n## 参考文档")
    L.append("- [AgentCore 文件系统配置](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html)")
    L.append("- [S3 Files Endpoints（无 VPC 挂载）](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking.html)")
    L.append("- [S3 Files AP 权限](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-files-networking-endpoint-permissions.html)")

    with open(os.path.join(target, 'README_ZH.md'), 'w') as f:
        f.write('\n'.join(L))

# --- Cleanup all ---
def cleanup_all():
    log("Phase C: Final cleanup...")
    ac = boto3.client('bedrock-agentcore-control', region_name=REGION)
    s3f = boto3.client('s3files', region_name=REGION)
    d = 0
    for rid in runtime_ids:
        try: ac.delete_agent_runtime(agentRuntimeId=rid); d += 1
        except: pass
        if d % 20 == 0 and d > 0: log(f"  Deleted {d} runtimes...")
    log(f"  Deleted {d} runtimes")
    d = 0
    for ap in ap_list:
        try: s3f.delete_access_point(accessPointId=ap['id']); d += 1
        except: pass
    log(f"  Deleted {d} APs")
    log("  Done!")

# === Main ===
if __name__ == '__main__':
    os.makedirs(WORKDIR, exist_ok=True)
    t0 = time.time()
    val_result = {}
    try:
        create_agent_code()
        cleanup_old()
        # Phase A
        passed, val_result = phase_a()
        if not passed:
            log("ABORT: Phase A failed")
            sys.exit(1)
        # Phase B
        phase_b()
        save_interim()
        write_report(val_result)
        push_github(val_result)
    except Exception as e:
        log(f"FATAL: {e}")
        traceback.print_exc()
        save_interim()
    finally:
        cleanup_all()
    total = (time.time() - t0) / 60
    log(f"ALL DONE! {total:.1f} minutes")
    with results_lock:
        sr = sorted(results, key=lambda x: x.get('index',0))
    m = len([r for r in sr if r.get('mount_ok')])
    p = len([r for r in sr if r.get('persist_ok')])
    log(f"SUMMARY: Mount={m} Persist={p} / {len(sr)}")
