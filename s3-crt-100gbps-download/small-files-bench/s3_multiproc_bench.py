#!/usr/bin/env python3
"""S3 小文件读取: 多线程 vs 多进程 vs Mountpoint — 验证 GIL 是否是瓶颈"""
import os, sys, time, threading, multiprocessing
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed

BUCKET = os.environ["BUCKET"]
PREFIX = "testdata"
NUM_FILES = 2000
MOUNT_PATH = "/mnt/s3mp"
REGION = "us-east-2"

# --- 多线程 boto3 ---
def _read_one_thread(args):
    i, bucket, prefix, region = args
    import boto3
    from botocore.config import Config
    # 每个调用复用 thread-local client 不方便在 ProcessPool，这里每次新建
    # 但线程版用 thread-local 优化
    client = _get_thread_client(region)
    resp = client.get_object(Bucket=bucket, Key=f"{prefix}/file_{i:04d}.bin")
    data = resp['Body'].read()
    return len(data)

_thread_local = threading.local()
def _get_thread_client(region):
    if not hasattr(_thread_local, 'client'):
        import boto3
        from botocore.config import Config
        _thread_local.client = boto3.client('s3', 
            config=Config(max_pool_connections=50, retries={'max_attempts':3}),
            region_name=region)
    return _thread_local.client

def bench_threads(workers):
    """多线程 (GIL)"""
    total = [0]
    lock = threading.Lock()
    def read_one(i):
        client = _get_thread_client(REGION)
        resp = client.get_object(Bucket=BUCKET, Key=f"{PREFIX}/file_{i:04d}.bin")
        data = resp['Body'].read()
        with lock: total[0] += len(data)
    # warmup
    read_one(0); total[0] = 0
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as p:
        fs = [p.submit(read_one, i) for i in range(NUM_FILES)]
        for f in as_completed(fs): f.result()
    elapsed = time.monotonic() - start
    mb = total[0] / (1024*1024)
    return mb / elapsed

# --- 多进程 boto3 ---
def _read_one_process(args):
    """每个进程独立创建 boto3 client，读一个文件"""
    i, bucket, prefix, region = args
    import boto3
    from botocore.config import Config
    # 进程池里每个 worker 进程会复用（ProcessPoolExecutor 保活 worker）
    # 但第一次调用要初始化 client
    global _proc_client
    try:
        _proc_client
    except NameError:
        _proc_client = boto3.client('s3',
            config=Config(max_pool_connections=20, retries={'max_attempts':3}),
            region_name=region)
    resp = _proc_client.get_object(Bucket=bucket, Key=f"{prefix}/file_{i:04d}.bin")
    data = resp['Body'].read()
    return len(data)

def bench_processes(workers):
    """多进程 (绕过 GIL)"""
    args_list = [(i, BUCKET, PREFIX, REGION) for i in range(NUM_FILES)]
    # warmup - 先跑一个
    _read_one_process(args_list[0])
    
    start = time.monotonic()
    total_bytes = 0
    with ProcessPoolExecutor(max_workers=workers) as p:
        for nbytes in p.map(_read_one_process, args_list, chunksize=10):
            total_bytes += nbytes
    elapsed = time.monotonic() - start
    mb = total_bytes / (1024*1024)
    return mb / elapsed

# --- Mountpoint POSIX read (多线程，因为 FUSE 瓶颈不在 GIL) ---
def bench_mount_threads(workers):
    base = f"{MOUNT_PATH}/{PREFIX}"
    if not os.path.isdir(base): return 0
    total = [0]; lock = threading.Lock()
    def read_one(i):
        with open(f"{base}/file_{i:04d}.bin", 'rb') as f: d = f.read()
        with lock: total[0] += len(d)
    read_one(0); total[0] = 0
    os.system("sync && echo 3 > /proc/sys/vm/drop_caches 2>/dev/null")
    time.sleep(0.3)
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as p:
        fs = [p.submit(read_one, i) for i in range(NUM_FILES)]
        for f in as_completed(fs): f.result()
    return total[0]/(1024*1024)/(time.monotonic()-start)

