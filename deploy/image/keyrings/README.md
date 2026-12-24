# APT Archive Signing Keyrings (ADR-0044 §5.3)

**Status:** AS-IS (both keyrings are committed).

`scripts/build_image.py` verifies the cryptographic signature (`InRelease`) and
`Valid-Until` expiry of every APT archive with `gpgv` before trusting any
`Packages` index or `.deb` checksum. Only the two archives named by ADR-0044
§5.3 are ever contacted — no third host (including `docker.io`) is pulled:

1. **Debian 13 (`deb.debian.org`):**
   - `deploy/image/keyrings/debian-archive-keyring.gpg` (or `--debian-keyring`), and no other place.
   - It is the file `/usr/share/keyrings/debian-archive-keyring.gpg` of the digest-pinned
     `debian:trixie-slim` image the release build uses; a test names the three keys of Debian 13.
2. **Raspberry Pi archive (`archive.raspberrypi.com`, `arm64` only):**
   - Uses `deploy/image/keyrings/raspberrypi-archive-keyring.gpg` (or `--rpi-keyring`).
   - It holds the one key of `https://archive.raspberrypi.com/debian/raspberrypi.gpg.key`,
     fingerprint `CF8A 1AF5 02A2 AA2D 763B AE7E 82B1 2992 7FA3 303E`; a test names it.

If the required keyring for the target architecture is missing, the build
refuses to download unsigned metadata.
