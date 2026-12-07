#!/usr/bin/env python3
"""zdupes: find duplicate files on ZFS from block checksums ZFS already stores.

Instead of reading and hashing file contents, zdupes asks `zdb` for each
candidate file's block pointers. Every block pointer carries the checksum ZFS
computed when the block was written. Files of equal size whose block-checksum
lists are identical are duplicate candidates, found by reading metadata only
(roughly 0.1 % of the data at a 128K recordsize). Candidates are then confirmed
by a single streaming byte-for-byte comparison, unless the dataset uses a
cryptographic checksum and you pass --trust-checksums.

Optionally, confirmed duplicates in the same dataset are replaced with block
clones of one copy (FICLONE), so every path stays but the space is shared.

Requires OpenZFS with `zdb` (run as root). Stdlib only, Python 3.10+.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__version__ = "0.1.0"

CRYPTO_CHECKSUMS = {"sha256", "sha512", "skein", "edonr", "blake3"}
FICLONE = 0x40049409          # _IOW(0x94, 9, int)
CHUNK = 8 << 20               # verification read size


# --------------------------------------------------------------------------- data


@dataclass
class FileInfo:
    path: str
    dev: int
    ino: int
    size: int
    nlink: int
    mtime_ns: int
    ctime_ns: int
    dataset: str

    @property
    def key(self) -> Tuple[int, int]:
        return (self.dev, self.ino)

    def unchanged(self) -> bool:
        try:
            st = os.stat(self.path, follow_symlinks=False)
        except OSError:
            return False
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) == (
            self.dev, self.ino, self.size, self.mtime_ns, self.ctime_ns)


@dataclass
class Block:
    offset: int
    lsize: int
    psize: int
    cksum: str
    dvas: Tuple[str, ...]


@dataclass
class ObjectMeta:
    obj: int
    type: str = ""
    path: Optional[str] = None
    size: Optional[int] = None
    links: Optional[int] = None
    blocks: List[Block] = field(default_factory=list)
    embedded: int = 0
    holes: int = 0

    @property
    def is_plain_file(self) -> bool:
        return self.type.startswith("ZFS plain file")

    def signature(self) -> Optional[tuple]:
        """Block-checksum signature, or None when metadata can't decide (embedded data)."""
        if self.embedded:
            return None
        return tuple((b.offset, b.lsize, b.psize, b.cksum) for b in self.blocks)

    @property
    def dva_list(self) -> Tuple[Tuple[str, ...], ...]:
        return tuple(b.dvas for b in self.blocks)

    @property
    def physical_bytes(self) -> int:
        return sum(b.psize for b in self.blocks)


@dataclass
class Group:
    files: List[FileInfo]
    size: int
    method: str                       # "verified", "trusted", "content-only"
    physical_bytes: Optional[int] = None
    shared_with_first: List[str] = field(default_factory=list)

    @property
    def reclaimable(self) -> int:
        per_copy = self.physical_bytes if self.physical_bytes is not None else self.size
        return per_copy * max(0, len(self.files) - 1 - len(self.shared_with_first))


@dataclass
class Stats:
    files_scanned: int = 0
    non_zfs_skipped: int = 0
    size_groups: int = 0
    candidate_files: int = 0
    zdb_objects: int = 0
    zdb_seconds: float = 0.0
    metadata_rejected: int = 0
    stale_or_embedded: int = 0
    bytes_read_verifying: int = 0
    verify_seconds: float = 0.0


# --------------------------------------------------------------------------- mounts / walk


def zfs_mounts(mountinfo: str = "/proc/self/mountinfo") -> Dict[int, Tuple[str, str]]:
    """Map st_dev -> (dataset, mountpoint) for mounted ZFS datasets."""
    out: Dict[int, Tuple[str, str]] = {}
    with open(mountinfo) as f:
        for line in f:
            left, _, right = line.partition(" - ")
            parts, rparts = left.split(), right.split()
            if len(rparts) < 2 or rparts[0] != "zfs":
                continue
            major, minor = (int(x) for x in parts[2].split(":"))
            mountpoint = parts[4].replace("\\040", " ")
            out[os.makedev(major, minor)] = (rparts[1], mountpoint)
    return out


def mount_resolver() -> Callable[[os.stat_result], Optional[str]]:
    mounts = zfs_mounts()
    return lambda st: mounts.get(st.st_dev, (None, None))[0]


