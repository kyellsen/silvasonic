# ADR-0040: Storage — What a Station Keeps, Archives and Runs On

> **Status:** Accepted (amended 2026-12-06) • **Date:** 2026-12-05 • **Amends:** [ADR-0011](0011-audio-recording-strategy.md) §6, [ADR-0038](0038-connection-classes-and-upload-path.md) (collection policy) • §2.6 answered by [ADR-0049](0049-reference-hardware-media-and-platforms.md), which supersedes [ADR-0015](0015-nvme-only-storage.md)

## 1. Context & Problem

From 2027-01-01 two stations at the house record for a year. **Station 1** carries an ultrasonic microphone (UltraMic 384K EVO) and a 48 kHz microphone (RØDE NT-USB), the set of the measurement device. **Station 2**, ordered for about 2026-12-15, is a Raspberry Pi 5 with 4 GB of RAM and one inexpensive microphone, no ultrasonic (Kyell to the roadmap session, 2026-12-05); which microphone, and whether it gets an NVMe, is open. Their archive is the NAS in the house, where 2–3 TB are free for both stations together during the first three months. Losing data is accepted; a full station disk is not.

**What a station produces (AS-IS, measured).** The measurement device wrote 88 GB of audio a day with these two microphones ([hardware](../hardware.md#measurement-device)). The formats are fixed by the microphone profiles (`config/profiles/`):

| Stream | Format | PCM per day |
| --- | --- | --- |
| UltraMic raw | 384 kHz, mono, 16 bit | 66.4 GB |
| UltraMic processed | 48 kHz, mono, 16 bit | 8.3 GB |
| RØDE raw (no processed stream) | 48 kHz, **stereo**, 16 bit | 16.6 GB |

A 1 TB NVMe at the Janitor's warning threshold of 70 % holds about **8 days** of station 1's audio; at the Panic threshold of 90 % about 10.

**What FLAC saves (measured).** Recordings in the workspace of the development workstation (`~/workspaces/silvasonic/recorder/`), indoors: the 2026-12-05 sets at the desk, the 2026-05-06 set at a place not recorded. Encoded at FLAC level 5 (the compression level used by the native Recorder and the Upload Worker's legacy WAV encoder; [ADR-0051](0051-rust-recorder-and-flac-first-storage.md)), size of the FLAC file over the size of the WAV file:

| Stream | Set | Files | Median | Range |
| --- | --- | --- | --- | --- |
| UltraMic raw, 384 kHz | 2026-05-06, every 20th of 3.7 h | 68 | 0.58 | 0.58–0.62 |
| UltraMic raw, 384 kHz | 2026-12-05 | 16 | 0.49 | 0.48–0.50 |
| UltraMic processed, 48 kHz | 2026-05-06, every 20th | 68 | 0.43 | 0.42–0.56 |
| UltraMic processed, 48 kHz | 2026-12-05 | 16 | 0.69 | 0.60–0.72 |
| RØDE raw, 48 kHz stereo | 2026-12-05 | 28 | 0.36 | 0.31–0.38 |

*   The ultrasonic ratio is stable because the microphone's own noise fills the band above 20 kHz. FLAC level 8 saves one point more, level 12 another half; not worth the CPU.
*   The 48 kHz ratio depends on what is heard: 0.43 in one set, 0.69 in the other.
*   The RØDE's two channels carry one capsule: their correlation is 0.99999 and their difference has an RMS of 4 against 750 for each channel. FLAC's stereo decorrelation finds that, but not completely: the left channel alone is 0.24 of the stereo WAV, the stereo FLAC 0.36.
*   **On the measurement device** (indoors, 2026-12-05) FLAC took 48 % at 384 kHz and 15 % at 48 kHz; those figures are to be recorded in [hardware](../hardware.md) by the session that took them.
*   **Not measured:** no set comes from outdoors. Wind, rain and a dawn chorus raise the ratio. The budget below (§2.4) counts the bytes that actually go up, so a wrong ratio moves its warning, not its truth. The calculation in §2.5 gives both ends; the upper uses 0.60 for 384 kHz, 0.70 for 48 kHz mono, 0.36 for the RØDE.

**What exists (AS-IS).** The Upload Worker uploads the raw file of every recording, oldest first, to one rclone target, and sets `recordings.uploaded_at`. The Janitor deletes in Housekeeping (from 70 %) and Defensive (from 80 %) only recordings with `uploaded_at` set, and in Panic (from 90 %) the oldest regardless ([Processor](https://github.com/kyellsen/silvasonic/blob/main/services/processor/README.md)). With an archive that takes only part of the audio, every recording it does not want would wait for Panic. [ADR-0038](0038-connection-classes-and-upload-path.md) (proposed) names the way out, "data that is not wanted is released to the Janitor as if it were uploaded", but defines no rule for what is wanted.

**What the milestone asks.** [Milestone v0.9.0](../development/milestones/milestone_0_9_0.md) Phase 1 lists this ADR for the storage media too: whether a 48 kHz station may run from an SD card, and the smallest RAM. §2.6 holds what is measured of that, and no more.

## 2. Decision

**We chose:** a local ring buffer of everything at full resolution, an archive of every stream of every microphone, an opt-in per microphone that keeps silent recordings out of the archive, and a byte budget that only warns.

*Revised 2026-12-05 (Kyell):* the first accepted version chose three archive classes (bat activity, one continuous 48 kHz track that replaced the UltraMic's own track with the RØDE's, and a time sample of the ultrasonic band) and a budget that paused classes when it ran short. Both lost data by default. Microphones are independent, and each keeps every resolution it records; whatever is left out of the archive is left out because its owner switched that on. §3 keeps the first version as an option considered.

### 2.1 Local: a ring buffer in full resolution

*   Every stream is kept as recorded until the Janitor needs the space; the oldest recording goes first. The thresholds and modes of the Janitor stay as they are.
*   A recording is **settled** when the archive owes nothing more for it: every file the archive wants (§2.2) is uploaded, or it wants none. A file the Indexer adds to a row later (a processed file promoted more than 30 s after its raw file) reopens the row, and a batch settles a row only if it gained no file since the batch read it. `recordings.uploaded_at` carries this meaning from now on. Housekeeping and Defensive delete settled recordings, as they delete uploaded ones today.
*   **Without an archive** (the `cloud_sync` module off, or on without a target in `sync.remote_type`) nothing is owed: Housekeeping deletes analysed recordings from 70 % and Defensive any recording from 80 %, without an upload condition (the Cloud-Sync-Fallback). That is this rule with an empty selection, and it stays. The Upload Worker does not run then, so it settles nothing either: `uploaded_at` stays empty, and an empty `uploaded_at` means "waiting" only while an archive exists. A count of waiting recordings is meaningless without one (§4, API).
*   **Switched on later:** recordings made while the archive was off and still on disk are not settled. They go up like new ones, oldest first; until they have, Housekeeping and Defensive cannot free them. A full ring buffer is about 400 GB of FLAC: at the default limit of 1 MiB/s (about 86 GB a day) that takes about five days, so a station switched on with a full disk may reach Panic before it has caught up. Raise the limit for the first days, or switch the archive on early.
*   **With an archive that cannot be reached**, nothing owed becomes settled: Housekeeping and Defensive find only what the archive released, and the rest waits for Panic at 90 %. On a 1 TB disk that is about one day between Defensive and Panic.
*   **Preventing a full disk always comes before archiving.** A recording the archive still owes, because the target is down or full, or the bat analysis is behind, is deleted in Panic like any other. Nothing in this ADR delays Panic.
*   **Deleted locally only after a confirmed upload, with these exceptions.** With an archive set up, Housekeeping and Defensive delete a recording only once it is settled: every stream it owes is uploaded, or released silent by its owner's opt-in (§2.2). Panic deletes the oldest recording whatever it owes, because otherwise the recording stops ([AGENTS.md](../AGENTS.md) §1). Without an archive there is no confirmation to wait for, and the Cloud-Sync fallback above applies.
*   **The thresholds count the whole file system, but the Janitor can free only audio.** On the measurement device's SD card, filled with placeholder files to 73 % and 91 % (2026-12-05), Housekeeping deleted 50 recordings a minute (264 MB a cycle) against 61 MiB of new audio a minute, without an error. In Panic no recording older than a minute stayed: the placeholders held the space, and the Janitor deleted audio to make up for them. Whatever else fills the disk (logs, images, the database, a backup) costs recordings one for one. The Defensive stage is not tested.
*   **The thresholds an operator sets** (amended 2026-12-06, with the Station API's settings write). Through `PATCH /settings/storage`, Housekeeping's threshold (`warning_percent`) lies between 50 and 93 %, Defensive's (`critical_percent`) between 60 and 94 % and Panic's (`emergency_percent`) between 70 and 95 % (`API_STORAGE_THRESHOLD_BOUNDS` in `silvasonic.core.schemas.settings`).
    *   The bounds are hard: no confirmation passes them. Above 95 % of the writable space Panic would start only when the Recorder can no longer write.
    *   A threshold lowered to or below the disk's present use makes the Janitor delete recordings in its next cycle, so the patch is refused with `409 would_delete_recordings` unless it carries `confirm=true`.
    *   The detection horizon (`detection_max_age_days`) is at least 30 days, or none. A shorter horizon than the stored one deletes detections and their clips: `409 would_delete_detections` without `confirm=true`.

### 2.2 Archive: every stream of every microphone

*   **Every file goes up.** Each microphone uploads every stream it records: the raw file, and the processed file where its profile makes one. Two microphones that recorded at the same time are two records; neither stands in for the other. Everything is FLAC, lossless, as recorded. Two channels stay two channels.
*   **Opt-in per microphone: silent recordings stay out.** For a microphone listed in `release_silent` (§2.8), a raw ultrasonic file that the bat worker judged silent is not archived. Silent means both: the worker's activity trigger did not fire (`analysis_state.bats.ultrasonic_activity` is false) **and** its model found nothing (`detection_count` 0). The trigger fires on any ultrasonic energy above a level, whatever a model makes of it (prior art: WURB-2026 above 17 kHz at −50 dBFS; AudioMoth's amplitude and frequency triggers), so a later model can look again at every call above that level; the model check keeps what the trigger missed. The worker records per recording the highest threshold at which the trigger would still have fired (`activity_db`) and the band it listened to (`trigger_min_frequency_hz`), so the rows tell, without audio, what any other threshold would have kept.
*   **Only the ultrasonic raw file, for now.** The 48 kHz streams (the RØDE, the UltraMic's processed track) have no energy trigger in the audible band yet; until one exists, they always go up, opted in or not. A trigger there would let the same opt-in cover them, judged by that trigger and BirdNET together.
*   **The audible trigger takes the bat worker's form.** BirdNET's `done` entry in `analysis_state.birdnet` gains `audible_activity` (bool: the trigger fired), `activity_db` (the highest threshold at which it would still have fired) and `trigger_min_frequency_hz` / `trigger_max_frequency_hz` (the band it listened to), beside its `detection_count`; the bat worker's entry carries `ultrasonic_activity`, `activity_db`, `trigger_min_frequency_hz` and `detection_count`. Once the fields exist, a 48 kHz file of an opted-in microphone is left out on `state = done`, `audible_activity` false and `detection_count` 0, and on nothing else.
*   **Unknown is not silent.** A file of an opted-in microphone waits for the bat analysis up to `analysis_wait_h` (default 24 h) after its start. A failed analysis, or none past the wait (no entry, or only a claim: the worker is down), sends the file up: a fault in the worker must not release exactly the recordings it could not judge. With the bat module switched off, nothing is judged and everything goes up. Microphones without the opt-in never wait.
*   **The opt-in is for the archive only.** A released file stays in the station's ring buffer until the Janitor needs the space, like an uploaded one (§2.1).
*   **Ultrasonic** means a native sample rate above 48 kHz (`recordings.sample_rate_hz`).
*   **A microphone without a profile** (`microphones.profile_slug` is null: a device no profile matched) is archived like any other, under `silvasonic/{station}/unprofiled-{hardware_id}/{stream}/{YYYY-MM-DD}/{segment}.flac` (`{station}` as in §2.7). Its recordings are not refused: a recording the archive will not take would wait for Panic. The hardware ID alone keeps two such microphones apart; a profile assigned later starts a new directory, and the old one stays.

### 2.3 What is lost, and what cannot be analysed again

| | Kept | Lost | Cannot be analysed again |
| --- | --- | --- | --- |
| **Local ring buffer** | The last days of every stream, full resolution (~8 on station 1's 1 TB NVMe) | Everything older that the archive did not take | — (it is the only copy for its 8 days) |
| **Archive, default** | Every stream of every microphone | Nothing, while the target has room | — |
| **Archive, microphone opted in** | Every ultrasonic segment with energy above the trigger level or a detection; every 48 kHz stream | Ultrasonic segments below the trigger level that the model also passed over | Quiet and distant calls below the trigger level, if today's model missed them too |
| **Target full** | What went up before | Everything the ring buffer drops after that (Panic, §2.1) | All of it |

*   **Results are not audio and stay on the station.** Detections, rollups and clips stay in the station database whatever the archive takes ([ADR-0037](0037-sqlite-station-database.md)); this ADR does not archive them.
*   **The trigger in winter.** Bats hibernate from about November to March; until then the trigger fires on rain, wind, insects and electronics. Under trigger rule 3 (`23 dB` per mel bin above the bin's floor or the model's log offset `1e-6`, `15 kHz` lower edge), an offline replay of 798 outdoor December 384 kHz segments (496 segments that had detections under rule 1 at `16 dB` / `9 kHz` and a 302-segment hourly sample without detections) fired on 190 of 798 segments (23.81 %, 722 of 15,149 windows = 4.77 %), and on 14 of 302 segments (4.64 %, 33 of 5,725 windows = 0.58 %) in the no-detection sample (`services/bats/README.md`). On synthetic white noise at the default threshold, no window triggers (white noise reaches about 11 dB).
*   **The trigger in late summer.** Bush crickets can keep it on for whole nights; an opted-in microphone then saves little on those nights.

### 2.4 The budget: a warning, never a cut

*   **A budget is a share of the target's capacity.** A station expects to write `budget_bytes` to the target between `budget_start` and `budget_end` (UTC days, the end included). Nothing is deleted on the NAS, so a budget that reset every month would mislead.
*   **It counts what went up:** the FLAC bytes of every successful upload since `budget_start` (`uploads.size_bytes`). Measured ratios and a wrong estimate correct themselves.
*   **It never pauses or releases anything.** The archive takes every file it wants whatever the budget says. When the target is full, uploads fail; nothing is settled, and the ring buffer's Panic stage (§2.1) is where data is then lost, with an alarm.
*   **It warns early.** The pace is `budget_bytes × (days since budget_start + 1) / days of the period`, never more than the budget (the extra day lets the first day start). The station raises a warning while it has used more than that pace allows (it will run out before the end), and another once the budget is used or its period has ended. Before `budget_start` it says nothing. The owner then makes room on the target, extends the budget, or opts microphones in (§2.2).
*   **The station says where it stands** in `GET /sync` (§4) and the Upload Worker's health message: budget, used, the pace's allowance, the phase, and while ahead of the pace the day the budget runs out at the average rate so far. No budget (`budget_bytes: null`) means no warning.
*   **Two alarms, warnings both, only while a target is set:** `sync.budget_ahead` while more is used than the pace allows (`params`: `used_bytes`, `allowance_bytes`, `exhausted_on`), raised as soon as the pace is passed, so that weeks remain to make room; `sync.budget_exhausted` once the budget is used or its period has ended (`params`: `used_bytes`, `budget_bytes`, `phase`).

### 2.4.1 When the target is full

*   **The Upload Worker tells a full target from a bad file.** rclone's error names it for most backends (`no space left on device`, `quota exceeded`, HTTP 507 `insufficient storage`); such an attempt is recorded with `"kind": "target_full"` and ends the batch. OpenSSH's SFTP server reports a full disk only as `Failure`, so five recordings refused in a row end the batch as well, and their refusals are re-marked `"kind": "target_failing"`. None of the three counts against a recording: like a connection error, a full target holds back no recording for its six-hour cooldown, and every recording goes up once there is room again.
*   **The alarms follow the station's disk.** The aborted batch turns the Upload Worker's health to error with the reason (`connection_error`, `target_full`, `target_failing`); `GET /sync` then says `failing`, and `sync.failing` is raised from the first failed attempt after the last success, naming the reason in `params.reason` (the Upload Worker's word first, else the kind of the newest failed upload). Nothing is settled while it lasts, so the disk fills at the recording rate: `storage.warning` at 70 % (Housekeeping finds nothing to free), `storage.critical` at 80 % (Defensive neither). At 90 % Panic deletes the oldest recordings, archived or not, and the data the archive still owed is lost; `storage.critical` stays raised. A station with a working archive sits at about 70 %, where Housekeeping keeps it, so on a 1 TB disk a full target leaves about two days before Panic, the second of them under `storage.critical`.

### 2.5 The numbers for the first three months

Station 1 as in §1. Station 2's microphone is assumed at **48 kHz, mono, 16 bit** (8.3 GB of PCM a day, FLAC 0.43 to 0.70 like the UltraMic's processed track); if it records two identical channels like the RØDE, take 6.0 GB a day. Ratios of §1, lower and upper end; GB = 10⁹ bytes, TB = 10¹² bytes.

| Stream | GB per day |
| --- | --- |
| UltraMic raw, 384 kHz | 32.5 to 39.8 |
| UltraMic processed, 48 kHz | 3.6 to 5.8 |
| RØDE raw, 48 kHz stereo as recorded | 6.0 |
| **Station 1, everything** | **42.1 to 51.6** |
| **Station 1, UltraMic opted in, winter** | **9.6 to 13.1** |
| **Station 2, one 48 kHz mono microphone** | **3.6 to 5.8** |

| Both stations | GB per day | 90 days | Days until 2 TB are full | Days until 3 TB are full |
| --- | --- | --- | --- | --- |
| Everything archived | 45.7 to 57.4 | 4.1 to 5.2 TB | 35 to 44 | 52 to 66 |
| UltraMic opted in, winter | 13.1 to 18.9 | 1.2 to 1.7 TB | 106 to 153 | 159 to 229 |

*   **The opted-in row:** the UltraMic's processed track and the RØDE as above (9.6 to 11.8 GB), plus the raw files the trigger keeps: none, up to one in twenty segments of a sixteen-hour winter night (39.8 × 16/24 × 0.05 = 1.3 GB). On synthetic noise the trigger kept 0.25 % (0.17 GB a day, §2.3); the outdoor rate is the unknown. Station 2 has no ultrasonic microphone, so the opt-in changes nothing there.
*   **Everything archived does not fit the NAS.** 2–3 TB are free for both stations: full after five to nine weeks, and after that the stations lose what their ring buffers drop. Either the target grows, or station 1's UltraMic is opted in, which keeps both stations within 2 TB for the winter.
*   **In summer** the trigger fires on bats and bush crickets. At worst it fires on every segment of a short (eight-hour) night, and the UltraMic's raw file adds 13.3 GB a day, about twice the winter total of the opted-in row.
*   **Recording the RØDE as mono** (its two channels are identical, §1) would save 2 GB a day per station; that is the Recorder's business.
*   With everything archived, station 1 uploads 3.9 to 4.8 Mbit/s on average; the default limit of 1 MiB/s (`bandwidth_limit_bytes_per_s`) carries about twice that, so a three-day backlog takes about three days to catch up. The house LAN carries far more; the limit is a setting.
*   Uploading one 10 s segment at a time means about 26,000 files per station and day, one SSH connection each. Whether that holds on the NAS is to be measured before 2027-01-01; bundles of an hour ([ADR-0038](0038-connection-classes-and-upload-path.md) §2.4) stay deferred until it fails.

### 2.6 Hardware floor (as far as measured)

*Answered 2026-12-06 by [ADR-0049](0049-reference-hardware-media-and-platforms.md):* the reference station is a Raspberry Pi 5 with 4 GB and a 256 GB endurance SD card; a Raspberry Pi 5 with 8 GB and an NVMe is the larger configuration. The open questions below are decided there; the figures stay as measured.

*   **NVMe, measured.** The measurement device writes about 120 GB a day, 88 GB of it audio. Its rated endurance against that volume is open.
*   **RAM, measured once.** Limited to 2 GB, the stack ran five minutes with a stand-in for the bat model, without a kill or a lost segment. A run of hours and the real models are open, so the smallest RAM is not decided.
*   **SD card for a 48 kHz station: open.** Station 2 may be one. The storage rule needs nothing new for it: the thresholds are shares of the file system, the ring buffer and settling work as on an NVMe, and the Janitor ran on an SD card in Housekeeping and Panic (§2.1). What changes, and what is not measured:
    *   **Days in the ring buffer.** One 48 kHz mono microphone writes 8.3 GB of PCM a day. A 128 GB card holds about 11 days at 70 % and 14 at 90 %, less what the system, its images and the database take, which costs recordings one for one (§2.1). From the 70 % a working archive keeps it at to Panic are about three days, so a target that is down or full costs data after three days; on a 64 GB card after one and a half.
    *   **Endurance.** 8.3 GB of audio a day plus the database's commits and WAL checkpoints on the same card. Whether a card lasts a year of that is not measured; a high-endurance card is the least to start with.
    *   **No ultrasonic microphone on a card.** 66.4 GB of PCM a day fill a 128 GB card to 90 % in under two days.
    *   ~~Until it is measured, ADR-0015 stands: NVMe only. A station on a card is a deviation from it that Kyell decides.~~ Decided by [ADR-0049](0049-reference-hardware-media-and-platforms.md): a card is the reference station's medium.

### 2.7 The target: the NAS over SFTP

*   **The archive is storage-agnostic.** It is one rclone remote of any type the station supports (`silvasonic.core.schemas.cloud_sync`: WebDAV such as Nextcloud, SFTP, S3); nothing in the Upload Worker, the budget or the remote path knows which. The NAS is the target of the first two stations because it is in the house and has room, not a dependency: everything below that names DSM is setup for this one target. A fleet ([ADR-0038](0038-connection-classes-and-upload-path.md)) sets each station's target itself, and object storage with a write-only key per station prefix (S3) is its intended target.
*   **The house NAS is a Synology DS920+ on the home LAN; the stations reach it over SFTP**, rclone's `sftp` backend, which the station already supports (`SFTPConfig`).
    *   DSM serves SFTP itself; nothing has to be installed on the NAS.
    *   The connection is encrypted and authenticated, in the LAN today and through the tailnet when a station moves away from the house.
    *   DSM confines an SFTP user to the shares it may use, so a station sees its own share and nothing of the family's data.
*   **One NAS user per station**, with read and write on one share `silvasonic` and nothing else. The share carries a quota: it protects the rest of the NAS, the family's data. A station that reaches it gets failed uploads and keeps its files until Panic (§2.1); its budget (§2.4) warns before that, if set a little below the quota.
*   **The password lives on the station and on the NAS only.** It is the station's own device password, like a laptop's app password: named after the station in DSM, revoked by deleting that NAS user, and kept in no password manager and no file on another machine.
    *   **How it gets there, until the interface can set it:** the owner creates the NAS user, logs in to the station over SSH and writes the four variables `SILVASONIC_CLOUD_REMOTE_TYPE=sftp`, `_URL=sftp://<NAS address>`, `_USER`, `_PASS` into the station's `.env`. At its next start the Controller's Cloud-Sync seeder stores user and password Fernet-encrypted in the `sync` section (AS-IS for WebDAV; this ADR adds SFTP) and switches upload on.
    *   **Then the four lines go again.** The database keeps the target, and the seeder leaves it alone while the variables are absent. The password then exists only encrypted, with the key beside it in `.env`: no protection against someone who has the disk, but no plaintext in a file that a backup or a support bundle copies.
    *   **Not through the provisioning playbook.** Its variables live in an inventory on the control machine, which would put the password into a file there.
    *   **Later:** `PUT /sync/target` of the Station API ([ADR-0032](0032-api-first-station-contract.md)) sets the same from the interface.
*   **rclone options for DSM:** `shell_type = none`, because a DSM user without shell access cannot run `md5sum` and rclone would otherwise probe for it. Without a hash, `--checksum` compares sizes.
*   **A password, not a key.** A key pair the station makes itself would mean no secret is ever typed. DSM does not offer it for a user that is not an administrator: Synology documents key login for administrators only ([KB](https://kb.synology.com/en-uk/DSM/tutorial/How_to_log_in_to_DSM_with_key_pairs_as_admin_or_root_permission_via_SSH_on_computers)), and for any other user it takes the user home service, an `authorized_keys` file placed and given strict modes through an administrator's shell, and in some reports a changed `sshd_config` that a DSM update can reset (community guides, not verified on this NAS). The house's other machine that writes to the NAS, brain's backup mirror, logs in with a password as well (`home_network` repository, NETWORK.md §4.1). Revisit when the target is no longer DSM.
*   **Not yet: the host key.** rclone checks it only against a `known_hosts_file`, and it has no "trust on first use": pinning it means the owner runs `ssh-keyscan <NAS address>` once and hands the line to the station, a fifth variable for the seeder. In the home LAN that step buys little; it comes before the first station outside the house.
*   **The station's folder is its ID** (*amended 2026-12-06*). `{station}` in the remote path is the last 12 hex digits of `station.id`, for example `silvasonic/0123456789ab/…`, and the name is not in the path:
    *   A name is not unique: two stations left at the default name would write into one folder, and a rename in the archive is the only repair once files are there.
    *   The name can change (`PATCH /station`), and a path built from it would split one station's archive into two folders.
    *   A name with nothing left to slug would leave the path part empty.
    *   The digits are the last group of the UUID's canonical form, random bits of the UUIDv7 ([ADR-0033](0033-unified-naming-and-global-identifiers.md)). The leading digits are its creation time, and two stations set up in the same minute would share them.
    *   Whoever browses the archive tells the stations apart by the place each writes to: one NAS user per station, named after the station. `GET /station` gives the ID.
    *   A station without `station.id` uploads nothing.
    *   No station had uploaded before this change, so no archive has an old folder to move.
*   **Not yet: delete protection.** The station may delete on its share. Without snapshots on the NAS (not installed) a station can empty its own share, and the loss is accepted.

### 2.8 Settings

The `sync` section gets an `archive` object. Every field has a default.

| Field | Default | Meaning |
| --- | --- | --- |
| `release_silent` | `[]` | Hardware IDs of microphones whose silent ultrasonic raw files stay out of the archive (§2.2) |
| `analysis_wait_h` | `24` | How long a raw ultrasonic file of such a microphone waits for the bat analysis |
| `budget_bytes` | `null` | No budget, no warning |
| `budget_start`, `budget_end` | `null` | The period, UTC days, the end included; required with a budget |

## 3. Options Considered

*   **Three archive classes with a pausing budget** (the first accepted version, 2026-12-05): Rejected by Kyell the same day. Class a sent an ultrasonic raw file only on bat activity, class b one 48 kHz track per segment (the RØDE's, replacing the UltraMic's own), class c a tenth of every hour of the ultrasonic band; a budget paused c, then b, when the pace ran short. It fitted 2 TB but dropped data by default, and made one microphone stand in for another.
*   **Keep only what the model flags** (acoupi from a score of 0.4, SPARROW from 0.80): Rejected. The archive would then hold only what one model saw, and its misses could never be looked at again; the opt-in needs the energy trigger and the model to agree (§2.2).
*   **A fixed duty cycle or time sample** (acoupi 3 s of 10 s; a tenth of every hour): Rejected as a default, because it drops data. It may come back as an opt-in beside `release_silent`.
*   **A budget that pauses or releases:** Rejected (§2.4). It hides a shortage as missing data instead of raising it.
*   **A budget per month:** Rejected. The NAS keeps what it receives, so a monthly reset misleads (§2.4).
*   **SMB to the NAS:** Rejected. It works in the LAN and the station needs no mount for it (rclone's `smb` backend), but encryption is optional, and over the tailnet it is the wrong protocol.
*   **WebDAV to the NAS:** Rejected. It needs DSM's WebDAV package and a certificate the station trusts. WebDAV stays a target type for Nextcloud.
*   **S3 on the NAS (MinIO or Garage in a container):** Deferred to the fleet. Only S3 gives the write-only credential per station prefix that [ADR-0038](0038-connection-classes-and-upload-path.md) asks for, but the NAS runs no containers today.
*   **Deleting the ultrasonic raw file first and keeping the 48 kHz files locally longer:** Deferred. It would keep months of the audible band on the station, but the Janitor would need a second deletion rule per file.

## 4. Consequences

*   **Positive:**
    *   By default nothing is lost while the target has room: every microphone's every stream goes up, lossless.
    *   The Janitor's rules do not change: a released recording is settled like an uploaded one.
    *   A shortage shows up as a warning before it costs data, not as data quietly left out.
*   **Negative:**
    *   Archiving everything needs 4.1 to 5.2 TB for both stations a quarter (§2.5); the NAS has 2–3 TB. Until the target grows or station 1's UltraMic is opted in, the stations lose what their ring buffers drop after five to nine weeks.
    *   An opted-in microphone's archive is only as complete as the trigger's recall below its level; `activity_db` makes that countable.
    *   The remote path gains the stream (`…/{profile}-{hardware_id}/{stream}/{YYYY-MM-DD}/{file}.flac`), because a raw and a processed file share a name. A microphone without a profile is filed as `unprofiled-{hardware_id}` (§2.2). The station's folder ends in its short ID (§2.7).
*   **Schema ([ADR-0039](0039-schema-migrations.md), in the baseline before the v0.9.0 tag):** `uploads.stream` (`raw` | `processed`), nullable for the rows before it; the `archive` object in every `sync` row.
*   **API:** `GET /sync` says whether an archive exists (`target_state`: `off`, `no_target`, `set`; the count of waiting recordings is null unless `set`) and carries `archive`: budget, used, the pace's allowance, the phase (`none` = no budget, `not_started`, `running`, `ahead_of_pace`, `exhausted`, `ended`), the period and `exhausted_on`, by the same `silvasonic.core.archive.budget_state` the Upload Worker paces itself by. `state` gains no value: a full target is `failing`. Alarms `sync.budget_ahead` and `sync.budget_exhausted` (§2.4); `sync.failing` names its reason (§2.4.1). `GET /storage` carries `held_for_archive_bytes`, the local bytes the archive still owes and Housekeeping and Defensive may not delete (0 unless `target_state` is `set`). `analysis.lagging` follows `analysis_wait_h`: half of it, never less than 30 minutes.
*   **Decided (Kyell, 2026-12-05, revised the same day):**
    1.  Every microphone archives every stream it records; none stands in for another, and no time sample replaces data.
    2.  The budget only warns, early and at its end; it never pauses or releases.
    3.  Leaving silent recordings out is an opt-in per microphone, for the archive only, and needs the energy trigger and the models to agree. It covers the ultrasonic raw file now and the 48 kHz streams once an audible trigger exists.
    4.  The RØDE's two identical channels (`config/profiles/rode_nt_usb.yml`: `channels: 2`, an ALSA constraint) are the Recorder's business; the archive sends what was recorded.
    5.  A budget for the two house stations (2027-01-01 to 2027-03-31) is set at station setup through `SILVASONIC_ARCHIVE_BUDGET_BYTES`, `_START` and `_END` in the station's `.env`, which the Controller's seeder writes into the `archive` object at every start. They are no secret and may come from the provisioning inventory. Like the target's variables they win while present; once the Station API can change the budget, the setup leaves them out. Its size follows from the target's free space.
*   **Changed on acceptance:** `services/processor/README.md` (Upload Worker, Janitor), ADR-0011 §6 (settled instead of uploaded), ADR-0038 §2.2 (this is the collection policy of a station without a fleet), `docs/user_stories/cloud_sync.md`. `docs/api/openapi.yaml` follows with the Station API.
