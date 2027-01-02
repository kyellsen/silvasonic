# Update Server Deployment & Offline Root CA Runbook

> **Status:** **AS-IS (publisher tools, contracts, and station pull client built):** `contracts/update-channel/` (`1.0.0`), `contracts/slot-bundle/` (`1.1.0`), `scripts/signing_ca.py`, `scripts/update_channel.py` (including content-addressed model serving), and the station pull client `silvasonic-update` (`deploy/slot/usr/local/libexec/silvasonic_update/`) are implemented ([ADR-0044 §6](../adr/0044-rollout-and-updates.md#6-amendment-2026-12-29-signed-update-channels-and-offline-root-ca)). **TO-BE (not yet deployed live):** the production static host, the live offline root CA ceremony, and Station API / fleet report / Console rollout visibility follow in the next packages.

Silvasonic stations pull updates from a plain static HTTPS file tree ([ADR-0044 §6 D1](../adr/0044-rollout-and-updates.md#61-decisions)). No server program, database, or private key runs on the update host: every channel file and every slot bundle is cryptographically signed offline and verified by the station against its keyring.

## 1. Served Tree Layout (AS-IS)

`scripts/update_channel.py --tree <local-tree>` maintains a local copy of the served directory:

```text
<tree>/
└── v1/
    ├── models/                         # content-addressed ML model files (permissive licences only)
    │   ├── <sha256>                    # immutable model bytes referenced by bundle manifests
    │   ├── <sha256>.license.txt        # bundled SPDX licence text
    │   └── <sha256>.attribution.txt    # required attribution text for CC-BY-* models
    └── <platform>/                     # e.g. rpi5-arm64
        ├── beta.json                   # signed UpdateChannelEnvelope (D2)
        ├── stable.json                 # signed UpdateChannelEnvelope (D2)
        └── bundles/
            └── silvasonic-<release>-<platform>-<sha256[:12]>.slot.tar
```

Dotfiles in `<tree>` (such as `.update-channel.lock`, atomic `.tmp.*` staging files, and `.uc-sign-*` / `.uc-verify-*` work directories) are local publisher artefacts and MUST NOT be uploaded or served.

## 2. Static File Server Requirements (AS-IS)

Any static web server or object storage behind a TLS proxy works as long as it meets five requirements:

| Requirement | Rule | Why |
| --- | --- | --- |
| **HTTPS** | Public TLS certificate (e.g. Let's Encrypt); redirect or refuse plain HTTP | Protects metadata in transit and lets stations use standard OS TLS trust alongside CMS signature checks |
| **Channel caching** | `Cache-Control: no-cache` on `/v1/*/*.json` | Stations and intermediate caches must revalidate every check so a `pause` or new wave (`sequence`) is seen immediately |
| **Bundle & model caching** | `Cache-Control: public, max-age=31536000, immutable` on `/v1/*/bundles/*` and `/v1/models/*` | Bundle filenames embed release + SHA-256 prefix and model paths are content-addressed by full SHA-256; bytes at these URLs never change |
| **HTTP Range requests** | `Accept-Ranges: bytes` / `206 Partial Content` enabled | Stations on slow or intermittent uplinks resume interrupted bundle downloads without restarting from byte 0 |
| **No directory listing** | Directory browsing disabled; dotfiles blocked (`404`) | Avoids exposing unreferenced files, staging artefacts, or directory indexes |

### Example Caddy Site Block (AS-IS)

Replace `updates.example.org` and `/srv/updates` with your deployment's domain and static root:

```caddyfile
updates.example.org {
    root * /srv/updates

    # Never serve hidden lock or temporary files.
    @dotfiles path_regexp dotfiles (^|/)\.
    respond @dotfiles 404

    # Channel envelopes must always be revalidated so waves and pauses take effect immediately.
    @channels path_regexp channels ^/v1/[a-z0-9_-]+/[a-z0-9-]+\.json$
    header @channels Cache-Control "no-cache"

    # Content-addressed slot bundles and models are immutable and cacheable.
    @bundles path_regexp bundles ^/v1/[a-z0-9_-]+/bundles/[^/]+$
    header @bundles Cache-Control "public, max-age=31536000, immutable"

    @models path_regexp models ^/v1/models/[0-9a-f]{64}(\.(license|attribution)\.txt)?$
    header @models Cache-Control "public, max-age=31536000, immutable"

    # Serve static files with HTTP Range support and no directory listing (browse omitted).
    file_server
}
```

Caddy terminates HTTPS automatically via ACME/Let's Encrypt, handles HTTP `Range` requests in `file_server` by default, and disables directory listings whenever `browse` is omitted.

## 3. Publishing & Upload Order (AS-IS)

Never publish directly on the public host and never upload a channel file before its referenced bundle exists on the server.

> **Important (`sequence` continuity):** The served tree is the only place each channel's monotonic `sequence` counter lives ([ADR-0044 §6 D4](../adr/0044-rollout-and-updates.md#61-decisions)). Before publishing from a new workstation, a second laptop, or a recovered disk, sync the live `v1/` tree down from the update server first (or inspect the served channel's `sequence` with `show --keyring` and pass `--min-sequence <last+1>`). Publishing onto a missing channel file starts at `sequence: 1`, which stations that have already seen a higher sequence will reject.

1. **Build and verify locally:**
   ```bash
   python3 scripts/update_channel.py --tree ./update-tree publish \
     --bundle ./silvasonic-0.14.0+a1b2c3d4-rpi5-arm64.slot.tar \
     --channel beta \
     --group canary --percent 0 \
     --model-cache ./model-cache \
     --key /path/to/signer.key.pem \
     --cert /path/to/signer.cert.pem \
     --keyring ./slot-keyring.pem

   python3 scripts/update_channel.py --tree ./update-tree verify \
     --keyring ./slot-keyring.pem
   ```
   When a bundle's manifest lists ML models, populate `--model-cache` with `python3 scripts/model_assets.py fetch --models-dir ./model-cache` (which lays out `<subdir>/<file>`, `birdnet/MODEL_LICENSE.txt`, `bats/LICENSE.txt`, and `bats/ATTRIBUTION.md`). For `CC-BY-4.0` models, CC BY 4.0 permits providing the licence URI (as in `services/bats/models/LICENSE.txt`) rather than duplicating the full legal code. `publish` reads each model's declared SPDX licence from the verified `root.img` release manifest and accepts only permissive licences (`Apache-2.0`, `MIT`, `BSD-2-Clause`, `BSD-3-Clause`, `CC0-1.0`, `CC-BY-4.0`), refusing any missing, unknown, or non-permissive licence. With `--model-cache`, `publish` copies and hash-verifies each model into `v1/models/<sha256>` alongside `<sha256>.license.txt` (resolved from `<path>.license.txt`, `<sha256>.license.txt`, `<subdir>/{MODEL_LICENSE.txt,LICENSE.txt,LICENSE}`, `licenses/<spdx>.txt`, or `services/<subdir>/models/`) and `<sha256>.attribution.txt` for `CC-BY-*` models (resolved from `<path>.attribution.txt`, `<sha256>.attribution.txt`, or `<subdir>/{ATTRIBUTION.md,ATTRIBUTION.txt,NOTICE.txt,NOTICE}`). Check the active channels, expiries (`(expired)` marker once `expires_at` has passed), channel signer end date (`signer_expires`), referenced bundle signer end date (`bundle_signer_expires`), and signature status (`status=verified` or `status=signer_expired`) with:
   ```bash
   python3 scripts/update_channel.py --tree ./update-tree show \
     --keyring ./slot-keyring.pem
   ```
   (Without `--keyring`, `show` prints `status=unverified` and notes this on stderr. `verify` verifies all channels, bundles, and referenced `v1/models/<sha256>` files; a tree containing verified bundles before its first channel is published exits `0` noting `0 channel(s)`, while an expired channel signer fails with a non-zero exit code.)
2. **Upload bundles and models FIRST** (excluding dotfiles and lock files, without `--delete`):
   ```bash
   rsync -av --exclude='.*' \
     ./update-tree/v1/ user@updates.example.org:/srv/updates/v1/ \
     --include='*/' --include='bundles/*' --include='models/*' --exclude='*'
   ```
3. **Upload channel files SECOND** (only after step 2 finishes cleanly):
   ```bash
   rsync -av --exclude='.*' \
     ./update-tree/v1/ user@updates.example.org:/srv/updates/v1/ \
     --include='*/' --include='*.json' --exclude='*'
   ```
4. **Promote without rebuilding** (`promote --from beta --to stable`) or **advance a wave** (`wave --channel stable --percent 25`) updates only the channel `.json` file; upload step 3 alone is sufficient because the bundle and models are already live. Publishing or promoting a new release onto a **paused** channel preserves `paused: true` and prints a note on stderr — only `resume` lifts the emergency brake. Re-publishing or promoting the same release onto an existing channel keeps its current `groups`, `percent`, and `paused` state unless changed explicitly. Emergency `pause` works even on a workstation that holds only the channel `.json` files without the local multi-GB bundle files, and all state-changing commands (`publish`, `promote`, `wave`, `pause`, `resume`, `refresh`) accept `--min-sequence`.
5. **Prune old bundles, models, and orphaned temp artefacts after a grace period:**
   ```bash
   # Inspect unreferenced bundles, models, and orphaned staging/work artefacts first (dry run)
   python3 scripts/update_channel.py --tree ./update-tree prune

   # Delete locally only once in-flight downloads have finished
   python3 scripts/update_channel.py --tree ./update-tree prune --yes
   ```
   `prune --yes` removes unreferenced bundles, unreferenced `v1/models/<sha256>` files (and their `.license.txt`/`.attribution.txt` sidecars) no longer referenced by any live bundle across any platform, and orphaned `.tmp.*` / `.uc-sign-*` / `.uc-verify-*` publisher artefacts. Remove pruned files from the remote host only after the updated channel files have been live long enough for in-flight station downloads to complete.

## 4. Offline Root CA Runbook (AS-IS / TO-BE)

Trust is anchored in a 20-year offline ECDSA P-384 root CA (`CA:TRUE, pathlen:1`, `keyCertSign`) that directly signs 2-year ECDSA P-256 signing certificates (`CA:FALSE`, `digitalSignature`, `codeSigning`; [ADR-0044 §6 D6](../adr/0044-rollout-and-updates.md#61-decisions)). `pathlen:1` leaves room for an intermediate CA later without replacing the root.

### 4.1 Creating & Storing the Offline Root CA

Run on an offline or clean trusted workstation with an interactive terminal (`create-root` refuses non-interactive runs; the passphrase is prompted directly by `openssl` and never passed as an argument):

```bash
python3 scripts/signing_ca.py create-root --out /mnt/offline-ca/root-ca
```

*   **Two physically separate offline copies:** Copy `/mnt/offline-ca/root-ca` (`root.key.pem`, mode `0600`, and `root.cert.pem`, mode `0644`, inside the `0700` directory) onto **two** separate, labelled offline storage media (for example, two encrypted USB drives stored in two separate physical locations).
*   **Separate passphrase storage:** Keep the root key's passphrase in an offline-accessible password vault or sealed backup stored separately from the media.
*   **Never online:** The root private key (`root.key.pem`) MUST NEVER be placed on GitHub, a CI runner, the update host, a cloud sync folder, or a station. Only the public certificate (`root.cert.pem`) enters keyrings and repositories.
*   **Verify both copies** before locking them away by reading `root.cert.pem` and checking its SHA-256 fingerprint (`python3 scripts/signing_ca.py keyring --add root.cert.pem --out ./check-keyring.pem`, then remove `./check-keyring.pem`).

### 4.2 Trust Transition from Today's Certificate (D9)

Existing stations trust only today's self-signed certificate. Follow this three-step transition before removing the old certificate:

1. **Build the transition keyring** containing both today's certificate and the new offline root CA:
   ```bash
   python3 scripts/signing_ca.py keyring \
     --add ./today-cert.pem \
     --add ./root.cert.pem \
     --out ./deploy/image/keyring/slot-keyring.pem
   ```
2. **Ship the transition bundle signed with today's key:** Existing stations accept it because they trust today's certificate; after installing it, they trust both today's certificate and any signer issued by the offline root CA.
3. **Switch to the root-issued signer and later drop today's certificate:** Issue a signing certificate (`issue-signer`) and sign subsequent bundles and channels with it. Before dropping today's certificate from the keyring, run `update_channel.py refresh` on every active channel with the new signer while still passing the transition keyring (containing both certificates) so no channel file stays signed by the retiring certificate. Once every deployed station has adopted the transition keyring and every active channel has been refreshed with the new signer, rebuild the keyring with `--replace --add ./root.cert.pem` and ship it in a bundle signed by the root-issued signer. If a state command ever fails because an existing channel is still signed by a retired certificate that already left `--keyring`, pass the transition keyring once to `refresh` it with the new signer.

### 4.3 Routine Signing Certificate Rotation

Issue a fresh 2-year signing certificate from the offline root CA before the current signer enters its final 180 days:

```bash
python3 scripts/signing_ca.py issue-signer \
  --root /mnt/offline-ca/root-ca \
  --out ./signer-2028 \
  --days 730
```

`issue-signer` never modifies `--root` and refuses any validity extending past the root CA's expiry. Because stations trust the root CA, no keyring change is needed for routine signer rotation: begin signing new bundles and channel revisions with the new signer, run `update_channel.py refresh` on active channels so their embedded channel signer certificate is updated, and securely delete the retired signer's private key. Note that any already-published slot bundle still carries the retired signer certificate inside `manifest.json.cms` and will stop verifying on stations once that certificate reaches its `notAfter` (`bundle_signer_expires` in `show`); rebuild or re-sign active bundles before that date (`refresh` warns when the referenced bundle's signer is within 180 days of expiry or already expired).

### 4.4 When a Signing Key Is Lost or Compromised

*   **Lost without suspected compromise (e.g. hardware failure):**
    1. Restore your local `--tree` from the live update server first (and pass `--min-sequence <last+1>` to `refresh`, `pause`, `resume`, `wave`, `publish`, or `promote` whenever you want a guaranteed lower bound), so `sequence` never restarts at `1`.
    2. Bring out one of the two offline root CA copies and issue a new signing certificate (`scripts/signing_ca.py issue-signer`).
    3. Run `update_channel.py refresh` on every active channel with the new signer and verify the tree (`update_channel.py verify`).
    4. Upload the refreshed channel files. Existing signed bundles on the mirror remain verifiable only until the lost key's certificate expires (`bundle_signer_expires` in `show`); rebuild and publish fresh bundles signed by the new key before that expiry.
*   **Suspected or confirmed compromise of a signing private key:**
    1. Because stations verify offline without CRL/OCSP, any certificate issued by a trusted root remains accepted until its `notAfter` date unless the trust anchor changes.
    2. **Pause active channels immediately** (`update_channel.py pause` works even without local multi-GB bundle files) if you still control a clean signing path, and audit all files currently on the update server (`update_channel.py verify` plus hash comparison against known-good build logs).
    3. **Replace the trust anchor to revoke immediately:** create a new offline root CA (`create-root`), issue a fresh signer from it, ship a transition bundle containing **only** the new root CA in its keyring (removing the compromised root once stations update — or via a two-step D9 transition if delivered via an uncompromised key), and rebuild/re-sign all offered bundles and channels under the new root.

### 4.5 When a Signing Certificate or Root CA Runs Out

*   **Warning window (< 180 days left on the signing certificate):** `update_channel.py` prints a warning on stderr on every publication. Rotate promptly using §4.3.
*   **Signing certificate already expired:** `update_channel.py` refuses to sign with it, and stations refuse any bundle or channel signed by an expired certificate (`openssl cms -verify -attime <now>`). Recovery requires **no station visit**:
    1. Issue a new signing certificate from the offline root CA (§4.3).
    2. Inspect the served tree with `update_channel.py show --keyring ./slot-keyring.pem` (which marks expired channel signers as `status=signer_expired` and prints each channel's `release`, `seq`, `wave`, and `bundle_signer_expires`) to verify that the carried-over channel state is genuine.
    3. By default, `update_channel.py` refuses an existing channel whose signer has expired so a stolen retired key cannot inject a forged channel state. After confirming the channel contents in step 2, pass `--allow-expired-previous` once to `pause`, `refresh`, `wave`, `publish`, or `promote` with the new signer; the command warns with the carried-over `seq`, `release`, `bundle`, and `rollout` and signs the new revision under the new key without losing `sequence` continuity.
    4. Rebuild or re-sign any offered slot bundle whose embedded signer has expired (`bundle_signer_expires` in `show`), then `publish` (or `refresh` if the bundle was already signed by a still-valid signer) every active channel with the new signer.
    5. Verify locally (`update_channel.py verify`) and upload (bundles first, then channels). Stations still trust the 20-year root CA and resume pulling automatically.
*   **Channel `expires_at` passed (without cert expiry):** Stations treat an expired channel as "no update" and report it without interrupting recording ([ADR-0044 §6 D4](../adr/0044-rollout-and-updates.md#61-decisions)). Run `update_channel.py refresh` with a valid signer and upload the refreshed channel file.
*   **Offline root CA approaching expiry (well before year 20):** Create a replacement offline root CA at least two years in advance, ship a transition keyring carrying both old and new root CAs signed under the old root (the D9 pattern), then drop the old root once the fleet has migrated. A station that misses a root CA expiry altogether cannot verify signed updates after that date and must be recovered by hand.

## 5. What a Station Does and When (AS-IS)

Every slot image ships `silvasonic-update` (`deploy/slot/README.md`) as two privilege-separated systemd services triggered by `silvasonic-update.timer` (`OnBootSec=15min` for catch-up after downtime, `OnUnitActiveSec=6h`, `RandomizedDelaySec=1h`; `Persistent=true` is included per R1 and is a no-op without `OnCalendar=`):

| Condition / Stage | What the station does |
| --- | --- |
| **Mode `manual`** (or missing/unknown) | Makes zero network requests, touches no slot, reports `phase: "disabled"` (`mode_manual`). |
| **Mode `notify`** | Fetches and verifies `<url>/v1/<platform>/<channel>.json` (`<= 64 KiB`, HTTPS only, redirects only to HTTPS, `User-Agent: silvasonic-update/<release>`, no `station_id` sent), reports `offered_release` (`notify_only`), downloads no bundle, touches no slot. |
| **Clock unsynced / expired channel / server down** | Treated as "no update" (exit `0`, unit stays healthy, recording untouched). Repeated network/server failures back off exponentially (`6 h -> 12 h -> 24 h`, never faster than the 6 h timer). |
| **Metered link or low disk space** | Refuses bundle/model downloads on metered NetworkManager links (`yes` or `guess-yes`) or when `/data` would have `< 3 GiB` or `< 5 %` free afterwards (`85 %`-full disks still update). |
| **Bundle & model download (`Fetch`, UID `454`)** | Streams into `/data/update-spool` at lowest CPU/I/O weight and `4 MiB/s` default rate limit (`SILVASONIC_UPDATE_RATE_LIMIT_KIB`), resumes via HTTP `Range` across reboots, caps bytes strictly at signed size, verifies SHA-256, fetches missing `v1/models/<sha256>` assets, and removes stale spool files. |
| **Install (`Apply`, root, `PrivateNetwork=yes`)** | Refuses while `/data/update/provisioned.json`, a `pending_trial`, or an unconfirmed running slot exists. Re-verifies channel, bundle, and model signatures/hashes into a root-only `0700` staging directory (rejecting symlinks and hard links), places missing models into `/data/silvasonic/models/<path>` (never overwriting a different hash or deleting running-release models), and runs `silvasonic-slot install` anytime outside the window. |
| **Activate (`Apply`)** | Arms the one-shot `tryboot` only when a timer tick lands inside `SILVASONIC_UPDATE_WINDOW` (default `11:00-14:00`) in `SILVASONIC_UPDATE_TIMEZONE` (default `UTC`) with `>= 20 min` remaining (supports midnight-crossing windows; default 3 h window hits in ~1 day median, narrower windows take proportionally longer; invalid window/timezone means "never" and is reported). Operators can override only the window with `silvasonic-update apply --now`. |
| **Station that never knew a microphone (`mic1` R7)** | If a station has never had a microphone attached (no loaded Recorder unit and no durable trace on `/data` under `config/recorder/.revisions`, `<id>.json`, or the Recorder workspace directory, evaluated fail-closed on any read/parse error) **and** readable USB sysfs shows zero audio-class devices, `silvasonic-slot install`, `activate`, and `check_recording_health()` proceed with an empty Recorder snapshot, and `silvasonic-update` treats recording health as met for its 24 h timers. Once a station has ever known a microphone, it keeps the full recording requirement and 24 h `--repair` path unchanged even when the microphone is unplugged across reboots or slot switches. |
| **24 h `--repair` & replaced microphone** | If `silvasonic-slot`'s recording check has been unmet for `24 h` uninterrupted (synced clock only, persisted across reboots), Apply passes `--repair` to `install` and `activate` inside the window. If a `--repair` trial fails solely because no Recorder recorded (`check1_no_recorder_recording`), `24 h` of uninterrupted healthy recording on the old release clears that failure so the release takes the normal path. **Limit:** a station whose only microphone stays dead gets one attempt per release and no new release until a higher release appears, the microphone recovers, or an operator runs `silvasonic-update retry` (a later package shows this in the Console). |
| **Trial fallback or power cut** | After fallback or an unconfirmed trial (including a power cut during trial), Apply records the release in `failed_releases` and refuses to re-arm it regardless of timer ticks or rising `sequence`, until a higher release is published or an operator runs `silvasonic-update retry`. |