def walk(paths: Sequence[str], resolver: Callable[[os.stat_result], Optional[str]],
         min_size: int, stats: Stats, one_file_system: bool = False) -> List[FileInfo]:
    seen: set = set()
    files: List[FileInfo] = []

    def add(path: str, st: os.stat_result) -> None:
        if not stat.S_ISREG(st.st_mode) or st.st_size < min_size:
            return
        stats.files_scanned += 1
        ds = resolver(st)
        if ds is None:
            stats.non_zfs_skipped += 1
            return
        if (st.st_dev, st.st_ino) in seen:   # same inode reached twice (hard link / overlap)
            return
        seen.add((st.st_dev, st.st_ino))
        files.append(FileInfo(path, st.st_dev, st.st_ino, st.st_size, st.st_nlink,
                              st.st_mtime_ns, st.st_ctime_ns, ds))

    for root in paths:
        st = os.stat(root, follow_symlinks=False)
        if not stat.S_ISDIR(st.st_mode):
            add(os.path.abspath(root), st)
            continue
        root_dev = st.st_dev
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames if d != ".zfs"]
            if one_file_system:
                dirnames[:] = [d for d in dirnames
                               if os.stat(os.path.join(dirpath, d), follow_symlinks=False).st_dev == root_dev]
            for name in filenames:
                p = os.path.join(dirpath, name)
                try:
                    add(os.path.abspath(p), os.stat(p, follow_symlinks=False))
                except OSError:
                    continue
    return files


# --------------------------------------------------------------------------- zdb parsing

OBJ_HEADER = re.compile(r"^\s*Object\s+lvl\s+iblk\s+dblk")
OBJ_ROW = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(.+?)\s*$")
BP_LINE = re.compile(r"^\s*([0-9a-f]+)\s+L([0-9a-f]+)\s+(\S.*)$")
DVA = re.compile(r"^\d+:[0-9a-f]+:[0-9a-f]+G?$")
SIZES = re.compile(r"^([0-9a-f]+)L(?:/([0-9a-f]+)P)?$")


def parse_zdb(text: str) -> Dict[int, ObjectMeta]:
    """Parse `zdb -ddddd <dataset> <obj>...` output into per-object block lists.

    Format reference: OpenZFS cmd/zdb/zdb.c, dump_object(), dump_znode(),
    print_indirect() and snprintf_blkptr_compact().
    """
    objects: Dict[int, ObjectMeta] = {}
    cur: Optional[ObjectMeta] = None
    expect_row = in_indirect = False
    for line in text.splitlines():
        if OBJ_HEADER.match(line):
            expect_row, in_indirect = True, False
            continue
        if expect_row:
            m = OBJ_ROW.match(line)
            if m:
                cur = ObjectMeta(obj=int(m.group(1)), type=m.group(9))
                objects[cur.obj] = cur
            expect_row = False
            continue
        if cur is None:
            continue
        if line.startswith("Indirect blocks:"):
            in_indirect = True
            continue
        if in_indirect:
            if not line.strip():
                in_indirect = False
                continue
            m = BP_LINE.match(line)
            if not m or int(m.group(2), 16) != 0:
                continue
            tokens = m.group(3).split()
            if tokens[0] == "EMBEDDED":
                cur.embedded += 1
                continue
            i = 0
            while i < len(tokens) and DVA.match(tokens[i]):
                i += 1
            if i >= len(tokens):
                continue
            sm = SIZES.match(tokens[i])
            if not sm:
                continue
            if sm.group(2) is None:            # hole: "<dva> <lsize>L B=<birth>"
                cur.holes += 1
                continue
            ck = next((t[6:] for t in tokens[i + 1:] if t.startswith("cksum=")), None)
            if ck is None:
                continue
            cur.blocks.append(Block(int(m.group(1), 16), int(sm.group(1), 16),
                                    int(sm.group(2), 16), ck, tuple(tokens[:i])))
            continue
        if line.startswith("\t") and "\t" in line[1:]:
            key, _, val = line[1:].partition("\t")
            val = val.strip()
            if key == "path":
                cur.path = val
            elif key == "size" and val.isdigit():
                cur.size = int(val)
            elif key == "links" and val.isdigit():
                cur.links = int(val)
    for o in objects.values():
        o.blocks.sort(key=lambda b: b.offset)
    return objects


