# SPDX-License-Identifier: GPL-3.0-or-later
"""iTunesSD writer for the 1st/2nd generation (screenless) iPod shuffle.

This is a Python 3 port of the database logic in KeyJ's iPod shuffle Database
Builder (rebuild_db.py 1.0-rc1, Martin Fiedler, GPL v2 or later,
https://sourceforge.net/projects/shuffle-db/). It writes the same bytes:

iTunesSD (big-endian 3-byte ints)
  header, 18 bytes: count(3) 01 06 00  00 00 12  9 x 00
  entry, 558 bytes: 00 02 2E  5A A5 01  20 x 00  64 00 00  type(1)  00 02 00
                    path as UTF-16LE, zero padded to 525 bytes, where byte 555
                    of the entry is the shuffle flag, 556 the bookmark flag
                    and 557 is kept (0).
  type: 1 = MP3, 2 = AAC (.m4a/.m4p/.m4b), 4 = WAV
iTunesStats   (little-endian 3-byte ints): count(3) 3 x 00, then per track
              12 00 00  FF FF FF  12 x 00
iTunesShuffle: one little-endian 3-byte track index per shuffleable track
iTunesPState : 21 bytes; volume(3), 12 bytes reset to "track 0, shuffle mode,
              start of track", rest kept. Reset to a default if it isn't 21.

Differences from rebuild_db.py, none of which change the format:
- only iPod_Control/Music is scanned (rebuild_db.py scans the whole volume);
- paths are encoded as real UTF-16LE (rebuild_db.py writes each byte followed
  by a zero byte, which is the same for ASCII names, the only kind used here);
- the shuffle order is a plain random shuffle with the "smart" spreading of
  rebuild_db.py done over albums instead of directories.
"""

import os
import random
import struct

SD_HEADER_LEN = 18
SD_ENTRY_LEN = 558
PATH_FIELD_LEN = 525          # bytes 33..557 of an entry
DEFAULT_MAIN_HEADER = bytes([0, 0, 0, 1, 6, 0, 0, 0, 18]) + bytes(9)
DEFAULT_ENTRY_HEADER = bytes([0, 2, 46, 90, 165, 1]) + bytes(20) + bytes([100, 0, 0, 1, 0, 2, 0])

# extension -> (type, shuffle, bookmark), as rebuild_db.py's default rules
RULES = {
    ".mp3": (1, 1, 0),
    ".m4a": (2, 1, 0),
    ".m4p": (2, 1, 0),
    ".m4b": (2, 0, 1),
    ".wav": (4, 0, 0),
}
PLAYABLE = tuple(RULES)


