# Silvasonic Partition Layout & `data` Definition

> **Status:** AS-IS (implemented in package ND1; legacy duplicates stay untouched until ND9 folds them).
> **Specification:** [ADR-0044 §5.2–§5.3](../../docs/adr/0044-rollout-and-updates.md); proposed ADR-0057 (provisioning design, not yet committed under `docs/adr/` on this branch).

## What It Owns (AS-IS)

`deploy/layout/silvasonic_layout/` is the single standard-library-only (Python 3.12+) definition of the A/B station disk layout and `data` tree, importable by adding `deploy/layout` to `sys.path`. It has no CLI and imports nothing from `deploy/convert`, `scripts`, or `silvasonic.*`.

- **`table.py`** — Labels, UEFI type GUIDs, 1 MiB alignment, slot sizes (`512 MiB` boot, `12 GiB` root, `>= 16 GiB` `data`, 512-byte sectors only), `compute_layout(disk_bytes, sector_size)`, Pi 5 firmware numbering (`firmware_partition_number`), GPT encoding/parsing (with usable-range and non-overlap checks), `clear_table` (sector 0 first), and `write_gpt` (refuses non-blank sector 0; writes sector 0 last behind per-write hooks).
  - **Deliberate departure from ADR-0044 §5.2:** ADR-0044 §5.2 lists `Linux file system` for `data`, but this package intentionally gives `data` the Microsoft Basic Data GUID (`EBD0A0A2-…`) because the Raspberry Pi 5 firmware numbers only Basic Data partitions — do not change `data` back to Linux filesystem, or `boot-a`/`boot-b` shift off firmware partitions 3 and 4.
- **`filesystems.py`** — Volume labels (`BOOTSEL`, `BOOT`, `root`, `data`), `mkfs.vfat` and `mke2fs` argument builders (including explicit `-s` FAT32 cluster size for offset formatting, byte-offset targets, `-m 0`, and `-i 65536` for `data`), and inode-count estimation.
- **`persistence.py`** — Strict parser for `deploy/image/persistence.tsv`, `AccountMap` (`DEFAULT_ACCOUNTS` and `/etc/passwd` + `/etc/group` parsing), and rootless `stage_data_tree(rows, accounts)` returning a pure-data manifest of every `data` directory with numeric owner, group, and mode.

## Who Imports It

### Today (AS-IS)

- `tests/unit/test_layout.py` — Unit, property, hook-stop, and filesystem tests for `silvasonic_layout`.
- `tests/unit/test_layout_pinning.py` — Temporary pinning tests holding existing duplicates equal to this package until ND9 removes them.

### Planned Callers (TO-BE)

- `deploy/provision/` (ND2, ND3) — The station medium writer.
- `tests/vm/` (ND8) — New provisioning VM cases.
- `deploy/convert/_convert/gpt.py`, `scripts/build_image.py`, and `packages/test-utils/` (ND9) — Folded onto `silvasonic_layout` once the first station conversion completes.
