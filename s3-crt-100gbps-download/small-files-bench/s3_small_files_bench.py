#!/usr/bin/env python3
"""S3 SDK (boto3 vanilla) vs CRT Transfer vs Mountpoint — 小文件多线程吞吐对比"""
import os, sys, time, threading, io
from concurrent.futures import ThreadPoolExecutor, as_completed
import boto3
from botocore.config import Config

BUCKET = os.environ["BUCKET"]
PREFIX = "testdata"
NUM_FILES = 2000
MOUNT_PATH = "/mnt/s3mp"
REGION = "us-east-2"
THREAD_COUNTS = [16, 32, 64, 128]

def bench_vanilla(threads):
    config = Config(max_pool_connections=threads+10, retries={'max_attempts':3})
    tl = threading.local()
    def get_client():
        if not hasattr(tl,'c'): tl.c = boto3.client('s3', config=config, region_name=REGION)
        return tl.c
    total=[0]; lock=threading.Lock()
    def read_one(i):
        c=get_client()
        d=c.get_object(Bucket=BUCKET, Key=f"{PREFIX}/file_{i:04d}.bin")['Body'].read()
        with lock: total[0]+=len(d)
    read_one(0); total[0]=0
    start=time.monotonic()
    with ThreadPoolExecutor(max_workers=threads) as p:
        fs=[p.submit(read_one,i) for i in range(NUM_FILES)]
        for f in as_completed(fs): f.result()
    return total[0]/(1024*1024)/(time.monotonic()-start)

def bench_crt_transfer(threads):
    from boto3.s3.transfer import TransferConfig
    tc = TransferConfig(max_concurrency=4, multipart_threshold=8*1024*1024)
    s3 = boto3.client('s3', region_name=REGION, config=Config(max_pool_connections=threads+10))
    total=[0]; lock=threading.Lock()
    def read_one(i):
        buf = io.BytesIO()
        s3.download_fileobj(BUCKET, f"{PREFIX}/file_{i:04d}.bin", buf, Config=tc)
        with lock: total[0] += buf.tell()
    read_one(0); total[0]=0
    start=time.monotonic()
    with ThreadPoolExecutor(max_workers=threads) as p:
        fs=[p.submit(read_one,i) for i in range(NUM_FILES)]
        for f in as_completed(fs): f.result()
    s3.close()
    return total[0]/(1024*1024)/(time.monotonic()-start)

def bench_mount(threads):
    base=f"{MOUNT_PATH}/{PREFIX}"
    if not os.path.isdir(base): return 0
    total=[0]; lock=threading.Lock()
    def read_one(i):
        with open(f"{base}/file_{i:04d}.bin",'rb') as f: d=f.read()
        with lock: total[0]+=len(d)
    read_one(0); total[0]=0
    os.system("sync && echo 3 > /proc/sys/vm/drop_caches 2>/dev/null")
    time.sleep(0.3)
    start=time.monotonic()
    with ThreadPoolExecutor(max_workers=threads) as p:
        fs=[p.submit(read_one,i) for i in range(NUM_FILES)]
        for f in as_completed(fs): f.result()
    return total[0]/(1024*1024)/(time.monotonic()-start)

print(f"Bucket: {BUCKET} | Files: {NUM_FILES} x 4MB")
print(f"boto3: {boto3.__version__}")
try: import awscrt; print(f"awscrt: {awscrt.__version__}")
except: print("awscrt: not installed")

results = []
for tc in THREAD_COUNTS:
    print(f"\nThreads: {tc}")
    row = {'t': tc}
    for name, func in [('vanilla', bench_vanilla), ('CRT xfer', bench_crt_transfer), ('Mountpoint', bench_mount)]:
        best = max(func(tc) for _ in range(2))
        print(f"  {name:12s}: {best:.1f} MB/s ({best*8/1024:.2f} Gbps)")
        row[name] = best
    results.append(row)

print(f"\nSUMMARY")
for r in results:
    print(f"  {r['t']:>3d}T | vanilla {r['vanilla']:.0f} | CRT {r['CRT xfer']:.0f} | Mount {r['Mountpoint']:.0f} MB/s")
