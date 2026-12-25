#!/usr/bin/env python3
"""Full-stack acceptance check for a Stage 2 native Silvasonic station (ADR-0042).

Strictly read-only operator tool (Python 3.11+ standard library only).  Verifies
the whole Stage 2 native stack — systemd units, status files, TCP listeners,
resource limits and idle worker RSS, host environment and credential files, the
native Rust Recorder (via sibling ``accept_recorder.py``), loopback Station API,
Gateway authentication, and SQLite schema version — without writing anything
under the data root, ``/etc``, ``/opt``, or ``/run``, creating no ``-wal`` or
``-shm`` files, sending no signals, and never printing any secret.

Exit codes:
    0  All checks passed.
    1  One or more checks failed, or an unexpected internal error occurred.
    2  CLI usage error (one JSON object on stdout).
    3  Not a Stage 2 station (no ``current`` release or manifest lacks a
       ``python_env`` artifact; runs no check).
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import grp
import importlib.util
import ipaddress
import json
import math
import os
import pwd
import re
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import traceback
import types
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, NoReturn

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_NOT_STAGE2 = 3

_THIS_DIR = Path(__file__).resolve().parent
_SIBLING_ACCEPT_RECORDER_PATH = _THIS_DIR / "accept_recorder.py"
_ACCEPT_RECORDER_SCRIPT = _THIS_DIR / "accept_recorder.py"
_INSTALL_SCRIPT = _THIS_DIR / "install.py"

_CURRENT_REL = "opt/silvasonic/current"
_RELEASES_REL = "opt/silvasonic/releases"
_OPT_DIR_REL = "opt/silvasonic"
_OPT_ALLOWED_ENTRIES: frozenset[str] = frozenset({"releases", "current", "previous"})
_INSTALL_STATE_DIR_REL = "var/lib/silvasonic-install"
_ETC_DIR_REL = "etc/silvasonic"
_STATION_ENV_REL = "etc/silvasonic/station.env"
_STATION_ID_REL = "etc/silvasonic/station-id"
_GATEWAY_ENV_REL = "etc/silvasonic/gateway.env"
_FLEET_ENV_REL = "etc/silvasonic/fleet.env"
_NETWORK_HELPER_MARKER_REL = "etc/silvasonic/network-helper.enabled"
_CREDENTIALS_DIR_REL = "etc/silvasonic/credentials"
_ENCRYPTION_KEY_REL = f"{_CREDENTIALS_DIR_REL}/encryption-key"
_FLEET_TOKEN_REL = f"{_CREDENTIALS_DIR_REL}/fleet-token"
_ETC_ALLOWED_ENTRIES: frozenset[str] = frozenset(
    {
        "station.env",
        "station-id",
        "gateway.env",
        "fleet.env",
        "network-helper.enabled",
        "credentials",
        "stage2-migration",
    }
)
_CREDENTIALS_ALLOWED_ENTRIES: frozenset[str] = frozenset({"encryption-key", "fleet-token"})
_HOST_TARGET_REL = "etc/systemd/system/silvasonic.target"
_HOST_TARGET_DROPIN_DIR_REL = "etc/systemd/system/silvasonic.target.d"
_RELEASE_TARGET_REL = "deploy/native/stage2/systemd/silvasonic.target"

_DEFAULT_DATA_ROOT = "/var/lib/silvasonic"
_DEFAULT_RUNTIME_PATH = "/run/silvasonic"
_DEFAULT_API_URL = "http://127.0.0.1:8000"
_DEFAULT_GATEWAY_ADDRESS = ":80"
_DEFAULT_GATEWAY_URL = "http://127.0.0.1:80"

_API_LOOPBACK_HOST = "127.0.0.1"
_API_PORT = 8000
_FORBIDDEN_PORTS: frozenset[int] = frozenset({6379, 9100, 9200, 9500})
_IDLE_WORKERS: tuple[str, ...] = ("birdnet", "bats")
_IDLE_WORKER_MAX_MIB = 100
_IDLE_WORKER_MAX_BYTES = _IDLE_WORKER_MAX_MIB * 1024 * 1024
_MIB = 1024 * 1024
_MEMORY_CLASS_UNIT = "silvasonic-memory-class.service"
_MEMORY_CLASS_THRESHOLD_BYTES = 4096 * _MIB
_STANDARD_WORKER_LIMITS_BYTES: dict[str, tuple[int, int]] = {
    "silvasonic-birdnet.service": (448 * _MIB, 512 * _MIB),
    "silvasonic-bats.service": (448 * _MIB, 512 * _MIB),
}
_HIGH_WORKER_LIMITS_BYTES: dict[str, tuple[int, int]] = {
    "silvasonic-birdnet.service": (1024 * _MIB, 1152 * _MIB),
    "silvasonic-bats.service": (512 * _MIB, 640 * _MIB),
}
_MEMTOTAL_RE = re.compile(r"^MemTotal:\s*(\d+)\s*(kB|KiB|mB|MB|MiB|B)?\s*$", re.MULTILINE)
_UINT64_MAX = (1 << 64) - 1
_HTTP_TIMEOUT_S = 10.0
_MAX_SECRET_SCAN_BYTES = 64 * 1024

_FORBIDDEN_STATION_ENV_KEY_SUFFIXES: tuple[str, ...] = (
    "_KEY",
    "_PASS",
    "_PASSWORD",
    "_TOKEN",
    "_SECRET",
    "_HASH",
)

# Units that deliberately write no /run/silvasonic/<id>/status.json file.
_NO_STATUS_FILE_UNITS: frozenset[str] = frozenset(
    {
        "caddy.service",
        "silvasonic-network-helper.service",
        "silvasonic-memory-class.service",
        "silvasonic-database-migrate.service",
        "silvasonic-database-recover.service",
    }
)

_SS_USER_RE = re.compile(r'\("([^"]*)",pid=(\d+)')
_CGROUP_UNIT_RE = re.compile(r"(silvasonic-[A-Za-z0-9@._-]+\.service|caddy\.service)\b")
_VMRSS_RE = re.compile(r"^VmRSS:\s*(\d+)\s*(kB|KiB|B|mB|MB|MiB)?\s*$", re.MULTILINE)
_AUTH_HEADER_RE = re.compile(r"(?i)(Authorization\s*:\s*(?:(?:Bearer|Basic|Token)\s+)?)\S+")
_SECRET_ENV_KEY_RE = re.compile(
    r"(?i)(?:PASSWORD|PASSWD|PASS$|SECRET|TOKEN|HASH|CREDENTIAL|API_KEY|"
    r"ENCRYPTION_KEY|PRIVATE_KEY|PASSPHRASE|AUTH|SALT|COOKIE|SIGNING|_KEY$|^KEY$)"
)
_FALLBACK_SECRET_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{20,}"), "<REDACTED>"),
    (re.compile(r"\$argon2(?:id|i|d)\$[^\s'\",}\]]+"), "<REDACTED>"),
    (re.compile(r"\bsft_[A-Za-z0-9_-]{6,}\b"), "<REDACTED>"),
    (re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}=(?![A-Za-z0-9_=-])"), "<REDACTED>"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}"), r"\1<REDACTED>"),
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|HASH|CREDENTIAL|"
            r"API_KEY|ENCRYPTION_KEY|PRIVATE_KEY)[A-Z0-9_]*)\s*=\s*([^\s'\",}\]]+)"
        ),
        r"\1=<REDACTED>",
    ),
    (re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@"), r"\1<REDACTED>:<REDACTED>@"),
)

_CANONICAL_CHECK_ORDER: dict[str, int] = {
    name: idx
    for idx, name in enumerate(
        (
            "units",
            "status_files",
            "listeners",
            "resources",
            "host_files",
            "recorder",
            "api",
            "gateway",
            "database",
            "station_id",
        )
    )
}

_SQLITE_STATION_ID_NO_SHM_HELPER = """
import json, os, re, sqlite3, stat, struct, sys, urllib.parse

def _wal_checksum(data, s0, s1, big_endian):
    fmt = ">2I" if big_endian else "<2I"
    for x0, x1 in struct.iter_unpack(fmt, data):
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1

def _pread_exact(fd, size, offset):
    chunks = []
    rem = size
    pos = offset
    while rem > 0:
        chunk = os.pread(fd, rem, pos)
        if not chunk:
            break
        chunks.append(chunk)
        rem -= len(chunk)
        pos += len(chunk)
    return b"".join(chunks)

def _scan_wal_committed_offsets(wal_fd, wal_size):
    if wal_size < 32:
        return None, {}, 0
    hdr = _pread_exact(wal_fd, 32, 0)
    if len(hdr) < 32:
        return None, {}, 0
    magic, fmt_ver, page_size, _ckpt, salt1, salt2, hdr_s0, hdr_s1 = struct.unpack(">8I", hdr)
    if (
        magic not in (0x377F0682, 0x377F0683)
        or fmt_ver != 3007000
        or page_size < 512
        or page_size > 65536
        or (page_size & (page_size - 1)) != 0
    ):
        return None, {}, 0
    big_endian = magic == 0x377F0683
    s0, s1 = _wal_checksum(hdr[:24], 0, 0, big_endian)
    if (s0, s1) != (hdr_s0, hdr_s1):
        return None, {}, 0
    frame_size = 24 + page_size
    offset = 32
    committed = {}
    pending = {}
    committed_db_size = 0
    while offset + frame_size <= wal_size:
        frame = _pread_exact(wal_fd, frame_size, offset)
        if len(frame) < frame_size:
            break
        fhdr = frame[:24]
        page = frame[24:]
        pgno, db_size, fs1, fs2, f_s0, f_s1 = struct.unpack(">6I", fhdr)
        if (fs1, fs2) != (salt1, salt2):
            break
        s0, s1 = _wal_checksum(fhdr[:8], s0, s1, big_endian)
        s0, s1 = _wal_checksum(page, s0, s1, big_endian)
        if (s0, s1) != (f_s0, f_s1):
            break
        pending[pgno] = offset + 24
        if db_size != 0:
            committed.update(pending)
            pending.clear()
            committed_db_size = db_size
            for stale_pgno in [k for k in committed if k > committed_db_size]:
                del committed[stale_pgno]
        offset += frame_size
    return page_size, committed, committed_db_size

def _read_varint(buf, pos):
    val = 0
    for _ in range(8):
        if pos >= len(buf):
            raise ValueError("truncated SQLite varint")
        b = buf[pos]
        pos += 1
        val = (val << 7) | (b & 0x7F)
        if (b & 0x80) == 0:
            return val, pos
    if pos >= len(buf):
        raise ValueError("truncated 9-byte SQLite varint")
    b = buf[pos]
    pos += 1
    return (val << 8) | b, pos

def _decode_record(payload, encoding):
    hdr_len, pos = _read_varint(payload, 0)
    if hdr_len > len(payload) or hdr_len < pos:
        raise ValueError("invalid SQLite record header")
    stypes = []
    while pos < hdr_len:
        st, pos = _read_varint(payload, pos)
        stypes.append(st)
    bpos = hdr_len
    vals = []
    for st in stypes:
        if st == 0:
            vals.append(None)
        elif st == 1:
            vals.append(struct.unpack(">b", payload[bpos : bpos + 1])[0])
            bpos += 1
        elif st == 2:
            vals.append(struct.unpack(">h", payload[bpos : bpos + 2])[0])
            bpos += 2
        elif st == 3:
            vals.append(int.from_bytes(payload[bpos : bpos + 3], "big", signed=True))
            bpos += 3
        elif st == 4:
            vals.append(struct.unpack(">i", payload[bpos : bpos + 4])[0])
            bpos += 4
        elif st == 5:
            vals.append(int.from_bytes(payload[bpos : bpos + 6], "big", signed=True))
            bpos += 6
        elif st == 6:
            vals.append(struct.unpack(">q", payload[bpos : bpos + 8])[0])
            bpos += 8
        elif st == 7:
            vals.append(struct.unpack(">d", payload[bpos : bpos + 8])[0])
            bpos += 8
        elif st == 8:
            vals.append(0)
        elif st == 9:
            vals.append(1)
        elif st >= 12 and (st % 2 == 0):
            n = (st - 12) // 2
            vals.append(payload[bpos : bpos + n])
            bpos += n
        elif st >= 13 and (st % 2 == 1):
            n = (st - 13) // 2
            vals.append(payload[bpos : bpos + n].decode(encoding))
            bpos += n
        else:
            raise ValueError(f"unsupported SQLite serial type {st}")
    return vals

def _parse_settings_col_indices(sql_text):
    if not isinstance(sql_text, str):
        return 0, 1
    m = re.search(r"\\((.*)\\)", sql_text, re.DOTALL)
    if not m:
        return 0, 1
    cols = []
    depth = 0
    cur = []
    for ch in m.group(1):
        if ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            cols.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        cols.append("".join(cur).strip())
    names = []
    for col in cols:
        first = col.split(None, 1)[0].strip('"`[]').lower() if col else ""
        if first in ("constraint", "primary", "unique", "check", "foreign"):
            continue
        names.append(first)
    if "section" in names and "value" in names:
        return names.index("section"), names.index("value")
    return 0, 1

