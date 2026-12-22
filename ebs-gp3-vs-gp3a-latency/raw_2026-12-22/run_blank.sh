#!/bin/bash
# Phase 2: blank volumes (no warmup), same params. Device by serial.
B=s3://<YOUR_BUCKET>/ebs-gp3a-retest/raw
mkdir -p /root/blank; cd /root/blank
log(){ echo "$(date -u +%FT%TZ) $*" | tee -a progress.log; aws s3 cp --region us-east-2 --only-show-errors progress.log $B/progress.log; true; }
dev(){ for d in /dev/nvme*n1; do s=$(cat /sys/block/$(basename $d)/device/serial 2>/dev/null | tr -d ' '); [ "$s" = "$1" ] && echo $d; done; true; }
log WAIT_PHASE1; until grep -q ALL_DONE /root/res/progress.log; do sleep 30; done
log START_BLANK; lsblk -o NAME,SERIAL > lsblk.txt; aws s3 cp --region us-east-2 --only-show-errors lsblk.txt $B/
for p in "3k vol021e97de6807bf2b9 vol0b6e948318ddc0d46" "6k vol0d14c27adc4dc6346 vol037a7fedc64a286a8" "10k vol005d9c2e973feb664 vol025a66002738149f0"; do set -- $p
A=$(dev $2); G=$(dev $3); log "MAP $1 gp3=$A($2) gp3a=$G($3)"
[ -z "$A" -o -z "$G" ] && { log "MAP_FAIL $1"; continue; }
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
filename=$A
[gp3a-$1]
filename=$G
J
aws s3 cp --region us-east-2 --only-show-errors pair$1.fio $B/
for r in 1 2 3; do log "RUN $1 r$r"; fio pair$1.fio --output-format=json+ --output=$1_r$r.json; gzip -kf $1_r$r.json; aws s3 cp --region us-east-2 --only-show-errors $1_r$r.json.gz $B/; log "DONE $1 r$r"; done
done
log BLANK_DONE; sleep 60; shutdown -h now
