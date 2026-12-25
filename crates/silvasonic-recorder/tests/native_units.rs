//! R5 static tests for native udev rule, systemd slice/service units, tmpfiles entry,
//! and `deploy/native/README.md` (N-8, N-9, R5, R7).

use std::collections::{BTreeSet, HashMap};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

/// Parse systemd INI sections -> key -> list of values.
fn parse_unit_sections(content: &str) -> HashMap<String, HashMap<String, Vec<String>>> {
    let mut sections: HashMap<String, HashMap<String, Vec<String>>> = HashMap::new();
    let mut current = String::new();
    for raw in content.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') || line.starts_with(';') {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') {
            current = line[1..line.len() - 1].trim().to_string();
            sections.entry(current.clone()).or_default();
            continue;
        }
        if let Some((k, v)) = line.split_once('=') {
            sections
                .entry(current.clone())
                .or_default()
                .entry(k.trim().to_string())
                .or_default()
                .push(v.trim().to_string());
        }
    }
    sections
}

fn directive_last<'a>(sec: &'a HashMap<String, Vec<String>>, key: &str) -> Option<&'a str> {
    sec.get(key).and_then(|v| v.last()).map(String::as_str)
}

fn directive_tokens<'a>(sec: &'a HashMap<String, Vec<String>>, key: &str) -> Vec<&'a str> {
    let mut tokens = Vec::new();
    if let Some(lines) = sec.get(key) {
        for line in lines {
            if line.trim().is_empty() {
                tokens.clear();
            } else {
                tokens.extend(line.split_whitespace());
            }
        }
    }
    tokens
}

fn assert_recorder_path_boundaries(svc_sec: &HashMap<String, Vec<String>>) {
    // L1: refuse alternative systemd keys that widen write or mount access outside ReadWritePaths=.
    for forbidden_key in [
        "ReadWriteDirectories",
        "StateDirectory",
        "BindPaths",
        "BindReadOnlyPaths",
        "ConfigurationDirectory",
        "CacheDirectory",
        "LogsDirectory",
    ] {
        let widening = directive_tokens(svc_sec, forbidden_key);
        assert!(
            widening.is_empty(),
            "forbidden access-widening directive {forbidden_key}= set: {widening:?}"
        );
    }

    // R1: ReadWritePaths must equal the exact pre-existing parent dir set (never per-instance %i).
    let rw_tokens = directive_tokens(svc_sec, "ReadWritePaths");
    assert!(
        rw_tokens.iter().all(|p| !p.contains("%i")),
        "ReadWritePaths must never include per-instance paths: {rw_tokens:?}"
    );
    let rw_set: BTreeSet<&str> = rw_tokens.iter().copied().collect();
    assert_eq!(
        rw_tokens.len(),
        rw_set.len(),
        "ReadWritePaths must not contain duplicates: {rw_tokens:?}"
    );
    let expected_rw = BTreeSet::from(["/run/silvasonic", "/var/lib/silvasonic/recorder"]);
    assert_eq!(
        rw_set, expected_rw,
        "ReadWritePaths must match exact set {expected_rw:?}, got {rw_set:?}"
    );

    // R3 & R4: hide D-Bus, the network helper socket dir, and the database dir (leading '-' on optional paths).
    let inacc_tokens = directive_tokens(svc_sec, "InaccessiblePaths");
    let inacc_set: BTreeSet<&str> = inacc_tokens.iter().copied().collect();
    assert_eq!(
        inacc_tokens.len(),
        inacc_set.len(),
        "InaccessiblePaths must not contain duplicates: {inacc_tokens:?}"
    );
    let expected_inacc = BTreeSet::from([
        "/run/dbus/system_bus_socket",
        "-/run/silvasonic-network-helper",
        "-/var/lib/silvasonic/database",
    ]);
    assert_eq!(
        inacc_set, expected_inacc,
        "InaccessiblePaths must match exact set {expected_inacc:?}, got {inacc_set:?}"
    );
}

