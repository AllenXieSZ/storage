#!/usr/bin/env python3
"""
AgentCore V2 Runtime 启动性能测试
100 个 Runtime，并发 10，不绑存储，纯测 Create→READY TPS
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
ROLE_ARN = "arn:aws:iam::<ACCOUNT_ID>:role/AmazonBedrockAgentCoreSDKRuntime-us-east-2-<ROLE_SUFFIX>"
CODE_BUCKET = "bedrock-agentcore-codebuild-sources-<ACCOUNT_ID>-us-east-2"
CODE_PREFIX = "v2_startup_bench/deployment.zip"
NUM_AGENTS = 100
CONCURRENCY = 10
WORKDIR = "/home/ubuntu/.openclaw/workspace/agentcore-v2-startup-bench"

results_lock = threading.Lock()
results = []
runtime_ids = []
runtime_ids_lock = threading.Lock()
ready_count = 0
ready_lock = threading.Lock()
test_start_time = None

def ts():
    return time.strftime("%H:%M:%S")

def log(msg):
    print(f"[{ts()}] {msg}", flush=True)

# --- Phase 0: Create minimal agent code ---
def create_agent_code():
    log("Phase 0: Creating minimal bench agent code...")
    code = '''import http.server, json, time, os

class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        info = {'ts': time.time(), 'pid': os.getpid(), 'status': 'ok'}
        try:
            with open('/proc/uptime') as f:
                info['uptime'] = float(f.read().split()[0])
        except: pass
        self.wfile.write(json.dumps(info).encode())
    def do_POST(self):
        cl = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(cl) if cl > 0 else b''
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(json.dumps({'status': 'ok', 'echo': body.decode('utf-8','replace')[:200]}).encode())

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

# --- Phase 1: Concurrent Runtime Creation ---
def create_one_runtime(idx):
    """Create a single runtime, wait for READY. Thread-safe."""
    global ready_count
    rname = f"v2bench_{idx:03d}"
    r = {'index': idx, 'name': rname}

    ac = boto3.client('bedrock-agentcore-control', region_name=REGION)
    t_start = time.time()

    # Create runtime (no filesystem, pure V2)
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
        r['error'] = str(e)[:300]
        r['create_api_s'] = round(time.time() - t_start, 2)
        log(f"  [{idx+1:3d}/{NUM_AGENTS}] FAIL {rname}: {str(e)[:100]}")
        return r

    # Wait for READY (max 20 min)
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
    r['wall_since_test_start_s'] = round(time.time() - test_start_time, 1)

    if not ready:
        r['error'] = f"not READY: {last_status}"
        log(f"  [{idx+1:3d}/{NUM_AGENTS}]   NOT READY after {r['wait_s']:.0f}s (status={last_status})")
        return r

    with ready_lock:
        ready_count += 1
    log(f"  [{idx+1:3d}/{NUM_AGENTS}]   READY in {r['create_to_ready_s']:.1f}s (total ready: {ready_count})")

    # Quick invoke test (no outfile!)
    t_inv = time.time()
    try:
        ac_data = boto3.client('bedrock-agentcore', region_name=REGION)
        resp = ac_data.invoke_agent_runtime(
            agentRuntimeArn=f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/{rid}",
            payload=json.dumps({"message": "ping"}).encode(),
            contentType='application/json',
            accept='application/json'
        )
        body = resp.get('payload', resp.get('body', b''))
        if hasattr(body, 'read'):
            body = body.read()
        if isinstance(body, bytes):
            body = body.decode('utf-8', 'replace')
        r['invoke_s'] = round(time.time() - t_inv, 2)
        r['invoke_ok'] = True
        r['invoke_resp'] = str(body)[:300]
        log(f"  [{idx+1:3d}/{NUM_AGENTS}]   Invoke OK ({r['invoke_s']}s)")
    except Exception as e:
        r['invoke_s'] = round(time.time() - t_inv, 2)
        r['invoke_ok'] = False
        r['invoke_err'] = str(e)[:200]
        log(f"  [{idx+1:3d}/{NUM_AGENTS}]   Invoke err ({r['invoke_s']}s): {str(e)[:80]}")

    r['e2e_s'] = round(time.time() - t_start, 1)
    return r

def run_concurrent():
    global test_start_time
    log(f"Phase 1: Creating {NUM_AGENTS} AgentCore V2 Runtimes (concurrent, workers={CONCURRENCY})...")
    log(f"  NO filesystem attached — pure startup test")
    test_start_time = time.time()

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        future_to_idx = {}
        for i in range(NUM_AGENTS):
            f = pool.submit(create_one_runtime, i)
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
                elapsed = time.time() - test_start_time
                log(f"  Completed: {completed}/{NUM_AGENTS}, elapsed {elapsed:.0f}s")
                save_interim()

    total_elapsed = time.time() - test_start_time
    ok = [r for r in results if r.get('ready')]
    log(f"  All done: {len(results)} results in {total_elapsed:.0f}s = {total_elapsed/60:.1f}min")
    log(f"  Ready: {len(ok)}/{len(results)}")
    if ok:
        log(f"  Concurrent throughput: {len(ok)} ready / {total_elapsed:.0f}s wall = {len(ok)/total_elapsed*3600:.1f} runtimes/hour")

def save_interim():
    p = os.path.join(WORKDIR, 'timings.json')
    with results_lock:
        with open(p, 'w') as f:
            json.dump({
                'config': {
                    'num_agents': NUM_AGENTS,
                    'concurrency': CONCURRENCY,
                    'platform_version': 'V2',
                    'filesystem': 'NONE',
                    'network_mode': 'PUBLIC',
                    'region': REGION,
                },
                'results': sorted(results, key=lambda x: x.get('index', 0))
            }, f, indent=2)

def write_report():
    log("Writing RESULTS.md...")
    with results_lock:
        sorted_results = sorted(results, key=lambda x: x.get('index', 0))

    ok = [r for r in sorted_results if r.get('ready')]
    fail_create = [r for r in sorted_results if r.get('error') and 'not READY' not in r.get('error','')]
    fail_ready = [r for r in sorted_results if r.get('error') and 'not READY' in r.get('error','')]
    inv_ok = [r for r in sorted_results if r.get('invoke_ok')]
    inv_fail = [r for r in sorted_results if r.get('invoke_err')]

    total_wall = max(r.get('wall_since_test_start_s', 0) for r in sorted_results) if sorted_results else 0

    L = []
    L.append("# AgentCore V2 Runtime 启动性能测试\n")
    L.append(f"**日期**: {time.strftime('%Y-%m-%d %H:%M UTC')}")
    L.append(f"**Region**: {REGION}")
    L.append(f"**Platform Version**: V2")
    L.append(f"**目标**: {NUM_AGENTS} 个 Runtime，并发 {CONCURRENCY}")
    L.append(f"**文件系统**: 无（纯启动测试）")
    L.append(f"**网络模式**: PUBLIC\n")

    L.append("## 总结")
    L.append(f"- 创建尝试: {len(sorted_results)}")
    L.append(f"- READY 成功: {len(ok)}")
    L.append(f"- 创建失败: {len(fail_create)}")
    L.append(f"- 等待 READY 超时: {len(fail_ready)}")
    L.append(f"- Invoke 成功: {len(inv_ok)}")
    L.append(f"- Invoke 失败: {len(inv_fail)}")
    L.append(f"- **总 Wall Clock**: {total_wall:.0f}s = {total_wall/60:.1f} 分钟")
    if ok:
        L.append(f"- **并发吞吐**: {len(ok)}/{total_wall:.0f}s = **{len(ok)/total_wall*3600:.1f} 个/小时**\n")

    if ok:
        c2r = sorted([r['create_to_ready_s'] for r in ok])
        api = sorted([r['create_api_s'] for r in ok])
        L.append("## Create→READY 延迟（秒）")
        L.append("| 指标 | 值 |")
        L.append("|------|-----|")
        L.append(f"| Mean | {statistics.mean(c2r):.1f} |")
        L.append(f"| P50 | {statistics.median(c2r):.1f} |")
        L.append(f"| P90 | {c2r[int(len(c2r)*0.9)]:.1f} |")
        L.append(f"| P99 | {c2r[min(int(len(c2r)*0.99), len(c2r)-1)]:.1f} |")
        L.append(f"| Min | {min(c2r):.1f} |")
        L.append(f"| Max | {max(c2r):.1f} |")
        if len(c2r) > 1:
            L.append(f"| Stdev | {statistics.stdev(c2r):.1f} |")
        L.append("")

        # Bimodal analysis
        short = [t for t in c2r if t < 215]
        long = [t for t in c2r if t >= 215]
        if short and long:
            L.append(f"**双峰分布**:")
            L.append(f"- ~206s 档: {len(short)} 个 ({len(short)/len(c2r)*100:.0f}%), mean={statistics.mean(short):.1f}s")
            L.append(f"- ~227s 档: {len(long)} 个 ({len(long)/len(c2r)*100:.0f}%), mean={statistics.mean(long):.1f}s")
            L.append("")

        L.append("## Create API 调用延迟（秒）")
        L.append("| 指标 | 值 |")
        L.append("|------|-----|")
        L.append(f"| Mean | {statistics.mean(api):.2f} |")
        L.append(f"| P50 | {statistics.median(api):.2f} |")
        L.append(f"| Max | {max(api):.2f} |")
        L.append("")

    if inv_ok:
        il = sorted([r['invoke_s'] for r in inv_ok])
        L.append("## 首次 Invoke 延迟（秒）")
        L.append("| 指标 | 值 |")
        L.append("|------|-----|")
        L.append(f"| Mean | {statistics.mean(il):.2f} |")
        L.append(f"| P50 | {statistics.median(il):.2f} |")
        L.append(f"| Min | {min(il):.2f} |")
        L.append(f"| Max | {max(il):.2f} |")
        L.append("")
        samples = [r for r in inv_ok if r.get('invoke_resp')][:3]
        if samples:
            L.append("### 样例 Invoke 响应")
            for s in samples:
                L.append(f"- `{s['name']}`: `{s.get('invoke_resp','')[:150]}`")
            L.append("")

    if inv_fail:
        L.append("## Invoke 失败")
        L.append(f"- 总数: {len(inv_fail)}")
        for r in inv_fail[:5]:
            L.append(f"- `{r.get('name','?')}`: {r.get('invoke_err','?')[:150]}")
        L.append("")

    # Comparison with S3 Files AP version
    L.append("## 对比：带 S3 Files AP vs 不带存储")
    L.append("| 指标 | 带 S3 Files AP (上次, N=64) | 不带存储 (本次, N=?) |")
    L.append("|------|---------------------------|---------------------|")
    if ok:
        L.append(f"| Create->READY Mean | 222.9s | {statistics.mean(c2r):.1f}s |")
        L.append(f"| Create->READY P50 | 227.3s | {statistics.median(c2r):.1f}s |")
    L.append(f"| Invoke 成功率 | 0% (RetryableConflict) | {len(inv_ok)}/{len(ok) if ok else 0} |")
    L.append("")

    if fail_create:
        L.append("## 创建失败详情")
        for r in fail_create[:10]:
            L.append(f"- {r.get('name','?')}: {r.get('error','?')[:200]}")
        L.append("")

    p = os.path.join(WORKDIR, 'RESULTS.md')
    with open(p, 'w') as f:
        f.write('\n'.join(L))
    log(f"  Wrote {p}")

# --- Push to GitHub ---
def push_to_github():
    log("Phase 3: Pushing to GitHub...")
    repo_dir = "/home/ubuntu/.openclaw/workspace/storage"
    target_dir = os.path.join(repo_dir, "agentcore-v2-startup-bench")

    if not os.path.isdir(repo_dir):
        os.system(f"cd /home/ubuntu/.openclaw/workspace && git clone git@github.com:AllenXieSZ/storage.git 2>&1")
    else:
        os.system(f"cd {repo_dir} && git pull 2>&1")

    if not os.path.isdir(repo_dir):
        log("  ERROR: could not clone repo")
        return

    os.makedirs(target_dir, exist_ok=True)

    import shutil
    for fname in ['RESULTS.md', 'timings.json', 'bench.py']:
        src = os.path.join(WORKDIR, fname)
        if os.path.exists(src):
            shutil.copy2(src, target_dir)

    # Write README_ZH.md
    write_readme_zh(target_dir)

    # Sanitize account IDs
    for f_name in os.listdir(target_dir):
        fp = os.path.join(target_dir, f_name)
        if os.path.isfile(fp):
            with open(fp, 'r') as f:
                content = f.read()
            content = content.replace('<ACCOUNT_ID>', '<ACCOUNT_ID>')
            content = content.replace('AmazonBedrockAgentCoreSDKRuntime-us-east-2-<ROLE_SUFFIX>',
                                      'AmazonBedrockAgentCoreSDKRuntime-us-east-2-<ROLE_SUFFIX>')
            with open(fp, 'w') as f:
                f.write(content)

    os.system(f'cd {repo_dir} && git add agentcore-v2-startup-bench/ && git commit -m "AgentCore V2 Runtime 启动性能测试（无存储，并发10，100个）" && git push 2>&1')
    log("  GitHub push done")

def write_readme_zh(target_dir):
    with results_lock:
        sorted_results = sorted(results, key=lambda x: x.get('index', 0))
    ok = [r for r in sorted_results if r.get('ready')]
    inv_ok = [r for r in sorted_results if r.get('invoke_ok')]

    c2r = sorted([r['create_to_ready_s'] for r in ok]) if ok else []
    total_wall = max(r.get('wall_since_test_start_s', 0) for r in sorted_results) if sorted_results else 0

    L = []
    L.append("# AgentCore V2 Runtime 启动性能测试（纯启动，无存储挂载）\n")
    L.append("## 背景\n")
    L.append("测试 Bedrock AgentCore V2 Runtime 从创建到 READY 的启动性能。")
    L.append("**不绑定任何文件系统**（无 S3 Files / EFS），纯测 Runtime 冷启动速度。\n")
    L.append("## 测试环境\n")
    L.append(f"| 项目 | 值 |")
    L.append(f"|------|-----|")
    L.append(f"| Region | {REGION} |")
    L.append(f"| Platform Version | V2 |")
    L.append(f"| 网络模式 | PUBLIC |")
    L.append(f"| Agent 代码 | 最小 HTTP server（Python 3.12） |")
    L.append(f"| 并发数 | {CONCURRENCY} |")
    L.append(f"| 目标数 | {NUM_AGENTS} |")
    L.append(f"| 文件系统 | 无 |")
    L.append("")

    if ok:
        L.append("## 核心结果\n")
        L.append("### Create -> READY 延迟\n")
        L.append("| 指标 | 值 |")
        L.append("|------|-----|")
        L.append(f"| Mean | {statistics.mean(c2r):.1f}s |")
        L.append(f"| P50 | {statistics.median(c2r):.1f}s |")
        p90 = c2r[int(len(c2r)*0.9)]
        p99 = c2r[min(int(len(c2r)*0.99), len(c2r)-1)]
        L.append(f"| P90 | {p90:.1f}s |")
        L.append(f"| P99 | {p99:.1f}s |")
        L.append(f"| Min | {min(c2r):.1f}s |")
        L.append(f"| Max | {max(c2r):.1f}s |")
        L.append("")

        L.append(f"### 吞吐\n")
        L.append(f"| 指标 | 值 |")
        L.append(f"|------|-----|")
        L.append(f"| READY 成功 | {len(ok)}/{len(sorted_results)} |")
        L.append(f"| 总 Wall Clock | {total_wall:.0f}s ({total_wall/60:.1f} 分钟) |")
        L.append(f"| 并发吞吐 | **{len(ok)/total_wall*3600:.1f} 个/小时** |")
        if inv_ok:
            L.append(f"| Invoke 成功 | {len(inv_ok)}/{len(ok)} |")
        L.append("")

    L.append("## 对比：带 S3 Files AP vs 纯启动\n")
    L.append("| 指标 | 带 S3 Files AP (N=64) | 纯启动 V2 (N=?) |")
    L.append("|------|----------------------|-----------------|")
    if ok:
        L.append(f"| Create->READY Mean | 222.9s | {statistics.mean(c2r):.1f}s |")
        L.append(f"| Create->READY P50 | 227.3s | {statistics.median(c2r):.1f}s |")
    L.append(f"| 文件系统 | S3 Files AP (100 个) | 无 |")
    L.append(f"| Invoke 成功率 | 0% | {len(inv_ok)}/{len(ok) if ok else '?'} |")
    L.append("")

    L.append("## 文件说明\n")
    L.append("- `README_ZH.md` -- 本文档")
    L.append("- `RESULTS.md` -- 详细结果")
    L.append("- `bench.py` -- 测试脚本")
    L.append("- `timings.json` -- 原始数据")
    L.append("")

    p = os.path.join(target_dir, 'README_ZH.md')
    with open(p, 'w') as f:
        f.write('\n'.join(L))
    log(f"  Wrote {p}")

# --- Cleanup ---
def cleanup():
    log("Phase 2: Cleanup...")
    ac = boto3.client('bedrock-agentcore-control', region_name=REGION)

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
            log(f"    Deleted {del_ok}...")
    log(f"  Deleted {del_ok} runtimes")

    # Clean up code
    try:
        s3 = boto3.client('s3', region_name=REGION)
        s3.delete_object(Bucket=CODE_BUCKET, Key=CODE_PREFIX)
    except: pass
    log("  Cleanup done!")

# --- Main ---
if __name__ == '__main__':
    os.makedirs(WORKDIR, exist_ok=True)
    overall_start = time.time()
    try:
        create_agent_code()
        run_concurrent()
        save_interim()
        write_report()
        push_to_github()
    except Exception as e:
        log(f"FATAL: {e}")
        traceback.print_exc()
        save_interim()
    finally:
        cleanup()

    total_min = (time.time() - overall_start) / 60
    log(f"ALL DONE! Total test time: {total_min:.1f} minutes")
