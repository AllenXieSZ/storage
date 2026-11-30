# FSx for Lustre File Change Auditing: Changelog Method (with S3 EventBridge Comparison, Export to S3 + Athena Queries)

Goal: Record **who, when, and which file** was created / deleted / renamed on FSx for Lustre, and enable after-the-fact querying.

> ⚠️ Changelog is a native Lustre capability that is **not documented in the FSx for Lustre official documentation**. All content in this document is based on hands-on testing; behavior may change with service updates.

---

## 1. Test Environment

| Item | Configuration |
|---|---|
| Region | us-east-2 |
| File System | FSx for Lustre PERSISTENT_2, 1200 GiB, Lustre 2.15, with S3 Data Repository Association (DRA) and auto-export enabled |
| Client | Amazon Linux 2023, lustre-client 2.15.6, root |
| Query | S3 + Athena |

---

## 2. What Is Changelog

Lustre's metadata server (MDT) records every metadata change as a sequential log entry, which can be read on the client using `lfs changelog`.

**Prerequisite: The file system must have an S3 Data Repository Association (DRA) with auto-export enabled.**

Test: 4 file systems were tested with operations (create → overwrite → move to subdirectory → create+delete → delete file/directory) both inside and outside the DRA path, while running `lfs changelog --follow`:

| File System | Auto-Import | Auto-Export | Inside DRA Path | Outside DRA Path |
|---|---|---|---|---|
| fs-A Bidirectional | NEW,CHANGED,DELETED | NEW,CHANGED,DELETED | ✅ 10 entries | ✅ 11 entries |
| fs-B Export Only | — | NEW,CHANGED,DELETED | ✅ 10 entries | ✅ 11 entries |
| fs-C Import Only | NEW,CHANGED,DELETED | — | ❌ 0 entries | ❌ 0 entries |
| fs-D No DRA | — | — | ❌ 0 entries (no DRA path; tested at root) | — |

(The extra entry outside the DRA path is the MKDIR for creating the `outside_dra` directory)

Records corresponding to each operation (identical for fs-A / fs-B):

| Operation | Record |
|---|---|
| `mkdir clt` | `02MKDIR` |
| `echo v1 > a.txt` (create) | `01CREAT` |
| `echo v2 > a.txt` (overwrite) | `13TRUNC` |
| `mkdir sub; mv a.txt sub/a.txt` (move) | `02MKDIR` + `08RENME` (with original path `/bidir/clt_bidir/a.txt`) |
| `echo t > b.txt; rm b.txt` | `01CREAT` + `06UNLNK` |
| `rm sub/a.txt; rmdir sub; rmdir clt` | `06UNLNK` + `07RMDIR` + `07RMDIR` |

When Changelog is active, it records changes across the **entire file system**, not just the DRA path.

---

## 3. Quick Start

```bash
# 1. Find the MDT name
lfs mdts /mnt/lustre
# 0: divrbb4v-MDT0000_UUID ACTIVE   → MDT name is divrbb4v-MDT0000

# 2. Continuously read (as root)
lfs changelog --follow divrbb4v-MDT0000
```

- Must run as **root**; non-root users get `Permission denied`.
- Must use **`--follow` for continuous reading**: records are cleared within seconds; running `lfs changelog` after the fact will return empty results.

---

## 4. What Information Is Available

### 4.1 Test Samples (Step-by-Step Operation-to-Record Mapping)

| Operation | Record |
|---|---|
| `mkdir cl8` | `12955 02MKDIR 05:55:15.024429670 2026.10.09 0x0 t=[0x200000403:0x1928:0x0] ef=0xf u=0:0 nid=172.31.x.x@tcp p=[0x200000007:0x1:0x0] cl8` |
| `echo a > a.txt` | `12957 01CREAT 05:55:18.028357979 2026.10.09 0x0 t=[0x200000403:0x1929:0x0] ef=0xf u=0:0 nid=172.31.x.x@tcp p=[0x200000403:0x1928:0x0] a.txt` |
| `echo more >> a.txt` | `12958 12LYOUT ...` |
| `truncate -s 1 a.txt` | `12959 13TRUNC ...` |
| `chmod` / `chown` / `touch` | `12960 14SATTR ...`, `12961 14SATTR ...` |
| `ln -s a.txt lnk` | `12962 04SLINK ... lnk` |
| `ln a.txt hard` | `12963 03HLINK ... hard` |
| `mv a.txt b.txt` | `12964 08RENME ... b.txt s=[0x200000403:0x1929:0x0] sp=[...] /cl8/a.txt` |
| `cat b.txt` | **No record** |
| `rm b.txt` | `12967 06UNLNK 05:55:21.970213014 2026.10.09 0x1 t=[0x200000403:0x1929:0x0] ef=0xf u=0:0 nid=172.31.x.x@tcp p=[...] /cl8/b.txt` |
| `rmdir cl8` | `12968 07RMDIR ... /cl8` |
| Non-root user (uid 1000) delete | `4148 06UNLNK 05:51:36.321249230 2026.10.09 0x1 ... u=1000:1000 nid=172.31.x.x@tcp ... /cl5/user_slow.txt` |