fn parse_systemd_seconds(val: &str) -> u64 {
    if let Some(s) = val.strip_suffix('s') {
        s.parse::<u64>().expect("valid seconds")
    } else if let Some(m) = val.strip_suffix("min") {
        m.parse::<u64>().expect("valid minutes") * 60
    } else {
        val.parse::<u64>().expect("valid integer seconds")
    }
}

fn is_allowed_layout_path(token: &str) -> bool {
    let p = token.trim_start_matches('-');
    if !p.starts_with('/') {
        return true;
    }
    const ALLOWED_PREFIXES: &[&str] = &[
        "/opt/silvasonic/current/",
        "/etc/silvasonic/",
        "/run/silvasonic",
        "/var/lib/silvasonic",
        "/dev/urandom",
        "/run/dbus/system_bus_socket",
    ];
    ALLOWED_PREFIXES.iter().any(|prefix| p.starts_with(prefix))
}

fn set_mode(path: &Path, mode: u32) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(mode)).unwrap();
    }
    #[cfg(not(unix))]
    {
        let _ = (path, mode);
    }
}

/// Populate `usr/lib/systemd/system/` in a temporary `--root=` tree with minimal
/// stand-in vendor units for every non-synthesized unit referenced by the three
/// shipped Silvasonic units (default, explicit, and implicit dependencies).
///
/// systemd >= 262 embeds built-in fallback fragments for `sysinit.target`,
/// `basic.target`, and `shutdown.target`, so an empty `--root=` passes there,
/// whereas systemd 255 (Ubuntu 24.04 CI) and systemd 257 (Debian 13 stations)
/// fail `Requires=sysinit.target` unless those vendor units exist on disk.
///
/// Synthesized units (`-.slice`, `system.slice`, `-.mount`) are created
/// internally by systemd and have no unit files on disk.
fn write_systemd_standin_units(root: &Path) {
    let vendor_dir = root.join("usr/lib/systemd/system");
    let usr_bin_dir = root.join("usr/bin");
    for dir in [&vendor_dir, &usr_bin_dir] {
        fs::create_dir_all(dir).unwrap();
    }

    let stub_true = usr_bin_dir.join("true");
    fs::write(&stub_true, "#!/bin/sh\nexit 0\n").unwrap();
    set_mode(&stub_true, 0o755);

    const TARGET_STANDINS: &[&str] = &[
        // Default dependencies of service units (systemd.service(5)):
        // Requires= + After= sysinit.target, After= basic.target,
        // Conflicts= + Before= shutdown.target (also default on slice units, systemd.slice(5)).
        "sysinit.target",
        "basic.target",
        "shutdown.target",
        // Explicit dependencies of the shipped units:
        // Before=slices.target (silvasonic.slice, silvasonic-capture.slice)
        "slices.target",
        // After=local-fs.target sound.target (silvasonic-recorder@.service)
        "local-fs.target",
        "sound.target",
    ];
    for name in TARGET_STANDINS {
        let dst = vendor_dir.join(name);
        fs::write(
            &dst,
            format!("[Unit]\nDescription=Stand-in {name}\nDefaultDependencies=no\n"),
        )
        .unwrap();
        set_mode(&dst, 0o644);
    }

    // Implicit execution dependencies of silvasonic-recorder@.service (systemd.exec(5)):
    // - PrivateTmp=yes -> After=systemd-tmpfiles-setup.service
    // - StandardOutput=journal / StandardError=journal -> After=systemd-journald.socket
    //   (paired with systemd-journald.service per systemd.socket(5)).
    const IMPLICIT_STANDINS: &[(&str, &str)] = &[
        (
            "systemd-tmpfiles-setup.service",
            "[Unit]\nDescription=Stand-in systemd-tmpfiles-setup.service\nDefaultDependencies=no\n\n\
             [Service]\nType=oneshot\nExecStart=/usr/bin/true\nStandardOutput=null\nStandardError=null\n",
        ),
        (
            "systemd-journald.socket",
            "[Unit]\nDescription=Stand-in systemd-journald.socket\nDefaultDependencies=no\n\n\
             [Socket]\nListenDatagram=/run/systemd/journal/socket\n",
        ),
        (
            "systemd-journald.service",
            "[Unit]\nDescription=Stand-in systemd-journald.service\nDefaultDependencies=no\n\n\
             [Service]\nExecStart=/usr/bin/true\nStandardOutput=null\nStandardError=null\n",
        ),
    ];
    for (name, body) in IMPLICIT_STANDINS {
        let dst = vendor_dir.join(name);
        fs::write(&dst, body).unwrap();
        set_mode(&dst, 0o644);
    }
}

