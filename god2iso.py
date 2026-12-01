#!/usr/bin/env python3
"""Convert an Xbox 360 Games on Demand (GOD) package back to an ISO.

A GOD package is a header file (named after a hash) next to a "<header>.data" folder of Data0000, Data0001, ...
files. The data files hold the game's XDVDFS (GDF) volume in 4 KB blocks, with SHA-1 hash tables in between.
This script drops the hash tables (checking every block against them), puts the volume back where an ISO keeps
it, and writes the ISO.

The result is a game-partition ISO: extract-xiso, Xenia and the "XEX folder" mode of this app read it. It is not
byte-for-byte the original disc image: a GOD package does not carry the disc's video partition.

usage: god2iso.py [--no-verify] <GOD header file, or a folder that holds one> <output .iso file or folder>

Exit codes: 0 done, 1 error, 3 done but some blocks failed their hash check (damaged package).
"""
import hashlib, os, re, signal, struct, sys

BLOCK = 0x1000                    # GOD block size
DATA_PER_GROUP = 0xCC             # data blocks after each level-0 hash block
GROUPS_PER_FILE = 0xCB            # level-0 groups in one DataXXXX file (0xA1C4 data blocks)
HASH = 20                         # SHA-1 size: one entry in a hash block
MEDIA_MAGIC = b"MICROSOFT*XBOX*MEDIA"
MAGIC_IN_ISO = 0x10000            # an XDVDFS volume keeps its magic at sector 32
HEADER_MAGICS = (b"CON ", b"LIVE", b"PIRS")
CONTENT_TYPES = {0x7000: "Games on Demand", 0x5000: "Xbox Original"}


class GodError(Exception):
    pass


def u32(b, o):
    return struct.unpack_from(">I", b, o)[0]


def read_header(path):
    """the fields of an XContent (CON / LIVE / PIRS) header this needs, or None when it isn't a GOD header"""
    try:
        with open(path, "rb") as f:
            h = f.read(0x1000)
    except OSError:
        return None
    if len(h) < 0x1000 or h[:4] not in HEADER_MAGICS:
        return None
    if u32(h, 0x3A9) != 1:                                   # volume type 1 = SVOD (GOD); 0 = STFS
        return None
    vd = h[0x379:0x379 + 0x24]                               # SVOD volume descriptor
    name = h[0x411:0x411 + 0x80].decode("utf-16-be", "replace").split("\0")[0].strip()
    return {
        "content_type": u32(h, 0x344),
        "title_id": u32(h, 0x360),
        "egdf": bool(vd[0x18] & 0x40),                       # "enhanced GDF layout" (official GOD packages)
        "data_files": u32(h, 0x39D),
        "name": name,
    }


def data_dir(header):
    d = header + ".data"
    return d if os.path.isdir(d) else None


def find_packages(path):
    """GOD header files at or under path (a header, its .data folder, or any folder above them)"""
    path = os.path.abspath(path)
    if os.path.isfile(path):
        return [path] if read_header(path) and data_dir(path) else []
    if path.lower().endswith(".data") and os.path.isfile(path[:-5]):
        return find_packages(path[:-5])
    found = []
    base_depth = path.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(path):
        if root.count(os.sep) - base_depth >= 6:             # Content\0000000000000000\<title>\00007000 is 4 deep
            dirs[:] = []
        dirs[:] = [d for d in dirs if not d.lower().endswith(".data")]
        for f in files:
            p = os.path.join(root, f)
            if data_dir(p) and read_header(p):
                found.append(p)
    return sorted(found)


def part_files(header, count):
    d = data_dir(header)
    names = {n.lower(): n for n in os.listdir(d)}
    files = []
    for i in range(max(count, 1)):
        n = names.get(f"data{i:04d}")
        if not n:
            if i < count:
                raise GodError(f"{os.path.basename(d)} is missing Data{i:04d} (the header lists {count} data files)")
            break
        files.append(os.path.join(d, n))
    return files


def data_block_total(files):
    """how many data blocks the part files hold (hash blocks not counted)"""
    total = 0
    for p in files:
        blocks = (os.path.getsize(p) + BLOCK - 1) // BLOCK - 1          # minus the level-1 hash block
        groups = (blocks + DATA_PER_GROUP) // (DATA_PER_GROUP + 1)
        total += max(0, blocks - groups)
    return total


class Checker:
    """checks blocks against their SHA-1 table; an all-zero table means the packer left it out"""
    def __init__(self, verify):
        self.verify, self.bad, self.unhashed = verify, 0, 0

    def table(self, data, table, n, what):
        if not self.verify:
            return
        if not any(table[:n * HASH]):
            self.unhashed += n
            return
        for i in range(n):
            if hashlib.sha1(data[i]).digest() != table[i * HASH:(i + 1) * HASH]:
                self.bad += 1
                if self.bad <= 5:
                    print(f"  hash mismatch: {what}, block {i}", flush=True)


