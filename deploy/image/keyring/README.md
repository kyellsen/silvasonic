# Slot-Bundle Signing Keyring (ADR-0044 §5.1, §5.3)

**Status:** TO-BE (awaiting the owner's first signing certificate, ADR-0044 §5.9 Q2).

Place the **public** X.509 certificate(s) used by `silvasonic-slot` to verify
signed slot bundles (`openssl cms -verify`) at:

    deploy/image/keyring/slot-keyring.pem

Or pass an explicit certificate file via `--slot-keyring <path>` to
`scripts/build_image.py`.

The image builder installs this file read-only at
`/usr/share/silvasonic/slot-keyring.pem` inside `root.img` and refuses any file
containing a `PRIVATE KEY` block. Never commit a private key here.