#[test]
fn old_deploy_recorder_directory_is_removed() {
    let legacy = repo_root().join("deploy/recorder");
    assert!(
        !legacy.exists(),
        "legacy {} must be removed in favor of deploy/native/",
        legacy.display()
    );
}

#[test]
fn udev_rule_matches_initialized_usb_sound_cards_and_imports_device_id() {
    let rule_path = repo_root().join("deploy/native/udev/90-silvasonic-recorder.rules");
    let content = fs::read_to_string(&rule_path)
        .unwrap_or_else(|e| panic!("missing {}: {e}", rule_path.display()));

    assert!(content.contains("SUBSYSTEM!=\"sound\"") || content.contains("SUBSYSTEM==\"sound\""));
    assert!(content.contains("card[0-9]*"));
    assert!(content.contains("SUBSYSTEMS!=\"usb\"") || content.contains("SUBSYSTEMS==\"usb\""));
    assert!(content.contains("SOUND_INITIALIZED"));
    assert!(
        content.contains(
            "IMPORT{program}=\"/opt/silvasonic/current/bin/silvasonic-recorder udev-identify\""
        ),
        "udev rule must invoke /opt/silvasonic/current/bin/silvasonic-recorder udev-identify"
    );
    assert!(
        content.contains("ENV{SILVASONIC_DEVICE_ID}==\"?*\""),
        "udev rule must gate activation on non-empty SILVASONIC_DEVICE_ID"
    );
    assert!(content.contains("TAG+=\"systemd\""));
    assert!(
        content.contains(
            "ENV{SYSTEMD_WANTS}+=\"silvasonic-recorder@$env{SILVASONIC_DEVICE_ID}.service\""
        ),
        "udev rule must activate silvasonic-recorder@$env{{SILVASONIC_DEVICE_ID}}.service"
    );
    assert!(
        !content.contains("%I"),
        "udev rule must never use systemd unescaped %I"
    );

    // Run `udevadm verify` when available on the host.
    if Command::new("udevadm")
        .args(["verify", "--help"])
        .output()
        .is_ok_and(|o| o.status.success())
    {
        let out = Command::new("udevadm")
            .args(["verify", "--no-style"])
            .arg(&rule_path)
            .output()
            .expect("run udevadm verify");
        assert!(
            out.status.success(),
            "udevadm verify failed on {}:\nstdout: {}\nstderr: {}",
            rule_path.display(),
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
    } else {
        eprintln!("SKIP: udevadm verify not available on this host");
    }
}

#[test]
fn slice_units_place_capture_weights_against_user_and_system_slices() {
    let parent_path = repo_root().join("deploy/native/systemd/silvasonic.slice");
    let capture_path = repo_root().join("deploy/native/systemd/silvasonic-capture.slice");

    for path in [&parent_path, &capture_path] {
        let content =
            fs::read_to_string(path).unwrap_or_else(|e| panic!("missing {}: {e}", path.display()));
        let sections = parse_unit_sections(&content);
        let slice_sec = sections
            .get("Slice")
            .unwrap_or_else(|| panic!("missing [Slice] in {}", path.display()));
        assert_eq!(directive_last(slice_sec, "CPUWeight"), Some("1000"));
        assert_eq!(directive_last(slice_sec, "IOWeight"), Some("1000"));
        assert!(
            !content.contains("%I"),
            "slice {} must never reference %I",
            path.display()
        );
    }

    let capture_content = fs::read_to_string(&capture_path).unwrap();
    assert!(
        capture_content.contains("user.slice") && capture_content.contains("system.slice"),
        "silvasonic-capture.slice comment must document placement relative to user.slice and system.slice"
    );
    assert!(
        capture_content.contains("silvasonic.slice"),
        "silvasonic-capture.slice comment must explain systemd dash-hierarchy under silvasonic.slice"
    );
}

#[test]
fn tmpfiles_creates_run_silvasonic_for_silvasonic_user() {
    let path = repo_root().join("deploy/native/tmpfiles/silvasonic.conf");
    let content =
        fs::read_to_string(&path).unwrap_or_else(|e| panic!("missing {}: {e}", path.display()));
    let active_lines: Vec<&str> = content
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty() && !l.starts_with('#'))
        .collect();
    assert!(
        active_lines.contains(&"d /run/silvasonic 0755 silvasonic silvasonic -"),
        "tmpfiles entry must create /run/silvasonic owned by silvasonic: {active_lines:?}"
    );
}