def be3(n):
    return bytes([(n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF])


def le3(n):
    if n < 0:
        n += 0x1000000
    return bytes([n & 0xFF, (n >> 8) & 0xFF, (n >> 16) & 0xFF])


def encode_path(path):
    """iPod path ('/iPod_Control/Music/F00/ABCD.mp3') -> 525-byte field."""
    raw = path.encode("utf-16-le")
    if len(raw) > PATH_FIELD_LEN - 3:
        raise ValueError(f"path too long for iTunesSD: {path}")
    return raw + bytes(PATH_FIELD_LEN - len(raw))


def decode_path(entry):
    raw = entry[33:33 + PATH_FIELD_LEN - 3]
    # find the first UTF-16 NUL on an even boundary
    for i in range(0, len(raw) - 1, 2):
        if raw[i] == 0 and raw[i + 1] == 0:
            raw = raw[:i]
            break
    return raw.decode("utf-16-le", errors="replace")


def read_sd(sd_path):
    """Return (main_header, entry_header, {path: entry}, [paths in order])."""
    try:
        with open(sd_path, "rb") as f:
            data = f.read()
    except OSError:
        return None, None, {}, []
    main = data[:SD_HEADER_LEN] if len(data) >= SD_HEADER_LEN else None
    entry_hdr = data[SD_HEADER_LEN:SD_HEADER_LEN + 33] if len(data) >= SD_HEADER_LEN + 33 else None
    known, order = {}, []
    off = SD_HEADER_LEN
    while off + SD_ENTRY_LEN <= len(data):
        e = data[off:off + SD_ENTRY_LEN]
        p = decode_path(e)
        known[p] = e
        order.append(p)
        off += SD_ENTRY_LEN
    return main, entry_hdr, known, order


def _natural_key(s):
    out, num = [], ""
    for ch in s.lower():
        if ch.isdigit():
            num += ch
        else:
            if num:
                out.append((1, int(num), ""))
                num = ""
            out.append((0, 0, ch))
    if num:
        out.append((1, int(num), ""))
    return out


def scan_music(mount):
    """iPod paths of playable files under iPod_Control/Music, in rebuild_db.py order
    (files sorted by natural key on 'Fxx/NAME.ext')."""
    music = os.path.join(mount, "iPod_Control", "Music")
    found = []
    for d in sorted(os.listdir(music)):
        sub = os.path.join(music, d)
        if d.startswith(".") or not os.path.isdir(sub) or os.path.islink(sub):
            continue
        for name in os.listdir(sub):
            full = os.path.join(sub, name)
            if name.startswith(".") or os.path.islink(full) or not os.path.isfile(full):
                continue
            if os.path.splitext(name)[1].lower() in PLAYABLE:
                found.append(f"{d}/{name}")
    found.sort(key=_natural_key)
    return ["/iPod_Control/Music/" + rel for rel in found]


def build_entry(path, entry_header, known):
    ext = os.path.splitext(path)[1].lower()
    ftype, shuffle, bookmark = RULES[ext]
    entry = known.get(path)
    if entry is None or len(entry) != SD_ENTRY_LEN:
        hdr = bytearray(entry_header)
        hdr[29] = ftype
        entry = bytes(hdr) + encode_path(path)
    return entry[:555] + bytes([shuffle, bookmark]) + entry[557:558]


def smart_order(indices, groups, rng):
    """Spread tracks of the same group (album) apart; fall back to random."""
    by_group = {}
    for i in indices:
        by_group.setdefault(groups.get(i, ""), []).append(i)
    # place each group's tracks at evenly spaced fractional positions + jitter
    keyed = []
    for members in by_group.values():
        rng.shuffle(members)
        n = len(members)
        off = rng.random()
        for k, i in enumerate(members):
            keyed.append(((k + off) / n + rng.random() * 0.3 / n, i))
    keyed.sort()
    return [i for _, i in keyed]


def rebuild(mount, groups_for=None, rng=None):
    """Rebuild iTunesSD, iTunesStats, iTunesShuffle and iTunesPState.

    groups_for: optional function(ipod_path) -> album key used for smart shuffle.
    Returns a dict report.
    """
    rng = rng or random.Random()
    itunes = os.path.join(mount, "iPod_Control", "iTunes")
    sd_path = os.path.join(itunes, "iTunesSD")
    main, entry_hdr, known, _ = read_sd(sd_path)
    if not main or len(main) != SD_HEADER_LEN:
        main = DEFAULT_MAIN_HEADER
    if not entry_hdr or len(entry_hdr) != 33:
        entry_hdr = DEFAULT_ENTRY_HEADER

    paths = scan_music(mount)
    if len(paths) > 0xFFFF:
        raise ValueError("too many tracks")
    entries = [build_entry(p, entry_hdr, known) for p in paths]
    data = be3(len(entries)) + main[3:] + b"".join(entries)
    _atomic_write(sd_path, data)

    # iTunesStats
    _atomic_write(os.path.join(itunes, "iTunesStats"),
                  le3(len(entries)) + bytes(3) + (le3(18) + b"\xff" * 3 + bytes(12)) * len(entries))

    # iTunesShuffle
    shuffleable = [i for i, e in enumerate(entries) if e[555]]
    groups = {i: groups_for(paths[i]) for i in shuffleable} if groups_for else {}
    seq = smart_order(shuffleable, groups, rng) if groups else rng.sample(shuffleable, len(shuffleable))
    _atomic_write(os.path.join(itunes, "iTunesShuffle"), b"".join(le3(i) for i in seq))

    # iTunesPState
    ps_path = os.path.join(itunes, "iTunesPState")
    try:
        with open(ps_path, "rb") as f:
            ps = list(f.read())
    except OSError:
        ps = []
    if len(ps) != 21:
        ps = list(le3(29)) + [0] * 15 + list(le3(1))   # volume 29, FW ver 1.0
    ps[3:15] = [0] * 6 + [1] + [0] * 5                  # track 0, shuffle mode, start
    _atomic_write(ps_path, bytes(ps))

    os.sync()
    return {"tracks": len(entries), "paths": paths, "reused_entries": sum(p in known for p in paths)}


def _atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def check_format(sd_path):
    """Verify an iTunesSD against the rebuild_db.py layout. Returns list of problems."""
    problems = []
    with open(sd_path, "rb") as f:
        data = f.read()
    if len(data) < SD_HEADER_LEN:
        return ["file shorter than header"]
    count = int.from_bytes(data[0:3], "big")
    if data[3:9] != bytes([1, 6, 0, 0, 0, 18]):
        problems.append(f"header bytes 3..8 are {data[3:9].hex()} (rebuild_db.py: 010600000012)")
    if data[9:18] != bytes(9):
        problems.append("header bytes 9..17 not zero")
    if len(data) != SD_HEADER_LEN + count * SD_ENTRY_LEN:
        problems.append(f"size {len(data)} != 18 + {count} * 558")
    for n in range(count):
        e = data[SD_HEADER_LEN + n * SD_ENTRY_LEN:SD_HEADER_LEN + (n + 1) * SD_ENTRY_LEN]
        if len(e) < SD_ENTRY_LEN:
            break
        exp = bytearray(DEFAULT_ENTRY_HEADER)
        exp[29] = e[29]
        if e[:33] != bytes(exp):
            problems.append(f"entry {n}: header {e[:33].hex()} differs")
        p = decode_path(e)
        ext = os.path.splitext(p)[1].lower()
        if ext not in RULES:
            problems.append(f"entry {n}: unknown extension {p}")
            continue
        t, s, b = RULES[ext]
        if e[29] != t or e[555] != s or e[556] != b:
            problems.append(f"entry {n}: type/shuffle/bookmark {e[29]}/{e[555]}/{e[556]} != {t}/{s}/{b}")
        if e[33:555] != encode_path(p)[:522]:
            problems.append(f"entry {n}: path padding differs")
    return problems