# --- Mountpoint 多进程 (看 FUSE 是否也受益) ---
def _read_one_mount_proc(args):
    i, mount_path, prefix = args
    with open(f"{mount_path}/{prefix}/file_{i:04d}.bin", 'rb') as f:
        data = f.read()
    return len(data)

def bench_mount_processes(workers):
    base = f"{MOUNT_PATH}/{PREFIX}"
    if not os.path.isdir(base): return 0
    args_list = [(i, MOUNT_PATH, PREFIX) for i in range(NUM_FILES)]
    os.system("sync && echo 3 > /proc/sys/vm/drop_caches 2>/dev/null")
    time.sleep(0.3)
    start = time.monotonic()
    total_bytes = 0
    with ProcessPoolExecutor(max_workers=workers) as p:
        for nbytes in p.map(_read_one_mount_proc, args_list, chunksize=10):
            total_bytes += nbytes
    elapsed = time.monotonic() - start
    return total_bytes/(1024*1024)/elapsed

def fmt(mbps):
    return f"{mbps:.0f} MB/s ({mbps*8/1024:.2f} Gbps)"

if __name__ == '__main__':
    import boto3
    print(f"S3 小文件读取: 多线程 vs 多进程 vs Mountpoint")
    print(f"Bucket: {BUCKET} | Files: {NUM_FILES} x 4MB = {NUM_FILES*4/1024:.1f} GB")
    print(f"boto3: {boto3.__version__} | Python: {sys.version.split()[0]}")
    print(f"vCPU: {multiprocessing.cpu_count()}")
    print()
    
    WORKERS = [16, 32, 64]
    results = []
    
    for w in WORKERS:
        print(f"{'='*70}")
        print(f"Workers: {w}")
        print(f"{'='*70}")
        row = {'w': w}
        
        # 多线程 SDK (best of 2)
        best = 0
        for r in range(2):
            v = bench_threads(w)
            print(f"  SDK 多线程  run{r+1}: {fmt(v)}")
            best = max(best, v)
        row['thread'] = best
        
        # 多进程 SDK (best of 2)
        best = 0
        for r in range(2):
            v = bench_processes(w)
            print(f"  SDK 多进程  run{r+1}: {fmt(v)}")
            best = max(best, v)
        row['proc'] = best
        
        # Mountpoint 多线程 (best of 2)
        best = 0
        for r in range(2):
            v = bench_mount_threads(w)
            print(f"  Mount 多线程 run{r+1}: {fmt(v)}")
            best = max(best, v)
        row['mt_thread'] = best
        
        # Mountpoint 多进程 (best of 2)
        best = 0
        for r in range(2):
            v = bench_mount_processes(w)
            print(f"  Mount 多进程 run{r+1}: {fmt(v)}")
            best = max(best, v)
        row['mt_proc'] = best
        
        results.append(row)
    
    print(f"\n{'='*70}")
    print(f"SUMMARY (best of 2)")
    print(f"{'='*70}")
    print(f"{'Workers':>8} | {'SDK 多线程':>16} | {'SDK 多进程':>16} | {'Mount 多线程':>16} | {'Mount 多进程':>16}")
    print("-"*90)
    for r in results:
        print(f"{r['w']:>8} | {fmt(r['thread']):>16} | {fmt(r['proc']):>16} | {fmt(r['mt_thread']):>16} | {fmt(r['mt_proc']):>16}")
    
    print(f"\n进程/线程 提升比:")
    for r in results:
        sdk_ratio = r['proc'] / r['thread'] if r['thread'] > 0 else 0
        mt_ratio = r['mt_proc'] / r['mt_thread'] if r['mt_thread'] > 0 else 0
        print(f"  {r['w']}W: SDK 多进程/多线程 = {sdk_ratio:.2f}x | Mount 多进程/多线程 = {mt_ratio:.2f}x")
    
    print(f"\nc6i.2xlarge baseline: 12.5 Gbps (~1526 MB/s)")
    print("Done.")