#[test]
fn recorder_service_unit_enforces_n8_n9_r5_and_verifies_with_systemd_analyze() {
    let systemd_dir = repo_root().join("deploy/native/systemd");
    let unit_path = systemd_dir.join("silvasonic-recorder@.service");
    let content = fs::read_to_string(&unit_path)
        .unwrap_or_else(|e| panic!("missing {}: {e}", unit_path.display()));
    let sections = parse_unit_sections(&content);

    // R5: No %I anywhere in the unit.
    assert!(
        !content.contains("%I"),
        "silvasonic-recorder@.service must use raw %i only, never %I"
    );

    let unit_sec = sections.get("Unit").expect("missing [Unit] section");
    let svc_sec = sections.get("Service").expect("missing [Service] section");

    // R5: Forbidden directives anywhere in any section.
    for forbidden in [
        "RuntimeDirectory",
        "RuntimeDirectoryPreserve",
        "ConditionPathExists",
        "BindsTo",
        "RestartPreventExitStatus",
        "RestartForceExitStatus",
    ] {
        for (sec_name, sec_map) in &sections {
            assert!(
                !sec_map.contains_key(forbidden),
                "forbidden directive {forbidden}= found in [{sec_name}]"
            );
        }
    }

    // [Unit] checks (N-8)
    assert_eq!(directive_last(unit_sec, "StartLimitIntervalSec"), Some("0"));
    assert!(
        directive_last(unit_sec, "Description").is_some_and(|d| d.contains("%i")),
        "Description must reference raw %i"
    );

    // [Service] lifecycle, command lines, watchdog, restart (N-1, N-6, N-8, N-9)
    assert_eq!(
        directive_last(svc_sec, "Slice"),
        Some("silvasonic-capture.slice")
    );
    assert_eq!(directive_last(svc_sec, "Type"), Some("notify"));
    assert_eq!(directive_last(svc_sec, "NotifyAccess"), Some("main"));
    assert_eq!(directive_last(svc_sec, "WatchdogSec"), Some("60s"));
    assert_eq!(
        directive_last(svc_sec, "EnvironmentFile"),
        Some("-/etc/silvasonic/station.env"),
        "EnvironmentFile must use '-' so the unit is valid standalone with ADR-0042 defaults when station.env is absent"
    );
    assert_eq!(
        directive_last(svc_sec, "ExecStart"),
        Some(
            "/opt/silvasonic/current/bin/silvasonic-recorder run --instance %i --config ${SILVASONIC_DATA_ROOT}/config/recorder/%i.json"
        )
    );
    assert_eq!(
        directive_last(svc_sec, "ExecStopPost"),
        Some("-/opt/silvasonic/current/bin/silvasonic-recorder record-stop --instance %i")
    );

    // Restart backoff (N-8)
    assert_eq!(directive_last(svc_sec, "Restart"), Some("always"));
    let restart_sec = parse_systemd_seconds(
        directive_last(svc_sec, "RestartSec").expect("RestartSec must be set"),
    );
    let restart_steps: u64 = directive_last(svc_sec, "RestartSteps")
        .expect("RestartSteps must be set")
        .parse()
        .expect("RestartSteps integer");
    let restart_max = parse_systemd_seconds(
        directive_last(svc_sec, "RestartMaxDelaySec").expect("RestartMaxDelaySec must be set"),
    );
    assert!(restart_sec >= 1 && restart_sec < restart_max);
    assert!(restart_steps >= 3);
    assert!(
        restart_max <= 60,
        "N-8 caps RestartMaxDelaySec at <= 60s, got {restart_max}s"
    );

    // Graceful drain timeout (N-9, A-2)
    assert_eq!(directive_last(svc_sec, "KillSignal"), Some("SIGTERM"));
    let stop_sec = parse_systemd_seconds(
        directive_last(svc_sec, "TimeoutStopSec").expect("TimeoutStopSec must be set"),
    );
    assert!(
        stop_sec >= 45,
        "TimeoutStopSec ({stop_sec}s) must cover full ring drain + two promotion waits"
    );

    // QoS & ADR-0020 resource limits (N-9)
    assert_eq!(directive_last(svc_sec, "OOMScoreAdjust"), Some("-999"));
    assert_eq!(directive_last(svc_sec, "CPUWeight"), Some("1000"));
    assert_eq!(directive_last(svc_sec, "IOWeight"), Some("1000"));
    assert_eq!(directive_last(svc_sec, "Nice"), Some("-10"));
    assert_eq!(directive_last(svc_sec, "MemoryHigh"), Some("192M"));
    assert_eq!(directive_last(svc_sec, "MemoryMax"), Some("256M"));
    assert!(
        content.contains("384") && content.contains("48"),
        "unit comment must include 384 kHz and 48 kHz ring buffer memory arithmetic"
    );

    // Identity, devices, zero-network hardening (N-2, N-9)
    assert_eq!(directive_last(svc_sec, "User"), Some("silvasonic"));
    assert_eq!(directive_last(svc_sec, "Group"), Some("silvasonic"));
    assert_eq!(
        directive_last(svc_sec, "SupplementaryGroups"),
        Some("audio")
    );
    assert_eq!(directive_last(svc_sec, "DevicePolicy"), Some("closed"));
    let dev_allow = svc_sec
        .get("DeviceAllow")
        .expect("DeviceAllow must be configured");
    assert!(dev_allow.iter().any(|v| v == "char-alsa rw"));
    assert!(dev_allow.iter().any(|v| v == "/dev/urandom r"));

    assert_eq!(directive_last(svc_sec, "ProtectSystem"), Some("strict"));
    assert_eq!(directive_last(svc_sec, "ProtectHome"), Some("yes"));
    assert_eq!(directive_last(svc_sec, "PrivateTmp"), Some("yes"));
    assert_eq!(directive_last(svc_sec, "NoNewPrivileges"), Some("yes"));
    assert_eq!(directive_last(svc_sec, "CapabilityBoundingSet"), Some(""));
    assert_eq!(directive_last(svc_sec, "AmbientCapabilities"), Some(""));
    assert_eq!(
        directive_last(svc_sec, "MemoryDenyWriteExecute"),
        Some("yes")
    );
    assert_eq!(directive_last(svc_sec, "PrivateNetwork"), Some("yes"));
    assert_eq!(directive_last(svc_sec, "IPAddressDeny"), Some("any"));
    assert_eq!(
        directive_last(svc_sec, "RestrictAddressFamilies"),
        Some("AF_UNIX")
    );
    assert_eq!(directive_last(svc_sec, "ProtectClock"), Some("no"));
    assert!(
        content.contains("adjtimex"),
        "unit comment must explain why ProtectClock=no is required (read-only adjtimex(2))"
    );
    assert_recorder_path_boundaries(svc_sec);

    // Every absolute path in every directive across all units must stay inside the documented layout (R5).
    for unit_name in [
        "silvasonic.slice",
        "silvasonic-capture.slice",
        "silvasonic-recorder@.service",
    ] {
        let u_content = fs::read_to_string(systemd_dir.join(unit_name)).unwrap();
        let u_secs = parse_unit_sections(&u_content);
        for (sec_name, map) in &u_secs {
            for (k, vals) in map {
                if k == "Documentation" || k == "Description" {
                    continue;
                }
                for val in vals {
                    for token in val.split_whitespace() {
                        let check_tok = token.split_once('=').map(|(_, rhs)| rhs).unwrap_or(token);
                        assert!(
                            is_allowed_layout_path(check_tok),
                            "{unit_name} [{sec_name}] {k}= contains path outside documented layout: {check_tok:?}"
                        );
                    }
                }
            }
        }
    }

    // Run `systemd-analyze verify` on every unit when available on the host (R5).
    if Command::new("systemd-analyze")
        .arg("--version")
        .output()
        .is_ok_and(|o| o.status.success())
    {
        let root = tempfile::tempdir().expect("temp root for systemd-analyze");
        let unit_dir = root.path().join("etc/systemd/system");
        let bin_dir = root.path().join("opt/silvasonic/current/bin");
        let run_dir = root.path().join("run/silvasonic");
        let rec_dir = root.path().join("var/lib/silvasonic/recorder");
        for d in [&unit_dir, &bin_dir, &run_dir, &rec_dir] {
            fs::create_dir_all(d).unwrap();
        }

        let stub_bin = bin_dir.join("silvasonic-recorder");
        fs::write(&stub_bin, "#!/bin/sh\nexit 0\n").unwrap();
        set_mode(&stub_bin, 0o755);
        // Intentionally do NOT create etc/silvasonic/station.env so `systemd-analyze verify`
        // proves standalone validity with the unit's ADR-0042 defaults (Finding 9).

        write_systemd_standin_units(root.path());

        for name in [
            "silvasonic.slice",
            "silvasonic-capture.slice",
            "silvasonic-recorder@.service",
        ] {
            let dst = unit_dir.join(name);
            fs::copy(systemd_dir.join(name), &dst).unwrap();
            set_mode(&dst, 0o644);
        }

        let out = Command::new("systemd-analyze")
            .arg(format!("--root={}", root.path().display()))
            .args([
                "verify",
                "--man=no",
                "silvasonic.slice",
                "silvasonic-capture.slice",
                "silvasonic-recorder@0869-0389-00000000CAFE.service",
            ])
            .output()
            .expect("run systemd-analyze verify");
        let stdout = String::from_utf8_lossy(&out.stdout);
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            out.status.success(),
            "systemd-analyze verify failed:\nstdout: {stdout}\nstderr: {stderr}"
        );
        assert!(
            stderr.trim().is_empty(),
            "systemd-analyze verify emitted warnings:\n{stderr}"
        );
    } else {
        eprintln!("SKIP: systemd-analyze not available on this host");
    }
}