### 4.2 Fields

| Field | Example | Meaning |
|---|---|---|
| Sequence | `12967` | Incrementing number; can be used to detect gaps |
| Type | `06UNLNK` | Operation type (see 4.3) |
| Time | `05:55:21.970213014 2026.10.09` | UTC, nanosecond precision |
| Flags | `0x1` | In delete records: `0x1` = file truly deleted; `0x0` = only one hard link removed |
| `u=` | `1000:1000` | **Operator uid:gid** |
| `nid=` | `172.31.x.x@tcp` | **Client IP that initiated the operation** |
| `t=` | `[0x200000403:0x1929:0x0]` | File ID (FID) |
| `p=` | `[0x200000403:0x1928:0x0]` | Parent directory FID |
| Name / Path | `a.txt` / `/cl8/b.txt` | Create-type records only have the filename; **delete, rmdir, and rename include the full path** |
| `s=` `sp=` | — | Rename source file FID and source parent directory FID |

Filenames can be resolved to paths via FID (while the file still exists):
```bash
lfs fid2path /mnt/lustre '[0x200000403:0x1c:0x0]'
```

### 4.3 Recorded Operation Types

| Type | Operation | Type | Operation |
|---|---|---|---|
| `01CREAT` | Create file | `07RMDIR` | Remove directory |
| `02MKDIR` | Create directory | `08RENME` | Rename / move |
| `03HLINK` | Create hard link | `12LYOUT` | First data write |
| `04SLINK` | Create symbolic link | `13TRUNC` | Truncate |
| `06UNLNK` | Delete file / link | `14SATTR` | Change permissions / owner / timestamp |

**Not recorded**: file reads, append writes / content overwrites (only the first write `LYOUT` and truncation `TRUNC` are recorded).

### 4.4 Completeness Testing

| Test | Result |
|---|---|
| 200 files slow / fast create + delete | 0 lost |
| 1000 files create → `rm -rf` | 0 lost |
| 3000 files create → `rm -rf` | 0 lost |
| Export to S3: 72 entries | 0 lost, sequence numbers consecutive |
| 2000 files create → `rm -rf` (first test) | **Some lost** (recorded up to 949 creates / 1149 deletes); cause unconfirmed |

---

## 5. Comparison with S3 EventBridge

An alternative approach is to enable EventBridge on the S3 bucket associated via DRA. When Lustre file changes sync to S3, they generate events (see [fsx-lustre-dra-eventbridge](../fsx-lustre-dra-eventbridge/README.md)).

### 5.1 Same Delete Operation, Two Methods

**Changelog:**
```
12967 06UNLNK 05:55:21.970213014 2026.10.09 0x1 t=[0x200000403:0x1929:0x0] ef=0xf u=0:0 nid=172.31.x.x@tcp p=[0x200000403:0x1928:0x0] /cl8/b.txt
```

**S3 EventBridge:**
```json
{
  "detail-type": "Object Deleted",
  "time": "2026-10-09T04:17:22Z",
  "detail": {
    "bucket": { "name": "my-lustre-bucket" },
    "object": { "key": "bidir/evt/evtfile.txt", "version-id": "JdSL83A6TIt1KHpdkYl_wBaEGm7EuSFG" },
    "requester": "111122223333",
    "source-ip-address": "18.224.234.254",
    "reason": "DeleteObject",
    "deletion-type": "Delete Marker Created"
  }
}
```
(The `requester` / `source-ip-address` in EventBridge is the FSx service, not the Lustre user or client)

### 5.2 Comparison Table

