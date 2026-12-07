#!/usr/bin/env python3
"""A stand-in for `zdb -ddddd <dataset> <obj>...` used by the tests.

It finds each object (inode number) under $FAKE_ZDB_ROOT and prints it in the
same layout OpenZFS zdb uses (dump_object / dump_znode / print_indirect /
snprintf_blkptr_compact). Block "checksums" are SHA-256 of each record, so
identical content gives identical checksums, as with a real pool.

Environment:
  FAKE_ZDB_ROOT        directory to search for objects (required)
  FAKE_ZDB_RECORDSIZE  record size in bytes (default 131072)
  FAKE_ZDB_WEAK=1      use a deliberately weak checksum (block length only), so
                       different files collide and byte verification must split them
  FAKE_ZDB_SHARE=a,b   report the files named a and b as sharing DVAs (block clones)
"""
import hashlib
import os
import sys

root = os.environ["FAKE_ZDB_ROOT"]
recsize = int(os.environ.get("FAKE_ZDB_RECORDSIZE", 131072))
weak = os.environ.get("FAKE_ZDB_WEAK") == "1"
shared = set(filter(None, os.environ.get("FAKE_ZDB_SHARE", "").split(",")))

args = [a for a in sys.argv[1:] if not a.startswith("-")]
dataset, objs = args[0], [int(a) for a in args[1:]]

by_ino = {}
for dirpath, _, names in os.walk(root):
    for n in names:
        p = os.path.join(dirpath, n)
        by_ino[os.stat(p).st_ino] = p

print(f"Dataset {dataset} [ZPL], ID 54, cr_txg 1, 1.00G, {len(objs)} objects, rootbp DVA[0]=<0:1000:200> "
      "DVA[1]=<0:2000:200> [L0 DMU objset] fletcher4 lz4 unencrypted LE contiguous unique double "
      "size=1000L/200P birth=10L/10P fill=10 cksum=0000000000000001:0000000000000002:0000000000000003:0000000000000004\n")

for obj in objs:
    path = by_ino.get(obj)
    if path is None:
        print(f"zdb: dmu_object_info() failed, errno 2", file=sys.stderr)
        continue
    data = open(path, "rb").read()
    size = len(data)
    nblocks = (size + recsize - 1) // recsize
    nlevels = 2 if nblocks > 3 else 1
    print(f"{'Object':>10}  {'lvl':>3}  {'iblk':>5}  {'dblk':>5}  {'dsize':>5}  {'dnsize':>6}  {'lsize':>5}  {'%full':>6}  type")
    print(f"{obj:>10}  {nlevels:>3}  {'128K':>5}  {'128K':>5}  {'1.0M':>5}  {'512':>6}  {'1.0M':>5}  {'100.00':>6}  ZFS plain file (K=inherit) (Z=inherit=lz4)")
    print(f"{'':>10}  {'':>3}  {'':>5}  {'':>5}  {'':>5}  {'':>5}  {'168':>5}  {'bonus':>6}  System attributes")
    print("\tdnode flags: USED_BYTES USERUSED_ACCOUNTED USEROBJUSED_ACCOUNTED ")
    print(f"\tdnode maxblkid: {max(nblocks - 1, 0)}")
    print(f"\tpath\t/{os.path.relpath(path, root)}")
    print("\tuid     1000\n\tgid     1000\n\tatime\tSun Dec  7 14:00:00 2026\n\tmtime\tSun Dec  7 14:00:00 2026")
    print("\tctime\tSun Dec  7 14:00:00 2026\n\tcrtime\tSun Dec  7 14:00:00 2026\n\tgen\t42\n\tmode\t100644")
    print(f"\tsize\t{size}\n\tparent\t34\n\tlinks\t1\n\tpflags\t840800000004")
    print("Indirect blocks:")
    name = os.path.basename(path)
    if 0 < size <= 112:
        print(f"{0:>16x}  L0 EMBEDDED et=0 {recsize:x}L/{size:x}P B=12")
    else:
        if nlevels == 2:
            print(f"{0:>16x} L1  0:{obj * 7919:x}:4000 20000L/1000P F={nblocks} B=12/12 "
                  "cksum=000000aaaa:000000bbbb:000000cccc:000000dddd")
        for i in range(nblocks):
            blk = data[i * recsize:(i + 1) * recsize]
            lsize = recsize if nblocks > 1 else ((len(blk) + 511) // 512) * 512
            pad = " " if nlevels == 2 else ""
            off = i * recsize
            if not any(blk):
                print(f"{off:>16x}{pad} L0 0:0:0 {lsize:x}L B=12")
                continue
            if weak:
                words = [len(blk), 0, 0, 0]
            else:
                h = hashlib.sha256(blk).digest()
                words = [int.from_bytes(h[j:j + 8], "big") for j in range(0, 32, 8)]
            ck = ":".join(f"{w:016x}" for w in words)
            dva_owner = "shared" if name in shared else str(obj)
            dva_off = int(hashlib.sha256(f"{dva_owner}:{i}".encode()).hexdigest()[:10], 16) & ~0x1ff
            print(f"{off:>16x}{pad} L0 0:{dva_off:x}:{lsize:x} {lsize:x}L/{lsize:x}P F=1 B=12/12 cksum={ck}")
    print()
    print(f"\t\tsegment [0000000000000000, {max(size, 1):016x}) size  1.0M")
    print()
