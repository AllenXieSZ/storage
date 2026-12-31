# POSIX ACL → NFSv4 ACL Migration Tool

[中文](./README.md) | **English**

Migrates file/directory permissions from **Lustre (POSIX ACL)** to **Amazon FSx for NetApp ONTAP (NFSv4 ACL)**.
It is a permissions-only tool: copy the data first (e.g. `rsync --numeric-ids` or AWS DataSync), then run this tool to
translate and apply ownership and ACLs on the destination.

## Features

- **Ownership migration** – copy owner and group (`--ownership`, requires root)
- **ACL translation** – POSIX ACL entries are converted to NFSv4 ACEs and applied with `nfs4_setfacl`
- **Incremental / resumable** – a SQLite database records what has been migrated (and its mtime); re-runs skip completed items
- **Folder-only mode** – migrate directory ACLs only and skip files (`--folderonly`)
- **Parallel** – multi-threaded workers (`-w`, 1–32, default 4)
- **Logging** – per-run log files with success / failure / skip details
- **DB management** – `manage_db.sh` for stats, reset, backup, restore

## Quick start

```bash
git clone https://github.com/AllenXieSZ/storage.git
cd storage/ACL_migration

# Dependencies (Amazon Linux / RHEL)
sudo yum install -y nfs4-acl-tools acl python3

# Basic directory migration (ownership + ACL)
sudo ./acl_migration.sh -s /mnt/lustre/data -d /mnt/netapp/data --ownership
```

## Command-line reference

### `acl_migration.sh` (main entry point)

```
./acl_migration.sh -s <source> -d <dest> [options]

Required
  -s, --source PATH     source file or directory (POSIX ACL, e.g. Lustre mount)
  -d, --dest PATH       destination file or directory (NFSv4 ACL, e.g. FSx ONTAP NFSv4 mount)

Optional
  -w, --workers NUM     number of worker threads (default 4, range 1–32)
  -i, --incremental     skip items already migrated successfully (resume)
  --ownership           also migrate owner/group (default: ACL only)
  --folderonly          migrate directory ACLs only, skip files
  -b, --background      run in background (no live output; follow the log file)
  --debug               verbose logging
  --domain DOMAIN       NFSv4 domain suffix appended to principals (e.g. example.com)
  --reset-db            clear all migration records
  --show-db-stats       print migration statistics from the DB
  -h, --help            show help
```

The shell script wraps `app/acl_migration_tool.py`, which also accepts `-l/--log-dir` (default `logs`) and `--db` (DB path).

### `manage_db.sh` (migration state DB)

```bash
./manage_db.sh stats     # migration statistics
./manage_db.sh reset     # clear migration records
./manage_db.sh backup    # back up the SQLite DB
./manage_db.sh restore   # restore from backup
```

### Helper scripts in `app/`

| Script | Purpose |
|---|---|
| `acl_migration_tool.py` | core migration engine (called by `acl_migration.sh`) |
| `diagnose_acl.py` | inspect/compare the ACL of a source and destination path |
| `test_single_acl.py` | test ACL conversion on a single file |
| `test_permissions.py` | permission verification helper |
| `setup_random_acl.py` | generate random POSIX ACLs on a test tree |

`setup_acl.sh` (repo root) prepares a test environment.

> Note: the Chinese README also mentions `debug_ownership.py` and `fix_ownership.sh`. Those two files are **not present** in this repository; use `app/diagnose_acl.py` and `--debug` instead.

## Usage scenarios

**1. Single file**

```bash
# ACL only
./acl_migration.sh -s /mnt/lustre/backup/origin/file.txt -d /mnt/netapp/vol0/dest/file.txt

# Ownership + ACL, with NFSv4 domain
sudo ./acl_migration.sh -s /mnt/lustre/backup/origin/file.txt -d /mnt/netapp/vol0/dest/file.txt \
  --ownership --domain example.com
```

**2. Directory tree (recommended form)**

```bash
sudo ./acl_migration.sh -s /mnt/lustre/data -d /mnt/netapp/data -w 8 --ownership --incremental --debug
```

**3. Large data sets**

```bash
# Background run
sudo ./acl_migration.sh -s /mnt/lustre/bigdata -d /mnt/netapp/bigdata -w 16 --ownership --incremental --background
tail -f logs/acl_migration_*.log

# Process in batches
for dir in batch1 batch2 batch3; do
  sudo ./acl_migration.sh -s /mnt/lustre/data/$dir -d /mnt/netapp/data/$dir -w 8 --ownership --incremental
done
```

**4. Periodic incremental sync (cron)**

```bash
0 2 * * * /opt/acl/ACL_migration/acl_migration.sh -s /mnt/lustre/data -d /mnt/netapp/data --ownership --incremental --background
```

**5. Directories first, then files**

```bash
# Phase 1 – directory ACLs only (fast)
sudo ./acl_migration.sh -s /mnt/lustre/data -d /mnt/netapp/data --folderonly --ownership --incremental
# Phase 2 – everything else
sudo ./acl_migration.sh -s /mnt/lustre/data -d /mnt/netapp/data --ownership --incremental
```