def run_zdb(zdb_cmd: Sequence[str], dataset: str, objs: Sequence[int], timeout: float) -> str:
    cmd = list(zdb_cmd) + ["-ddddd", dataset] + [str(o) for o in objs]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0 and not p.stdout:
        raise RuntimeError(f"{' '.join(cmd[:3])} ... failed ({p.returncode}): {p.stderr.strip()[:500]}")
    return p.stdout


def fetch_metadata(zdb_cmd: Sequence[str], files: Sequence[FileInfo], batch: int, jobs: int,
                   timeout: float, stats: Stats, progress: bool) -> Dict[Tuple[str, int], ObjectMeta]:
    by_ds: Dict[str, List[int]] = defaultdict(list)
    for f in files:
        by_ds[f.dataset].append(f.ino)
    tasks = [(ds, objs[i:i + batch]) for ds, objs in by_ds.items() for i in range(0, len(objs), batch)]
    out: Dict[Tuple[str, int], ObjectMeta] = {}
    t0 = time.monotonic()
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for (ds, objs), text in zip(tasks, pool.map(lambda t: run_zdb(zdb_cmd, t[0], t[1], timeout), tasks)):
            for obj, meta in parse_zdb(text).items():
                out[(ds, obj)] = meta
            done += len(objs)
            if progress:
                print(f"\r  zdb metadata: {done}/{len(files)} objects", end="", file=sys.stderr, flush=True)
    if progress and tasks:
        print(file=sys.stderr)
    stats.zdb_objects += len(files)
    stats.zdb_seconds += time.monotonic() - t0
    return out


# --------------------------------------------------------------------------- verification


def split_identical(files: Sequence[FileInfo], stats: Stats) -> List[List[FileInfo]]:
    """Stream all files in lockstep; return groups (>=2) with byte-identical content."""
    handles = {}
    try:
        for f in files:
            try:
                handles[f.key] = open(f.path, "rb", buffering=0)
            except OSError:
                pass
        groups = [[f for f in files if f.key in handles]]
        while groups:
            next_groups, finished = [], True
            for g in groups:
                buckets: Dict[bytes, List[FileInfo]] = {}
                for f in g:
                    data = handles[f.key].read(CHUNK)
                    stats.bytes_read_verifying += len(data)
                    buckets.setdefault(data, []).append(f)
                for data, members in buckets.items():
                    if len(members) < 2:
                        continue
                    if data:
                        finished = False
                        next_groups.append(members)
                    else:
                        next_groups.append(members)   # all at EOF together: identical
            if finished:
                return [g for g in next_groups if len(g) >= 2]
            groups = next_groups
        return []
    finally:
        for h in handles.values():
            h.close()


# --------------------------------------------------------------------------- pipeline


def dataset_checksum(dataset: str) -> str:
    try:
        p = subprocess.run(["zfs", "get", "-H", "-o", "value", "checksum", dataset],
                           capture_output=True, text=True, timeout=30)
        return p.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def find_duplicates(paths: Sequence[str], zdb_cmd: Sequence[str], *, resolver=None, min_size: int = 1,
                    batch: int = 256, jobs: int = 4, timeout: float = 3600, trust_checksums: bool = False,
                    checksum_of: Callable[[str], str] = dataset_checksum, one_file_system: bool = False,
                    progress: bool = False, stats: Optional[Stats] = None) -> Tuple[List[Group], Stats]:
    stats = stats or Stats()
    resolver = resolver or mount_resolver()
    files = walk(paths, resolver, min_size, stats, one_file_system)

    by_size: Dict[int, List[FileInfo]] = defaultdict(list)
    for f in files:
        by_size[f.size].append(f)
    size_groups = [g for g in by_size.values() if len(g) >= 2]
    stats.size_groups = len(size_groups)
    candidates = [f for g in size_groups for f in g]
    stats.candidate_files = len(candidates)
    if progress:
        print(f"  {stats.files_scanned} files, {len(size_groups)} size groups, "
              f"{len(candidates)} candidates", file=sys.stderr)

    meta = fetch_metadata(zdb_cmd, candidates, batch, jobs, timeout, stats, progress)

    groups: List[Group] = []
    checksum_cache: Dict[str, str] = {}
    t0 = time.monotonic()
    for g in size_groups:
        by_sig: Dict[tuple, List[FileInfo]] = defaultdict(list)
        content_only: List[FileInfo] = []
        for f in g:
            m = meta.get((f.dataset, f.ino))
            if m is None or not m.is_plain_file or m.size != f.size:
                content_only.append(f)          # changed since last txg sync, or unknown
                stats.stale_or_embedded += 1
                continue
            sig = m.signature()
            if sig is None:
                content_only.append(f)          # embedded block: data lives in the block pointer
                stats.stale_or_embedded += 1
                continue
            by_sig[sig].append(f)

        for sig, members in by_sig.items():
            if len(members) < 2:
                stats.metadata_rejected += len(members)
                continue
            metas = [meta[(f.dataset, f.ino)] for f in members]
            phys = metas[0].physical_bytes
            trusted = trust_checksums and all(
                checksum_cache.setdefault(f.dataset, checksum_of(f.dataset)) in CRYPTO_CHECKSUMS
                for f in members)
            confirmed = [members] if trusted else split_identical(members, stats)
            confirmed = [[f for f in c if f.unchanged()] for c in confirmed]
            for c in (c for c in confirmed if len(c) >= 2):
                c.sort(key=lambda f: f.path)
                first_dvas = meta[(c[0].dataset, c[0].ino)].dva_list
                shared = [f.path for f in c[1:]
                          if first_dvas and meta[(f.dataset, f.ino)].dva_list == first_dvas]
                groups.append(Group(c, c[0].size, "trusted" if trusted else "verified", phys, shared))

        if len(content_only) >= 2:
            for c in split_identical(content_only, stats):
                c = [f for f in c if f.unchanged()]
                if len(c) < 2:
                    continue
                c.sort(key=lambda f: f.path)
                groups.append(Group(c, c[0].size, "content-only"))
    stats.verify_seconds = time.monotonic() - t0
    groups.sort(key=lambda g: g.reclaimable, reverse=True)
    return groups, stats


