set -e
find_dev(){ for s in /sys/block/nvme*n1; do [ "$(tr -d ' ' < $s/device/serial)" = "$1" ] && echo /dev/$(basename $s); done; true; }
SAZ=$(find_dev <SINGLE_AZ_VOL_SERIAL>); MAZ=$(find_dev <MULTI_AZ_VOL_SERIAL>)
echo SAZ=$SAZ MAZ=$MAZ
[ -n "$SAZ" -a -n "$MAZ" ] || exit 1
blkid $SAZ && exit 1 || true
O=/root/maz_cmp2; mkdir -p $O; cd $O
run(){ fio --name=$1 --filename=$2 --direct=1 --ioengine=libaio --rw=randwrite --time_based --runtime=60 --ramp_time=5 --group_reporting --percentile_list=50:90:99:99.9 --output-format=json --output=$1.json --bs=$3 --iodepth=$4 --numjobs=1; }
for r in 1 2; do
 for bs in 4k 16k; do
  run saz_${bs}_qd1_r$r $SAZ $bs 1
  run maz_${bs}_qd1_r$r $MAZ $bs 1
 done
done
run saz_4k_qd8 $SAZ 4k 8
run maz_4k_qd8 $MAZ 4k 8
python - <<'P'
import json,os
for f in sorted(os.listdir('.')):
    if not f.endswith('.json'): continue
    j=json.load(open(f))["jobs"][0]["write"]; c=j["clat"]; p=c["percentile"]
    g=lambda k:[v for kk,v in p.items() if kk.startswith(k)][0]
    print("%-18s iops=%6.0f avg=%6.0f p50=%5d p90=%5d p99=%5d p99.9=%6d max=%6d"%(f[:-5],j["iops"],c["mean"],g("50.0"),g("90.0"),g("99.0"),g("99.9"),c["max"]))
P