Example from the original author's test environment (100 directories + 10,000 files):

| Mode | Items processed | Time |
|---|---|---|
| normal | 10,100 | 45 min |
| `--folderonly` | 100 | 2 min |

**6. Recover from an interruption**

```bash
./manage_db.sh stats                                                         # where did it stop?
sudo ./acl_migration.sh -s /mnt/lustre/data -d /mnt/netapp/data --ownership --incremental   # resume
# or start over
./manage_db.sh reset && sudo ./acl_migration.sh -s /mnt/lustre/data -d /mnt/netapp/data --ownership
```

## End-to-end procedure

1. **Prepare**
   ```bash
   nfs4_setfacl --help; getfacl --help; python3 --version
   mount | grep -E "(lustre|nfs)"          # destination must be mounted as NFSv4 (nfs4)
   ```
2. **Copy data (optional, if not done yet)**
   ```bash
   rsync -avP --numeric-ids /mnt/lustre/data/ /mnt/netapp/data/
   ```
3. **Test on one file, then run the batch**
   ```bash
   sudo ./acl_migration.sh -s /mnt/lustre/data/test.txt -d /mnt/netapp/data/test.txt --ownership --debug
   sudo ./acl_migration.sh -s /mnt/lustre/data -d /mnt/netapp/data -w 8 --ownership --incremental --debug
   ```
4. **Verify**
   ```bash
   ls -la /mnt/netapp/data/
   nfs4_getfacl /mnt/netapp/data/sample_file
   ./manage_db.sh stats
   ```

## Permission mapping

| POSIX ACL | NFSv4 ACE | Note |
|---|---|---|
| `user:john:rwx` | `A::john:rwx` | named user |
| `group:dev:rw-` | `A:g:dev:rw` | named group (`g` flag) |
| `user:bob:r--` | `A::bob:r` | read-only |

Owner / group / other are expressed with the NFSv4 special principals `OWNER@`, `GROUP@`, `EVERYONE@`.

**Domain suffix** – with `--domain example.com`, `user:john:rwx` becomes `A::john@example.com:rwx`.
The domain must match the NFSv4 ID-mapping domain used by the client and the ONTAP SVM, otherwise principals map to `nobody`.

## Tuning

- **Workers**: start around `nproc × 2`, e.g. `-w 16`; the bottleneck is usually metadata round-trips to the NFS server rather than client CPU.
- **`--folderonly`** when files vastly outnumber directories and only directory permissions matter (e.g. inheritance is set at directory level).
- **Batch by top-level directory** for very large trees:
  ```bash
  find /mnt/lustre/data -mindepth 1 -maxdepth 1 -type d | while read dir; do
    ./acl_migration.sh -s "$dir" -d "/mnt/netapp/data/$(basename "$dir")" -w 8
  done
  ```

## Option details

- **`--ownership`** – needs root; the users/groups must already exist (or be resolvable via LDAP/AD) on the destination side.
- **`--incremental`** – uses the SQLite DB (`logs/acl_migration.db`) and file mtime to skip completed items.
- **`--folderonly`** – file ACLs are *not* migrated; the destination directory tree must already exist; combine with `--incremental` and `--debug` as needed.
- **`--domain`** – see *Permission mapping* above.

## Troubleshooting

```bash
sudo ./acl_migration.sh -s /src -d /dest --ownership     # permission denied → run as root
id username; getent group groupname                      # user/group missing on destination
sudo useradd username; sudo groupadd groupname
mount | grep nfs4                                        # destination must be NFSv4, not NFSv3
./acl_migration.sh -s /src -d /dest --debug              # verbose
python3 app/diagnose_acl.py <source> <dest>              # compare one path
```

Log analysis (log messages are in Chinese: 成功 = success, 失败 = failed, 跳过 = skipped):

```bash
grep ERROR logs/acl_migration_*.log
grep "成功:" logs/acl_migration_*.log | wc -l
grep "失败:" logs/acl_migration_*.log
tail -f logs/acl_migration_*.log | grep -E "(成功|失败|跳过)"
```

## Best practices

- Before: back up, test on a small subset, confirm UID/GID and user/group name mapping, confirm the volume security style and NFSv4 ACL support on the SVM.
- During: use `--incremental`, enable `--debug`, size `-w` sensibly, watch NFS server load.
- After: spot-check permissions with `nfs4_getfacl`, test real application access, review DB stats, keep the logs.

## Layout

```
ACL_migration/
├── acl_migration.sh          # main entry point
├── manage_db.sh              # migration-state DB management
├── setup_acl.sh              # test environment setup
├── app/
│   ├── acl_migration_tool.py # core engine
│   ├── diagnose_acl.py       # ACL diagnostics
│   ├── test_single_acl.py    # single-file test
│   ├── test_permissions.py   # permission checks
│   └── setup_random_acl.py   # random test ACLs
├── logs/                     # created at runtime: *.log and acl_migration.db (git-ignored)
├── README.md                 # Chinese
└── README_EN.md              # this file
```

## Origin

Migrated from `github.com/tzhu0704/ACL_migration` with commit history preserved.

## License

The original README states MIT; no LICENSE file was included in the original repository.