#[test]
fn deploy_native_readme_lists_every_file_under_deploy_native() {
    let base = repo_root().join("deploy/native");
    let readme =
        fs::read_to_string(base.join("README.md")).expect("deploy/native/README.md must exist");

    let mut files = Vec::new();
    for sub in ["udev", "systemd", "tmpfiles"] {
        let dir = base.join(sub);
        assert!(dir.is_dir(), "expected directory {}", dir.display());
        for entry in fs::read_dir(&dir).unwrap().flatten() {
            if entry.path().is_file() {
                let rel = format!("{sub}/{}", entry.file_name().to_string_lossy());
                files.push(rel);
            }
        }
    }
    assert!(!files.is_empty());
    for rel in &files {
        assert!(
            readme.contains(rel),
            "deploy/native/README.md must list and describe {rel}"
        );
    }
    assert!(
        !readme.to_ascii_lowercase().contains("status: implemented"),
        "R7: must not claim implemented before station run"
    );
}

#[test]
fn r4_f6_unit_avoids_time_sync_ordering_and_requires_its_data_directory() {
    let unit_path = repo_root().join("deploy/native/systemd/silvasonic-recorder@.service");
    let content = fs::read_to_string(&unit_path).unwrap();
    let sections = parse_unit_sections(&content);
    let unit_sec = sections.get("Unit").expect("missing [Unit] section");
    let svc_sec = sections.get("Service").expect("missing [Service] section");

    let after_tokens: Vec<&str> = unit_sec
        .get("After")
        .into_iter()
        .flatten()
        .flat_map(|v| v.split_whitespace())
        .collect();
    assert!(
        !after_tokens.contains(&"time-sync.target"),
        "Finding 6: capture unit must not order After=time-sync.target (offline stations handle NTP jumps via _unsynced): {after_tokens:?}"
    );
    let wants_tokens: Vec<&str> = unit_sec
        .get("Wants")
        .into_iter()
        .flatten()
        .flat_map(|v| v.split_whitespace())
        .collect();
    assert!(
        !wants_tokens.contains(&"time-sync.target"),
        "Finding 6: capture unit must not pull in Wants=time-sync.target: {wants_tokens:?}"
    );

    let rw_set: BTreeSet<&str> = directive_tokens(svc_sec, "ReadWritePaths")
        .into_iter()
        .collect();
    assert_eq!(
        rw_set,
        BTreeSet::from(["/run/silvasonic", "/var/lib/silvasonic/recorder"]),
        "ADR-0056 §2.6 / iso1 R1: ReadWritePaths must equal the exact pre-existing parent dirs"
    );
    let mounts: Vec<&str> = unit_sec
        .get("RequiresMountsFor")
        .into_iter()
        .flatten()
        .flat_map(|v| v.split_whitespace())
        .collect();
    assert_eq!(
        mounts,
        ["/var/lib/silvasonic"],
        "ADR-0056 §2.6: the Recorder waits for the data partition and for nothing else"
    );
}