def _read_station_id_wal_overlay(db_fd, wal_fd, page_size, committed, committed_db_size):
    def read_page(pgno):
        if pgno < 1 or (committed_db_size > 0 and pgno > committed_db_size):
            raise ValueError(f"SQLite page {pgno} out of bounds")
        wal_off = committed.get(pgno)
        if wal_off is not None:
            data = _pread_exact(wal_fd, page_size, wal_off)
        else:
            data = _pread_exact(db_fd, page_size, (pgno - 1) * page_size)
        if len(data) != page_size:
            raise ValueError(f"short read for SQLite page {pgno}")
        return data

    page1 = read_page(1)
    if len(page1) < 100 or page1[:16] != b"SQLite format 3\\x00":
        raise ValueError("not a valid SQLite database header")
    raw_ps = struct.unpack(">H", page1[16:18])[0]
    db_ps = 65536 if raw_ps == 1 else raw_ps
    if db_ps != page_size:
        raise ValueError(f"WAL page size {page_size} disagrees with DB header {db_ps}")
    usable = page_size - page1[20]
    if usable < 480:
        raise ValueError("invalid SQLite usable page size")
    enc_code = struct.unpack(">I", page1[56:60])[0]
    encoding = {1: "utf-8", 2: "utf-16-le", 3: "utf-16-be"}.get(enc_code, "utf-8")

    def read_payload(page, pos, payload_len, max_local):
        if payload_len <= max_local:
            return page[pos : pos + payload_len]
        min_local = ((usable - 12) * 32 // 255) - 23
        k = min_local + ((payload_len - min_local) % (usable - 4))
        local_len = k if k <= max_local else min_local
        chunks = [page[pos : pos + local_len]]
        ovf = struct.unpack(">I", page[pos + local_len : pos + local_len + 4])[0]
        rem = payload_len - local_len
        seen_ovf = set()
        while rem > 0:
            if ovf < 1 or ovf in seen_ovf:
                raise ValueError("corrupt SQLite overflow page chain")
            seen_ovf.add(ovf)
            ovf_page = read_page(ovf)
            next_ovf = struct.unpack(">I", ovf_page[:4])[0]
            take = min(rem, usable - 4)
            chunks.append(ovf_page[4 : 4 + take])
            rem -= take
            ovf = next_ovf
        return b"".join(chunks)

    def iter_btree_records(root_pgno):
        stack = [root_pgno]
        visited = set()
        while stack:
            pgno = stack.pop()
            if pgno in visited:
                raise ValueError("cycle in SQLite B-tree")
            visited.add(pgno)
            page = read_page(pgno)
            hdr_off = 100 if pgno == 1 else 0
            ptype = page[hdr_off]
            cell_count = struct.unpack(">H", page[hdr_off + 3 : hdr_off + 5])[0]
            if ptype == 0x05:
                right_child = struct.unpack(">I", page[hdr_off + 8 : hdr_off + 12])[0]
                ptrs_off = hdr_off + 12
                children = []
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    children.append(struct.unpack(">I", page[cptr : cptr + 4])[0])
                stack.append(right_child)
                for child in reversed(children):
                    stack.append(child)
            elif ptype == 0x0D:
                ptrs_off = hdr_off + 8
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    plen, pos = _read_varint(page, cptr)
                    _rowid, pos = _read_varint(page, pos)
                    yield _decode_record(read_payload(page, pos, plen, usable - 35), encoding)
            elif ptype == 0x02:
                right_child = struct.unpack(">I", page[hdr_off + 8 : hdr_off + 12])[0]
                ptrs_off = hdr_off + 12
                max_local = ((usable - 12) * 64 // 255) - 23
                children = []
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    children.append(struct.unpack(">I", page[cptr : cptr + 4])[0])
                    plen, pos = _read_varint(page, cptr + 4)
                    yield _decode_record(read_payload(page, pos, plen, max_local), encoding)
                stack.append(right_child)
                for child in reversed(children):
                    stack.append(child)
            elif ptype == 0x0A:
                ptrs_off = hdr_off + 8
                max_local = ((usable - 12) * 64 // 255) - 23
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    plen, pos = _read_varint(page, cptr)
                    yield _decode_record(read_payload(page, pos, plen, max_local), encoding)
            else:
                raise ValueError(f"unexpected SQLite B-tree page type 0x{ptype:02x}")

    settings_root = None
    settings_sql = None
    for rec in iter_btree_records(1):
        if len(rec) >= 4 and rec[0] == "table" and rec[1] == "settings":
            settings_root = rec[3]
            settings_sql = rec[4] if len(rec) >= 5 else None
            break
    if not isinstance(settings_root, int) or settings_root < 1:
        return {"status": "absent"}
    sec_idx, val_idx = _parse_settings_col_indices(settings_sql)
    for rec in iter_btree_records(settings_root):
        if len(rec) > max(sec_idx, val_idx) and rec[sec_idx] == "station":
            raw_val = rec[val_idx]
            if raw_val is None:
                return {"status": "absent"}
            doc = json.loads(raw_val)
            if not isinstance(doc, dict):
                raise ValueError("settings.station row is not a JSON object")
            sid = doc.get("id")
            if sid is None or (isinstance(sid, str) and not sid.strip()):
                return {"status": "absent"}
            if not isinstance(sid, str):
                raise ValueError(f"settings.station.id must be a string, got {type(sid).__name__}")
            return {"status": "found", "station_id": sid.strip()}
    return {"status": "absent"}

def _query_station_id(con):
    con.execute("PRAGMA query_only = ON")
    tbl = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='settings'"
    ).fetchone()
    if tbl is None:
        return {"status": "absent"}
    row = con.execute("SELECT value FROM settings WHERE section='station'").fetchone()
    if row is None or row[0] is None:
        return {"status": "absent"}
    doc = json.loads(row[0])
    if not isinstance(doc, dict):
        raise ValueError("settings.station row is not a JSON object")
    sid = doc.get("id")
    if sid is None or (isinstance(sid, str) and not sid.strip()):
        return {"status": "absent"}
    if not isinstance(sid, str):
        raise ValueError(f"settings.station.id must be a string, got {type(sid).__name__}")
    return {"status": "found", "station_id": sid.strip()}

def _main():
    req = json.loads(sys.stdin.read())
    db_path = req["db_path"]
    st = os.lstat(db_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"database path is not a regular file: {db_path}")
    for attempt in range(2):
        wal_fd = -1
        db_fd = -1
        try:
            try:
                wal_fd = os.open(db_path + "-wal", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                wal_fd = -1
            if wal_fd >= 0:
                wst = os.fstat(wal_fd)
                if not stat.S_ISREG(wst.st_mode):
                    raise RuntimeError(f"database WAL path is not a regular file: {db_path}-wal")
                page_size, committed, committed_db_size = _scan_wal_committed_offsets(
                    wal_fd, wst.st_size
                )
                if committed and page_size is not None:
                    db_fd = os.open(db_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    try:
                        res = _read_station_id_wal_overlay(
                            db_fd, wal_fd, page_size, committed, committed_db_size
                        )
                        print(json.dumps(res))
                        return
                    except ValueError:
                        if attempt == 0:
                            continue
                        raise
        finally:
            if db_fd >= 0:
                os.close(db_fd)
            if wal_fd >= 0:
                os.close(wal_fd)
        if st.st_size == 0:
            print(json.dumps({"status": "absent"}))
            return
        uri = "file:" + urllib.parse.quote(db_path, safe="/") + "?mode=ro&immutable=1"
        con = sqlite3.connect(uri, uri=True, timeout=15.0)
        try:
            print(json.dumps(_query_station_id(con)))
            return
        finally:
            con.close()

try:
    _main()
except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""

_SQLITE_USER_VERSION_NO_SHM_HELPER = """
import json, os, sqlite3, stat, struct, sys, urllib.parse

def _wal_checksum(data, s0, s1, big_endian):
    fmt = ">2I" if big_endian else "<2I"
    for x0, x1 in struct.iter_unpack(fmt, data):
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1

def _read_wal_user_version(wal_path, base_ver):
    try:
        fd = os.open(wal_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return base_ver
    try:
        wst = os.fstat(fd)
        if not stat.S_ISREG(wst.st_mode):
            raise RuntimeError(f"database WAL path is not a regular file: {wal_path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            wal = fh.read()
    finally:
        if fd >= 0:
            os.close(fd)
    if len(wal) < 32:
        return base_ver
    magic, fmt_ver, page_size, _ckpt, salt1, salt2, hdr_s0, hdr_s1 = struct.unpack(">8I", wal[:32])
    if magic not in (0x377F0682, 0x377F0683) or fmt_ver != 3007000 or page_size < 512:
        return base_ver
    big_endian = magic == 0x377F0683
    s0, s1 = _wal_checksum(wal[:24], 0, 0, big_endian)
    if (s0, s1) != (hdr_s0, hdr_s1):
        return base_ver
    frame_size = 24 + page_size
    offset = 32
    committed_ver = base_ver
    pending_ver = None
    while offset + frame_size <= len(wal):
        fhdr = wal[offset : offset + 24]
        page = wal[offset + 24 : offset + frame_size]
        pgno, db_size, fs1, fs2, f_s0, f_s1 = struct.unpack(">6I", fhdr)
        if (fs1, fs2) != (salt1, salt2):
            break
        s0, s1 = _wal_checksum(fhdr[:8], s0, s1, big_endian)
        s0, s1 = _wal_checksum(page, s0, s1, big_endian)
        if (s0, s1) != (f_s0, f_s1):
            break
        if pgno == 1 and len(page) >= 64:
            pending_ver = struct.unpack(">i", page[60:64])[0]
        if db_size != 0 and pending_ver is not None:
            committed_ver = pending_ver
            pending_ver = None
        offset += frame_size
    return committed_ver

def _main():
    req = json.loads(sys.stdin.read())
    db_path = req["db_path"]
    st = os.lstat(db_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"database path is not a regular file: {db_path}")
    uri = "file:" + urllib.parse.quote(db_path, safe="/") + "?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    try:
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute("PRAGMA user_version").fetchone()
        version = int(row[0]) if row is not None else 0
    finally:
        conn.close()
    version = _read_wal_user_version(db_path + "-wal", version)
    print(json.dumps({"user_version": version}))

try:
    _main()
except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
    sys.stderr.write(f"{exc}\\n")
    sys.exit(1)
"""

_SAFE_REDACTION_STOPWORDS: frozenset[str] = frozenset(
    {
        "true",
        "false",
        "null",
        "none",
        "root",
        "admin",
        "silvasonic",
        "caddy",
        "active",
        "inactive",
        "skipped",
        "idle",
        "running",
        "success",
    }
)

_HELP_EPILOG = """exit codes:
  0  all acceptance checks passed
  1  one or more checks failed or an unexpected internal error occurred
  2  CLI usage error (one JSON object on stdout)
  3  not a Stage 2 station (no current release or manifest has no python_env artifact)
"""


def _load_sibling(cache_name: str, script_path: Path) -> types.ModuleType:
    """Import a sibling script beside ``accept_station.py`` without writing bytecode."""
    existing = sys.modules.get(cache_name)
    if existing is not None:
        return existing
    if not script_path.is_file():
        raise RuntimeError(f"cannot load sibling module at {script_path}")
    spec = importlib.util.spec_from_file_location(cache_name, script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load sibling module at {script_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[cache_name] = mod
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(cache_name, None)
        raise
    finally:
        sys.dont_write_bytecode = prev_dont_write
    return mod


def _install_mod() -> Any:
    return _load_sibling("_silvasonic_native_install", _INSTALL_SCRIPT)


def _try_install_mod() -> Any | None:
    """Return the sibling ``install`` module if available, else ``None``."""
    try:
        return _install_mod()
    except Exception as _exc:
        return None


def _recorder_mod() -> Any:
    return _load_sibling("_silvasonic_native_accept_recorder", _SIBLING_ACCEPT_RECORDER_PATH)


class _UsageError(RuntimeError):
    """CLI usage error converted to exit 2 JSON on stdout."""


class _NotStage2Error(RuntimeError):
    """Pre-check gate failure when target root is not a Stage 2 station (exit 3)."""

    def __init__(
        self,
        message: str,
        *,
        release_id: str | None = None,
        stage: int | None = None,
    ) -> None:
        super().__init__(message)
        self.release_id = release_id
        self.stage = stage


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser whose usage errors emit JSON through the outermost boundary."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        raise _UsageError(message)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent urllib from silently following HTTP redirects during probes."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


@dataclasses.dataclass(frozen=True)
class _Listener:
    """One parsed TCP LISTEN socket from ``ss -H -tlnp``."""

    local_raw: str
    host: str
    port: int
    processes: tuple[tuple[str, int], ...]


@dataclasses.dataclass(frozen=True)
class _GatewayAddressSpec:
    """Parsed Gateway bind target derived from ``SILVASONIC_GATEWAY_ADDRESS``."""

    probe_url: str
    listen_host: str | None
    listen_port: int
    is_hostname: bool = False


def _collect_secret_literals(
    root: Path | None,
    *,
    include_all_gateway_values: bool = False,
) -> list[str]:
    """Collect secret values from ``credentials/*`` and ``etc/silvasonic/*.env``.

    Never depends on sibling ``install.py`` being importable so the JSON boundary
    stays self-contained.  Matches ``install.py`` (RV2 L1, B5): bare values from
    env files are collected only for secret-bearing keys so non-secret usernames
    such as ``SILVASONIC_GATEWAY_USER=processor`` never mangle diagnostics.
    Pass ``include_all_gateway_values=True`` only when scrubbing unhandled
    exception text and tracebacks.
    """
    found: set[str] = set()
    inst = _try_install_mod()
    if inst is not None:
        with contextlib.suppress(Exception):
            found.update(inst._collect_credential_secrets(root))
            found.update(inst._collect_env_secrets(root))

    if root is not None:
        cred_dir = root / _CREDENTIALS_DIR_REL
        if cred_dir.is_dir() and not cred_dir.is_symlink():
            try:
                cred_entries = sorted(cred_dir.iterdir())
            except OSError as _exc:
                cred_entries = []
            for entry in cred_entries:
                if entry.is_symlink() or not entry.is_file():
                    continue
                try:
                    if entry.stat().st_size > _MAX_SECRET_SCAN_BYTES:
                        continue
                    raw_cred = entry.read_text(encoding="utf-8", errors="replace").strip()
                except OSError as _exc:
                    continue
                if len(raw_cred) >= 4:
                    found.add(raw_cred)
                for raw_line in raw_cred.splitlines():
                    stripped = raw_line.strip()
                    if len(stripped) >= 4:
                        found.add(stripped)

        etc_dir = root / "etc" / "silvasonic"
        if etc_dir.is_dir() and not etc_dir.is_symlink():
            try:
                env_entries = sorted(etc_dir.iterdir())
            except OSError as _exc:
                env_entries = []
            for env_path in env_entries:
                if (
                    not env_path.name.endswith(".env")
                    or env_path.is_symlink()
                    or not env_path.is_file()
                ):
                    continue
                try:
                    if env_path.stat().st_size > _MAX_SECRET_SCAN_BYTES:
                        continue
                    raw = env_path.read_text(encoding="utf-8", errors="replace")
                except OSError as _exc:
                    continue
                for raw_line in raw.splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val_raw = val.strip()
                    val_unquoted = val_raw.strip("'\"")
                    if env_path.name == "station.env" and key in {
                        "SILVASONIC_DATA_ROOT",
                        "SILVASONIC_RUNTIME_PATH",
                    }:
                        continue
                    if env_path.name == "gateway.env" and key == "SILVASONIC_GATEWAY_ADDRESS":
                        continue
                    found.add(line)
                    is_secret_key = bool(_SECRET_ENV_KEY_RE.search(key))
                    if not is_secret_key and not (
                        include_all_gateway_values and env_path.name == "gateway.env"
                    ):
                        continue
                    for candidate in (val_raw, val_unquoted):
                        if (
                            len(candidate) >= 4
                            and candidate.lower() not in _SAFE_REDACTION_STOPWORDS
                        ):
                            found.add(candidate)

    return sorted(found, key=len, reverse=True)


def _redact_text(text: str, literals: list[str]) -> str:
    """Scrub collected secret literals and secret patterns from ``text``."""
    inst = _try_install_mod()
    patterns = (
        inst._SECRET_REDACTION_PATTERNS
        if inst is not None and hasattr(inst, "_SECRET_REDACTION_PATTERNS")
        else _FALLBACK_SECRET_REDACTION_PATTERNS
    )
    result = text
    for literal in literals:
        if literal and literal in result:
            result = result.replace(literal, "<REDACTED>")
    for pattern, repl in patterns:
        result = pattern.sub(repl, result)
    result = _AUTH_HEADER_RE.sub(r"\1<REDACTED>", result)
    return result


def _redact_obj(obj: Any, *, root: Path | None) -> Any:
    """Recursively scrub secrets from every string value in a JSON structure."""
    literals = _collect_secret_literals(root, include_all_gateway_values=False)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _redact_text(node, literals)
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return [_walk(item) for item in node]
        if isinstance(node, dict):
            return {k: _walk(v) for k, v in node.items()}
        return node

    return _walk(obj)


def _order_checks(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order completed checks into canonical A1..A9 order while preserving unknown items."""
    return sorted(
        checks,
        key=lambda item: _CANONICAL_CHECK_ORDER.get(str(item.get("name", "")), 999),
    )


def _compute_totals(checks: list[dict[str, Any]]) -> dict[str, int]:
    """Summarize check counts and warning totals."""
    skipped = sum(1 for c in checks if c.get("skipped") is True)
    failed = sum(1 for c in checks if not c.get("ok"))
    passed = sum(1 for c in checks if c.get("ok") and not c.get("skipped"))
    warnings = sum(
        len(c.get("warnings", [])) for c in checks if isinstance(c.get("warnings"), list)
    )
    return {
        "total": len(checks),
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "warnings": warnings,
    }


def _parse_env_file_raw(path: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """Parse ``KEY=VALUE`` lines preserving raw values (no quote stripping)."""
    entries: list[tuple[str, str]] = []
    errors: list[str] = []
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            errors.append(f"{path.name}: malformed line {lineno}")
            continue
        key, val = line.split("=", 1)
        entries.append((key.strip(), val.strip()))
    return entries, errors


def _parse_gateway_address(raw_addr: str | None) -> _GatewayAddressSpec:
    """Derive default loopback probe URL and expected Caddy listener from Caddy address."""
    raw = (raw_addr or "").strip()
    if not raw or raw.startswith(("'", '"')) or raw.endswith(("'", '"')):
        raw = _DEFAULT_GATEWAY_ADDRESS

    scheme = "http"
    rest = raw
    if "://" in rest:
        parsed_scheme, rest = rest.split("://", 1)
        if parsed_scheme.lower() in ("http", "https"):
            scheme = parsed_scheme.lower()
    rest = rest.split("/", 1)[0].strip()
    default_port = 443 if scheme == "https" else 80

    host = ""
    port = default_port
    if rest.startswith("["):
        closing = rest.find("]")
        if closing == -1:
            return _GatewayAddressSpec(_DEFAULT_GATEWAY_URL, None, 80)
        host = rest[1:closing]
        tail = rest[closing + 1 :]
        if tail.startswith(":") and tail[1:].isdigit():
            port = int(tail[1:])
        elif tail:
            return _GatewayAddressSpec(_DEFAULT_GATEWAY_URL, None, 80)
    elif rest.startswith(":"):
        if rest[1:].isdigit():
            port = int(rest[1:])
        else:
            return _GatewayAddressSpec(_DEFAULT_GATEWAY_URL, None, 80)
    elif ":" in rest:
        h_part, p_part = rest.rsplit(":", 1)
        if p_part.isdigit():
            host = h_part
            port = int(p_part)
        else:
            return _GatewayAddressSpec(_DEFAULT_GATEWAY_URL, None, 80)
    else:
        host = rest

    if port < 1 or port > 65535:
        return _GatewayAddressSpec(_DEFAULT_GATEWAY_URL, None, 80)

    if host in ("", "*", "0.0.0.0"):
        return _GatewayAddressSpec(f"{scheme}://127.0.0.1:{port}", None, port)
    if host == "::":
        return _GatewayAddressSpec(f"{scheme}://[::1]:{port}", None, port)

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError as _exc:
        return _GatewayAddressSpec(f"{scheme}://{host}:{port}", None, port, is_hostname=True)

    if ip_obj.version == 6:
        return _GatewayAddressSpec(f"{scheme}://[{host}]:{port}", str(ip_obj), port)
    return _GatewayAddressSpec(f"{scheme}://{host}:{port}", str(ip_obj), port)


def _read_gateway_address_from_env(root: Path) -> str | None:
    """Best-effort read of ``SILVASONIC_GATEWAY_ADDRESS`` from ``gateway.env``."""
    gw_path = root / _GATEWAY_ENV_REL
    if not gw_path.is_file() or gw_path.is_symlink():
        return None
    try:
        entries, _ = _parse_env_file_raw(gw_path)
    except (OSError, UnicodeDecodeError) as _exc:
        return None
    mapping = dict(entries)
    return mapping.get("SILVASONIC_GATEWAY_ADDRESS")


def _parse_signed_int_prop(raw: str | None) -> int | None:
    """Parse a possibly negative integer property from ``systemctl show``."""
    if raw is None:
        return None
    text = raw.strip()
    if not text or text in ("infinity", "[not set]"):
        return None
    try:
        return int(text)
    except ValueError as _exc:
        return None


def _parse_uint_prop(raw: str | None) -> int | None:
    """Parse a non-negative uint64 property, treating ``UINT64_MAX`` as unset."""
    val = _parse_signed_int_prop(raw)
    if val is None or val < 0 or val >= _UINT64_MAX:
        return None
    return val


def _parse_systemd_timestamp(raw: str | None) -> dt.datetime | None:
    """Parse a systemd UTC/RFC3339/unix timestamp into an aware UTC ``datetime``."""
    if not raw:
        return None
    text = raw.strip()
    if not text or text in ("n/a", "0", "[not set]"):
        return None
    rec = _recorder_mod()
    iso_dt = rec._try_parse_iso_utc(text)
    if iso_dt is not None:
        return iso_dt
    if text.startswith("@"):
        try:
            return dt.datetime.fromtimestamp(float(text[1:]), tz=dt.UTC)
        except (ValueError, OSError) as _exc:
            return None
    for suffix in (" UTC", " GMT"):
        if text.endswith(suffix):
            stem = text[: -len(suffix)].strip()
            for fmt in (
                "%a %Y-%m-%d %H:%M:%S.%f",
                "%a %Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S",
            ):
                try:
                    return dt.datetime.strptime(stem, fmt).replace(tzinfo=dt.UTC)
                except ValueError as _exc:
                    continue
    return None


def _systemctl_is_active_state(unit: str) -> tuple[bool, str]:
    """Return ``(is_active, state_text)`` from ``systemctl is-active``."""
    proc = _recorder_mod()._run_tool(["systemctl", "is-active", unit])
    state = proc.stdout.strip() or proc.stderr.strip() or f"exit-{proc.returncode}"
    return (proc.returncode == 0 and state == "active"), state


def _systemctl_is_enabled_state(unit: str) -> tuple[bool, str]:
    """Return ``(is_enabled, state_text)`` from ``systemctl is-enabled``."""
    proc = _recorder_mod()._run_tool(["systemctl", "is-enabled", unit])
    state = proc.stdout.strip() or proc.stderr.strip() or f"exit-{proc.returncode}"
    return (proc.returncode == 0 and state in ("enabled", "enabled-runtime")), state


def _systemctl_list_active_recorders() -> tuple[list[str], str | None]:
    """Return sorted active ``silvasonic-recorder@*.service`` units."""
    proc = _recorder_mod()._run_tool(
        [
            "systemctl",
            "list-units",
            "--type=service",
            "--state=active",
            "--no-legend",
            "--no-pager",
            "--plain",
            "silvasonic-recorder@*.service",
        ]
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return [], f"systemctl list-units failed: {detail}"
    units: list[str] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].startswith("silvasonic-recorder@") and parts[0].endswith(".service"):
            units.append(parts[0])
    return sorted(set(units)), None


def _systemctl_show(
    unit: str,
    props: list[str],
    *,
    timestamp_utc: bool = False,
) -> tuple[dict[str, str], str | None]:
    """Read systemd unit properties via ``systemctl show``."""
    rec = _recorder_mod()
    cmd = ["systemctl", "show"]
    if timestamp_utc:
        cmd.append("--timestamp=utc")
    cmd.extend(["-p", ",".join(props), unit])
    proc = rec._run_tool(cmd)
    if proc.returncode != 0 and timestamp_utc:
        proc = rec._run_tool(["systemctl", "show", "-p", ",".join(props), unit])
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return {}, f"systemctl show {unit} failed: {detail}"
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out, None


def _parse_unit_wants_from_text(text: str, current: list[str]) -> list[str]:
    """Apply ``[Unit] Wants=`` directives from one systemd unit or drop-in file."""
    result = list(current)
    section = ""
    raw_lines = text.splitlines()
    joined_lines: list[str] = []
    buf = ""
    for raw in raw_lines:
        stripped = raw.strip()
        if not buf and (not stripped or stripped.startswith(("#", ";"))):
            continue
        if raw.rstrip().endswith("\\"):
            buf += raw.rstrip()[:-1] + " "
        else:
            joined_lines.append((buf + raw).strip())
            buf = ""
    if buf.strip():
        joined_lines.append(buf.strip())

    for line in joined_lines:
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section != "Unit" or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.strip() != "Wants":
            continue
        val_stripped = val.strip()
        if not val_stripped:
            result = []
            continue
        for token in val_stripped.split():
            if token not in result:
                result.append(token)
    return result


def _discover_target_wants(root: Path, release_dir: Path) -> tuple[list[str], str | None]:
    """Read ``silvasonic.target`` ``Wants=`` from the host tree or installed release."""
    host_target = root / _HOST_TARGET_REL
    rel_target = release_dir / _RELEASE_TARGET_REL
    source_path = host_target if host_target.is_file() else rel_target
    if not source_path.is_file():
        return [], (f"silvasonic.target unit file not found at {host_target} or {rel_target}")
    try:
        wants = _parse_unit_wants_from_text(source_path.read_text(encoding="utf-8"), [])
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"cannot read {source_path}: {exc}"

    dropin_dir = root / _HOST_TARGET_DROPIN_DIR_REL
    if dropin_dir.is_dir():
        for conf in sorted(dropin_dir.glob("*.conf")):
            if not conf.is_file():
                continue
            try:
                wants = _parse_unit_wants_from_text(conf.read_text(encoding="utf-8"), wants)
            except (OSError, UnicodeDecodeError) as exc:
                return wants, f"cannot read drop-in {conf}: {exc}"
    return wants, None


def _read_proc_cgroup_unit(root: Path, pid: int) -> str | None:
    """Return the Silvasonic or Caddy systemd unit name from ``/proc/<pid>/cgroup``."""
    if pid <= 0:
        return None
    cg_path = root / "proc" / str(pid) / "cgroup"
    try:
        text = cg_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as _exc:
        return None
    match = _CGROUP_UNIT_RE.search(text)
    return match.group(1) if match else None


def _read_proc_vm_rss_bytes(root: Path, pid: int) -> tuple[int | None, str | None]:
    """Read ``VmRSS`` from ``<root>/proc/<pid>/status`` in bytes."""
    if pid <= 0:
        return None, "invalid MainPID (<= 0)"
    status_path = root / "proc" / str(pid) / "status"
    try:
        text = status_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"cannot read {status_path}: {exc}"
    match = _VMRSS_RE.search(text)
    if match is None:
        return None, f"VmRSS not found in {status_path}"
    value = int(match.group(1))
    unit = (match.group(2) or "kB").lower()
    if unit == "b":
        return value, None
    if unit in ("mb", "mib"):
        return value * 1024 * 1024, None
    return value * 1024, None


def _read_effective_memory_bytes(root: Path) -> tuple[int | None, str | None]:
    """Read host effective memory in bytes strictly under ``root`` (matching ``ConditionMemory=``).

    Reads ``MemTotal`` from ``<root>/proc/meminfo`` (never falling back to host
    ``/proc/meminfo``) and caps it by ``<root>/sys/fs/cgroup/memory.max`` when that
    file holds a finite positive byte limit (the container memory limit systemd's
    ``ConditionMemory=`` evaluates against).
    """
    meminfo_path = root / "proc" / "meminfo"
    if meminfo_path.is_symlink():
        return None, f"refusing symlink meminfo path: {meminfo_path}"
    try:
        raw = meminfo_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"cannot read host memory from {meminfo_path}: {exc}"
    match = _MEMTOTAL_RE.search(raw)
    if match is None:
        return None, f"MemTotal line missing or malformed in {meminfo_path}"
    raw_val = int(match.group(1))
    unit = (match.group(2) or "kB").lower()
    if unit == "b":
        total_bytes = raw_val
    elif unit in ("mb", "mib"):
        total_bytes = raw_val * 1024 * 1024
    else:
        total_bytes = raw_val * 1024
    if total_bytes <= 0:
        return None, f"MemTotal must be positive in {meminfo_path}, got {raw_val}"

    cg_max_path = root / "sys" / "fs" / "cgroup" / "memory.max"
    if cg_max_path.is_file() and not cg_max_path.is_symlink():
        with contextlib.suppress(OSError, UnicodeDecodeError):
            cg_raw = cg_max_path.read_text(encoding="utf-8").strip()
            if cg_raw.isdigit():
                cg_bytes = int(cg_raw)
                if cg_bytes > 0:
                    total_bytes = min(total_bytes, cg_bytes)
    return total_bytes, None


def _parse_ss_local_addr(local: str) -> tuple[str, int] | None:
    """Parse an ``ss`` local ``address:port`` column into ``(host, port)``."""
    raw = local.strip()
    if not raw:
        return None
    if raw.startswith("["):
        closing = raw.find("]")
        if closing == -1:
            return None
        host = raw[1:closing]
        tail = raw[closing + 1 :]
        if not tail.startswith(":") or not tail[1:].isdigit():
            return None
        port = int(tail[1:])
    else:
        if ":" not in raw:
            return None
        host, port_str = raw.rsplit(":", 1)
        if not port_str.isdigit():
            return None
        port = int(port_str)
    if "%" in host:
        host = host.split("%", 1)[0]
    return host, port


def _parse_ss_output(stdout: str) -> list[_Listener]:
    """Parse ``ss -H -tlnp`` stdout lines into ``_Listener`` records."""
    listeners: list[_Listener] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) < 4 or parts[0] != "LISTEN":
            continue
        parsed_addr = _parse_ss_local_addr(parts[3])
        if parsed_addr is None:
            continue
        host, port = parsed_addr
        proc_col = " ".join(parts[5:]) if len(parts) > 5 else ""
        procs = tuple((name, int(pid_str)) for name, pid_str in _SS_USER_RE.findall(proc_col))
        listeners.append(_Listener(local_raw=parts[3], host=host, port=port, processes=procs))
    return listeners


def _is_loopback_host(host: str) -> bool:
    """Return True iff ``host`` is a loopback IP address (never wildcard or LAN)."""
    if host in ("", "*", "0.0.0.0", "::"):
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError as _exc:
        return False


def _is_wildcard_host(host: str) -> bool:
    """Return True iff ``host`` is a wildcard bind address in ``ss`` output."""
    return host in ("", "*", "0.0.0.0", "::")


def _http_get_probe(url: str) -> tuple[int | None, bytes, str | None]:
    """Perform a plain loopback HTTP GET without proxies, redirects, or credentials."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=_HTTP_TIMEOUT_S) as resp:
            return int(resp.status), resp.read(), None
    except urllib.error.HTTPError as exc:
        body = b""
        with contextlib.suppress(OSError):
            body = exc.read()
        return int(exc.code), body, None
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return None, b"", str(exc)


def _snapshot_nrestarts(units: list[str]) -> dict[str, int | None]:
    """Read ``NRestarts`` for each unit in ``units``."""
    out: dict[str, int | None] = {}
    for unit in units:
        props, err = _systemctl_show(unit, ["NRestarts"])
        out[unit] = None if err else _parse_uint_prop(props.get("NRestarts"))
    return out


def _check_units(
    *,
    root: Path,
    release_id: str,
    release_dir: Path,
    target_wants: list[str],
    target_wants_error: str | None,
    fleet_enabled: bool,
    network_helper_enabled: bool,
    network_helper_uses_marker: bool = False,
    active_recorders: list[str],
    recorders_list_error: str | None,
    before_nrestarts: dict[str, int | None],
    after_nrestarts: dict[str, int | None],
    hotplugged_recorders: set[str] | None = None,
    before_recorders_list_error: str | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
    """A1 ``units``: target, recover/migrate, caddy, optional units, exe release, NRestarts."""
    inst = _install_mod()
    rec = _recorder_mod()
    issues: list[str] = []
    warnings: list[str] = []
    hotplugged = hotplugged_recorders or set()
    unit_details: dict[str, dict[str, Any]] = {}
    cached_props: dict[str, dict[str, str]] = {}

    if target_wants_error:
        issues.append(target_wants_error)
    elif not target_wants:
        issues.append("silvasonic.target declares no Wants= units")
    if before_recorders_list_error:
        issues.append(f"pre-window Recorder listing failed: {before_recorders_list_error}")
    if recorders_list_error:
        issues.append(recorders_list_error)

    target_enabled, target_enabled_state = _systemctl_is_enabled_state("silvasonic.target")
    target_active, target_active_state = _systemctl_is_active_state("silvasonic.target")
    if not target_enabled:
        issues.append(f"silvasonic.target is not enabled (state={target_enabled_state})")
    if not target_active:
        issues.append(f"silvasonic.target is not active (state={target_active_state})")

    stage2_pending: bool | None
    managed_state_error: str | None = None
    try:
        stage2_pending = bool(inst._is_stage2_start_pending(root))
    except Exception as exc:
        stage2_pending = None
        managed_state_error = str(exc)
        issues.append(managed_state_error)
    else:
        if stage2_pending:
            state_path = inst._resolve_managed_state_path(root)
            try:
                state_display = "/" + state_path.relative_to(root).as_posix()
            except ValueError as _exc:
                state_display = str(state_path)
            issues.append(f"stage2_start_pending is true in {state_display}")

    def _inspect_long_running_unit(
        unit: str,
        *,
        expected_active: bool,
        check_release_exe: bool,
        extra_props: list[str] | None = None,
    ) -> dict[str, Any]:
        is_active, active_state = _systemctl_is_active_state(unit)
        query_props = [
            "MainPID",
            "NRestarts",
            "Result",
            "ActiveState",
            "SubState",
            "User",
            "MemoryCurrent",
            "MemoryHigh",
            "MemoryMax",
        ]
        if extra_props:
            query_props.extend(extra_props)
        props, show_err = _systemctl_show(unit, query_props)
        cached_props[unit] = props
        u_issues: list[str] = []
        if show_err:
            u_issues.append(show_err)

        pid = _parse_uint_prop(props.get("MainPID")) or 0
        exe = rec._read_proc_exe(root, pid) if is_active else None
        exe_release = inst._release_from_exe(root, exe) if exe else None
        nr_before = before_nrestarts.get(unit)
        nr_after = after_nrestarts.get(unit)
        if nr_after is None:
            nr_after = _parse_uint_prop(props.get("NRestarts"))

        if expected_active:
            if not is_active:
                u_issues.append(f"unit is not active (state={active_state})")
            elif check_release_exe and not rec._exe_in_release(root, exe, release_id):
                u_issues.append(
                    f"main process exe {exe!r} is not from current release {release_id!r}"
                )
            if nr_before is None and unit in hotplugged:
                if nr_after is None:
                    u_issues.append(
                        f"NRestarts unavailable (before={nr_before!r}, after={nr_after!r})"
                    )
                elif nr_after > 0:
                    u_issues.append(
                        "Recorder plugged in during window already restarted "
                        f"(NRestarts={nr_after})"
                    )
                else:
                    warnings.append(
                        f"{unit}: plugged in during observation window "
                        f"(no pre-window NRestarts baseline; NRestarts={nr_after})"
                    )
            elif nr_before is None or nr_after is None:
                u_issues.append(f"NRestarts unavailable (before={nr_before!r}, after={nr_after!r})")
            elif nr_after != nr_before:
                u_issues.append(f"NRestarts changed during window ({nr_before} -> {nr_after})")
        elif is_active or active_state == "failed":
            u_issues.append(
                f"unit must be inactive when optional gate is absent (state={active_state})"
            )

        info = {
            "expected_active": expected_active,
            "active": is_active,
            "state": active_state,
            "main_pid": pid,
            "exe": exe,
            "release": exe_release,
            "n_restarts_before": nr_before,
            "n_restarts_after": nr_after,
            "issues": u_issues,
        }
        unit_details[unit] = info
        issues.extend(f"{unit}: {msg}" for msg in u_issues)
        return info

    # 1. Every unit in silvasonic.target's Wants=
    for unit in target_wants:
        if unit == "silvasonic-fleet-agent.service" and not fleet_enabled:
            _inspect_long_running_unit(unit, expected_active=False, check_release_exe=False)
        elif unit == "silvasonic-network-helper.service":
            continue
        else:
            _inspect_long_running_unit(unit, expected_active=True, check_release_exe=True)

    # 2. silvasonic-database-migrate.service (Type=oneshot, RemainAfterExit=yes)
    mig_unit = "silvasonic-database-migrate.service"
    mig_active, mig_state = _systemctl_is_active_state(mig_unit)
    mig_props, mig_err = _systemctl_show(
        mig_unit, ["Result", "ActiveState", "SubState", "NRestarts"]
    )
    cached_props[mig_unit] = mig_props
    mig_result = mig_props.get("Result", "")
    mig_nr_before = before_nrestarts.get(mig_unit)
    mig_nr_after = after_nrestarts.get(mig_unit)
    mig_issues: list[str] = []
    if mig_err:
        mig_issues.append(mig_err)
    if not mig_active:
        mig_issues.append(f"unit is not active/exited (state={mig_state})")
    if mig_result != "success":
        mig_issues.append(f"Result={mig_result!r}, expected 'success'")
    if mig_nr_before is not None and mig_nr_after is not None and mig_nr_after != mig_nr_before:
        mig_issues.append(f"NRestarts changed during window ({mig_nr_before} -> {mig_nr_after})")
    issues.extend(f"{mig_unit}: {msg}" for msg in mig_issues)

    # 2b. silvasonic-database-recover.service (when shipped by the release, ADR-0056 P2)
    rec_db_unit = "silvasonic-database-recover.service"
    has_recover_unit = rec_db_unit in inst._release_stage2_service_units(release_dir)
    rec_db_summary: dict[str, Any] = {"checked": False}
    if has_recover_unit:
        rdb_active, rdb_state = _systemctl_is_active_state(rec_db_unit)
        rdb_props, rdb_err = _systemctl_show(
            rec_db_unit, ["Result", "ActiveState", "SubState", "NRestarts"]
        )
        cached_props[rec_db_unit] = rdb_props
        rdb_result = rdb_props.get("Result", "")
        rdb_nr_before = before_nrestarts.get(rec_db_unit)
        rdb_nr_after = after_nrestarts.get(rec_db_unit)
        rdb_issues: list[str] = []
        if rdb_err:
            rdb_issues.append(rdb_err)
        if not rdb_active:
            rdb_issues.append(f"unit is not active/exited (state={rdb_state})")
        if rdb_result != "success":
            rdb_issues.append(f"Result={rdb_result!r}, expected 'success'")
        if rdb_nr_before is not None and rdb_nr_after is not None and rdb_nr_after != rdb_nr_before:
            rdb_issues.append(
                f"NRestarts changed during window ({rdb_nr_before} -> {rdb_nr_after})"
            )
        issues.extend(f"{rec_db_unit}: {msg}" for msg in rdb_issues)
        rec_db_summary = {
            "checked": True,
            "active": rdb_active,
            "state": rdb_state,
            "result": rdb_result,
            "issues": rdb_issues,
        }

    # 2c. silvasonic-memory-class.service (when shipped by the release, ADR-0056 §2.7 P6b).
    # Active/exited on > 4096 MiB hosts; skipped (inactive/dead, Result=success) on <= 4096 MiB.
    has_memory_class_unit = _MEMORY_CLASS_UNIT in inst._release_stage2_service_units(release_dir)
    mc_summary: dict[str, Any] = {"checked": False}
    if has_memory_class_unit:
        mc_active, mc_state = _systemctl_is_active_state(_MEMORY_CLASS_UNIT)
        mc_props, mc_err = _systemctl_show(
            _MEMORY_CLASS_UNIT, ["Result", "ActiveState", "SubState", "NRestarts"]
        )
        cached_props[_MEMORY_CLASS_UNIT] = mc_props
        mc_result = mc_props.get("Result", "")
        mc_active_state = mc_props.get("ActiveState", mc_state)
        mc_nr_before = before_nrestarts.get(_MEMORY_CLASS_UNIT)
        mc_nr_after = after_nrestarts.get(_MEMORY_CLASS_UNIT)
        mc_issues: list[str] = []
        if mc_err:
            mc_issues.append(mc_err)
        if mc_active_state == "failed" or mc_state == "failed":
            mc_issues.append(f"unit entered failed state (state={mc_active_state})")
        if mc_result != "success":
            mc_issues.append(f"Result={mc_result!r}, expected 'success'")
        if mc_nr_before is not None and mc_nr_after is not None and mc_nr_after != mc_nr_before:
            mc_issues.append(f"NRestarts changed during window ({mc_nr_before} -> {mc_nr_after})")
        issues.extend(f"{_MEMORY_CLASS_UNIT}: {msg}" for msg in mc_issues)
        mc_summary = {
            "checked": True,
            "active": mc_active,
            "state": mc_active_state,
            "result": mc_result,
            "issues": mc_issues,
        }

    # 3. caddy.service
    caddy_info = _inspect_long_running_unit(
        "caddy.service", expected_active=True, check_release_exe=False
    )

    # 4. silvasonic-network-helper.service (marker-gated on P4+, else is-enabled)
    nh_unit = "silvasonic-network-helper.service"
    if network_helper_uses_marker:
        if network_helper_enabled:
            nh_info = _inspect_long_running_unit(
                nh_unit, expected_active=True, check_release_exe=True
            )
            nh_summary: dict[str, Any] = {
                "enabled": True,
                "checked": True,
                "marker_present": True,
                **nh_info,
            }
        else:
            nh_info = _inspect_long_running_unit(
                nh_unit, expected_active=False, check_release_exe=False
            )
            nh_summary = {
                "enabled": False,
                "checked": False,
                "marker_present": False,
                **nh_info,
            }
    else:
        nh_summary = {"enabled": network_helper_enabled, "checked": False}
        if network_helper_enabled:
            nh_info = _inspect_long_running_unit(
                nh_unit, expected_active=True, check_release_exe=True
            )
            nh_summary = {"enabled": True, "checked": True, **nh_info}

    # 5. Active Recorder units
    recorder_extra_props = ["OOMScoreAdjust", "Nice", "CPUWeight", "IOWeight"]
    for rec_unit in active_recorders:
        _inspect_long_running_unit(
            rec_unit,
            expected_active=True,
            check_release_exe=True,
            extra_props=recorder_extra_props,
        )

    check_doc: dict[str, Any] = {
        "name": "units",
        "ok": not issues,
        "issues": issues,
        "warnings": warnings,
        "target_enabled": target_enabled,
        "target_active": target_active,
        "stage2_start_pending": stage2_pending,
        **({"managed_state_error": managed_state_error} if managed_state_error else {}),
        "fleet_env_present": fleet_enabled,
        "database_migrate": {
            "active": mig_active,
            "state": mig_state,
            "result": mig_result,
            "issues": mig_issues,
        },
        "database_recover": rec_db_summary,
        "memory_class": mc_summary,
        "caddy": {
            "active": caddy_info["active"],
            "n_restarts_before": caddy_info["n_restarts_before"],
            "n_restarts_after": caddy_info["n_restarts_after"],
        },
        "network_helper": nh_summary,
        "units": unit_details,
    }
    return check_doc, cached_props


def _status_id_for_unit(unit: str) -> str | None:
    """Derive the ``/run/silvasonic/<id>/status.json`` directory name for ``unit``."""
    if unit in _NO_STATUS_FILE_UNITS:
        return None
    if unit.startswith("silvasonic-recorder@") and unit.endswith(".service"):
        return unit.removeprefix("silvasonic-recorder@").removesuffix(".service")
    if unit.startswith("silvasonic-") and unit.endswith(".service"):
        return unit.removeprefix("silvasonic-").removesuffix(".service")
    return None


def _check_status_files(
    *,
    runtime_dir: Path,
    release_id: str,
    target_wants: list[str],
    fleet_enabled: bool,
    active_recorders: list[str],
    hotplugged_recorders: set[str] | None = None,
) -> dict[str, Any]:
    """A2 ``status_files``: every status-writing service has a fresh, matching-version file."""
    rec = _recorder_mod()
    issues: list[str] = []
    warnings: list[str] = []
    hotplugged = hotplugged_recorders or set()
    services_out: dict[str, dict[str, Any]] = {}

    expected: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for unit in target_wants:
        if unit == "silvasonic-fleet-agent.service" and not fleet_enabled:
            continue
        svc_id = _status_id_for_unit(unit)
        if svc_id is not None and svc_id not in seen_ids:
            seen_ids.add(svc_id)
            expected.append((unit, svc_id))

    for rec_unit in active_recorders:
        inst_id = _status_id_for_unit(rec_unit)
        if inst_id is not None and inst_id not in seen_ids:
            seen_ids.add(inst_id)
            expected.append((rec_unit, inst_id))

    for unit, svc_id in expected:
        status_path = runtime_dir / svc_id / "status.json"
        doc, age_s, status_err = rec.read_and_validate_status(
            status_path, expected_instance_id=svc_id
        )
        svc_issues: list[str] = []
        if doc is None or age_s is None:
            detail = status_err or "status.json missing or unreadable"
            if unit in hotplugged:
                warnings.append(
                    f"{unit}: status.json not yet available for Recorder plugged in during window "
                    f"({detail})"
                )
            else:
                svc_issues.append(detail)
        else:
            interval_raw = doc.get("interval_s")
            interval_s = float(interval_raw) if interval_raw is not None else 10.0
            fresh_limit = max(30.0, 3.0 * interval_s)
            if age_s > fresh_limit:
                stale_msg = f"status is stale (age {age_s:.1f}s > {fresh_limit:.1f}s)"
                if unit in hotplugged:
                    warnings.append(
                        f"{unit}: status.json not yet fresh for Recorder plugged in during window "
                        f"({stale_msg})"
                    )
                else:
                    svc_issues.append(stale_msg)
            actual_ver = doc.get("version")
            if actual_ver != release_id:
                svc_issues.append(
                    f"status version {actual_ver!r} != current release {release_id!r}"
                )

        services_out[svc_id] = {
            "unit": unit,
            "path": str(status_path),
            "age_s": round(age_s, 3) if age_s is not None else None,
            "version": doc.get("version") if isinstance(doc, dict) else None,
            "issues": svc_issues,
        }
        issues.extend(f"{svc_id}: {msg}" for msg in svc_issues)

    return {
        "name": "status_files",
        "ok": not issues,
        "issues": issues,
        "warnings": warnings,
        "runtime_path": str(runtime_dir),
        "services": services_out,
    }


def _check_listeners(
    *,
    root: Path,
    gateway_spec: _GatewayAddressSpec,
    unit_props: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """A3 ``listeners``: verify TCP sockets via ``ss -H -tlnp``."""
    proc = _recorder_mod()._run_tool(["ss", "-H", "-tlnp"])
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return {
            "name": "listeners",
            "ok": False,
            "issues": [f"ss -H -tlnp failed: {detail}"],
            "api_ok": False,
            "gateway_ok": False,
            "forbidden_ports_found": [],
            "non_loopback_silvasonic": [],
            "listeners": [],
        }

    listeners = _parse_ss_output(proc.stdout)

    # Map known PIDs to their systemd unit names.
    pid_to_unit: dict[int, str] = {}
    for unit_name, props in unit_props.items():
        pid = _parse_uint_prop(props.get("MainPID"))
        if pid and pid > 0:
            pid_to_unit[pid] = unit_name

    def _units_for_listener(item: _Listener) -> set[str]:
        found: set[str] = set()
        for proc_name, pid in item.processes:
            if pid in pid_to_unit:
                found.add(pid_to_unit[pid])
            else:
                cg_unit = _read_proc_cgroup_unit(root, pid)
                if cg_unit:
                    found.add(cg_unit)
                elif proc_name == "caddy":
                    found.add("caddy.service")
        return found

    issues: list[str] = []
    forbidden_found: list[int] = []
    non_loopback_silvasonic: list[dict[str, Any]] = []
    api_valid_listener = False
    api_bad_listeners: list[str] = []
    gateway_listener_found = False
    any_proc_info = any(bool(item.processes) for item in listeners)

    for item in listeners:
        units = _units_for_listener(item)
        silvasonic_units = sorted(u for u in units if u.startswith("silvasonic-"))
        is_caddy = "caddy.service" in units or any(name == "caddy" for name, _ in item.processes)
        is_api = "silvasonic-api.service" in units

        if item.port in _FORBIDDEN_PORTS:
            forbidden_found.append(item.port)
            issues.append(f"forbidden port {item.port} has a TCP listener on {item.local_raw}")

        if silvasonic_units and not _is_loopback_host(item.host):
            non_loopback_silvasonic.append({"local": item.local_raw, "units": silvasonic_units})
            issues.append(
                f"Silvasonic unit(s) {', '.join(silvasonic_units)} listen on non-loopback "
                f"address {item.local_raw}"
            )

        # API listener rule: strictly 127.0.0.1:8000 only.
        if is_api:
            if item.host == _API_LOOPBACK_HOST and item.port == _API_PORT:
                api_valid_listener = True
            else:
                api_bad_listeners.append(item.local_raw)
        elif item.port == _API_PORT and not is_caddy:
            if item.host == _API_LOOPBACK_HOST and not item.processes:
                api_valid_listener = True
            elif item.host != _API_LOOPBACK_HOST:
                api_bad_listeners.append(item.local_raw)

        # Gateway (Caddy) listener rule: Caddyfile has no `bind` directive, so an
        # IP-literal site address still listens on the wildcard socket for that port.
        if item.port == gateway_spec.listen_port and (is_caddy or not any_proc_info):
            if gateway_spec.listen_host is None:
                if _is_wildcard_host(item.host) or (gateway_spec.is_hostname and bool(item.host)):
                    gateway_listener_found = True
            elif item.host == gateway_spec.listen_host or _is_wildcard_host(item.host):
                gateway_listener_found = True

    if not api_valid_listener:
        issues.append(f"Station API is not listening on {_API_LOOPBACK_HOST}:{_API_PORT}")
    for bad in api_bad_listeners:
        issues.append(f"Station API listener found outside {_API_LOOPBACK_HOST}:{_API_PORT}: {bad}")
    if not gateway_listener_found:
        expected_label = (
            f"{gateway_spec.listen_host}:{gateway_spec.listen_port}"
            if gateway_spec.listen_host
            else f"*:{gateway_spec.listen_port}"
        )
        issues.append(f"Caddy is not listening on the Gateway address ({expected_label})")

    api_ok = api_valid_listener and not api_bad_listeners
    return {
        "name": "listeners",
        "ok": not issues,
        "issues": issues,
        "api_ok": api_ok,
        "gateway_ok": gateway_listener_found,
        "forbidden_ports_found": sorted(set(forbidden_found)),
        "non_loopback_silvasonic": non_loopback_silvasonic,
        "listeners": [
            {
                "local": item.local_raw,
                "host": item.host,
                "port": item.port,
                "processes": [{"name": n, "pid": p} for n, p in item.processes],
            }
            for item in listeners
        ],
    }


def _check_resources(
    *,
    root: Path,
    data_root_dir: Path,
    runtime_dir: Path,
    target_wants: list[str],
    fleet_enabled: bool,
    network_helper_enabled: bool,
    active_recorders: list[str],
    unit_props: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """A4 ``resources``: Recorder QoS, MemoryCurrent < MemoryHigh, idle worker RSS <= 100 MiB."""
    rec = _recorder_mod()
    issues: list[str] = []
    recorders_out: dict[str, dict[str, Any]] = {}
    memory_out: dict[str, dict[str, Any]] = {}
    idle_workers_out: dict[str, dict[str, Any]] = {}

    # 1. Recorder QoS properties
    expected_qos: dict[str, int] = {
        "OOMScoreAdjust": -999,
        "Nice": -10,
        "CPUWeight": 1000,
        "IOWeight": 1000,
    }
    for rec_unit in active_recorders:
        props = unit_props.get(rec_unit)
        if props is None or not all(k in props for k in expected_qos):
            props, _ = _systemctl_show(
                rec_unit, [*expected_qos.keys(), "MemoryCurrent", "MemoryHigh"]
            )
        r_issues: list[str] = []
        observed: dict[str, int | None] = {}
        for key, want in expected_qos.items():
            val = _parse_signed_int_prop(props.get(key))
            observed[key] = val
            if val != want:
                r_issues.append(f"{key}={val!r}, expected {want}")
        recorders_out[rec_unit] = {
            "oom_score_adjust": observed["OOMScoreAdjust"],
            "nice": observed["Nice"],
            "cpu_weight": observed["CPUWeight"],
            "io_weight": observed["IOWeight"],
            "issues": r_issues,
        }
        issues.extend(f"{rec_unit}: {msg}" for msg in r_issues)

    # 2. Every active Silvasonic unit with MemoryHigh has MemoryCurrent below it
    candidate_units: list[str] = []
    for unit in target_wants:
        if unit == "silvasonic-fleet-agent.service" and not fleet_enabled:
            continue
        if unit == "silvasonic-network-helper.service" and not network_helper_enabled:
            continue
        if unit not in candidate_units:
            candidate_units.append(unit)
    if network_helper_enabled and "silvasonic-network-helper.service" not in candidate_units:
        candidate_units.append("silvasonic-network-helper.service")
    for rec_unit in active_recorders:
        if rec_unit not in candidate_units:
            candidate_units.append(rec_unit)

    for unit in candidate_units:
        props = unit_props.get(unit)
        if props is None:
            props, _ = _systemctl_show(unit, ["ActiveState", "MemoryCurrent", "MemoryHigh"])
        if props.get("ActiveState") != "active":
            continue
        mem_high = _parse_uint_prop(props.get("MemoryHigh"))
        mem_current = _parse_uint_prop(props.get("MemoryCurrent"))
        m_issues: list[str] = []
        if mem_high is not None:
            if mem_current is None:
                m_issues.append(f"MemoryCurrent unavailable (MemoryHigh={mem_high})")
            elif mem_current >= mem_high:
                m_issues.append(
                    f"MemoryCurrent ({mem_current} bytes) >= MemoryHigh ({mem_high} bytes)"
                )
        memory_out[unit] = {
            "memory_current": mem_current,
            "memory_high": mem_high,
            "issues": m_issues,
        }
        issues.extend(f"{unit}: {msg}" for msg in m_issues)

    # 3. Idle workers without marker: active, activity == "idle", VmRSS <= 100 MiB
    markers_dir = data_root_dir / "config" / "modules"
    for worker in _IDLE_WORKERS:
        unit = f"silvasonic-{worker}.service"
        marker = markers_dir / f"{worker}.enabled"
        if marker.is_file():
            idle_workers_out[worker] = {
                "unit": unit,
                "marker_present": True,
                "issues": [],
            }
            continue

        w_issues: list[str] = []
        is_active, active_state = _systemctl_is_active_state(unit)
        props = unit_props.get(unit)
        if props is None:
            props, _ = _systemctl_show(unit, ["MainPID"])
        pid = _parse_uint_prop(props.get("MainPID")) or 0

        if not is_active:
            w_issues.append(f"idle worker is not active (state={active_state})")

        status_path = runtime_dir / worker / "status.json"
        doc, _, status_err = rec.read_and_validate_status(status_path, expected_instance_id=worker)
        activity: str | None = None
        if doc is None:
            w_issues.append(f"cannot verify idle activity ({status_err})")
        else:
            raw_act = doc.get("activity")
            activity = raw_act if isinstance(raw_act, str) else None
            if activity != "idle":
                w_issues.append(f"activity={activity!r} without marker, expected 'idle'")

        rss_bytes, rss_err = _read_proc_vm_rss_bytes(root, pid)
        rss_mib = round(rss_bytes / (1024 * 1024), 2) if rss_bytes is not None else None
        if rss_err is not None or rss_bytes is None:
            w_issues.append(rss_err or "VmRSS unavailable")
        elif rss_bytes > _IDLE_WORKER_MAX_BYTES:
            w_issues.append(
                f"idle VmRSS {rss_mib:.2f} MiB exceeds {_IDLE_WORKER_MAX_MIB} MiB limit"
            )

        idle_workers_out[worker] = {
            "unit": unit,
            "marker_present": False,
            "active": is_active,
            "activity": activity,
            "vm_rss_bytes": rss_bytes,
            "vm_rss_mib": rss_mib,
            "limit_mib": _IDLE_WORKER_MAX_MIB,
            "issues": w_issues,
        }
        issues.extend(f"{unit}: {msg}" for msg in w_issues)

    # 4. Worker MemoryHigh/MemoryMax limits in force match the host's memory class (ADR-0056 §2.7).
    eff_mem_bytes, mem_err = _read_effective_memory_bytes(root)
    memory_class: str | None = None
    worker_limits_out: dict[str, dict[str, Any]] = {}
    if mem_err is not None or eff_mem_bytes is None:
        issues.append(mem_err or "host effective memory unavailable")
    else:
        memory_class = "high" if eff_mem_bytes > _MEMORY_CLASS_THRESHOLD_BYTES else "standard"
        expected_table = (
            _HIGH_WORKER_LIMITS_BYTES if memory_class == "high" else _STANDARD_WORKER_LIMITS_BYTES
        )
        for worker_unit, (exp_high, exp_max) in expected_table.items():
            props = unit_props.get(worker_unit)
            if props is None or "MemoryHigh" not in props or "MemoryMax" not in props:
                props, _ = _systemctl_show(worker_unit, ["MemoryHigh", "MemoryMax"])
            obs_high = _parse_uint_prop(props.get("MemoryHigh"))
            obs_max = _parse_uint_prop(props.get("MemoryMax"))
            wl_issues: list[str] = []
            if obs_high != exp_high:
                wl_issues.append(
                    f"MemoryHigh={obs_high!r} bytes, expected {exp_high} bytes "
                    f"({exp_high // _MIB}M) for {memory_class} memory class"
                )
            if obs_max != exp_max:
                wl_issues.append(
                    f"MemoryMax={obs_max!r} bytes, expected {exp_max} bytes "
                    f"({exp_max // _MIB}M) for {memory_class} memory class"
                )
            worker_limits_out[worker_unit] = {
                "memory_high": obs_high,
                "expected_memory_high": exp_high,
                "memory_max": obs_max,
                "expected_memory_max": exp_max,
                "issues": wl_issues,
            }
            issues.extend(f"{worker_unit}: {msg}" for msg in wl_issues)

    return {
        "name": "resources",
        "ok": not issues,
        "issues": issues,
        "memory_class": memory_class,
        "effective_memory_bytes": eff_mem_bytes,
        "worker_limits": worker_limits_out,
        "recorders": recorders_out,
        "memory": memory_out,
        "idle_workers": idle_workers_out,
    }


def _check_mode_and_owner(
    path: Path,
    *,
    label: str,
    expect_dir: bool,
    expected_mode: int,
    expected_uid: int | None,
    expected_gid: int | None,
) -> tuple[os.stat_result | None, list[str]]:
    """Inspect ``path`` with ``os.lstat`` and verify file type, mode, and ownership."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, [f"{label} missing at {path}"]
    except OSError as exc:
        return None, [f"cannot inspect {label} at {path}: {exc}"]

    errs: list[str] = []
    if stat.S_ISLNK(st.st_mode):
        errs.append(f"{label} must not be a symlink")
        return st, errs
    if expect_dir and not stat.S_ISDIR(st.st_mode):
        errs.append(f"{label} must be a directory")
    if not expect_dir and not stat.S_ISREG(st.st_mode):
        errs.append(f"{label} must be a regular file")

    actual_mode = stat.S_IMODE(st.st_mode)
    if actual_mode != expected_mode:
        errs.append(f"{label} mode is {actual_mode:04o}, expected {expected_mode:04o}")
    if expected_uid is not None and st.st_uid != expected_uid:
        errs.append(f"{label} uid is {st.st_uid}, expected {expected_uid}")
    if expected_gid is not None and st.st_gid != expected_gid:
        errs.append(f"{label} gid is {st.st_gid}, expected {expected_gid}")
    return st, errs


def _check_host_files(
    *,
    root: Path,
    release_dir: Path,
    data_root_dir: Path,
    fleet_enabled: bool,
    target_wants: list[str],
    active_recorders: list[str],
    unit_props: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """A5 ``host_files``: station.env, gateway.env, credentials, install state, and data root."""
    inst = _install_mod()
    issues: list[str] = []

    enforce_real_root = root == Path("/") or os.geteuid() == 0
    expected_root_uid = 0 if enforce_real_root else os.geteuid()
    expected_root_gid = 0 if enforce_real_root else os.getegid()

    # 1. Data root ownership (must not be root; must match station units' User=)
    dr_issues: list[str] = []
    dr_uid: int | None = None
    dr_gid: int | None = None
    dr_user: str | None = None
    dr_group: str | None = None
    dr_not_root = False
    dr_matches_units = True

    try:
        dr_st = os.lstat(data_root_dir)
    except OSError as exc:
        dr_issues.append(f"data root missing or unreadable at {data_root_dir}: {exc}")
    else:
        if stat.S_ISLNK(dr_st.st_mode) or not stat.S_ISDIR(dr_st.st_mode):
            dr_issues.append(f"data root is not a real directory: {data_root_dir}")
        else:
            dr_uid = dr_st.st_uid
            dr_gid = dr_st.st_gid
            try:
                dr_user = pwd.getpwuid(dr_uid).pw_name
            except KeyError:
                dr_user = str(dr_uid)
            try:
                dr_group = grp.getgrgid(dr_gid).gr_name
            except KeyError:
                dr_group = str(dr_gid)
            if dr_uid == 0 or dr_user == "root":
                dr_issues.append(f"data root {data_root_dir} is owned by root (uid 0)")
            else:
                dr_not_root = True

            station_units = [
                u
                for u in (*target_wants, *active_recorders)
                if u not in ("silvasonic-network-helper.service", "caddy.service")
                and not (u == "silvasonic-fleet-agent.service" and not fleet_enabled)
            ]
            for unit in station_units:
                props = unit_props.get(unit)
                if props is None or props.get("ActiveState") != "active":
                    continue
                unit_user = props.get("User", "").strip()
                if unit_user not in (dr_user, str(dr_uid)):
                    dr_matches_units = False
                    dr_issues.append(
                        f"data root owner {dr_user!r} (uid={dr_uid}) does not match "
                        f"{unit} User={unit_user!r}"
                    )

    issues.extend(dr_issues)

    # 2. station.env (optional per ADR-0056 §2.6; path keys optional when file exists)
    station_env_path = root / _STATION_ENV_REL
    st_env_stat: os.stat_result | None = None
    st_env_issues: list[str] = []
    forbidden_keys: list[str] = []
    if station_env_path.exists() or station_env_path.is_symlink():
        st_env_stat, st_env_issues = _check_mode_and_owner(
            station_env_path,
            label="station.env",
            expect_dir=False,
            expected_mode=0o640,
            expected_uid=expected_root_uid,
            expected_gid=dr_gid,
        )
        if st_env_stat is not None and stat.S_ISREG(st_env_stat.st_mode):
            try:
                entries, parse_errs = _parse_env_file_raw(station_env_path)
                st_env_issues.extend(parse_errs)
                seen_keys = {k for k, _ in entries}
                env_map = dict(entries)
                for opt_path_key in ("SILVASONIC_DATA_ROOT", "SILVASONIC_RUNTIME_PATH"):
                    if opt_path_key in env_map:
                        try:
                            inst._validate_abs_env_path(opt_path_key, env_map[opt_path_key])
                        except Exception as exc:
                            st_env_issues.append(f"station.env invalid {opt_path_key}: {exc}")
                if "SILVASONIC_REDIS_URL" in seen_keys:
                    forbidden_keys.append("SILVASONIC_REDIS_URL")
                    st_env_issues.append("station.env must not define SILVASONIC_REDIS_URL")
                for key in sorted(seen_keys):
                    if key.upper().endswith(_FORBIDDEN_STATION_ENV_KEY_SUFFIXES):
                        forbidden_keys.append(key)
                        st_env_issues.append(f"station.env contains forbidden secret key {key}")
            except UnicodeDecodeError as _exc:
                st_env_issues.append("station.env is not valid UTF-8")
            except OSError as exc:
                st_env_issues.append(f"cannot read station.env: {exc}")
    issues.extend(st_env_issues)

    # 3. gateway.env (reports booleans ONLY, never values)
    gw_env_path = root / _GATEWAY_ENV_REL
    gw_stat, gw_issues = _check_mode_and_owner(
        gw_env_path,
        label="gateway.env",
        expect_dir=False,
        expected_mode=0o600,
        expected_uid=expected_root_uid,
        expected_gid=expected_root_gid,
    )
    hash_present = False
    hash_unquoted = False
    if gw_stat is not None and stat.S_ISREG(gw_stat.st_mode):
        try:
            gw_entries, gw_parse_errs = _parse_env_file_raw(gw_env_path)
            gw_issues.extend(gw_parse_errs)
            gw_map = dict(gw_entries)
            raw_hash = gw_map.get("SILVASONIC_GATEWAY_PASSWORD_HASH")
            if raw_hash is None or not raw_hash.strip():
                gw_issues.append(
                    "gateway.env: SILVASONIC_GATEWAY_PASSWORD_HASH is missing or empty"
                )
            else:
                val = raw_hash.strip()
                has_quotes = val.startswith(("'", '"')) or val.endswith(("'", '"'))
                unquoted = val.strip("'\"")
                hash_present = bool(unquoted)
                hash_unquoted = not has_quotes
                if not hash_present:
                    gw_issues.append(
                        "gateway.env: SILVASONIC_GATEWAY_PASSWORD_HASH is missing or empty"
                    )
                if has_quotes:
                    gw_issues.append(
                        "gateway.env: SILVASONIC_GATEWAY_PASSWORD_HASH must not have "
                        "surrounding quotes"
                    )
        except UnicodeDecodeError as _exc:
            gw_issues.append("gateway.env is not valid UTF-8")
        except OSError as exc:
            gw_issues.append(f"cannot read gateway.env: {exc}")
    hash_ok = hash_present and hash_unquoted
    issues.extend(gw_issues)

    # 4. /etc/silvasonic/credentials/
    creds_dir = root / _CREDENTIALS_DIR_REL
    creds_stat, creds_issues = _check_mode_and_owner(
        creds_dir,
        label="credentials directory",
        expect_dir=True,
        expected_mode=0o700,
        expected_uid=expected_root_uid,
        expected_gid=expected_root_gid,
    )
    enc_path = root / _ENCRYPTION_KEY_REL
    enc_stat, enc_issues = _check_mode_and_owner(
        enc_path,
        label="credentials/encryption-key",
        expect_dir=False,
        expected_mode=0o600,
        expected_uid=expected_root_uid,
        expected_gid=expected_root_gid,
    )
    if enc_stat is not None and stat.S_ISREG(enc_stat.st_mode) and enc_stat.st_size == 0:
        enc_issues.append("credentials/encryption-key is empty")
    creds_issues.extend(enc_issues)

    fleet_token_ok: bool | None = None
    if fleet_enabled:
        ft_path = root / _FLEET_TOKEN_REL
        ft_stat, ft_issues = _check_mode_and_owner(
            ft_path,
            label="credentials/fleet-token",
            expect_dir=False,
            expected_mode=0o600,
            expected_uid=expected_root_uid,
            expected_gid=expected_root_gid,
        )
        if ft_stat is not None and stat.S_ISREG(ft_stat.st_mode) and ft_stat.st_size == 0:
            ft_issues.append("credentials/fleet-token is empty")
        fleet_token_ok = not ft_issues
        creds_issues.extend(ft_issues)

    issues.extend(creds_issues)

    # 4b. /etc/silvasonic/station-id (optional on pre-P4, 0644 root:root UUID when present)
    station_id_path = root / _STATION_ID_REL
    sid_stat: os.stat_result | None = None
    sid_issues: list[str] = []
    sid_valid = False
    if station_id_path.exists() or station_id_path.is_symlink():
        sid_stat, sid_issues = _check_mode_and_owner(
            station_id_path,
            label="station-id",
            expect_dir=False,
            expected_mode=0o644,
            expected_uid=expected_root_uid,
            expected_gid=expected_root_gid,
        )
        if sid_stat is not None and stat.S_ISREG(sid_stat.st_mode):
            try:
                raw_sid = station_id_path.read_text(encoding="utf-8").strip()
                if not raw_sid:
                    sid_issues.append("station-id is empty")
                else:
                    uuid.UUID(raw_sid)
                    sid_valid = True
            except (UnicodeDecodeError, ValueError) as _exc:
                sid_issues.append("station-id does not contain a valid UUID")
            except OSError as exc:
                sid_issues.append(f"cannot read station-id: {exc}")
    issues.extend(sid_issues)

    # 4c. /etc/silvasonic/ holds identity and operator settings only (ADR-0056 §2.1 rule 2 / R3)
    etc_layout_issues: list[str] = []
    etc_layout_warnings: list[str] = []
    etc_extra_entries: list[str] = []
    etc_dir = root / _ETC_DIR_REL
    if etc_dir.is_dir() and not etc_dir.is_symlink():
        try:
            etc_names = sorted(os.listdir(etc_dir))
        except OSError as exc:
            etc_layout_issues.append(f"cannot list {etc_dir}: {exc}")
        else:
            for entry_name in etc_names:
                if entry_name in _ETC_ALLOWED_ENTRIES:
                    continue
                if entry_name == "recorder":
                    rec_path = etc_dir / "recorder"
                    if rec_path.is_dir() and not rec_path.is_symlink():
                        etc_layout_warnings.append(
                            "/etc/silvasonic/recorder/ is a pre-cutover Stage 1 directory; "
                            "remove it once Stage 1 rollback is no longer needed"
                        )
                        continue
                etc_extra_entries.append(entry_name)
                etc_layout_issues.append(
                    f"/etc/silvasonic contains non-identity entry {entry_name!r}"
                )
    if creds_dir.is_dir() and not creds_dir.is_symlink():
        try:
            cred_names = sorted(os.listdir(creds_dir))
        except OSError as exc:
            etc_layout_issues.append(f"cannot list {creds_dir}: {exc}")
        else:
            for cred_name in cred_names:
                if cred_name not in _CREDENTIALS_ALLOWED_ENTRIES:
                    etc_extra_entries.append(f"credentials/{cred_name}")
                    etc_layout_issues.append(
                        f"/etc/silvasonic/credentials contains unexpected entry {cred_name!r}"
                    )
    issues.extend(etc_layout_issues)

    # 5. /var/lib/silvasonic-install/ (0700 root:root) and /opt/silvasonic/ releases-only (R5/R8)
    install_state_dir = root / _INSTALL_STATE_DIR_REL
    install_state_issues: list[str] = []
    install_state_stat: os.stat_result | None = None
    if install_state_dir.exists() or install_state_dir.is_symlink():
        install_state_stat, install_state_issues = _check_mode_and_owner(
            install_state_dir,
            label="install state directory (/var/lib/silvasonic-install)",
            expect_dir=True,
            expected_mode=0o700,
            expected_uid=expected_root_uid,
            expected_gid=expected_root_gid,
        )
    issues.extend(install_state_issues)

    opt_layout_issues: list[str] = []
    opt_extra_entries: list[str] = []
    if not inst._release_uses_legacy_install_records(release_dir):
        opt_dir = root / _OPT_DIR_REL
        if opt_dir.is_dir() and not opt_dir.is_symlink():
            try:
                opt_names = sorted(os.listdir(opt_dir))
            except OSError as exc:
                opt_layout_issues.append(f"cannot list {opt_dir}: {exc}")
            else:
                for entry_name in opt_names:
                    if entry_name not in _OPT_ALLOWED_ENTRIES:
                        opt_extra_entries.append(entry_name)
                        opt_layout_issues.append(
                            f"/opt/silvasonic contains non-release entry {entry_name!r} "
                            "(expected releases, current, previous only)"
                        )
    issues.extend(opt_layout_issues)

    return {
        "name": "host_files",
        "ok": not issues,
        "issues": issues,
        **({"warnings": etc_layout_warnings} if etc_layout_warnings else {}),
        "station_env": {
            "exists": st_env_stat is not None,
            "mode": f"{stat.S_IMODE(st_env_stat.st_mode):04o}" if st_env_stat is not None else None,
            "ok": not st_env_issues,
            "forbidden_keys": sorted(set(forbidden_keys)),
            "issues": st_env_issues,
        },
        "gateway_env": {
            "exists": gw_stat is not None,
            "mode": f"{stat.S_IMODE(gw_stat.st_mode):04o}" if gw_stat is not None else None,
            "hash_present": hash_present,
            "hash_unquoted": hash_unquoted,
            "hash_ok": hash_ok,
            "ok": not gw_issues,
            "issues": gw_issues,
        },
        "credentials": {
            "dir_mode": (
                f"{stat.S_IMODE(creds_stat.st_mode):04o}" if creds_stat is not None else None
            ),
            "encryption_key_ok": not enc_issues,
            "fleet_env_present": fleet_enabled,
            "fleet_token_ok": fleet_token_ok,
            "issues": creds_issues,
        },
        "station_id": {
            "exists": sid_stat is not None,
            "valid": sid_valid if sid_stat is not None else None,
            "mode": f"{stat.S_IMODE(sid_stat.st_mode):04o}" if sid_stat is not None else None,
            "ok": not sid_issues,
            "issues": sid_issues,
        },
        "etc_layout": {
            "extra_entries": etc_extra_entries,
            "ok": not etc_layout_issues,
            "issues": etc_layout_issues,
        },
        "install_state": {
            "exists": install_state_stat is not None,
            "dir_mode": (
                f"{stat.S_IMODE(install_state_stat.st_mode):04o}"
                if install_state_stat is not None
                else None
            ),
            "ok": not install_state_issues,
            "issues": install_state_issues,
        },
        "opt_layout": {
            "extra_entries": opt_extra_entries,
            "ok": not opt_layout_issues,
            "issues": opt_layout_issues,
        },
        "data_root": {
            "path": str(data_root_dir),
            "owner": dr_user,
            "group": dr_group,
            "not_root": dr_not_root,
            "matches_units": dr_matches_units,
            "issues": dr_issues,
        },
    }


def _check_recorder(
    *,
    root: Path,
    window_s: float,
    index_grace_s: float,
    api_url: str,
    skip_recorder: bool,
) -> dict[str, Any]:
    """A6 ``recorder``: invoke sibling ``accept_recorder.py`` and embed its JSON."""
    if skip_recorder:
        return {
            "name": "recorder",
            "ok": True,
            "skipped": True,
            "reason": "--skip-recorder",
            "issues": [],
        }

    cmd = [
        sys.executable,
        "-I",
        "-B",
        str(_ACCEPT_RECORDER_SCRIPT),
        "--root",
        str(root),
        "--window",
        str(window_s),
        "--index-grace",
        str(index_grace_s),
        "--api-url",
        api_url,
    ]
    timeout_s = max(60.0, window_s + 120.0)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "name": "recorder",
            "ok": False,
            "exit_code": None,
            "last_stderr_line": "",
            "issues": [f"accept_recorder.py timed out after {timeout_s:.0f}s: {exc}"],
            "result": None,
        }
    except OSError as exc:
        return {
            "name": "recorder",
            "ok": False,
            "exit_code": None,
            "last_stderr_line": str(exc),
            "issues": [f"failed to start accept_recorder.py: {exc}"],
            "result": None,
        }

    stderr_lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
    last_stderr = stderr_lines[-1] if stderr_lines else ""

    child_doc: Any = None
    if proc.stdout.strip():
        try:
            child_doc = json.loads(proc.stdout)
        except json.JSONDecodeError as _exc:
            child_doc = None

    if not isinstance(child_doc, dict):
        suffix = f": {last_stderr}" if last_stderr else ""
        return {
            "name": "recorder",
            "ok": False,
            "exit_code": proc.returncode,
            "last_stderr_line": last_stderr,
            "issues": [f"accept_recorder.py produced no JSON (exit {proc.returncode}{suffix})"],
            "result": None,
        }

    child_ok = child_doc.get("ok") is True and proc.returncode == 0
    issues: list[str] = []
    if not child_ok:
        err_msg = child_doc.get("error")
        if isinstance(err_msg, str) and err_msg:
            issues.append(err_msg)
        for sub in child_doc.get("checks", []):
            if isinstance(sub, dict) and not sub.get("ok"):
                sub_name = str(sub.get("name", "unknown"))
                sub_issues = sub.get("issues")
                if isinstance(sub_issues, list) and sub_issues:
                    issues.extend(f"{sub_name}: {item}" for item in sub_issues)
                else:
                    issues.append(f"{sub_name}: failed")
        if proc.returncode != 0 and child_doc.get("ok") is True:
            issues.append(f"accept_recorder.py exited {proc.returncode} despite ok=true")
        if not issues:
            issues.append(f"accept_recorder.py failed (exit {proc.returncode})")

    return {
        "name": "recorder",
        "ok": child_ok,
        "exit_code": proc.returncode,
        "issues": issues,
        "result": child_doc,
    }


def _check_api(
    *,
    api_url: str,
    data_root_dir: Path,
    skip_recorder: bool,
) -> dict[str, Any]:
    """A7 ``api``: loopback /health, /station/status counts + warnings, /logs freshness."""
    base = api_url.rstrip("/")
    rec = _recorder_mod()
    issues: list[str] = []
    warnings: list[str] = []

    # 1. GET /api/v1/health
    h_status, h_body, h_err = _http_get_probe(f"{base}/api/v1/health")
    health_ok = False
    if h_err is not None:
        issues.append(f"GET /api/v1/health failed: {h_err}")
    elif h_status != 200:
        issues.append(f"GET /api/v1/health answered {h_status}, expected 200")
    else:
        try:
            h_doc = json.loads(h_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            issues.append(f"GET /api/v1/health returned invalid JSON: {exc}")
        else:
            if isinstance(h_doc, dict) and h_doc.get("status") == "ok":
                health_ok = True
            else:
                issues.append(f"GET /api/v1/health returned unexpected body: {h_doc!r}")

    # 2. GET /api/v1/station/status
    cfg_dir = data_root_dir / "config" / "recorder"
    config_count = (
        sum(1 for p in cfg_dir.glob("*.json") if p.is_file() and not p.name.startswith("."))
        if cfg_dir.is_dir()
        else 0
    )
    min_recording = config_count if skip_recorder else max(1, config_count)

    s_status, s_body, s_err = _http_get_probe(f"{base}/api/v1/station/status")
    status_ok = False
    rec_count: int | None = None
    exp_count: int | None = None
    if s_err is not None:
        issues.append(f"GET /api/v1/station/status failed: {s_err}")
    elif s_status != 200:
        issues.append(f"GET /api/v1/station/status answered {s_status}, expected 200")
    else:
        try:
            s_doc = json.loads(s_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            issues.append(f"GET /api/v1/station/status returned invalid JSON: {exc}")
        else:
            rec_obj = s_doc.get("recording") if isinstance(s_doc, dict) else None
            if not isinstance(rec_obj, dict):
                issues.append("GET /api/v1/station/status missing 'recording' object")
            else:
                raw_rc = rec_obj.get("recording_count")
                raw_ec = rec_obj.get("expected_count")
                if isinstance(raw_rc, bool) or not isinstance(raw_rc, int):
                    issues.append(f"station/status invalid recording.recording_count: {raw_rc!r}")
                else:
                    rec_count = raw_rc
                if isinstance(raw_ec, bool) or not isinstance(raw_ec, int):
                    issues.append(f"station/status invalid recording.expected_count: {raw_ec!r}")
                else:
                    exp_count = raw_ec
                if rec_count is not None and exp_count is not None:
                    if rec_count < min_recording:
                        issues.append(
                            f"station/status recording.recording_count ({rec_count}) < "
                            f"required minimum ({min_recording}, recorder configs={config_count})"
                        )
                    else:
                        status_ok = True
                    if exp_count > rec_count:
                        warnings.append(
                            f"station/status expected_count ({exp_count}) exceeds "
                            f"recording_count ({rec_count}); an enabled microphone may be "
                            "unplugged"
                        )

    # 3. GET /api/v1/logs newer than silvasonic-api.service start
    api_ts_props, api_ts_err = _systemctl_show(
        "silvasonic-api.service",
        ["ExecMainStartTimestamp", "ActiveEnterTimestamp"],
        timestamp_utc=True,
    )
    api_start_dt = _parse_systemd_timestamp(
        api_ts_props.get("ExecMainStartTimestamp")
    ) or _parse_systemd_timestamp(api_ts_props.get("ActiveEnterTimestamp"))

    l_status, l_body, l_err = _http_get_probe(f"{base}/api/v1/logs")
    logs_ok = False
    line_count = 0
    newer_count = 0
    if l_err is not None:
        issues.append(f"GET /api/v1/logs failed: {l_err}")
    elif l_status != 200:
        issues.append(f"GET /api/v1/logs answered {l_status}, expected 200")
    else:
        try:
            l_doc = json.loads(l_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            issues.append(f"GET /api/v1/logs returned invalid JSON: {exc}")
        else:
            items = l_doc.get("items") if isinstance(l_doc, dict) else None
            if not isinstance(items, list):
                issues.append("GET /api/v1/logs missing 'items' list")
            else:
                line_count = len(items)
                if api_start_dt is None:
                    detail = f" ({api_ts_err})" if api_ts_err else ""
                    issues.append(f"cannot determine start time of silvasonic-api.service{detail}")
                else:
                    for entry in items:
                        if not isinstance(entry, dict):
                            continue
                        line_dt = rec._try_parse_iso_utc(entry.get("time"))
                        if line_dt is not None and line_dt > api_start_dt:
                            newer_count += 1
                    if newer_count < 1:
                        issues.append(
                            "GET /api/v1/logs returned no line newer than "
                            f"silvasonic-api.service start ({api_start_dt.isoformat()})"
                        )
                    else:
                        logs_ok = True

    return {
        "name": "api",
        "ok": not issues,
        "issues": issues,
        "warnings": warnings,
        "health": {"status": h_status, "ok": health_ok},
        "station_status": {
            "status": s_status,
            "recording_count": rec_count,
            "expected_count": exp_count,
            "recorder_config_count": config_count,
            "min_required_recording_count": min_recording,
            "ok": status_ok,
        },
        "logs": {
            "status": l_status,
            "api_unit_started_at": api_start_dt.isoformat() if api_start_dt else None,
            "line_count": line_count,
            "newer_line_count": newer_count,
            "ok": logs_ok,
        },
    }


def _check_gateway(*, gateway_url: str) -> dict[str, Any]:
    """A8 ``gateway``: unauthenticated GET / and GET /api/v1/health both answer 401."""
    base = gateway_url.rstrip("/")
    issues: list[str] = []
    probes: list[dict[str, Any]] = []

    for path in ("/", "/api/v1/health"):
        status, _, err = _http_get_probe(f"{base}{path}")
        probe_ok = status == 401 and err is None
        if err is not None:
            issues.append(f"Gateway GET {path} failed: {err}")
        elif status == 200:
            issues.append(
                f"Gateway GET {path} answered 200 without credentials (authentication missing)"
            )
        elif status != 401:
            issues.append(f"Gateway GET {path} answered {status}, expected 401")
        probes.append({"path": path, "status": status, "ok": probe_ok})

    return {
        "name": "gateway",
        "ok": not issues,
        "issues": issues,
        "probes": probes,
    }


def _wal_checksum(data: bytes, s0: int, s1: int, big_endian: bool) -> tuple[int, int]:
    """Compute SQLite cumulative WAL checksum over 8-byte aligned ``data``."""
    fmt = ">2I" if big_endian else "<2I"
    for x0, x1 in struct.iter_unpack(fmt, data):
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _read_wal_committed_user_version(wal_path: Path, base_ver: int) -> int:
    """Scan committed SQLite WAL frames for page 1 ``user_version`` without creating ``-shm``."""
    try:
        fd = os.open(wal_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return base_ver
    try:
        wst = os.fstat(fd)
        if not stat.S_ISREG(wst.st_mode):
            raise OSError(f"database WAL path is not a regular file: {wal_path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            wal = fh.read()
    finally:
        if fd >= 0:
            os.close(fd)
    if len(wal) < 32:
        return base_ver
    magic, fmt_ver, page_size, _ckpt, salt1, salt2, hdr_s0, hdr_s1 = struct.unpack(">8I", wal[:32])
    if magic not in (0x377F0682, 0x377F0683) or fmt_ver != 3007000 or page_size < 512:
        return base_ver
    big_endian = magic == 0x377F0683
    s0, s1 = _wal_checksum(wal[:24], 0, 0, big_endian)
    if (s0, s1) != (hdr_s0, hdr_s1):
        return base_ver
    frame_size = 24 + page_size
    offset = 32
    committed_ver = base_ver
    pending_ver: int | None = None
    while offset + frame_size <= len(wal):
        fhdr = wal[offset : offset + 24]
        page = wal[offset + 24 : offset + frame_size]
        pgno, db_size, fs1, fs2, f_s0, f_s1 = struct.unpack(">6I", fhdr)
        if (fs1, fs2) != (salt1, salt2):
            break
        s0, s1 = _wal_checksum(fhdr[:8], s0, s1, big_endian)
        s0, s1 = _wal_checksum(page, s0, s1, big_endian)
        if (s0, s1) != (f_s0, f_s1):
            break
        if pgno == 1 and len(page) >= 64:
            pending_ver = struct.unpack(">i", page[60:64])[0]
        if db_size != 0 and pending_ver is not None:
            committed_ver = pending_ver
            pending_ver = None
        offset += frame_size
    return committed_ver


def _read_sqlite_user_version_ro(db_path: Path) -> tuple[int | None, str | None, str | None]:
    """Read ``PRAGMA user_version`` strictly read-only as the database file owner.

    Never opens a root-owned database and never creates ``-wal`` / ``-shm`` files.
    Returns ``(user_version, owner_name, error_message)``.
    """
    try:
        st = os.lstat(db_path)
    except FileNotFoundError:
        return None, None, f"station database not found at {db_path}"
    except OSError as exc:
        return None, None, f"cannot stat station database {db_path}: {exc}"

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, None, f"station database is not a regular file: {db_path}"

    db_uid = st.st_uid
    try:
        db_user = pwd.getpwuid(db_uid).pw_name
    except KeyError:
        db_user = str(db_uid)

    if db_uid == 0 or db_user == "root":
        return (
            None,
            db_user,
            f"station database {db_path} is owned by root (uid 0); refusing to open",
        )

    if os.geteuid() != db_uid:
        rec = _recorder_mod()
        payload = json.dumps({"db_path": str(db_path)})
        try:
            proc = rec._run_as_owner(
                db_uid,
                db_user,
                [sys.executable, "-I", "-B", "-c", _SQLITE_USER_VERSION_NO_SHM_HELPER],
                payload,
                timeout=15.0,
            )
        except subprocess.TimeoutExpired:
            return None, db_user, f"timed out reading PRAGMA user_version of {db_path} as {db_user}"
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            return (
                None,
                db_user,
                f"failed to read PRAGMA user_version of {db_path} as {db_user}: {detail}",
            )
        try:
            doc = json.loads(proc.stdout.strip())
            version = doc["user_version"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            return None, db_user, f"malformed PRAGMA user_version output for {db_path}: {exc}"
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            return None, db_user, f"invalid PRAGMA user_version {version!r} for {db_path}"
        return version, db_user, None

    # Same non-root UID as the database file: ALWAYS open immutable=1 so SQLite can never
    # create -wal or -shm under any file state or concurrent close race (A1/L1), then scan
    # any existing -wal file directly for committed user_version updates.
    wal_path = Path(f"{db_path}-wal")
    uri = f"file:{urllib.parse.quote(str(db_path), safe='/')}?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            row = conn.execute("PRAGMA user_version").fetchone()
            version = int(row[0]) if row is not None else 0
        finally:
            conn.close()
        version = _read_wal_committed_user_version(wal_path, version)
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        return None, db_user, f"failed to read PRAGMA user_version from {db_path}: {exc}"
    return version, db_user, None


def _check_database(*, data_root_dir: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    """A9 ``database``: read-only owner ``PRAGMA user_version == min_schema_version``."""
    issues: list[str] = []
    db_path = data_root_dir / "database" / "silvasonic.db"

    raw_min = manifest.get("min_schema_version")
    min_schema_version: int | None
    if raw_min is None:
        min_schema_version = None
    elif isinstance(raw_min, int) and not isinstance(raw_min, bool) and raw_min >= 1:
        min_schema_version = raw_min
    else:
        min_schema_version = None
        issues.append(f"release manifest has invalid min_schema_version (got {raw_min!r})")

    user_version, db_owner, read_err = _read_sqlite_user_version_ro(db_path)
    if read_err is not None:
        issues.append(read_err)
    elif (
        min_schema_version is not None
        and user_version is not None
        and user_version != min_schema_version
    ):
        op = "<" if user_version < min_schema_version else ">"
        issues.append(
            f"database user_version ({user_version}) {op} release head schema version "
            f"({min_schema_version}, expected equality)"
        )

    return {
        "name": "database",
        "ok": not issues,
        "issues": issues,
        "path": str(db_path),
        "owner": db_owner,
        "user_version": user_version,
        "min_schema_version": min_schema_version,
    }


def _pread_exact(fd: int, size: int, offset: int) -> bytes:
    """Read up to ``size`` bytes at ``offset`` via ``os.pread`` without moving the fd offset."""
    chunks: list[bytes] = []
    rem = size
    pos = offset
    while rem > 0:
        chunk = os.pread(fd, rem, pos)
        if not chunk:
            break
        chunks.append(chunk)
        rem -= len(chunk)
        pos += len(chunk)
    return b"".join(chunks)


def _scan_wal_committed_offsets(
    wal_fd: int, wal_size: int
) -> tuple[int | None, dict[int, int], int]:
    """Stream SQLite WAL frames in O(1) memory, returning ``(page_size, offsets, db_size)``."""
    if wal_size < 32:
        return None, {}, 0
    hdr = _pread_exact(wal_fd, 32, 0)
    if len(hdr) < 32:
        return None, {}, 0
    magic, fmt_ver, page_size, _ckpt, salt1, salt2, hdr_s0, hdr_s1 = struct.unpack(">8I", hdr)
    if (
        magic not in (0x377F0682, 0x377F0683)
        or fmt_ver != 3007000
        or page_size < 512
        or page_size > 65536
        or (page_size & (page_size - 1)) != 0
    ):
        return None, {}, 0
    big_endian = magic == 0x377F0683
    s0, s1 = _wal_checksum(hdr[:24], 0, 0, big_endian)
    if (s0, s1) != (hdr_s0, hdr_s1):
        return None, {}, 0
    frame_size = 24 + page_size
    offset = 32
    committed: dict[int, int] = {}
    pending: dict[int, int] = {}
    committed_db_size = 0
    while offset + frame_size <= wal_size:
        frame = _pread_exact(wal_fd, frame_size, offset)
        if len(frame) < frame_size:
            break
        fhdr = frame[:24]
        page = frame[24:]
        pgno, db_size, fs1, fs2, f_s0, f_s1 = struct.unpack(">6I", fhdr)
        if (fs1, fs2) != (salt1, salt2):
            break
        s0, s1 = _wal_checksum(fhdr[:8], s0, s1, big_endian)
        s0, s1 = _wal_checksum(page, s0, s1, big_endian)
        if (s0, s1) != (f_s0, f_s1):
            break
        pending[pgno] = offset + 24
        if db_size != 0:
            committed.update(pending)
            pending.clear()
            committed_db_size = db_size
            for stale_pgno in [k for k in committed if k > committed_db_size]:
                del committed[stale_pgno]
        offset += frame_size
    return page_size, committed, committed_db_size


def _read_sqlite_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Decode one SQLite 1..9 byte big-endian varint starting at ``pos``."""
    val = 0
    for _ in range(8):
        if pos >= len(buf):
            raise ValueError("truncated SQLite varint")
        b = buf[pos]
        pos += 1
        val = (val << 7) | (b & 0x7F)
        if (b & 0x80) == 0:
            return val, pos
    if pos >= len(buf):
        raise ValueError("truncated 9-byte SQLite varint")
    b = buf[pos]
    pos += 1
    return (val << 8) | b, pos


def _decode_sqlite_record(payload: bytes, encoding: str) -> list[Any]:
    """Decode one SQLite record payload into Python column values."""
    hdr_len, pos = _read_sqlite_varint(payload, 0)
    if hdr_len > len(payload) or hdr_len < pos:
        raise ValueError("invalid SQLite record header")
    stypes: list[int] = []
    while pos < hdr_len:
        st, pos = _read_sqlite_varint(payload, pos)
        stypes.append(st)
    bpos = hdr_len
    vals: list[Any] = []
    for st in stypes:
        if st == 0:
            vals.append(None)
        elif st == 1:
            vals.append(struct.unpack(">b", payload[bpos : bpos + 1])[0])
            bpos += 1
        elif st == 2:
            vals.append(struct.unpack(">h", payload[bpos : bpos + 2])[0])
            bpos += 2
        elif st == 3:
            vals.append(int.from_bytes(payload[bpos : bpos + 3], "big", signed=True))
            bpos += 3
        elif st == 4:
            vals.append(struct.unpack(">i", payload[bpos : bpos + 4])[0])
            bpos += 4
        elif st == 5:
            vals.append(int.from_bytes(payload[bpos : bpos + 6], "big", signed=True))
            bpos += 6
        elif st == 6:
            vals.append(struct.unpack(">q", payload[bpos : bpos + 8])[0])
            bpos += 8
        elif st == 7:
            vals.append(struct.unpack(">d", payload[bpos : bpos + 8])[0])
            bpos += 8
        elif st == 8:
            vals.append(0)
        elif st == 9:
            vals.append(1)
        elif st >= 12 and (st % 2 == 0):
            n = (st - 12) // 2
            vals.append(payload[bpos : bpos + n])
            bpos += n
        elif st >= 13 and (st % 2 == 1):
            n = (st - 13) // 2
            vals.append(payload[bpos : bpos + n].decode(encoding))
            bpos += n
        else:
            raise ValueError(f"unsupported SQLite serial type {st}")
    return vals


def _parse_settings_col_indices(sql_text: Any) -> tuple[int, int]:
    """Extract ``(section_idx, value_idx)`` from ``CREATE TABLE settings (...)`` DDL."""
    if not isinstance(sql_text, str):
        return 0, 1
    m = re.search(r"\((.*)\)", sql_text, re.DOTALL)
    if not m:
        return 0, 1
    cols: list[str] = []
    depth = 0
    cur: list[str] = []
    for ch in m.group(1):
        if ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            cols.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        cols.append("".join(cur).strip())
    names: list[str] = []
    for col in cols:
        first = col.split(None, 1)[0].strip('"`[]').lower() if col else ""
        if first in ("constraint", "primary", "unique", "check", "foreign"):
            continue
        names.append(first)
    if "section" in names and "value" in names:
        return names.index("section"), names.index("value")
    return 0, 1


def _read_station_id_wal_overlay(
    db_fd: int,
    wal_fd: int,
    page_size: int,
    committed: dict[int, int],
    committed_db_size: int,
) -> tuple[str | None, str | None]:
    """Read ``settings.station.id`` by resolving only needed B-tree pages over ``db_fd`` + WAL."""

    def read_page(pgno: int) -> bytes:
        if pgno < 1 or (committed_db_size > 0 and pgno > committed_db_size):
            raise ValueError(f"SQLite page {pgno} out of bounds")
        wal_off = committed.get(pgno)
        if wal_off is not None:
            data = _pread_exact(wal_fd, page_size, wal_off)
        else:
            data = _pread_exact(db_fd, page_size, (pgno - 1) * page_size)
        if len(data) != page_size:
            raise ValueError(f"short read for SQLite page {pgno}")
        return data

    page1 = read_page(1)
    if len(page1) < 100 or page1[:16] != b"SQLite format 3\x00":
        raise ValueError("not a valid SQLite database header")
    raw_ps = struct.unpack(">H", page1[16:18])[0]
    db_ps = 65536 if raw_ps == 1 else raw_ps
    if db_ps != page_size:
        raise ValueError(f"WAL page size {page_size} disagrees with DB header {db_ps}")
    usable = page_size - page1[20]
    if usable < 480:
        raise ValueError("invalid SQLite usable page size")
    enc_code = struct.unpack(">I", page1[56:60])[0]
    encoding = {1: "utf-8", 2: "utf-16-le", 3: "utf-16-be"}.get(enc_code, "utf-8")

    def read_payload(page: bytes, pos: int, payload_len: int, max_local: int) -> bytes:
        if payload_len <= max_local:
            return page[pos : pos + payload_len]
        min_local = ((usable - 12) * 32 // 255) - 23
        k = min_local + ((payload_len - min_local) % (usable - 4))
        local_len = k if k <= max_local else min_local
        chunks = [page[pos : pos + local_len]]
        ovf = struct.unpack(">I", page[pos + local_len : pos + local_len + 4])[0]
        rem = payload_len - local_len
        seen_ovf: set[int] = set()
        while rem > 0:
            if ovf < 1 or ovf in seen_ovf:
                raise ValueError("corrupt SQLite overflow page chain")
            seen_ovf.add(ovf)
            ovf_page = read_page(ovf)
            next_ovf = struct.unpack(">I", ovf_page[:4])[0]
            take = min(rem, usable - 4)
            chunks.append(ovf_page[4 : 4 + take])
            rem -= take
            ovf = next_ovf
        return b"".join(chunks)

    def iter_btree_records(root_pgno: int) -> Any:
        stack = [root_pgno]
        visited: set[int] = set()
        while stack:
            pgno = stack.pop()
            if pgno in visited:
                raise ValueError("cycle in SQLite B-tree")
            visited.add(pgno)
            page = read_page(pgno)
            hdr_off = 100 if pgno == 1 else 0
            ptype = page[hdr_off]
            cell_count = struct.unpack(">H", page[hdr_off + 3 : hdr_off + 5])[0]
            if ptype == 0x05:
                right_child = struct.unpack(">I", page[hdr_off + 8 : hdr_off + 12])[0]
                ptrs_off = hdr_off + 12
                children: list[int] = []
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    children.append(struct.unpack(">I", page[cptr : cptr + 4])[0])
                stack.append(right_child)
                for child in reversed(children):
                    stack.append(child)
            elif ptype == 0x0D:
                ptrs_off = hdr_off + 8
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    plen, pos = _read_sqlite_varint(page, cptr)
                    _rowid, pos = _read_sqlite_varint(page, pos)
                    yield _decode_sqlite_record(
                        read_payload(page, pos, plen, usable - 35), encoding
                    )
            elif ptype == 0x02:
                right_child = struct.unpack(">I", page[hdr_off + 8 : hdr_off + 12])[0]
                ptrs_off = hdr_off + 12
                max_local = ((usable - 12) * 64 // 255) - 23
                idx_children: list[int] = []
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    idx_children.append(struct.unpack(">I", page[cptr : cptr + 4])[0])
                    plen, pos = _read_sqlite_varint(page, cptr + 4)
                    yield _decode_sqlite_record(read_payload(page, pos, plen, max_local), encoding)
                stack.append(right_child)
                for child in reversed(idx_children):
                    stack.append(child)
            elif ptype == 0x0A:
                ptrs_off = hdr_off + 8
                max_local = ((usable - 12) * 64 // 255) - 23
                for idx in range(cell_count):
                    cptr = struct.unpack(">H", page[ptrs_off + 2 * idx : ptrs_off + 2 * idx + 2])[0]
                    plen, pos = _read_sqlite_varint(page, cptr)
                    yield _decode_sqlite_record(read_payload(page, pos, plen, max_local), encoding)
            else:
                raise ValueError(f"unexpected SQLite B-tree page type 0x{ptype:02x}")

    settings_root: Any = None
    settings_sql: Any = None
    for rec in iter_btree_records(1):
        if len(rec) >= 4 and rec[0] == "table" and rec[1] == "settings":
            settings_root = rec[3]
            settings_sql = rec[4] if len(rec) >= 5 else None
            break
    if not isinstance(settings_root, int) or settings_root < 1:
        return None, None
    sec_idx, val_idx = _parse_settings_col_indices(settings_sql)
    for rec in iter_btree_records(settings_root):
        if len(rec) > max(sec_idx, val_idx) and rec[sec_idx] == "station":
            raw_val = rec[val_idx]
            if raw_val is None:
                return None, None
            doc = json.loads(raw_val)
            if not isinstance(doc, dict):
                return None, "settings.station row is not a JSON object"
            sid = doc.get("id")
            if sid is None or (isinstance(sid, str) and not sid.strip()):
                return None, None
            if not isinstance(sid, str):
                return repr(sid), f"settings.station.id must be a string, got {type(sid).__name__}"
            return sid.strip(), None
    return None, None


def _query_station_id_from_conn(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
    """Return ``(raw_station_id, error_message)`` from an open read-only SQLite connection."""
    conn.execute("PRAGMA query_only = ON")
    tbl = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='settings'"
    ).fetchone()
    if tbl is None:
        return None, None
    row = conn.execute("SELECT value FROM settings WHERE section='station'").fetchone()
    if row is None or row[0] is None:
        return None, None
    doc = json.loads(row[0])
    if not isinstance(doc, dict):
        return None, "settings.station row is not a JSON object"
    sid = doc.get("id")
    if sid is None or (isinstance(sid, str) and not sid.strip()):
        return None, None
    if not isinstance(sid, str):
        return repr(sid), f"settings.station.id must be a string, got {type(sid).__name__}"
    return sid.strip(), None


def _read_sqlite_station_id_ro(db_path: Path) -> tuple[str | None, str | None, str | None]:
    """Read ``settings.station.id`` strictly read-only without creating sidecars.

    Returns ``(station_id, owner_name, error_message)``. A missing, empty, or
    not-yet-migrated database returns ``(None, owner_name, None)``. Never opens
    a root-owned database.
    """
    try:
        st = os.lstat(db_path)
    except FileNotFoundError:
        return None, None, None
    except OSError as exc:
        return None, None, f"cannot stat station database {db_path}: {exc}"

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, None, None

    db_uid = st.st_uid
    try:
        db_user = pwd.getpwuid(db_uid).pw_name
    except KeyError:
        db_user = str(db_uid)

    if db_uid == 0 or db_user == "root":
        return None, db_user, None

    raw_sid: str | None = None
    if os.geteuid() != db_uid:
        rec = _recorder_mod()
        payload = json.dumps({"db_path": str(db_path)})
        try:
            proc = rec._run_as_owner(
                db_uid,
                db_user,
                [sys.executable, "-I", "-B", "-c", _SQLITE_STATION_ID_NO_SHM_HELPER],
                payload,
                timeout=15.0,
            )
        except subprocess.TimeoutExpired:
            return None, db_user, f"timed out reading station id from {db_path} as {db_user}"
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            return None, db_user, f"failed to read station id from {db_path} as {db_user}: {detail}"
        try:
            doc = json.loads(proc.stdout.strip())
        except json.JSONDecodeError as exc:
            return None, db_user, f"malformed station id helper output for {db_path}: {exc}"
        if not isinstance(doc, dict):
            return None, db_user, f"unexpected station id helper output for {db_path}"
        if doc.get("status") == "absent":
            return None, db_user, None
        raw_sid_val = doc.get("station_id")
        if not isinstance(raw_sid_val, str):
            return None, db_user, f"database {db_path} returned non-string station id"
        raw_sid = raw_sid_val.strip()
    else:
        wal_path = Path(f"{db_path}-wal")
        try:
            for attempt in range(2):
                wal_fd = -1
                db_fd = -1
                try:
                    try:
                        wal_fd = os.open(wal_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    except FileNotFoundError:
                        wal_fd = -1
                    if wal_fd >= 0:
                        wst = os.fstat(wal_fd)
                        if not stat.S_ISREG(wst.st_mode):
                            raise OSError(f"database WAL path is not a regular file: {wal_path}")
                        page_size, committed, committed_db_size = _scan_wal_committed_offsets(
                            wal_fd, wst.st_size
                        )
                        if committed and page_size is not None:
                            db_fd = os.open(db_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                            try:
                                raw_sid, q_err = _read_station_id_wal_overlay(
                                    db_fd, wal_fd, page_size, committed, committed_db_size
                                )
                            except ValueError:
                                if attempt == 0:
                                    continue
                                raise
                            if q_err is not None:
                                return raw_sid, db_user, q_err
                            break
                finally:
                    if db_fd >= 0:
                        os.close(db_fd)
                    if wal_fd >= 0:
                        os.close(wal_fd)
                if st.st_size == 0:
                    return None, db_user, None
                uri = f"file:{urllib.parse.quote(str(db_path), safe='/')}?mode=ro&immutable=1"
                conn = sqlite3.connect(uri, uri=True, timeout=5.0)
                try:
                    raw_sid, q_err = _query_station_id_from_conn(conn)
                finally:
                    conn.close()
                if q_err is not None:
                    return raw_sid, db_user, q_err
                break
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            return None, db_user, f"failed to read station id from {db_path}: {exc}"

    if raw_sid is None:
        return None, db_user, None
    try:
        return str(uuid.UUID(raw_sid)), db_user, None
    except ValueError:
        return raw_sid, db_user, f"database settings.station.id is not a valid UUID: {raw_sid!r}"


def _check_station_id(*, root: Path, data_root_dir: Path) -> dict[str, Any]:
    """A10 ``station_id``: verify ``/etc/silvasonic/station-id`` matches ``settings.station.id``."""
    issues: list[str] = []
    station_id_path = root / _STATION_ID_REL
    db_path = data_root_dir / "database" / "silvasonic.db"

    file_id: str | None = None
    if station_id_path.is_file() and not station_id_path.is_symlink():
        try:
            raw_sid = station_id_path.read_text(encoding="utf-8").strip()
            if raw_sid:
                file_id = str(uuid.UUID(raw_sid))
        except (OSError, UnicodeDecodeError, ValueError) as _exc:
            file_id = None

    db_id: str | None = None
    match: bool | None = None
    if file_id is not None:
        db_id, _, read_err = _read_sqlite_station_id_ro(db_path)
        if read_err is not None:
            if db_id is not None:
                issues.append(
                    f"station-id file ({file_id}) disagrees with database "
                    f"settings.station.id ({db_id}): {read_err}"
                )
                match = False
            else:
                issues.append(read_err)
        elif db_id is not None:
            if file_id.lower() != db_id.lower():
                match = False
                issues.append(
                    f"station-id file ({file_id}) disagrees with "
                    f"database settings.station.id ({db_id}); "
                    "running services and the fleet report the database identifier — "
                    f"verify the attached data medium or update {station_id_path} to match"
                )
            else:
                match = True

    return {
        "name": "station_id",
        "ok": not issues,
        "issues": issues,
        "file_path": str(station_id_path),
        "database_path": str(db_path),
        "file_station_id": file_id,
        "database_station_id": db_id,
        "match": match,
    }


def _verify_stage2_release(root: Path) -> tuple[str, Path, dict[str, Any]]:
    """Verify ``current`` points to a Stage 2 release or raise ``_NotStage2Error`` (exit 3)."""
    inst = _try_install_mod()
    if inst is not None:
        release_id = inst._read_symlink_release(root, _CURRENT_REL)
    else:
        link_path = root / _CURRENT_REL
        release_id = Path(os.readlink(link_path)).name if link_path.is_symlink() else None
    if not release_id or release_id in (".", "..") or "/" in release_id or "\\" in release_id:
        raise _NotStage2Error(
            f"current release symlink missing or invalid at {root / _CURRENT_REL}",
            release_id=None,
            stage=None,
        )
    release_dir = root / _RELEASES_REL / release_id
    if not release_dir.is_dir():
        raise _NotStage2Error(
            f"current release directory missing: {release_dir}",
            release_id=release_id,
            stage=None,
        )
    if inst is not None:
        manifest = inst._read_release_manifest_dict(release_dir)
    else:
        mf = release_dir / "manifest.json"
        manifest = None
        if mf.is_file() and not mf.is_symlink():
            try:
                loaded = json.loads(mf.read_text(encoding="utf-8"))
                manifest = loaded if isinstance(loaded, dict) else None
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as _exc:
                manifest = None
    if manifest is None:
        raise _NotStage2Error(
            f"release manifest missing or invalid at {release_dir / 'manifest.json'}",
            release_id=release_id,
            stage=None,
        )
    if inst is not None:
        is_stage2 = bool(inst.is_stage2_manifest(manifest))
    else:
        artifacts = manifest.get("artifacts")
        is_stage2 = isinstance(artifacts, list) and any(
            isinstance(entry, dict) and entry.get("kind") == "python_env" for entry in artifacts
        )
    if not is_stage2:
        raise _NotStage2Error(
            f"release {release_id} is not a Stage 2 station "
            "(manifest contains no python_env artifact)",
            release_id=release_id,
            stage=1,
        )
    return release_id, release_dir, manifest


def _resolve_station_paths(root: Path) -> tuple[Path, Path]:
    """Read station data and runtime paths with ADR-0042 fallbacks if ``station.env`` is broken."""
    inst = _install_mod()
    data_root_str = _DEFAULT_DATA_ROOT
    runtime_path_str = _DEFAULT_RUNTIME_PATH
    env_path = root / _STATION_ENV_REL
    if env_path.is_file() and not env_path.is_symlink():
        try:
            entries, _ = _parse_env_file_raw(env_path)
            mapping = dict(entries)
            if "SILVASONIC_DATA_ROOT" in mapping:
                data_root_str = inst._validate_abs_env_path(
                    "SILVASONIC_DATA_ROOT", mapping["SILVASONIC_DATA_ROOT"]
                )
            if "SILVASONIC_RUNTIME_PATH" in mapping:
                runtime_path_str = inst._validate_abs_env_path(
                    "SILVASONIC_RUNTIME_PATH", mapping["SILVASONIC_RUNTIME_PATH"]
                )
        except Exception as _exc:
            pass
    return inst.under_root(root, data_root_str), inst.under_root(root, runtime_path_str)


def _validate_http_url(flag: str, value: str) -> str:
    """Validate an HTTP(S) URL CLI option."""
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise _UsageError(f"{flag} must be a valid http(s) URL, got {value!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser for ``deploy/native/accept_station.py``."""
    parser = _JsonArgumentParser(
        prog="accept_station.py",
        description="Read-only full-stack acceptance check for a Stage 2 Silvasonic station.",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("/"),
        help="Root filesystem prefix (default: /).",
    )
    parser.add_argument(
        "--window",
        type=float,
        default=120.0,
        help="Observation window in seconds (default: 120).",
    )
    parser.add_argument(
        "--index-grace",
        type=float,
        default=600.0,
        help="Grace seconds passed to accept_recorder.py for recordings indexing (default: 600).",
    )
    parser.add_argument(
        "--api-url",
        default=_DEFAULT_API_URL,
        help=f"Loopback Station API base URL (default: {_DEFAULT_API_URL}).",
    )
    parser.add_argument(
        "--gateway-url",
        default=None,
        help=(
            "Gateway base URL (default: derived from SILVASONIC_GATEWAY_ADDRESS in "
            f"gateway.env, else {_DEFAULT_GATEWAY_URL})."
        ),
    )
    parser.add_argument(
        "--skip-recorder",
        action="store_true",
        help="Omit check A6 (accept_recorder.py) for a station with no microphone.",
    )
    return parser


def _validate_args(args: argparse.Namespace) -> None:
    """Validate parsed CLI options (raising ``_UsageError`` for exit 2)."""
    if not math.isfinite(args.window) or args.window < 0:
        raise _UsageError(f"--window must be a finite number >= 0, got {args.window!r}")
    if not math.isfinite(args.index_grace) or args.index_grace < 0:
        raise _UsageError(f"--index-grace must be a finite number >= 0, got {args.index_grace!r}")
    _validate_http_url("--api-url", args.api_url)
    if args.gateway_url is not None:
        _validate_http_url("--gateway-url", args.gateway_url)


def _run_checks(
    args: argparse.Namespace,
    *,
    release_id: str,
    release_dir: Path,
    manifest: dict[str, Any],
    completed_checks: list[dict[str, Any]],
) -> int:
    """Execute A1..A9 in order, appending each finished check to ``completed_checks``."""
    root: Path = args.root
    data_root_dir, runtime_dir = _resolve_station_paths(root)
    fleet_enabled = (root / _FLEET_ENV_REL).is_file()
    gateway_spec = _parse_gateway_address(_read_gateway_address_from_env(root))
    gateway_url = args.gateway_url if args.gateway_url is not None else gateway_spec.probe_url

    target_wants, target_wants_err = _discover_target_wants(root, release_dir)
    network_helper_uses_marker = "silvasonic-network-helper.service" in target_wants
    if network_helper_uses_marker:
        marker_path = root / _NETWORK_HELPER_MARKER_REL
        network_helper_enabled = marker_path.is_file() and not marker_path.is_symlink()
    else:
        network_helper_enabled, _ = _systemctl_is_enabled_state("silvasonic-network-helper.service")
    before_recorders, before_recorders_err = _systemctl_list_active_recorders()

    inst = _install_mod()
    release_stage2_units = inst._release_stage2_service_units(release_dir)
    has_recover_unit = "silvasonic-database-recover.service" in release_stage2_units
    has_memory_class_unit = _MEMORY_CLASS_UNIT in release_stage2_units
    monitored_units: list[str] = []
    for unit in (
        *[
            u
            for u in target_wants
            if not (u == "silvasonic-fleet-agent.service" and not fleet_enabled)
            and not (u == "silvasonic-network-helper.service" and not network_helper_enabled)
        ],
        *(["silvasonic-database-recover.service"] if has_recover_unit else []),
        "silvasonic-database-migrate.service",
        *([_MEMORY_CLASS_UNIT] if has_memory_class_unit else []),
        "caddy.service",
        *(["silvasonic-network-helper.service"] if network_helper_enabled else []),
        *before_recorders,
    ):
        if unit not in monitored_units:
            monitored_units.append(unit)

    # Snapshot NRestarts at start of --window, run the observation window (A6 or sleep),
    # then snapshot NRestarts at end of --window.
    before_nrestarts = _snapshot_nrestarts(monitored_units)
    if args.skip_recorder:
        if args.window > 0:
            time.sleep(args.window)
        recorder_check = _check_recorder(
            root=root,
            window_s=args.window,
            index_grace_s=args.index_grace,
            api_url=args.api_url,
            skip_recorder=True,
        )
    else:
        recorder_check = _check_recorder(
            root=root,
            window_s=args.window,
            index_grace_s=args.index_grace,
            api_url=args.api_url,
            skip_recorder=False,
        )
    # Record A6 immediately upon completion so an exception in A1..A5 preserves it.
    completed_checks.append(recorder_check)

    after_recorders, recorders_err = _systemctl_list_active_recorders()
    all_recorders = sorted(set(before_recorders) | set(after_recorders))
    hotplugged_recorders = (
        set(after_recorders) - set(before_recorders)
        if before_recorders_err is None and recorders_err is None
        else set()
    )
    for rec_unit in all_recorders:
        if rec_unit not in monitored_units:
            monitored_units.append(rec_unit)
    after_nrestarts = _snapshot_nrestarts(monitored_units)

    # A1 units
    units_check, unit_props = _check_units(
        root=root,
        release_id=release_id,
        release_dir=release_dir,
        target_wants=target_wants,
        target_wants_error=target_wants_err,
        fleet_enabled=fleet_enabled,
        network_helper_enabled=network_helper_enabled,
        network_helper_uses_marker=network_helper_uses_marker,
        active_recorders=all_recorders,
        recorders_list_error=recorders_err,
        before_nrestarts=before_nrestarts,
        after_nrestarts=after_nrestarts,
        hotplugged_recorders=hotplugged_recorders,
        before_recorders_list_error=before_recorders_err,
    )
    completed_checks.append(units_check)

    # A2 status_files
    completed_checks.append(
        _check_status_files(
            runtime_dir=runtime_dir,
            release_id=release_id,
            target_wants=target_wants,
            fleet_enabled=fleet_enabled,
            active_recorders=all_recorders,
            hotplugged_recorders=hotplugged_recorders,
        )
    )

    # A3 listeners
    completed_checks.append(
        _check_listeners(
            root=root,
            gateway_spec=gateway_spec,
            unit_props=unit_props,
        )
    )

    # A4 resources
    completed_checks.append(
        _check_resources(
            root=root,
            data_root_dir=data_root_dir,
            runtime_dir=runtime_dir,
            target_wants=target_wants,
            fleet_enabled=fleet_enabled,
            network_helper_enabled=network_helper_enabled,
            active_recorders=all_recorders,
            unit_props=unit_props,
        )
    )

    # A5 host_files
    completed_checks.append(
        _check_host_files(
            root=root,
            release_dir=release_dir,
            data_root_dir=data_root_dir,
            fleet_enabled=fleet_enabled,
            target_wants=target_wants,
            active_recorders=all_recorders,
            unit_props=unit_props,
        )
    )

    # A7 api
    completed_checks.append(
        _check_api(
            api_url=args.api_url,
            data_root_dir=data_root_dir,
            skip_recorder=args.skip_recorder,
        )
    )

    # A8 gateway
    completed_checks.append(_check_gateway(gateway_url=gateway_url))

    # A9 database
    completed_checks.append(_check_database(data_root_dir=data_root_dir, manifest=manifest))

    # A10 station_id (consistency between /etc/silvasonic/station-id and settings.station.id)
    completed_checks.append(_check_station_id(root=root, data_root_dir=data_root_dir))

    ordered_checks = _order_checks(completed_checks)
    all_ok = all(bool(c.get("ok")) for c in ordered_checks)
    payload = {
        "ok": all_ok,
        "release_id": release_id,
        "stage": 2,
        "checks": ordered_checks,
        "totals": _compute_totals(ordered_checks),
    }
    print(json.dumps(_redact_obj(payload, root=root), indent=2))
    return EXIT_OK if all_ok else EXIT_FAIL


def _emit_json_boundary(payload: dict[str, Any], *, root: Path | None) -> None:
    """Serialize and redact one JSON object to stdout without ever raising (A4/L6)."""
    try:
        rendered = json.dumps(_redact_obj(payload, root=root), indent=2)
    except Exception as _exc:
        try:
            raw = json.dumps(payload, indent=2, default=str)
            literals = _collect_secret_literals(root, include_all_gateway_values=True)
            rendered = _redact_text(raw, literals)
        except Exception as _exc2:
            safe_fallback = {
                "ok": False,
                "exit_code": payload.get("exit_code", EXIT_FAIL)
                if isinstance(payload.get("exit_code"), int)
                else EXIT_FAIL,
                "release_id": payload.get("release_id")
                if isinstance(payload.get("release_id"), str)
                else None,
                "stage": payload.get("stage") if isinstance(payload.get("stage"), int) else None,
                "error_type": payload.get("error_type")
                if isinstance(payload.get("error_type"), str)
                else "RedactionError",
                "error": "output redacted because payload redaction failed",
                "checks": [],
                "totals": _compute_totals([]),
            }
            rendered = json.dumps(safe_fallback, indent=2)
    with contextlib.suppress(OSError):
        print(rendered)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint wrapped in one outermost JSON exception boundary."""
    completed_checks: list[dict[str, Any]] = []
    root: Path | None = None
    release_id: str | None = None
    stage: int | None = None
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        raw_root = getattr(args, "root", None)
        root = raw_root if isinstance(raw_root, Path) else None
        _validate_args(args)
        release_id, release_dir, manifest = _verify_stage2_release(args.root)
        stage = 2
        return _run_checks(
            args,
            release_id=release_id,
            release_dir=release_dir,
            manifest=manifest,
            completed_checks=completed_checks,
        )
    except _UsageError as exc:
        payload: dict[str, Any] = {
            "ok": False,
            "exit_code": EXIT_USAGE,
            "release_id": None,
            "stage": None,
            "error_type": "UsageError",
            "error": str(exc),
            "checks": [],
            "totals": _compute_totals([]),
        }
        _emit_json_boundary(payload, root=root)
        return EXIT_USAGE
    except _NotStage2Error as exc:
        payload = {
            "ok": False,
            "exit_code": EXIT_NOT_STAGE2,
            "release_id": exc.release_id,
            "stage": exc.stage,
            "error_type": "NotStage2Error",
            "error": str(exc),
            "checks": [],
            "totals": _compute_totals([]),
        }
        _emit_json_boundary(payload, root=root)
        return EXIT_NOT_STAGE2
    except Exception as exc:
        try:
            literals = _collect_secret_literals(root, include_all_gateway_values=True)
            safe_msg = _redact_text(str(exc), literals)
            safe_tb = _redact_text(traceback.format_exc(), literals)
        except Exception as _exc:
            safe_msg = type(exc).__name__
            safe_tb = f"{type(exc).__name__}\n"
        with contextlib.suppress(OSError):
            sys.stderr.write(safe_tb)
        ordered_checks = _order_checks(completed_checks)
        err_payload: dict[str, Any] = {
            "ok": False,
            "exit_code": EXIT_FAIL,
            "release_id": release_id,
            "stage": stage,
            "error_type": type(exc).__name__,
            "error": safe_msg,
            "checks": ordered_checks,
            "totals": _compute_totals(ordered_checks),
        }
        _emit_json_boundary(err_payload, root=root)
        return EXIT_FAIL


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.exit(main())
