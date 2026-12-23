# APT Archive Signing Keyrings (ADR-0044 §5.3)

**Status:** AS-IS (verification and builder-container extraction implemented; Raspberry Pi keyring must be committed by the operator before the first `arm64` build).

`scripts/build_image.py` verifies the cryptographic signature (`InRelease`) of
every APT archive with `gpgv` before trusting any `Packages` index or `.deb`
checksum. Only the two archives named by ADR-0044 §5.3 are permitted:

1. **Debian 13 (`deb.debian.org`):**
   - Uses `deploy/image/keyrings/debian-archive-keyring.gpg` (or `--debian-keyring`) when present.
   - Otherwise uses host `/usr/share/keyrings/debian-archive-keyring.gpg` if present.
   - Otherwise extracts `/usr/share/keyrings/debian-archive-keyring.gpg` from the
     built pinned Debian 13 builder container (`deploy/image/Containerfile.builder`)
     into `<cache-dir>/keyrings/debian-archive-keyring.gpg`.
2. **Raspberry Pi archive (`archive.raspberrypi.com`, `arm64` only):**
   - Uses `deploy/image/keyrings/raspberrypi-archive-keyring.gpg` (or `--rpi-keyring`).
   - Not committed yet because the offline build environment has no network access;
     before the first `arm64` lock update, export and verify the official
     `raspberrypi-archive-keyring.gpg` from Raspberry Pi OS (or a Raspberry Pi 5
     station's `/usr/share/keyrings/raspberrypi-archive-keyring.gpg`) and commit it
     at `deploy/image/keyrings/raspberrypi-archive-keyring.gpg`.

If the required keyring for the target architecture is missing, the build
refuses to download unsigned metadata.