| Comparison | Changelog | S3 EventBridge |
|---|---|---|
| Coverage | Entire file system | DRA-associated paths only |
| **Operator uid / gid** | ✅ Yes | ❌ No |
| **Client IP** | ✅ Yes | ❌ No |
| Time precision | Nanoseconds (time of operation) | Seconds (time of S3 sync) |
| Latency | Milliseconds | ~5–10 seconds |
| File creation | ✅ | ✅ |
| File deletion | ✅ (with full path) | ✅ `Object Deleted` |
| Directory deletion | ✅ `RMDIR` | ✅ `Object Deleted` (key ends with `/`; `rm -rf` generates one event per file and directory) |
| File rename | ✅ Single `RENME` entry with old path + new name | ⚠️ Two events: new name `Object Created` (reason=`CopyObject`) + old name `Object Deleted`; **cannot directly correlate as a single rename** |
| Directory rename | ✅ Single `RENME` entry | ⚠️ One Created(CopyObject) + Deleted pair per object under the directory; more files = more events |
| chmod / chown | ✅ `SATTR` | ⚠️ `Object Created` (reason=`CopyObject`, same-name object overwritten); **cannot tell what changed** |
| touch (timestamp only) | ✅ `SATTR` | ❌ No event |
| File read | ❌ | ❌ |
| File size | ❌ | ✅ (in creation events) |
| Deployment | Persistent client-side process (root) | No client needed; pure AWS configuration |
| Reliability | Lost during collector downtime; cannot backfill; one loss observed in testing | S3 at-least-once delivery |
| Official support | ❌ Not documented | ✅ |
| Prerequisite | DRA + auto-export | DRA + auto-export |

EventBridge behavior for directories, renames, and attribute changes is detailed in Section 5.3.

### 5.3 EventBridge Supplementary Testing: Directories / Renames / Attribute Changes

Operations performed under bidirectional DRA path `/bidir/ebt/`, with 45–60 second intervals between steps. Events received in chronological order:

| Lustre Operation | Time | EventBridge Event | Key | Reason |
|---|---|---|---|---|
| `mkdir -p d1 d2/sub emptydir` | 07:03:04 | Object Created ×5 | `ebt/` `d1/` `d2/` `d2/sub/` `emptydir/` (0 bytes) | PutObject |
| Write 4 files | 07:03:07 | Object Created ×4 | `file.txt` `d1/x.txt` `d2/sub/y.txt` … | PutObject |
| `mv file.txt file_renamed.txt` | 07:04:04 | Object Created | `file_renamed.txt` | **CopyObject** |
| | 07:04:04 | Object Deleted | `file.txt` | DeleteObject |
| `chmod 600 file_renamed.txt` | 07:04:48 | Object Created | `file_renamed.txt` | **CopyObject** |
| `chown ec2-user file_renamed.txt` | 07:05:34 | Object Created | `file_renamed.txt` | **CopyObject** |
| `touch -d 2020-01-01 file_renamed.txt` | — | **No event** | — | — |
| `mv d1 d1_renamed` (contains 1 file) | 07:07:04 | Object Created | `d1_renamed/` | PutObject |
| | 07:07:04 | Object Created | `d1_renamed/x.txt` | CopyObject |
| | 07:07:04 | Object Deleted | `d1/` | DeleteObject |
| | 07:07:04 | Object Deleted | `d1/x.txt` | DeleteObject |
| `rmdir emptydir` | 07:08:04 | Object Deleted | `emptydir/` | DeleteObject |
| `rm -rf d2` (d2/sub/y.txt) | 07:08:47 | Object Deleted ×3 | `d2/sub/y.txt` `d2/sub/` `d2/` | DeleteObject |

Conclusions:
- **Directory deletion generates events** (key ends with `/`); `rm -rf` produces one event per file and per directory level.
- **Rename = copy new object + delete old object**: two events with no field to directly correlate them. Directory renames generate one pair of events per object under the directory.
- **chmod / chown produces `Object Created` (CopyObject)**, indistinguishable from content modification; cannot tell what changed.
- **Timestamp-only changes (`touch`) generate no events.**
- All delete events have `deletion-type` = `Delete Marker Created` (bucket has Versioning enabled).

### 5.4 Which to Choose

| Requirement | Recommendation |
|---|---|
| Need to know **who** deleted / from which machine | Changelog |
| Need official support, reliable delivery, only care about "which files changed" | S3 EventBridge |
| Compliance auditing | Use both: EventBridge as the safety net, Changelog for operator details |

---

## 6. Integration: Export to S3 + Athena Queries

### 6.1 Architecture

