#!/bin/bash
# gp3 vs gp3a tail latency, pairs 3k/6k/10k, 3 rounds x 600s
B=s3://<YOUR_BUCKET>/ebs-gp3a-retest/raw
mkdir -p /root/res; cd /root/res
log(){ echo "$(date -u +%FT%TZ) $*" | tee -a /root/res/progress.log; aws s3 cp --region us-east-2 -q /root/res/progress.log $B/progress.log; true; }
log START; lsblk -o NAME,SERIAL > lsblk.txt; aws s3 cp --region us-east-2 -q lsblk.txt $B/
for d in 1 2 3 4 5 6; do fio --name=w$d --filename=/dev/nvme${d}n1 --rw=write --bs=1M --iodepth=32 --direct=1 --ioengine=libaio --size=100G --output=warm$d.txt & done; wait
log WARMUP_DONE
for p in "3k 1 2" "6k 3 4" "10k 5 6"; do set -- $p
cat > pair$1.fio <<J
[global]
ioengine=libaio
direct=1
rw=randwrite
bs=16k
iodepth=1
numjobs=1
size=100G
runtime=600
time_based
percentile_list=50:90:99:99.9:99.99:99.999
[gp3-$1]
filename=/dev/nvme$2n1
[gp3a-$1]
filename=/dev/nvme$3n1
J
aws s3 cp --region us-east-2 -q pair$1.fio $B/
for r in 1 2 3; do log "RUN $1 r$r"; fio pair$1.fio --output-format=json+ --output=$1_r$r.json; gzip -kf $1_r$r.json; aws s3 cp --region us-east-2 -q $1_r$r.json.gz $B/; log "DONE $1 r$r"; done
done
log ALL_DONE