#[test]
fn seeded_recorder_unit_path_faults_are_caught() {
    let valid_base = "\
[Service]
ReadWritePaths=/run/silvasonic /var/lib/silvasonic/recorder
InaccessiblePaths=/run/dbus/system_bus_socket -/run/silvasonic-network-helper -/var/lib/silvasonic/database
";
    let base_secs = parse_unit_sections(valid_base);
    assert_recorder_path_boundaries(base_secs.get("Service").unwrap());

    let seeded_cases = [
        (
            "extra_database_rw",
            valid_base.replace(
                "ReadWritePaths=/run/silvasonic /var/lib/silvasonic/recorder",
                "ReadWritePaths=/run/silvasonic /var/lib/silvasonic/recorder /var/lib/silvasonic/database",
            ),
        ),
        (
            "extra_run_subdir_rw",
            valid_base.replace(
                "ReadWritePaths=/run/silvasonic /var/lib/silvasonic/recorder",
                "ReadWritePaths=/run/silvasonic /var/lib/silvasonic/recorder /run/silvasonic/controller",
            ),
        ),
        (
            "missing_helper_inaccessible",
            valid_base.replace(" -/run/silvasonic-network-helper", ""),
        ),
        (
            "missing_leading_dash_helper",
            valid_base.replace(
                "-/run/silvasonic-network-helper",
                "/run/silvasonic-network-helper",
            ),
        ),
        (
            "missing_database_inaccessible",
            valid_base.replace(" -/var/lib/silvasonic/database", ""),
        ),
        (
            "missing_leading_dash_database",
            valid_base.replace(
                "-/var/lib/silvasonic/database",
                "/var/lib/silvasonic/database",
            ),
        ),
        (
            "reset_inaccessible_paths",
            format!("{valid_base}InaccessiblePaths=\n"),
        ),
        (
            "reset_read_write_paths",
            format!("{valid_base}ReadWritePaths=\n"),
        ),
        (
            "read_write_directories_alias",
            format!("{valid_base}ReadWriteDirectories=/var/lib/silvasonic/database\n"),
        ),
        (
            "state_directory_bypass",
            format!("{valid_base}StateDirectory=silvasonic/database\n"),
        ),
        (
            "bind_paths_bypass",
            format!("{valid_base}BindPaths=/var/lib/silvasonic/database\n"),
        ),
    ];

    for (name, mutated) in seeded_cases {
        let secs = parse_unit_sections(&mutated);
        let svc = secs.get("Service").unwrap().clone();
        let caught = std::panic::catch_unwind(move || {
            assert_recorder_path_boundaries(&svc);
        });
        assert!(
            caught.is_err(),
            "seeded recorder unit fault '{name}' was not caught"
        );
    }
}