```
Lustre client (root, only one node needed)
 ├─ lustre-changelog@<MDT>.service   Persistent: lfs changelog --follow → parse to JSON → rotate to .jsonl.gz every N seconds
 └─ lustre-changelog-upload.timer    Every 1 minute: upload to S3, delete local file on success
                 │
                 ▼
s3://<BUCKET>/lustre-changelog/mdt=<MDT>/dt=YYYY-MM-DD/*.jsonl.gz
                 │
                 ▼
Athena table lustre_audit.changelog (SQL queries)
```

- Collection must be **persistent**; only the upload is "scheduled".
- Write locally first, then upload: S3 / network blips won't cause data loss.

### 6.2 Deployment

Prerequisites: Client has Lustre mounted; instance role has `s3:PutObject` to the target bucket.

```bash
# 1. Install scripts
install -m755 scripts/lustre-changelog-collector.py /usr/local/bin/
install -m755 scripts/lustre-changelog-upload.sh    /usr/local/bin/

# 2. Create 3 systemd files per scripts/systemd-units.txt (replace <BUCKET> with your bucket)

# 3. Start (find MDT name with lfs mdts)
systemctl daemon-reload
systemctl enable --now lustre-changelog@divrbb4v-MDT0000.service lustre-changelog-upload.timer
```

| File | Description |
|---|---|
| [scripts/lustre-changelog-collector.py](scripts/lustre-changelog-collector.py) | Collect + parse to JSON + time-based file rotation |
| [scripts/lustre-changelog-upload.sh](scripts/lustre-changelog-upload.sh) | Upload to S3 partitioned by `mdt=/dt=` |
| [scripts/systemd-units.txt](scripts/systemd-units.txt) | Collection service, upload service, upload timer |
| [scripts/athena_ddl.sql](scripts/athena_ddl.sql) | Athena CREATE TABLE |
| [scripts/athena_queries.sql](scripts/athena_queries.sql) | Common queries |

`ROTATE_SEC`: seconds between file rotations (default 300; 60 was used in testing). No file is generated for time periods with no records.

### 6.3 Data in S3 (One JSON per Line, from Testing)

```json
{"mdt":"divrbb4v-MDT0000","seq":13134,"type":"UNLNK","type_code":"06UNLNK","time":"2026-10-09T06:18:30.919731382Z","flags":"0x1","collector":"ip-172-31-39-207.us-east-2.compute.internal","target_fid":"[0x200000403:0x1995:0x0]","ef":"0xf","uid":1000,"gid":1000,"client_nid":"172.31.x.x@tcp","client_ip":"172.31.x.x","parent_fid":"[0x200000403:0x1962:0x0]","path":"/clarch/user2.txt"}
{"mdt":"divrbb4v-MDT0000","seq":13133,"type":"RENME","type_code":"08RENME","time":"2026-10-09T06:18:30.918221737Z","flags":"0x0","collector":"ip-172-31-39-207.us-east-2.compute.internal","target_fid":"[0:0x0:0x0]","ef":"0xf","uid":1000,"gid":1000,"client_nid":"172.31.x.x@tcp","client_ip":"172.31.x.x","parent_fid":"[0x200000403:0x1962:0x0]","name":"user2.txt","source_fid":"[0x200000403:0x1995:0x0]","source_parent_fid":"[0x200000403:0x1962:0x0]","old_path":"/clarch/user.txt"}
```

| Field | Meaning |
|---|---|
| `seq` | Sequence number |
| `type` | CREAT / MKDIR / UNLNK / RMDIR / RENME / SATTR / TRUNC / LYOUT / HLINK / SLINK |
| `time` | Operation time (UTC, nanoseconds) |
| `uid` `gid` | Operator |
| `client_ip` | Client IP |
| `path` | Full path for delete / rmdir |
| `name` | Filename for creates; new name for renames |
| `old_path` | Full path before rename |
| `flags` | In delete records: `0x1` = file truly deleted |

### 6.4 Athena Table Creation

```sql
CREATE DATABASE IF NOT EXISTS lustre_audit;

CREATE EXTERNAL TABLE IF NOT EXISTS lustre_audit.changelog (
  seq bigint, type string, type_code string, `time` string, flags string, collector string,
  target_fid string, parent_fid string, source_fid string, source_parent_fid string,
  uid int, gid int, client_nid string, client_ip string,
  name string, path string, old_path string )
PARTITIONED BY (mdt string, dt string)
ROW FORMAT SERDE 'org.openx.data.jsonserde.JsonSerDe'
LOCATION 's3://<BUCKET>/lustre-changelog/'
TBLPROPERTIES (
  'projection.enabled'='true',
  'projection.mdt.type'='injected',
  'projection.dt.type'='date', 'projection.dt.format'='yyyy-MM-dd', 'projection.dt.range'='2026-01-01,NOW',
  'storage.location.template'='s3://<BUCKET>/lustre-changelog/mdt=${mdt}/dt=${dt}/');
```
- Uses partition projection: new files are **immediately queryable** without `MSCK REPAIR` / Glue Crawler.
- `mdt` must be specified in the WHERE clause.

