set -e
D=/dev/nvmeXn1
[ "$(cat /sys/block/nvmeXn1/device/serial | tr -d ' ')" = "<MULTI_AZ_VOL_SERIAL>" ] || { echo WRONG DEV; exit 1; }
blkid $D && { echo HAS FS; exit 1; } || true
mkdir -p /root/maz_fio && cd /root/maz_fio
run(){ n=$1; shift; fio --name=$n --filename=$D --direct=1 --ioengine=libaio --rw=randwrite --time_based --runtime=60 --ramp_time=5 --group_reporting --percentile_list=50:90:99:99.9:99.99 --output-format=json --output=$n.json "$@"; }
run lat_4k_qd1  --bs=4k  --iodepth=1 --numjobs=1
run lat_16k_qd1 --bs=16k --iodepth=1 --numjobs=1
for q in 2 4 8 16 32 64; do run iops_4k_qd$q --bs=4k --iodepth=$q --numjobs=1; done
python - <<'P'
import json,glob
for f in ["lat_4k_qd1","lat_16k_qd1"]+["iops_4k_qd%d"%q for q in (2,4,8,16,32,64)]:
    j=json.load(open("/root/maz_fio/%s.json"%f))["jobs"][0]["write"]
    c=j["clat"]; p=c["percentile"]
    g=lambda k:[v for kk,v in p.items() if kk.startswith(k)][0]
    print("%-13s iops=%8.0f bw=%6.1fMB/s clat_avg=%7.0fus p50=%6d p90=%6d p99=%6d p99.9=%6d p99.99=%6d max=%7d"%(f,j["iops"],j["bw"]/1024.,c["mean"],g("50.0"),g("90.0"),g("99.0"),g("99.9"),g("99.99"),c["max"]))
P