# --------------------------------------------------------------------------- cloning


def bclone_enabled() -> bool:
    try:
        with open("/sys/module/zfs/parameters/zfs_bclone_enabled") as f:
            return f.read().strip() not in ("0", "")
    except OSError:
        return False


def clone_over(keeper: FileInfo, dup: FileInfo) -> None:
    """Atomically replace `dup` with a block clone of `keeper`, keeping dup's metadata."""
    st = os.stat(dup.path, follow_symlinks=False)
    directory, base = os.path.split(dup.path)
    tmp = os.path.join(directory, f".{base}.zdupes-{os.getpid()}")
    src = os.open(keeper.path, os.O_RDONLY)
    dst = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        fcntl.ioctl(dst, FICLONE, src)
        if os.geteuid() == 0:
            os.fchown(dst, st.st_uid, st.st_gid)
        os.fchmod(dst, stat.S_IMODE(st.st_mode))
        for name in os.listxattr(dup.path, follow_symlinks=False):
            os.setxattr(tmp, name, os.getxattr(dup.path, name, follow_symlinks=False),
                        follow_symlinks=False)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.close(dst)
        dst = -1
        if not (keeper.unchanged() and dup.unchanged()):
            raise RuntimeError("file changed during cloning")
        os.replace(tmp, dup.path)
    except BaseException:
        if dst >= 0:
            os.close(dst)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(src)


def clone_groups(groups: Sequence[Group], dry_run: bool, out) -> Tuple[int, int, int]:
    cloned = skipped = saved = 0
    for g in groups:
        keeper, shared = g.files[0], set(g.shared_with_first)
        for dup in g.files[1:]:
            reason = None
            if dup.path in shared:
                reason = "already shares blocks"
            elif dup.dev != keeper.dev:
                reason = "different dataset (FICLONE cannot cross datasets)"
            elif dup.nlink > 1:
                reason = "has hard links"
            elif not (keeper.unchanged() and dup.unchanged()):
                reason = "changed since verification"
            if reason:
                skipped += 1
                print(f"  skip  {dup.path}  ({reason})", file=out)
                continue
            if dry_run:
                print(f"  would clone  {keeper.path}  ->  {dup.path}", file=out)
                cloned += 1
                saved += g.physical_bytes or g.size
                continue
            try:
                clone_over(keeper, dup)
                cloned += 1
                saved += g.physical_bytes or g.size
                print(f"  cloned  {keeper.path}  ->  {dup.path}", file=out)
            except (OSError, RuntimeError) as exc:
                skipped += 1
                print(f"  fail  {dup.path}  ({exc})", file=out)
    return cloned, skipped, saved


# --------------------------------------------------------------------------- output


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(n) < 1024 or unit == "PiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


