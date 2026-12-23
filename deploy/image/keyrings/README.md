# APT Archive Signing Keyrings (ADR-0044 §5.3)

**Status:** AS-IS (verification code ready; Raspberry Pi keyring staged on first arm64 lock update).

`scripts/build_image.py` verifies the cryptographic signature (`InRelease`) of
every APT archive with `gpgv` before trusting any `Packages` index or `.deb`
checksum. Only the two archives named by ADR-0044 §5.3 are permitted:

1. **Debian 13 (`deb.debian.org`)**: uses
   `deploy/image/keyrings/debian-archive-keyring.gpg` when present, or the
   keyring shipped inside the pinned Debian 13 builder container
   (`/usr/share/keyrings/debian-archive-keyring.gpg`).
2. **Raspberry Pi archive (`archive.raspberrypi.com`, `arm64` only)**: uses
   `deploy/image/keyrings/raspberrypi-archive-keyring.gpg` (or `--rpi-keyring`).

If the required keyring for the target architecture is missing, the build
refuses to download unsigned metadata.