def blocks(files, check):
    """the data blocks of all part files, in order"""
    for fi, p in enumerate(files):
        with open(p, "rb") as f:
            l1 = f.read(BLOCK)                               # level 1: the hashes of this file's level-0 tables
            l0s = []
            for g in range(GROUPS_PER_FILE):
                l0 = f.read(BLOCK)
                if not l0:
                    break
                l0s.append(l0)
                group = []
                for _ in range(DATA_PER_GROUP):
                    b = f.read(BLOCK)
                    if not b:
                        break
                    if len(b) < BLOCK:
                        print(f"  {os.path.basename(p)} ends in the middle of a block (padded with zeros)", flush=True)
                        b = b.ljust(BLOCK, b"\0")
                    group.append(b)
                check.table(group, l0, len(group), f"{os.path.basename(p)} group {g}")
                yield from group
                if len(group) < DATA_PER_GROUP:
                    break
            check.table(l0s, l1, len(l0s), f"{os.path.basename(p)} hash tables")


def convert(src, out, verify=True, log=print):
    pkgs = find_packages(src)
    if not pkgs:
        raise GodError(f"no GOD package found in {src} (looking for a header file next to a .data folder)")
    if len(pkgs) > 1:
        raise GodError("more than one GOD package here - choose one of them:\n" + "\n".join(pkgs))
    header = pkgs[0]
    info = read_header(header)
    files = part_files(header, info["data_files"])
    kind = CONTENT_TYPES.get(info["content_type"], f"content type {info['content_type']:X}")
    name = info["name"] or f"{info['title_id']:08X}"
    log(f"GOD package: {name} (title {info['title_id']:08X}, {kind}, {len(files)} data file(s)"
        f"{', enhanced GDF layout' if info['egdf'] else ''})")

    if os.path.isdir(out) or out.endswith(os.sep):
        safe = re.sub(r'[\\/:*?"<>|]+', " ", name).strip() or f"{info['title_id']:08X}"
        out = os.path.join(out, safe + ".iso")
    if os.path.exists(out):
        raise GodError(f"already exists: {out}")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)

    total = data_block_total(files)
    need = total * BLOCK + MAGIC_IN_ISO
    free = os.statvfs(os.path.dirname(os.path.abspath(out)))
    if free.f_bavail * free.f_frsize < need:
        raise GodError(f"not enough free space for the ISO: needs {need / 2**30:.1f} GB")

    check = Checker(verify)
    stream = blocks(files, check)
    head = b""                                               # enough of the start to find the volume's magic
    while len(head) < MAGIC_IN_ISO + 2 * BLOCK:
        b = next(stream, None)
        if b is None:
            break
        head += b
    at = next((o for o in range(0, len(head) - len(MEDIA_MAGIC) + 1, 0x800)
               if head[o:o + len(MEDIA_MAGIC)] == MEDIA_MAGIC), None)
    if at is None:
        raise GodError("the package has no Xbox game volume (no MICROSOFT*XBOX*MEDIA): not a game GOD package")

    tmp = out + ".part"
    done = 0
    try:
        with open(tmp, "wb") as f:
            shift = MAGIC_IN_ISO - at                        # EGDF packages start at the magic, others 0x10000 before
            if shift > 0:
                f.write(b"\0" * shift)
                f.write(head)
            else:
                f.write(head[-shift:])
            done = len(head) // BLOCK
            step = max(1, total // 200)
            for b in stream:
                f.write(b)
                done += 1
                if done % step == 0:
                    log(f"PROGRESS {done}/{total}")
        if verify and check.bad:
            log(f"WARNING: {check.bad} block(s) failed the hash check - the package is damaged, "
                "the game may crash or fail to load")
        elif verify and check.unhashed == done:
            log("(the package has no hash tables: blocks not checked)")
        elif verify:
            log("hash check: all blocks OK")
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    log(f"PROGRESS {total}/{total}")
    log(f"DONE: {out}")
    return out, check.bad


def main(argv):
    args = [a for a in argv if a != "--no-verify"]
    if len(args) != 2 or any(a in ("-h", "--help") for a in argv):
        print(__doc__.strip())
        return 0 if any(a in ("-h", "--help") for a in argv) else 1
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(130))  # cancel: the .part file is removed on the way out
    try:
        _, bad = convert(args[0], args[1], verify="--no-verify" not in argv,
                         log=lambda s: print(s, flush=True))
    except GodError as e:
        print(f"error: {e}", flush=True)
        return 1
    return 3 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
