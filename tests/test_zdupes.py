"""Tests for zdupes. Run with: python3 -m unittest discover -s tests -v"""
import fcntl
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import zdupes  # noqa: E402

FAKE_ZDB = [sys.executable, str(HERE / "fake_zdb.py")]

# Hand-written sample in the exact layout of OpenZFS 2.4 zdb -ddddd
# (cmd/zdb/zdb.c: dump_object, dump_znode, print_indirect, snprintf_blkptr_compact).
SAMPLE = """\
Dataset tank/test [ZPL], ID 260, cr_txg 9, 2.50M, 9 objects, rootbp DVA[0]=<0:3c00:200> [L0 DMU objset] fletcher4 lz4 unencrypted LE contiguous unique double size=1000L/200P birth=60L/60P fill=9 cksum=0011223344556677:8899aabbccddeeff:0011223344556677:8899aabbccddeeff

    Object  lvl   iblk   dblk  dsize  dnsize  lsize   %full  type
         2    1   128K    512     0     512    512  100.00  ZFS directory
                                               168   bonus  System attributes
\tdnode flags: USED_BYTES USERUSED_ACCOUNTED USEROBJUSED_ACCOUNTED
\tdnode maxblkid: 0
\tpath\t/
\tsize\t3
Indirect blocks:
               0 L0 EMBEDDED et=0 200L/3fP B=10

    Object  lvl   iblk   dblk  dsize  dnsize  lsize   %full  type
       128    2   128K   128K   512K     512   640K  100.00  ZFS plain file (K=inherit) (Z=inherit=zstd)
                                               168   bonus  System attributes
\tdnode flags: USED_BYTES USERUSED_ACCOUNTED USEROBJUSED_ACCOUNTED
\tdnode maxblkid: 4
\tpath\t/movies/a.mkv
\tgen\t40
\tmode\t100644
\tsize\t655360
\tparent\t34
\tlinks\t1
Indirect blocks:
               0 L1  0:a4000:1000 20000L/400P F=4 B=50/50 cksum=000000aaaa:000000bbbb:000000cccc:000000dddd
               0  L0 0:20000:20000 20000L/20000P F=1 B=50/50 cksum=0000001111111111:0000002222222222:0000003333333333:0000004444444444
           20000  L0 0:40000:20000 20000L/20000P F=1 B=50/50 cksum=0000005555555555:0000006666666666:0000007777777777:0000008888888888
           40000  L0 0:0:0 20000L B=50
           60000  L0 0:60000:20000 20000L/8000P F=1 B=50/50 cksum=0000009999999999:000000aaaaaaaaaa:000000bbbbbbbbbb:000000cccccccccc
           80000  L0 0:80000:20000G 20000L/20000P F=1 B=51/51 cksum=000000dddddddddd:000000eeeeeeeeee:000000ffffffffff:0000001010101010

\t\tsegment [0000000000000000, 00000000000a0000) size  640K

    Object  lvl   iblk   dblk  dsize  dnsize  lsize   %full  type
       129    1   128K    512     0     512    512  100.00  ZFS plain file
\tpath\t/tiny.txt
\tsize\t20
\tlinks\t2
Indirect blocks:
               0 L0 EMBEDDED et=0 200L/14P B=52

"""