### 6.5 Query Examples (from Testing)

Test operations: create 50 files → non-root user (uid 1000) creates / renames / deletes `user.txt` → root renames `f1.txt`, deletes `f2` and `f3` → `rm -rf` the entire directory.

**Who deleted which files**
```sql
SELECT "time", uid, client_ip, type, path FROM lustre_audit.changelog
WHERE mdt='divrbb4v-MDT0000' AND dt='2026-10-09' AND type IN ('UNLNK','RMDIR') AND flags='0x1'
ORDER BY seq;
```
| time | uid | client_ip | type | path |
|---|---|---|---|---|
| 2026-10-09T06:18:30.919731382Z | 1000 | 172.31.x.x | UNLNK | /clarch/user2.txt |
| 2026-10-09T06:18:30.924751823Z | 0 | 172.31.x.x | UNLNK | /clarch/f2.txt |
| 2026-10-09T06:18:30.925292080Z | 0 | 172.31.x.x | UNLNK | /clarch/f3.txt |
| … | | | | |

**Complete history of a specific file**
```sql
SELECT "time", type, uid, client_ip, coalesce(path, old_path, name) AS f FROM lustre_audit.changelog
WHERE mdt='divrbb4v-MDT0000' AND dt='2026-10-09'
  AND (path LIKE '%user%' OR old_path LIKE '%user%' OR name LIKE 'user%')
ORDER BY seq;
```
| time | type | uid | client_ip | f |
|---|---|---|---|---|
| 06:18:30.914924380Z | CREAT | 1000 | 172.31.x.x | user.txt |
| 06:18:30.918221737Z | RENME | 1000 | 172.31.x.x | /clarch/user.txt (→ user2.txt) |
| 06:18:30.919731382Z | UNLNK | 1000 | 172.31.x.x | /clarch/user2.txt |

**Rename records**
| time | uid | old_path | name |
|---|---|---|---|
| 06:18:30.918221737Z | 1000 | /clarch/user.txt | user2.txt |
| 06:18:30.923168924Z | 0 | /clarch/f1.txt | f1_renamed.txt |

**Statistics by user**
| uid | type | n |
|---|---|---|
| 0 | CREAT | 50 |
| 0 | UNLNK | 16 |
| 0 | RENME / MKDIR / SATTR | 1 / 1 / 1 |
| 1000 | CREAT / RENME / UNLNK | 1 / 1 / 1 |

**Check for missing records**: see [scripts/athena_queries.sql](scripts/athena_queries.sql) query #5 (detect gaps by `seq`).

### 6.6 Integration Test Results

| Item | Result |
|---|---|
| Changelog records | 72 entries (sequence 13080–13151) |
| Records in S3 | 72 entries, **consecutive sequence numbers, 0 missing** |
| Operation → queryable in Athena | ~1–2 minutes (60-second rotation + 1-minute upload cycle) |
| Single Athena query | ~0.6 seconds |
| Data volume | ~23 bytes/entry compressed (estimated 10 million operations/day ≈ 230 MB/day) |

---

## 7. Limitations

1. **Unofficial feature**: FSx for Lustre documentation does not mention Changelog; behavior may change.
2. **Only file systems with DRA auto-export enabled have Changelog.**
3. **Records are retained for only a few seconds**: a persistent collector is required; changes during collector downtime are **lost and cannot be recovered**.
4. **Possible record loss**: one loss was observed during bulk operation testing. Monitor with sequence gap queries.
5. **Single-point collector**: runs on one client only (multiple clients would cause duplicates; deduplicate by `seq`); changes during that client's downtime are lost.
6. **Requires root privileges.**
7. **No user configuration**: cannot register your own Changelog consumer or choose which operation types to record.
8. **Does not record reads or content modifications**: only the first write (LYOUT) and truncation (TRUNC) are recorded.
9. **Create-type records only have the filename**, not the full path (can be resolved using the parent directory FID or correlated with other records in the same directory).
10. **Multi-MDT file systems**: each MDT requires a separate collector instance.
11. Consider configuring S3 lifecycle rules on the prefix to control costs.
