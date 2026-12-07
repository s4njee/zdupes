<div align="center">

# zdupes

**Find duplicate files on ZFS without reading them, using the checksums ZFS already stores.**

[![CI](https://github.com/s4njee/zdupes/actions/workflows/ci.yml/badge.svg)](https://github.com/s4njee/zdupes/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![OpenZFS](https://img.shields.io/badge/OpenZFS-2.2%2B-2a6db0)
![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

</div>

---

Every block ZFS writes carries a 256-bit checksum in its block pointer. ZFS computes it at write time and keeps it for the life of the block, so every file on a pool already has its content fingerprinted. `zdupes` reads those fingerprints with `zdb` and groups files whose block-checksum lists match. It reads about **0.1 % of the data** (the metadata) instead of all of it, then byte-verifies only the real candidates.

It can also **reclaim the space** by replacing each confirmed duplicate with a [block clone](#reclaiming-space-with-block-cloning) of the first copy. Every path, permission and timestamp stays the same, and the copies share their blocks on disk.

<sub>A real run on a 227 GiB ebook dataset (1 MiB records, zstd-19, fletcher4) on an 87 TB RAIDZ2 pool. Paths shortened, 65 groups omitted:</sub>

```console
$ sudo zdupes -j 8 /mnt/raid6/ebooks
2 x 540.7 MiB  reclaimable 452.5 MiB  [verified]
  /mnt/raid6/ebooks/Uploads/organic-chemistry.pdf
  /mnt/raid6/ebooks/textbooks/organic-chemistry.pdf

2 x 2.3 MiB  reclaimable 2.3 MiB  [verified]
  /mnt/raid6/ebooks/songbooks/part-4/0400 - Preludes.pdf
  /mnt/raid6/ebooks/sheet-music/Preludes for Piano.pdf
...

67 duplicate groups, 467.4 MiB reclaimable (physical, before parity)
scanned 23959 files; 3432 same-size candidates; zdb read 3432 objects in 149.5s; 3288 rejected by checksums alone; 1.1 GiB read to verify
```

## Contents

- [Why](#why)
- [How it works](#how-it-works)
  - [The block pointer is a content hash](#the-block-pointer-is-a-content-hash)
  - [Reading it with zdb](#reading-it-with-zdb)
  - [The pipeline](#the-pipeline)
  - [When checksums can't be compared](#when-checksums-cant-be-compared)
- [zdupes vs fdupes](#zdupes-vs-fdupes)
- [Installation](#installation)
- [Usage](#usage)
- [Reclaiming space with block cloning](#reclaiming-space-with-block-cloning)
- [Safety](#safety)
- [Limitations](#limitations)
- [Testing](#testing)
- [Roadmap](#roadmap)
- [License](#license)

## Why

Conventional duplicate finders (fdupes, jdupes, rmlint, fclones, czkawka) work on any filesystem, so they have to read file contents to hash them. On a large pool of big files that is slow. A 60 TB array of spinning disks reading sequentially at ~1.5 GB/s needs about **11 hours** to hash everything once. In practice it takes longer, because the hashing reads compete with the pool's normal workload.

A ZFS pool has already done that hashing. Each time a block was written, ZFS checksummed it so it could detect corruption on later reads and repair it from redundancy. Those checksums sit in the block pointers. For a file written with the default 128 KiB recordsize, its block pointers total about 1/1000th of its size. Reading them is a metadata walk rather than a data scan.

## How it works

### The block pointer is a content hash

ZFS stores everything as a tree of blocks. A file (a *dnode*) points to its data blocks either directly or through levels of *indirect* blocks. Each pointer is a 128-byte `blkptr_t`:

```
┌───────────────────────────── blkptr_t (128 bytes) ──────────────────────────────┐
│ DVA[0..2]   up to 3 disk addresses (vdev : offset : allocated size)            │
│ lsize       logical size (bytes the application sees)                          │
│ psize       physical size (after compression)                                  │
│ comp        compression algorithm         cksum   checksum algorithm           │
│ birth txg   transaction group the block was written in                         │
│ checksum    256 bits computed over the physical (stored) bytes                 │
└─────────────────────────────────────────────────────────────────────────────────┘
```

The checksum lives in the *parent's* pointer, not next to the data. That is what makes ZFS a Merkle tree. It is also why the checksum can be read without touching the data block.

Two consequences matter for deduplication:

1. **Identical content gives identical checksums**, as long as the data was cut into blocks the same way and stored the same way: same `recordsize`, same compression algorithm, same checksum algorithm. A file is then a deterministic list of `(lsize, psize, checksum)` tuples. Two files with the same list are duplicate candidates.
2. **The checksum is over the *physical* block.** It is computed after compression (and encryption). The same file stored under `compression=zstd` in one dataset and `lz4` in another has different checksums. zdupes detects this case and falls back to a content compare (see [below](#when-checksums-cant-be-compared)).

### Reading it with zdb

`zdb` is the ZFS debugger. With five `d`s it dumps an object's dnode, its ZPL attributes and its full block-pointer list (abridged):

```console
$ sudo zdb -ddddd tank/ebooks 4211
    Object  lvl   iblk   dblk  dsize  dnsize  lsize   %full  type
      4211    2   128K   128K  3.05M     512  3.25M  100.00  ZFS plain file
        ...
        path    /library/Collected Works.pdf
        size    3405712
        links   1
Indirect blocks:
               0 L1  0:2a9c41e000:3000 20000L/1000P F=26 B=1180311/1180311 cksum=...
               0  L0 0:2a9c3b2000:1e000 20000L/1c600P F=1 B=1180311/1180311 cksum=1a2f...:...:...:...
           20000  L0 0:2a9c3d0000:1f800 20000L/1e200P F=1 B=1180311/1180311 cksum=9c04...:...:...:...
           ...
```

zdupes reads only the `L0` (data) lines and takes three things from each:

| Field | Used for |
|---|---|
| `20000L/1c600P` | logical and physical size, part of the signature and the reclaimable-space estimate |
| `cksum=w0:w1:w2:w3` | the 256-bit checksum, the core of the signature |
| `0:2a9c3b2000:1e000` | the DVAs: if two files have *identical* DVAs, they already share storage (they are clones) |

Holes (`0:0:0 20000L B=…`) become a fixed marker in the signature. Embedded blocks, small files whose data is stored inside the block pointer itself (`EMBEDDED et=0 …`), have no checksum and are sent to the content compare.

On ZFS a file's inode number (`st_ino`) *is* its object number, and the dataset is found by matching `st_dev` against `/proc/self/mountinfo`. So zdupes can go from a `stat()` straight to `zdb <dataset> <object>` with no lookup table. `zdb` accepts many object numbers per call, so objects are fetched in batches of 256 per dataset, with several `zdb` processes running in parallel.

### The pipeline

```mermaid
flowchart LR
    A["walk + stat<br/><sub>size, inode, dataset</sub>"] --> B{"same size<br/>as another file?"}
    B -- no --> X1(("unique"))
    B -- yes --> C["zdb -ddddd<br/><sub>batched per dataset</sub>"]
    C --> D{"identical<br/>block-checksum list?"}
    D -- no --> X2(("unique<br/><sub>0 data bytes read</sub>"))
    D -- yes --> E{"cryptographic checksum<br/>and --trust-checksums?"}
    E -- yes --> G["duplicate group"]
    E -- no --> F["lockstep byte compare<br/><sub>every copy read once</sub>"]
    F --> G
    C -. "stale / embedded /<br/>different layout" .-> F
    G --> H["report<br/>or --clone"]
```

1. **Walk and size.** `os.scandir` + `lstat`. Symlinks, `.zfs` snapshot directories, non-ZFS mounts and extra hard links to an inode already seen are skipped. Files with a unique size can't have a duplicate and drop out immediately, as in every dupe finder.
2. **Fetch block pointers.** Same-size candidates are looked up with `zdb`, read-only, batched per dataset.
3. **Signature match.** The signature is the ordered list of `(lsize, psize, checksum)` for every L0 block. Files whose signature is unique are dismissed **without reading a single data byte**. On the ebook dataset in the [measurement below](#measured-on-a-real-pool) this dismissed 3,288 of 3,432 same-size candidates (96 %), and every group that survived turned out to be a true duplicate.
4. **Verify.** The remaining groups are confirmed by opening every member at once and comparing them in 8 MiB chunks in lockstep. Members that diverge split off into their own subgroups. Each copy is read exactly **once**, and a non-match is detected at the first differing chunk.
5. **Report or clone.**

### When checksums can't be compared

The signature is a shortcut, never the only way to find a duplicate. zdupes sends a file to the **content-only** path (a plain lockstep compare against its same-size peers) whenever the metadata is unusable:

| Situation | Why the signature doesn't work |
|---|---|
| Written since the last transaction group sync | `zdb` reads the on-disk state, so the size it reports differs from `stat()` |
| Small file with an embedded block | the data is in the block pointer and has no checksum |
| Different `recordsize`, compression or checksum algorithm | the same bytes are blocked or stored differently |
| Object not found or not a plain file | raced with a delete or a rename |

Files whose block layout differs entirely (for example, copied between a `recordsize=1M` and a `recordsize=128K` dataset) get different signatures and are reported unique by the metadata pass. To catch those, scan each dataset on its own and compare across datasets with a content-based tool, or see the [roadmap](#roadmap).

## zdupes vs fdupes

[fdupes](https://github.com/adrianlopezroche/fdupes) is the classic duplicate finder, and most others refine its approach. It compares sizes, then a hash of the first part of each file, then a full-file hash, then (by default) a byte-by-byte comparison. It is portable and correct, and on a ZFS pool it pays for work the pool has already done.

| Step | fdupes | zdupes |
|---|---|---|
| Group by size | ✓ | ✓ |
| Same size, different content | reads a prefix of every candidate; reads whole files if prefixes match (common for media containers and disk images) | reads **no data**: rejected by block-checksum mismatch |
| Same size, same content (true duplicate) | reads every copy **twice**: full hash, then byte compare (`-Q` skips the compare) | reads every copy **once** (lockstep compare); **zero** times with `--trust-checksums` on sha256/blake3/skein/edonr/sha512 datasets |
| Already-shared copies | reported as reclaimable | detected from identical DVAs and reported as **0 B reclaimable** |
| Reclaim | delete (`-d`) or hard link (jdupes `-L`) | delete is left to you, or **block clone** (`--clone`): separate files, shared blocks |
| Works on | any filesystem | ZFS only (OpenZFS with `zdb`, root) |

### How much I/O that saves

Take *N* same-size candidate files of total size *S*, of which a fraction *d* is truly duplicated:

| | Bytes read from the pool |
|---|---|
| fdupes (default) | `≈ prefix × N + S × d × 2` (+ the whole of any non-duplicates sharing a prefix) |
| fdupes `-Q` | `≈ prefix × N + S × d` |
| zdupes | `≈ S / 1000 (metadata) + S × d` |
| zdupes `--trust-checksums` | `≈ S / 1000` |

On the **duplicate** side, zdupes reads half as much as fdupes's default, and nothing at all when the checksum is cryptographic and you choose to trust it. On the **non-duplicate** side the outcome depends on the data. If same-size files differ in their first few KB, fdupes's prefix hash rejects them almost as cheaply as zdupes's metadata. If they share long identical headers (video containers from the same encoder, disk and VM images, padded archives, re-tagged audio), fdupes ends up hashing them in full, while zdupes still rejects them from metadata.

### Measured on a real pool

Two datasets on an 87 TB, 16-disk RAIDZ2 pool of hard drives running OpenZFS 2.4.4, both `recordsize=1M`, zstd, `checksum=fletcher4`. Nothing was cloned.

**`tank/ebooks`:** 227 GiB, 23,959 files, mostly PDFs. The fdupes column replays fdupes's algorithm (4 KiB prefix MD5 → full MD5 → byte compare) over the same files and counts the bytes read. It counts the byte compare as one read of each file, which flatters fdupes slightly.

| | fdupes algorithm | zdupes |
|---|---|---|
| Same-size candidates | 3,432 (37.5 GiB) | 3,432 (37.5 GiB) |
| Rejected without a full read | 3,280 by 4 KiB prefix | 3,288 by block checksums |
| Data read | **2.40 GiB** (13 MiB prefixes + 1.30 GiB hashing + 1.09 GiB compare) | **1.09 GiB** (compare only) + block-pointer metadata |
| Duplicate groups found | 67 (142 files) | 67 (142 files) |
| `zdb` time | — | 150 s (14 calls, 8 in parallel) |

**`tank/movies`:** 21 TiB, 2,176 files, mostly MKVs and fixed-size RAR volumes. This is the real fdupes 2.4.0 (`fdupes -r`), run first so neither tool benefited from the other's cache.

| | fdupes 2.4.0 | zdupes |
|---|---|---|
| Same-size candidates | 283 (57.7 GiB) | 283 (57.7 GiB) |
| Rejected without a full read | all non-empty files, by prefix | 280 by block checksums, 3 small files by a 160-byte compare |
| Data read | **~0.48 GiB** (kernel `read_bytes`; fdupes reads via `mmap`) | **160 bytes** + block-pointer metadata |
| Duplicate groups found | 1: 142 empty files | none (empty files are skipped by default) |
| Wall time | 122 s | 148 s (97 s of it in 2 `zdb` calls) |

zdupes read **55 % less data on ebooks and essentially none on movies**, and found exactly the same duplicates. Neither dataset is a showcase for it, though. PDFs and RAR volumes almost never share their first 4 KiB (a RAR volume's header carries its volume number), so fdupes's prefix hash already does nearly everything the checksum signature does, for a few hundred MiB of reads.

The cost that decides the race is **`zdb` itself**. Every invocation opens the pool in userspace with a cold cache, and on this pool a call took **roughly 75–100 s** whether it covered 27 objects or 256. That fixed cost is larger than the reads it saves on both datasets, so on files like these fdupes is the faster choice. zdupes pays off when the reads it avoids are large: big files whose prefixes collide (raw camera footage, disk and VM images, backups of the same tree), many true duplicates on a cryptographic-checksum dataset with `--trust-checksums`, or pools where the disks are busy serving other work and every GB of read hurts.

### Where fdupes (and friends) win

- **Anything that isn't ZFS**, and ZFS without root.
- **Cross-layout duplicates.** A file copied between datasets with different `recordsize` or compression is invisible to a signature match but trivial for a content hash.
- **Small files with distinctive headers.** Documents, images and source trees rarely share a 4 KiB prefix, so a prefix hash rejects them almost for free. There, `zdb`'s fixed start-up cost (75–100 s per call on a 16-disk pool) is slower than just reading. See the [measurement](#measured-on-a-real-pool).
- **Ecosystem.** Interactive deletion, similarity matching for images and audio (czkawka), rich filtering (rmlint), cross-platform builds (fclones).

### The broader field

| Tool | Narrowing strategy | Verification | Reclaim options |
|---|---|---|---|
| fdupes | size → partial hash → full hash | byte compare | delete, hard link |
| jdupes | size → partial hash → full hash (fast non-cryptographic hash) | optional byte compare | delete, hard link, symlink, `FIDEDUPERANGE` |
| rmlint | size → progressive incremental hashing | optional `--paranoid` | shell script: delete, link, `--dedupe` reflink |
| fclones | size → prefix/suffix hash → full hash, highly parallel | hash | delete, link, reflink |
| czkawka | size → partial hash → full hash (BLAKE3 by default) | hash | delete, link |
| ZFS `dedup=on` | inline, every write, via the dedup table | checksum (+ optional `verify`) | automatic, but costs DDT RAM and I/O forever |
| **zdupes** | size → **ZFS block checksums** (no data read) | lockstep byte compare, or trust a crypto checksum | report, **`FICLONE` block clone** |

zdupes is the offline counterpart to ZFS's own deduplication. It finds the duplicates after the fact from the same checksums the dedup table would use, then shares them through the **Block Reference Table** (block cloning), which only tracks blocks that are actually shared. It doesn't keep a dedup-table entry for every block in the dataset.

## Installation

zdupes is a single file with no dependencies beyond Python 3.10+ and the OpenZFS userland (`zdb`).

```bash
pipx install git+https://github.com/s4njee/zdupes
```

or just copy the script:

```bash
curl -O https://raw.githubusercontent.com/s4njee/zdupes/main/zdupes.py && chmod +x zdupes.py
```

`zdb` needs root to open the pool. Either run zdupes itself under `sudo`, or run it as yourself and let it call `zdb` through sudo:

```bash
zdupes --zdb 'sudo zdb' ~/data
```

## Usage

```
zdupes [options] PATH [PATH ...]
```

| Option | Default | Description |
|---|---|---|
| `--min-size BYTES` | `1` | ignore files smaller than this |
| `-x`, `--one-file-system` | off | don't descend into child datasets |
| `--trust-checksums` | off | skip byte verification where the dataset checksum is cryptographic (`sha256`, `sha512`, `skein`, `edonr`, `blake3`) |
| `--json` | | machine-readable output (groups + scan statistics) |
| `--fdupes` | | fdupes-compatible output (blank-line-separated groups), for piping into existing tooling |
| `--clone` | off | replace verified duplicates with block clones of the first file in each group |
| `-n`, `--dry-run` | off | with `--clone`, show what would be cloned |
| `--zdb CMD` | `zdb` | the zdb command, e.g. `'sudo zdb'` |
| `--batch N` | `256` | objects per zdb invocation |
| `-j`, `--jobs N` | `4` | parallel zdb invocations |
| `-q`, `--quiet` | off | no progress on stderr |

Examples:

```bash
# Report duplicates in two datasets
sudo zdupes /mnt/raid6/music /mnt/raid6/backup

# Only big files, as JSON
sudo zdupes --min-size 100M --json /mnt/raid6 > dupes.json

# Hand the groups to another tool
sudo zdupes --fdupes /mnt/raid6/comics | my-review-script

# Preview, then reclaim space with block clones
sudo zdupes --clone --dry-run /mnt/raid6/ebooks
sudo zdupes --clone /mnt/raid6/ebooks
```

Each group is tagged with how it was confirmed:

| Tag | Meaning |
|---|---|
| `verified` | block checksums matched **and** the bytes were compared |
| `trusted` | block checksums matched on a cryptographic-checksum dataset with `--trust-checksums` |
| `content-only` | metadata unusable (see [above](#when-checksums-cant-be-compared)), confirmed by byte compare alone |
| `N already cloned` | N of the copies already share the first file's blocks, so they aren't counted as reclaimable |

*Reclaimable* is the **physical** (compressed) size of the redundant copies, before RAIDZ parity and padding. The space actually freed on a RAIDZ pool is larger.

## Reclaiming space with block cloning

OpenZFS 2.2 added **block cloning**: a new file can point at another file's existing blocks, with a reference count in the Block Reference Table (BRT), and no data is copied. zdupes uses it to deduplicate without changing what anyone sees:

1. `FICLONE` the first file of the group into a temporary file next to the duplicate (`.name.zdupes-PID`).
2. Copy the duplicate's owner, mode, extended attributes and timestamps onto the temporary file.
3. Re-check that both files are unchanged since verification (size, mtime, ctime).
4. `rename()` the temporary file over the duplicate. This is atomic: readers see either the old file or the clone, never a partial one.

Afterwards each path is still an independent file. Writing to one triggers copy-on-write for just the blocks touched, unlike a hard link, where an edit through one name changes "both" files.

It needs the `block_cloning` pool feature, the `zfs_bclone_enabled` module parameter set to 1, and both files in the **same dataset**. The Linux VFS refuses `FICLONE` across superblocks, and each ZFS dataset is its own superblock. zdupes skips cross-dataset groups when cloning.

```bash
zpool get feature@block_cloning tank
cat /sys/module/zfs/parameters/zfs_bclone_enabled
zpool get bcloneused,bclonesaved,bcloneratio tank   # after cloning
```

> [!NOTE]
> **Snapshots keep the old blocks.** If a duplicate's blocks are also referenced by a snapshot, cloning over it frees nothing until that snapshot is destroyed. The report shows what *will* be reclaimed once snapshots holding the old copies expire.

## Safety

zdupes is built so that a parsing mistake or a race can only cost speed. It can never produce a false duplicate.

- **The checksum match is only a candidate filter.** The default `fletcher4` checksum is fast, not cryptographic: an adversary can construct collisions. So by default every group is confirmed by an actual byte compare. `--trust-checksums` is honoured only on datasets whose checksum property is cryptographic, and it's checked per file.
- **zdb sees committed state.** Data written in the current transaction group isn't on disk yet. Any size mismatch between `zdb` and `stat()` sends the file to the content compare. Files are rechecked (size, mtime, ctime) after verification and again immediately before cloning.
- **zdb is read-only.** zdupes only runs `zdb -ddddd`. It never writes to the pool except through `--clone`, which goes through the normal kernel VFS.
- **Cloning skips** files with multiple hard links (rewriting one would split the link set), groups spanning datasets, and copies that already share the keeper's blocks.
- **Nothing is ever deleted.** zdupes has no delete mode. The `--fdupes` and `--json` outputs exist so you can feed a tool you trust for that.

## Limitations

- **ZFS on Linux only** for now: discovery uses `/proc/self/mountinfo` and cloning uses the Linux `FICLONE` ioctl. FreeBSD support needs a different mount lookup and `copy_file_range`-based cloning.
- **`zdb`'s output is not a stable interface.** zdupes parses the human-readable dump. It is written against OpenZFS 2.4's layout, and any line it can't parse makes that file fall back to the content compare rather than produce a wrong match.
- **`zdb` is slow to start.** Each invocation opens the pool in userspace with its own cold cache, then reads every candidate's dnode and indirect blocks from disk. On a 16-disk RAIDZ2 of hard drives each call took 75–100 s, mostly fixed overhead. zdupes is therefore best on scans where the data reads it avoids cost more than a few minutes.
- **Encrypted datasets.** Checksums are over ciphertext, which depends on per-block keys and IVs, so identical files rarely share signatures. They take the content-only path.
- **Whole-file duplicates only.** Files that share most but not all blocks (an edited video, an appended log) are not reported, even though their block lists say so. See the roadmap.

## Testing

The tests don't need a ZFS pool. `tests/fake_zdb.py` emulates `zdb -ddddd`'s exact output format for an ordinary directory. It hashes each record with SHA-256 and emits holes and embedded blocks like the real thing, with switches for colliding checksums (to prove verification catches them) and shared DVAs (to exercise already-cloned detection). The parser is also checked against a verbatim `zdb -ddddd` dump from OpenZFS 2.4.4 in [`tests/data/`](tests/data/).

```bash
python3 -m unittest discover -s tests -v
```

The `FICLONE` round-trip test runs only when the test directory is on a filesystem that supports cloning. Point `ZDUPES_TEST_DIR` at a ZFS dataset (or btrfs/XFS) to include it.

## Roadmap

- **Partial-file duplicates.** The block-checksum list already shows which blocks two files share. Report "these two 40 GB files are 97 % identical" and clone the shared ranges.
- **Cross-dataset reclaim.** Block cloning across datasets in the same pool works in the kernel (`zfs_clone_range`) but is blocked by the VFS. Revisit when OpenZFS exposes it.
- **`FIDEDUPERANGE`**, once OpenZFS implements it. It makes the kernel compare and share the blocks atomically, which is safer than clone-and-rename and needs no temporary file.
- **Cut the `zdb` start-up cost**: a single `zdb` call per dataset covering every object, or a small libzpool helper that opens the pool once and dumps block pointers directly, instead of parsing `zdb` text. On the measured pool this is the dominant cost.
- **FreeBSD support.**

## License

[MIT](LICENSE)