def print_text(groups: Sequence[Group], stats: Stats, out) -> None:
    for g in groups:
        tag = g.method + (f", {len(g.shared_with_first)} already cloned" if g.shared_with_first else "")
        print(f"{len(g.files)} x {human(g.size)}  reclaimable {human(g.reclaimable)}  [{tag}]", file=out)
        for f in g.files:
            print(f"  {f.path}", file=out)
        print(file=out)
    total = sum(g.reclaimable for g in groups)
    print(f"{len(groups)} duplicate groups, {human(total)} reclaimable (physical, before parity)", file=out)
    print(f"scanned {stats.files_scanned} files; {stats.candidate_files} same-size candidates; "
          f"zdb read {stats.zdb_objects} objects in {stats.zdb_seconds:.1f}s; "
          f"{stats.metadata_rejected} rejected by checksums alone; "
          f"{human(stats.bytes_read_verifying)} read to verify", file=out)


def print_fdupes(groups: Sequence[Group], out) -> None:
    for g in groups:
        for f in g.files:
            print(f.path, file=out)
        print(file=out)


def to_json(groups: Sequence[Group], stats: Stats) -> dict:
    return {
        "version": __version__,
        "stats": stats.__dict__,
        "groups": [{
            "size": g.size, "physical_bytes": g.physical_bytes, "method": g.method,
            "reclaimable": g.reclaimable, "already_cloned": g.shared_with_first,
            "files": [f.path for f in g.files]} for g in groups],
    }


# --------------------------------------------------------------------------- CLI


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="zdupes", description="Find duplicate files on ZFS using the block checksums in zdb metadata.")
    ap.add_argument("paths", nargs="+", help="files or directories on mounted ZFS datasets")
    ap.add_argument("--zdb", default="zdb", help="zdb command, e.g. 'sudo zdb' (default: zdb)")
    ap.add_argument("--min-size", type=int, default=1, help="ignore files smaller than this (bytes)")
    ap.add_argument("--batch", type=int, default=256, help="objects per zdb invocation")
    ap.add_argument("-j", "--jobs", type=int, default=4, help="parallel zdb invocations")
    ap.add_argument("-x", "--one-file-system", action="store_true", help="don't descend into other datasets")
    ap.add_argument("--trust-checksums", action="store_true",
                    help="skip byte verification where the dataset checksum is cryptographic "
                         f"({', '.join(sorted(CRYPTO_CHECKSUMS))})")
    fmt = ap.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="machine-readable output")
    fmt.add_argument("--fdupes", action="store_true", help="fdupes-compatible output")
    ap.add_argument("--clone", action="store_true",
                    help="replace verified duplicates with block clones of the first file (same dataset only)")
    ap.add_argument("-n", "--dry-run", action="store_true", help="with --clone: show what would be cloned")
    ap.add_argument("-q", "--quiet", action="store_true", help="no progress on stderr")
    ap.add_argument("--version", action="version", version=f"zdupes {__version__}")
    args = ap.parse_args(argv)

    zdb_cmd = shlex.split(args.zdb)
    if zdb_cmd == ["zdb"] and os.geteuid() != 0:
        print("zdupes: zdb needs root. Run with sudo, or pass --zdb 'sudo zdb'.", file=sys.stderr)
        return 2
    if args.clone and not args.dry_run and not bclone_enabled():
        print("zdupes: block cloning is disabled (zfs_bclone_enabled=0); refusing --clone.", file=sys.stderr)
        return 2

    groups, stats = find_duplicates(args.paths, zdb_cmd, min_size=args.min_size, batch=args.batch,
                                    jobs=args.jobs, trust_checksums=args.trust_checksums,
                                    one_file_system=args.one_file_system, progress=not args.quiet)
    if args.json:
        json.dump(to_json(groups, stats), sys.stdout, indent=2)
        print()
    elif args.fdupes:
        print_fdupes(groups, sys.stdout)
    else:
        print_text(groups, stats, sys.stdout)

    if args.clone:
        verified = [g for g in groups if g.method in ("verified", "trusted", "content-only")]
        print("\nCloning" + (" (dry run)" if args.dry_run else "") + ":", file=sys.stderr)
        cloned, skipped, saved = clone_groups(verified, args.dry_run, sys.stderr)
        print(f"{'would clone' if args.dry_run else 'cloned'} {cloned} files, skipped {skipped}, "
              f"~{human(saved)} shared. Space held by snapshots is freed only when they expire.",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
