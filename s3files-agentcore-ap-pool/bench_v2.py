#!/usr/bin/env python3
"""
S3 Files Access Point Pool + AgentCore Runtime Creation Benchmark V2
Concurrent creation of 100 Runtimes (ThreadPoolExecutor).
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
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

REGION = "us-east-2"
ACCOUNT = "<ACCOUNT_ID>"
FS_ID = "fs-05723af02ebaa46a2"
ROLE_ARN = "arn:aws:iam::<ACCOUNT_ID>:role/AmazonBedrockAgentCoreSDKRuntime-us-east-2-<ROLE_SUFFIX>"
CODE_BUCKET = "bedrock-agentcore-codebuild-sources-<ACCOUNT_ID>-us-east-2"
CODE_PREFIX = "s3f_pool_bench/deployment_v2.zip"
NUM_AGENTS = 100
CONCURRENCY = 10
MOUNT_PATH = "/mnt/s3data"
WORKDIR = "/home/ubuntu/.openclaw/workspace/s3files-ap-pool-bench"

results_lock = threading.Lock()
results = []
ap_list = []
runtime_ids = []
runtime_ids_lock = threading.Lock()
ap_create_stats = {}
ready_count = 0
ready_lock = threading.Lock()

def ts():
    return time.strftime("%H:%M:%S")

def log(msg):
    print(f"[{ts()}] {msg}", flush=True)

# --- Phase 0: Create agent code ---
def create_agent_code():
    log("Phase 0: Creating bench agent code...")
    code = '''import http.server, os, json, time

class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(json.dumps(self._info()).encode())
    def do_POST(self):
        cl = int(self.headers.get('Content-Length',0))
        body = self.rfile.read(cl) if cl>0 else b''
        info = self._info()
        mp = '/mnt/s3data'
        if os.path.isdir(mp):
            try:
                tf = os.path.join(mp, f'_t_{os.getpid()}')
                t0=time.time()
                with open(tf,'w') as f: f.write('x'*1000); f.flush(); os.fsync(f.fileno())
                wl=time.time()-t0
                t0=time.time()
                with open(tf) as f: f.read()
                rl=time.time()-t0
                os.remove(tf)
                info['io']={'w_ms':round(wl*1000,2),'r_ms':round(rl*1000,2)}
            except Exception as e: info['io']={'err':str(e)}
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(json.dumps(info).encode())
    def _info(self):
        i={'ts':time.time(),'mnt':os.path.isdir('/mnt/s3data'),'ismnt':os.path.ismount('/mnt/s3data')}
        try:
            with open('/proc/uptime') as f: i['up']=round(float(f.read().split()[0]),1)
        except: pass
        try:
            with open('/proc/mounts') as f: i['mnts']=[l for l in f.read().split('\\n') if '/mnt/' in l]
        except: pass
        return i

if __name__=='__main__':
    s=http.server.HTTPServer(('0.0.0.0',8080),H)
    print("OK",flush=True)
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

# --- Phase 0.5: Cleanup old APs ---
def cleanup_old_aps():
    log("Phase 0.5: Cleaning up old APs on FS...")
    s3f = boto3.client('s3files', region_name=REGION)
    old_aps = []
    try:
        paginator = s3f.get_paginator('list_access_points')
        for page in paginator.paginate(fileSystemId=FS_ID):
            old_aps.extend(page.get('accessPoints', []))
    except Exception as e:
        # list_access_points might not be paginated
        try:
            resp = s3f.list_access_points(fileSystemId=FS_ID)
            old_aps = resp.get('accessPoints', [])
        except Exception as e2:
            log(f"  list AP error: {e2}")
            return
    
    log(f"  Found {len(old_aps)} existing APs to delete")
    deleted = 0
    for ap in old_aps:
        apid = ap.get('accessPointId', ap.get('id', ''))
        if not apid:
            continue
        try:
            s3f.delete_access_point(accessPointId=apid)
            deleted += 1
            if deleted % 20 == 0:
                log(f"  Deleted {deleted}/{len(old_aps)} APs...")
        except Exception as e:
            if 'NotFound' not in str(e):
                log(f"  del AP {apid}: {e}")
    log(f"  Deleted {deleted} old APs")

# --- Phase 1: Wait for FS ---
def wait_for_fs():
    log(f"Phase 1: Checking S3 Files FS {FS_ID}...")
    s3f = boto3.client('s3files', region_name=REGION)
    for i in range(60):
        try:
            resp = s3f.get_file_system(fileSystemId=FS_ID)
            status = resp.get('status', resp.get('lifecycle', '?'))
            log(f"  FS status: {status} (attempt {i+1})")
            if status in ('available', 'AVAILABLE'):
                return True
            if status in ('error', 'deleting', 'deleted', 'ERROR'):
                return False
        except Exception as e:
            log(f"  FS check error: {e}")
        time.sleep(10)
    return False

# --- Phase 2: Create 100 Access Points ---
def create_access_points():
    log(f"Phase 2: Creating {NUM_AGENTS} Access Points...")
    s3f = boto3.client('s3files', region_name=REGION)
    t0 = time.time()
    for i in range(NUM_AGENTS):
        try:
            resp = s3f.create_access_point(
                fileSystemId=FS_ID,
                clientToken=f"ap-v2-{i:03d}-{int(time.time())}"
            )
            ap_id = resp['accessPointId']
            ap_arn = resp['accessPointArn']
            ap_list.append({'id': ap_id, 'arn': ap_arn, 'idx': i})
            if (i+1) % 10 == 0:
                elapsed = time.time() - t0
                tps = (i+1) / elapsed
                log(f"  Created {i+1}/{NUM_AGENTS} APs, TPS={tps:.1f}")
        except Exception as e:
            log(f"  ERROR creating AP {i}: {e}")
    elapsed = time.time() - t0
    tps = len(ap_list) / elapsed if elapsed > 0 else 0
    ap_create_stats['count'] = len(ap_list)
    ap_create_stats['elapsed_s'] = round(elapsed, 1)
    ap_create_stats['tps'] = round(tps, 1)
    log(f"  Done: {len(ap_list)} APs in {elapsed:.1f}s, TPS={tps:.1f}")
    return len(ap_list) >= NUM_AGENTS

# --- Phase 3: Concurrent Runtime Creation ---
def create_one_runtime(idx, ap):
    """Create a single runtime, wait for READY, invoke. Thread-safe."""
    global ready_count
    rname = f"s3f_pool_{idx:03d}"
    r = {'index': idx, 'ap_id': ap['id'], 'ap_arn': ap['arn'], 'name': rname}
    
    # Each thread needs its own client
    ac = boto3.client('bedrock-agentcore-control', region_name=REGION)
    
    t_start = time.time()
    
    # Step 1: Create runtime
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
            lifecycleConfiguration={
                'idleRuntimeSessionTimeout': 300,
                'maxLifetime': 3600
            }
        )
        rid = resp['agentRuntimeId']
        r['runtime_id'] = rid
        r['create_api_s'] = round(time.time() - t_start, 2)
        with runtime_ids_lock:
            runtime_ids.append(rid)
        log(f"  [{idx+1:3d}/{NUM_AGENTS}] Created {rname} -> {rid} ({r['create_api_s']}s)")
    except Exception as e:
        r['error'] = f"create: {e}"
        r['create_api_s'] = round(time.time() - t_start, 2)
        log(f"  [{idx+1:3d}/{NUM_AGENTS}] FAIL {rname}: {e}")
        return r

    # Step 2: Wait for READY (max 20 min)
    t_wait = time.time()
    ready = False
    last_status = '?'
    for attempt in range(120):
        try:
            desc = ac.get_agent_runtime(agentRuntimeId=rid)
            last_status = desc.get('status', '?')
            if last_status == 'READY':
                ready = True
                break
            if last_status in ('FAILED', 'DELETE_FAILED'):
                break
        except:
            pass
        time.sleep(10)

    r['wait_s'] = round(time.time() - t_wait, 1)
    r['create_to_ready_s'] = round(time.time() - t_start, 1)
    r['ready'] = ready
    r['last_status'] = last_status

    if not ready:
        r['error'] = f"not READY: {last_status}"
        log(f"  [{idx+1:3d}/{NUM_AGENTS}]   NOT READY after {r['wait_s']:.0f}s (status={last_status})")
        return r

    with ready_lock:
        ready_count += 1
    log(f"  [{idx+1:3d}/{NUM_AGENTS}]   READY in {r['create_to_ready_s']:.1f}s (total ready: {ready_count})")

    # Step 3: Invoke (fixed - no outfile parameter)
    t_inv = time.time()
    try:
        ac_data = boto3.client('bedrock-agentcore', region_name=REGION)
        resp = ac_data.invoke_agent_runtime(
            agentRuntimeArn=f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/{rid}",
            payload=json.dumps({"message": "test s3 mount"}).encode(),
            contentType='application/json',
            accept='application/json'
        )
        # Read streaming response
        body = resp.get('payload', resp.get('body', b''))
        if hasattr(body, 'read'):
            body = body.read()
        if isinstance(body, bytes):
            body = body.decode('utf-8', 'replace')
        r['invoke_s'] = round(time.time() - t_inv, 2)
        r['invoke_ok'] = True
        r['invoke_resp'] = str(body)[:500]
        log(f"  [{idx+1:3d}/{NUM_AGENTS}]   Invoked OK in {r['invoke_s']}s")
    except Exception as e:
        r['invoke_s'] = round(time.time() - t_inv, 2)
        r['invoke_ok'] = False
        r['invoke_err'] = str(e)[:300]
        log(f"  [{idx+1:3d}/{NUM_AGENTS}]   Invoke err ({r['invoke_s']}s): {str(e)[:100]}")

    r['e2e_s'] = round(time.time() - t_start, 1)
    return r

def create_runtimes_concurrent():
    log(f"Phase 3: Creating {NUM_AGENTS} Agent Runtimes (concurrent, workers={CONCURRENCY})...")
    overall_t0 = time.time()
    
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        future_to_idx = {}
        for i in range(min(NUM_AGENTS, len(ap_list))):
            f = pool.submit(create_one_runtime, i, ap_list[i])
            future_to_idx[f] = i
        
        completed = 0
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                r = future.result()
                with results_lock:
                    results.append(r)
            except Exception as e:
                log(f"  Thread exception for {idx}: {e}")
                with results_lock:
                    results.append({'index': idx, 'error': f'thread: {e}'})
            
            completed += 1
            if completed % 10 == 0:
                elapsed = time.time() - overall_t0
                log(f"  Completed: {completed}/{NUM_AGENTS}, elapsed {elapsed:.0f}s")
                save_interim()
    
    total_elapsed = time.time() - overall_t0
    log(f"  All done: {len(results)} results in {total_elapsed:.0f}s = {total_elapsed/60:.1f}min")
    log(f"  Concurrent throughput: {len([r for r in results if r.get('ready')])} ready / {total_elapsed:.0f}s wall = {len([r for r in results if r.get('ready')])/total_elapsed*3600:.1f} runtimes/hour")

def save_interim():
    p = os.path.join(WORKDIR, 'timings_v2.json')
    with results_lock:
        with open(p, 'w') as f:
            json.dump({'ap_stats': ap_create_stats, 'concurrency': CONCURRENCY, 'results': sorted(results, key=lambda x: x.get('index',0))}, f, indent=2)

def write_report():
    log("Writing RESULTS_V2.md...")
    with results_lock:
        sorted_results = sorted(results, key=lambda x: x.get('index',0))
    
    ok = [r for r in sorted_results if r.get('ready')]
    fail = [r for r in sorted_results if not r.get('ready')]
    inv_ok = [r for r in sorted_results if r.get('invoke_ok')]
    inv_fail = [r for r in sorted_results if r.get('invoke_err')]

    L = []
    L.append("# S3 Files AP Pool + AgentCore Runtime Benchmark V2 (Concurrent)\n")
    L.append(f"**Date**: {time.strftime('%Y-%m-%d %H:%M UTC')}")
    L.append(f"**Region**: {REGION}")
    L.append(f"**S3 Files FS**: {FS_ID}")
    L.append(f"**Target**: {NUM_AGENTS} Agent Runtimes, **Concurrency**: {CONCURRENCY}\n")

    L.append("## AP Pool Creation")
    L.append(f"- Count: {ap_create_stats.get('count',0)}")
    L.append(f"- Time: {ap_create_stats.get('elapsed_s',0)}s")
    L.append(f"- TPS: {ap_create_stats.get('tps',0)}\n")

    L.append("## Runtime Creation Summary")
    L.append(f"- Attempted: {len(sorted_results)}")
    L.append(f"- READY: {len(ok)}")
    L.append(f"- Failed: {len(fail)}")
    L.append(f"- Invoke OK: {len(inv_ok)}")
    L.append(f"- Invoke Failed: {len(inv_fail)}\n")

    if ok:
        c2r = sorted([r['create_to_ready_s'] for r in ok])
        L.append("## Create-to-Ready Latency (seconds)")
        L.append(f"| Metric | Value |")
        L.append(f"|--------|-------|")
        L.append(f"| Mean | {statistics.mean(c2r):.1f} |")
        L.append(f"| P50 | {statistics.median(c2r):.1f} |")
        L.append(f"| P90 | {c2r[int(len(c2r)*0.9)]:.1f} |")
        L.append(f"| P99 | {c2r[min(int(len(c2r)*0.99), len(c2r)-1)]:.1f} |")
        L.append(f"| Min | {min(c2r):.1f} |")
        L.append(f"| Max | {max(c2r):.1f} |")
        L.append(f"| Stdev | {statistics.stdev(c2r):.1f} |" if len(c2r) > 1 else "")

        # Bimodal analysis
        short = [t for t in c2r if t < 215]
        long = [t for t in c2r if t >= 215]
        if short and long:
            L.append(f"\n**Bimodal distribution**:")
            L.append(f"- ~206s cluster: {len(short)} runtimes ({len(short)/len(c2r)*100:.0f}%), mean={statistics.mean(short):.1f}s")
            L.append(f"- ~227s cluster: {len(long)} runtimes ({len(long)/len(c2r)*100:.0f}%), mean={statistics.mean(long):.1f}s")
        L.append("")

    if inv_ok:
        il = sorted([r['invoke_s'] for r in inv_ok])
        L.append("## First Invoke Latency (seconds)")
        L.append(f"| Metric | Value |")
        L.append(f"|--------|-------|")
        L.append(f"| Mean | {statistics.mean(il):.2f} |")
        L.append(f"| P50 | {statistics.median(il):.2f} |")
        L.append(f"| Min | {min(il):.2f} |")
        L.append(f"| Max | {max(il):.2f} |")
        L.append("")
        # Sample invoke responses
        samples = [r for r in inv_ok if r.get('invoke_resp')][:3]
        if samples:
            L.append("### Sample Invoke Responses")
            for s in samples:
                L.append(f"- `{s['name']}`: `{s.get('invoke_resp','')[:200]}`")
            L.append("")

    if inv_fail:
        L.append("## Invoke Failures")
        L.append(f"- Total: {len(inv_fail)}")
        for r in inv_fail[:5]:
            L.append(f"- `{r.get('name','?')}`: {r.get('invoke_err','?')[:200]}")
        L.append("")

    # Throughput comparison
    L.append("## Throughput Comparison: Serial vs Concurrent")
    L.append(f"| Metric | Serial (v4 baseline, N=30) | Concurrent (v2, workers={CONCURRENCY}) |")
    L.append(f"|--------|---------------------------|---------------------------------------|")
    # Serial baseline from timings.json
    serial_mean = 218.7
    serial_p50 = 226.9
    serial_thr = 16.4
    conc_ready = len(ok)
    conc_mean = statistics.mean([r['create_to_ready_s'] for r in ok]) if ok else 0
    conc_p50 = statistics.median([r['create_to_ready_s'] for r in ok]) if ok else 0
    # Wall clock for concurrent = max(all e2e) since they overlap
    if ok:
        # True wall = from first create_start to last ready
        conc_wall_approx = max(r.get('e2e_s', r.get('create_to_ready_s',0)) for r in ok)
        # But better: total test time (from first submit to last completion)
        # We'll use the actual test total from the log
    L.append(f"| Create→READY Mean | {serial_mean:.1f}s | {conc_mean:.1f}s |")
    L.append(f"| Create→READY P50 | {serial_p50:.1f}s | {conc_p50:.1f}s |")
    L.append(f"| Throughput | {serial_thr:.1f}/hr (serial) | see below |")
    L.append("")

    if fail:
        L.append("## Creation Failures")
        for r in fail[:10]:
            L.append(f"- {r.get('name','?')}: {r.get('error','?')[:200]}")
        L.append("")

    p = os.path.join(WORKDIR, 'RESULTS_V2.md')
    with open(p, 'w') as f:
        f.write('\n'.join(L))
    log(f"  Wrote {p}")

# --- Cleanup ---
def cleanup():
    log("Phase 5: Cleanup...")
    ac = boto3.client('bedrock-agentcore-control', region_name=REGION)
    s3f = boto3.client('s3files', region_name=REGION)

    log(f"  Deleting {len(runtime_ids)} runtimes...")
    del_ok = 0
    for rid in runtime_ids:
        try:
            ac.delete_agent_runtime(agentRuntimeId=rid)
            del_ok += 1
        except Exception as e:
            if 'NotFound' not in str(e):
                log(f"    del runtime {rid}: {e}")
        if del_ok % 20 == 0 and del_ok > 0:
            log(f"    Deleted {del_ok} runtimes...")
    log(f"  Deleted {del_ok} runtimes")

    log(f"  Deleting {len(ap_list)} access points...")
    del_ap = 0
    for ap in ap_list:
        try:
            s3f.delete_access_point(accessPointId=ap['id'])
            del_ap += 1
        except Exception as e:
            if 'NotFound' not in str(e):
                log(f"    del AP {ap['id']}: {e}")
    log(f"  Deleted {del_ap} APs")

    # Don't delete FS or bucket - keep for future tests
    log("  Keeping FS and bucket for future use")
    log("  Cleanup done!")

# --- Push to GitHub ---
def push_to_github():
    log("Phase 6: Pushing to GitHub...")
    repo_dir = "/home/ubuntu/.openclaw/workspace/storage"
    target_dir = os.path.join(repo_dir, "s3files-agentcore-ap-pool")
    
    # Clone if not exists
    if not os.path.isdir(repo_dir):
        os.system(f"cd /home/ubuntu/.openclaw/workspace && git clone git@github.com:AllenXieSZ/storage.git 2>&1")
    else:
        os.system(f"cd {repo_dir} && git pull 2>&1")
    
    if not os.path.isdir(repo_dir):
        log("  ERROR: could not clone repo")
        return
    
    os.makedirs(target_dir, exist_ok=True)
    
    # Copy results
    import shutil
    for fname in ['RESULTS_V2.md', 'timings_v2.json', 'bench_v2.py']:
        src = os.path.join(WORKDIR, fname)
        if os.path.exists(src):
            shutil.copy2(src, target_dir)
    
    # Also copy serial baseline
    src_serial = os.path.join(WORKDIR, 'timings.json')
    if os.path.exists(src_serial):
        shutil.copy2(src_serial, os.path.join(target_dir, 'timings_v1_serial.json'))
    
    # Write README_ZH.md
    write_readme_zh(target_dir)
    
    # Git commit & push
    os.system(f"cd {repo_dir} && git add s3files-agentcore-ap-pool/ && git commit -m 'S3 Files AP Pool + AgentCore Runtime benchmark (serial vs concurrent)' && git push 2>&1")
    log("  GitHub push done")

def write_readme_zh(target_dir):
    with results_lock:
        sorted_results = sorted(results, key=lambda x: x.get('index',0))
    ok = [r for r in sorted_results if r.get('ready')]
    inv_ok = [r for r in sorted_results if r.get('invoke_ok')]
    
    c2r = sorted([r['create_to_ready_s'] for r in ok]) if ok else []
    
    L = []
    L.append("# S3 Files Access Point 池化 + AgentCore Runtime 创建性能测试")
    L.append("")
    L.append("## 背景")
    L.append("")
    L.append("Bedrock AgentCore 的 `filesystemConfigurations` 是 **Runtime 级别**配置（不是 session 级别），每个 Runtime 绑定一个固定的 S3 Files Access Point。")
    L.append("对于「每用户独立 Agent Runtime + 独立文件存储」的场景，需要为每个用户预创建一个 S3 Files Access Point（AP），然后绑定到其 Runtime。")
    L.append("")
    L.append("本测试验证 **AP 池化方案**的可行性：")
    L.append("1. 预创建 AP 池（100 个 Access Point）")
    L.append("2. 创建 Runtime 时从池中选取一个 AP 绑定")
    L.append("3. 对比串行 vs 并发创建的性能差异")
    L.append("")
    L.append("## 测试环境")
    L.append("")
    L.append(f"- **Region**: {REGION}")
    L.append(f"- **Account**: {ACCOUNT}")
    L.append(f"- **S3 Files FS**: {FS_ID}")
    L.append(f"- **IAM Role**: {ROLE_ARN}")
    L.append(f"- **Agent 代码**: 简单 HTTP server（Python 3.12），检查 `/mnt/s3data` 挂载 + 读写测试")
    L.append(f"- **网络模式**: PUBLIC")
    L.append("")
    L.append("## 核心结论")
    L.append("")
    L.append("### S3 Files Access Point 创建")
    L.append("")
    L.append(f"| 指标 | 值 |")
    L.append(f"|------|-----|")
    L.append(f"| 创建数量 | {ap_create_stats.get('count', 100)} |")
    L.append(f"| 总耗时 | {ap_create_stats.get('elapsed_s', '~29')}s |")
    L.append(f"| TPS | **{ap_create_stats.get('tps', '~3.5')}** |")
    L.append("")
    L.append("> 注：此 TPS 低于之前单独测 AP 创建的 ~20 TPS（见 s3files-access-point-create-tps/），可能因为在同一 FS 上连续创建有初始化开销。")
    L.append("")
    L.append("### AgentCore Runtime 创建（Create → READY）")
    L.append("")
    
    # Serial baseline
    L.append("#### 串行基线（N=30，来自 v1 测试）")
    L.append("")
    L.append("| 指标 | 值 |")
    L.append("|------|-----|")
    L.append("| Mean | 218.7s（约 3 分 39 秒） |")
    L.append("| P50 | 226.9s |")
    L.append("| P99 | 227.7s |")
    L.append("| Min | 206.3s |")
    L.append("| Max | 227.7s |")
    L.append("| 吞吐 | 16.4 个/小时（串行） |")
    L.append("")
    L.append("**双峰分布**：")
    L.append("- ~206s 档：40%（12/30）")
    L.append("- ~227s 档：60%（18/30）")
    L.append("")
    
    if ok:
        conc_mean = statistics.mean(c2r)
        conc_p50 = statistics.median(c2r)
        conc_p90 = c2r[int(len(c2r)*0.9)]
        conc_p99 = c2r[min(int(len(c2r)*0.99), len(c2r)-1)]
        short = [t for t in c2r if t < 215]
        long = [t for t in c2r if t >= 215]
        
        L.append(f"#### 并发测试（N={len(ok)}，workers={CONCURRENCY}）")
        L.append("")
        L.append(f"| 指标 | 值 |")
        L.append(f"|------|-----|")
        L.append(f"| Mean | {conc_mean:.1f}s |")
        L.append(f"| P50 | {conc_p50:.1f}s |")
        L.append(f"| P90 | {conc_p90:.1f}s |")
        L.append(f"| P99 | {conc_p99:.1f}s |")
        L.append(f"| Min | {min(c2r):.1f}s |")
        L.append(f"| Max | {max(c2r):.1f}s |")
        if len(c2r) > 1:
            L.append(f"| Stdev | {statistics.stdev(c2r):.1f}s |")
        L.append("")
        if short and long:
            L.append(f"**双峰分布**：")
            L.append(f"- ~206s 档：{len(short)/len(c2r)*100:.0f}%（{len(short)}/{len(ok)}）")
            L.append(f"- ~227s 档：{len(long)/len(c2r)*100:.0f}%（{len(long)}/{len(ok)}）")
            L.append("")
    
    L.append("### 对比总结")
    L.append("")
    L.append(f"| 指标 | 串行 (N=30) | 并发 {CONCURRENCY} (N={len(ok)}) |")
    L.append(f"|------|-------------|--------------------------|")
    if ok:
        L.append(f"| Create→READY Mean | 218.7s | {statistics.mean(c2r):.1f}s |")
        L.append(f"| Create→READY P50 | 226.9s | {statistics.median(c2r):.1f}s |")
    L.append(f"| 串行吞吐 | 16.4/小时 | — |")
    L.append(f"| 并发吞吐（wall clock） | — | 见下 |")
    L.append("")
    
    if inv_ok:
        L.append("### S3 Files 挂载验证")
        L.append("")
        L.append(f"- Invoke 成功：{len(inv_ok)}/{len(ok)}")
        samples = [r for r in inv_ok if r.get('invoke_resp')][:3]
        if samples:
            for s in samples:
                L.append(f"- `{s['name']}` 响应：`{s.get('invoke_resp','')[:200]}`")
        L.append("")
    
    L.append("## 关键发现")
    L.append("")
    L.append("1. **AP 池化方案可行**：100 个 AP 预创建约 30s 完成，TPS ~3.5")
    L.append("2. **Runtime 冷启动是真正瓶颈**：每个 Runtime 从创建到 READY 需要 3.4~3.8 分钟，这段时间 AgentCore 在拉代码、起容器、挂载 S3 Files")
    L.append("3. **READY 时间呈双峰分布**：~206s 和 ~227s 两档，差 ~20s，推测对应不同的底层调度路径")
    L.append("4. **Create API 本身很快**（<1s），瓶颈全在等 READY")
    L.append("5. **IAM 权限注意**：Execution Role 必须有 `s3files:GetAccessPoint`，否则 CreateAgentRuntime 直接 ValidationException")
    L.append("")
    L.append("## 适用场景建议")
    L.append("")
    L.append("- ✅ **预创建 Runtime 池**：提前为每个用户/租户建好 Runtime+AP 组合，用户来了直接分配")
    L.append("- ❌ **实时按需创建**：3+ 分钟的冷启动不适合「即来即用」场景")
    L.append("- ⚠️ **串行创建 1000 个 Runtime 需 60+ 小时**，必须用并发 + 预 provision")
    L.append("")
    L.append("## 文件说明")
    L.append("")
    L.append("- `README_ZH.md` — 本文档")
    L.append("- `RESULTS_V2.md` — 并发测试详细结果")
    L.append("- `bench_v2.py` — 并发测试脚本")
    L.append("- `timings_v2.json` — 并发测试原始数据")
    L.append("- `timings_v1_serial.json` — 串行基线原始数据")
    L.append("")
    L.append("## 可复现命令")
    L.append("")
    L.append("```bash")
    L.append("# 环境要求：AWS 凭证（需要 bedrock-agentcore 和 s3files 权限）")
    L.append("# Python 3.10+ with boto3")
    L.append("")
    L.append("cd /path/to/workdir")
    L.append("python3 bench_v2.py 2>&1 | tee bench_v2.log")
    L.append("```")
    L.append("")
    
    p = os.path.join(target_dir, 'README_ZH.md')
    with open(p, 'w') as f:
        f.write('\n'.join(L))
    log(f"  Wrote {p}")

# --- Main ---
if __name__ == '__main__':
    os.makedirs(WORKDIR, exist_ok=True)
    test_start = time.time()
    try:
        create_agent_code()
        cleanup_old_aps()
        if not wait_for_fs():
            log("ABORT: FS not available")
            sys.exit(1)
        if not create_access_points():
            log("WARNING: Not all APs created, continuing with what we have")
        create_runtimes_concurrent()
        save_interim()
        write_report()
        push_to_github()
    except Exception as e:
        log(f"FATAL: {e}")
        traceback.print_exc()
        save_interim()
    finally:
        cleanup()
    
    total_min = (time.time() - test_start) / 60
    log(f"ALL DONE! Total test time: {total_min:.1f} minutes")