class ParseTests(unittest.TestCase):
    def test_real_zdb_2_4_4(self):
        """Verbatim `zdb -ddddd` output from OpenZFS 2.4.4 (1M records, zstd-19, fletcher4)."""
        objs = zdupes.parse_zdb((HERE / "data" / "zdb-2.4.4-plain-file.txt").read_text())
        self.assertEqual(set(objs), {386})
        m = objs[386]
        self.assertTrue(m.is_plain_file)
        self.assertEqual(m.path, "/MicroPython-Programming-with-ESP32-and-ESP8266.pdf")
        self.assertEqual((m.size, m.links), (64386983, 1))
        self.assertEqual(len(m.blocks), 62)
        self.assertEqual((m.embedded, m.holes), (0, 0))
        self.assertTrue(all(b.lsize == 1 << 20 for b in m.blocks))
        self.assertEqual(m.blocks[0].psize, 0xb4000)
        self.assertEqual(m.blocks[-1].offset, 0x3d00000)
        self.assertEqual(m.blocks[0].cksum,
                         "0001666ee9c2a9ae:f74206a615b36395:991be106aac6a5f8:1ad68a8b4ec861b6")
        self.assertIsNotNone(m.signature())
        self.assertEqual(m.physical_bytes, 39157760)

    def test_sample(self):
        objs = zdupes.parse_zdb(SAMPLE)
        self.assertEqual(set(objs), {2, 128, 129})
        self.assertFalse(objs[2].is_plain_file)
        a = objs[128]
        self.assertTrue(a.is_plain_file)
        self.assertEqual((a.path, a.size, a.links), ("/movies/a.mkv", 655360, 1))
        self.assertEqual([b.offset for b in a.blocks], [0, 0x20000, 0x60000, 0x80000])
        self.assertEqual(a.holes, 1)
        self.assertEqual(a.blocks[2].psize, 0x8000)
        self.assertEqual(a.blocks[3].dvas, ("0:80000:20000G",))
        self.assertEqual(a.physical_bytes, 3 * 0x20000 + 0x8000)
        self.assertIsNotNone(a.signature())
        tiny = objs[129]
        self.assertEqual(tiny.embedded, 1)
        self.assertIsNone(tiny.signature())

    def test_multiple_dvas(self):
        text = SAMPLE.replace("0:20000:20000 20000L", "0:20000:20000 1:9000:20000 20000L")
        b = zdupes.parse_zdb(text)[128].blocks[0]
        self.assertEqual(b.dvas, ("0:20000:20000", "1:9000:20000"))

    def test_mountinfo(self):
        line = ("212 30 0:58 / /tank/movies rw,noatime shared:110 - zfs tank/movies rw,xattr,posixacl\n"
                "30 1 0:27 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw\n")
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write(line)
        try:
            m = zdupes.zfs_mounts(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(m, {os.makedev(0, 58): ("tank/movies", "/tank/movies")})


class Base(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("ZDUPES_TEST_DIR")
        self.dir = Path(tempfile.mkdtemp(prefix="zdupes-test-", dir=base))
        os.environ["FAKE_ZDB_ROOT"] = str(self.dir)
        for k in ("FAKE_ZDB_WEAK", "FAKE_ZDB_SHARE"):
            os.environ.pop(k, None)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, data):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def run_find(self, **kw):
        return zdupes.find_duplicates([str(self.dir)], FAKE_ZDB, resolver=lambda st: "fake/ds",
                                      jobs=2, **kw)


class PipelineTests(Base):
    def test_finds_duplicates_without_reading_unique_files(self):
        big = os.urandom(600_000)
        self.write("a/one.bin", big)
        self.write("b/two.bin", big)
        self.write("c/three.bin", big)
        other = bytearray(big)
        other[-1] ^= 1
        self.write("d/same-size-different.bin", bytes(other))
        self.write("e/unique.bin", os.urandom(1234))
        groups, stats = self.run_find()
        self.assertEqual(len(groups), 1)
        self.assertEqual([Path(f.path).name for f in groups[0].files], ["one.bin", "two.bin", "three.bin"])
        self.assertEqual(groups[0].method, "verified")
        self.assertEqual(stats.metadata_rejected, 1)          # rejected from checksums alone
        self.assertEqual(stats.bytes_read_verifying, 3 * len(big))  # only true duplicates were read

    def test_weak_checksum_collisions_are_split_by_verification(self):
        os.environ["FAKE_ZDB_WEAK"] = "1"
        self.write("x", b"A" * 5000)
        self.write("y", b"B" * 5000)
        self.write("z", b"A" * 5000)
        groups, _ = self.run_find()
        self.assertEqual(len(groups), 1)
        self.assertEqual(sorted(Path(f.path).name for f in groups[0].files), ["x", "z"])

    def test_embedded_and_sparse_files(self):
        self.write("t1", b"hello world")
        self.write("t2", b"hello world")
        hole = b"\0" * 300_000 + b"tail"
        self.write("s1", hole)
        self.write("s2", hole)
        groups, stats = self.run_find()
        methods = sorted(g.method for g in groups)
        self.assertEqual(methods, ["content-only", "verified"])
        self.assertEqual(stats.stale_or_embedded, 2)

    def test_trust_checksums(self):
        data = os.urandom(200_000)
        self.write("p", data)
        self.write("q", data)
        groups, stats = self.run_find(trust_checksums=True, checksum_of=lambda ds: "sha256")
        self.assertEqual(groups[0].method, "trusted")
        self.assertEqual(stats.bytes_read_verifying, 0)
        groups, stats = self.run_find(trust_checksums=True, checksum_of=lambda ds: "fletcher4")
        self.assertEqual(groups[0].method, "verified")

    def test_already_cloned_detected(self):
        data = os.urandom(300_000)
        self.write("m1", data)
        self.write("m2", data)
        os.environ["FAKE_ZDB_SHARE"] = "m1,m2"
        groups, _ = self.run_find()
        self.assertEqual(len(groups[0].shared_with_first), 1)
        self.assertEqual(groups[0].reclaimable, 0)

    def test_json_and_fdupes_output(self):
        data = os.urandom(10_000)
        self.write("j1", data)
        self.write("j2", data)
        groups, stats = self.run_find()
        js = zdupes.to_json(groups, stats)
        self.assertEqual(len(js["groups"][0]["files"]), 2)
        buf = io.StringIO()
        zdupes.print_fdupes(groups, buf)
        self.assertEqual(buf.getvalue().count("\n"), 3)


def ficlone_supported(directory):
    a, b = Path(directory) / ".probe-a", Path(directory) / ".probe-b"
    a.write_bytes(b"x" * 4096)
    try:
        with open(a, "rb") as src, open(b, "wb") as dst:
            fcntl.ioctl(dst.fileno(), zdupes.FICLONE, src.fileno())
        return True
    except OSError:
        return False
    finally:
        a.unlink(missing_ok=True)
        b.unlink(missing_ok=True)


class CloneTests(Base):
    def test_clone_replaces_duplicate_and_keeps_metadata(self):
        if not ficlone_supported(self.dir):
            self.skipTest("FICLONE not supported here (set ZDUPES_TEST_DIR to a ZFS directory)")
        data = os.urandom(400_000)
        keep = self.write("k/keep.bin", data)
        dup = self.write("k/dup.bin", data)
        os.chmod(dup, 0o640)
        os.setxattr(dup, "user.note", b"hello")
        os.utime(dup, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
        groups, _ = self.run_find()
        cloned, skipped, _ = zdupes.clone_groups(groups, dry_run=False, out=io.StringIO())
        self.assertEqual((cloned, skipped), (1, 0))
        st = os.stat(dup)
        self.assertEqual(dup.read_bytes(), data)
        self.assertEqual(st.st_mode & 0o777, 0o640)
        self.assertEqual(st.st_mtime_ns, 1_600_000_000_000_000_000)
        self.assertEqual(os.getxattr(dup, "user.note"), b"hello")
        self.assertEqual(keep.read_bytes(), data)
        self.assertEqual([p.name for p in dup.parent.iterdir() if "zdupes" in p.name], [])

    def test_dry_run_and_hardlink_skip(self):
        data = os.urandom(50_000)
        self.write("h/a", data)
        b = self.write("h/b", data)
        os.link(b, self.dir / "h" / "b-link")
        groups, _ = self.run_find()
        out = io.StringIO()
        zdupes.clone_groups(groups, dry_run=True, out=out)
        self.assertIn("has hard links", out.getvalue())


if __name__ == "__main__":
    unittest.main()
