//! Black-box CLI tests for `silvasonic-network-helper --version` (R1).

use std::process::Command;

#[test]
fn version_flag_prints_release_id_without_reading_env_socket_or_bus() {
    let bin = env!("CARGO_BIN_EXE_silvasonic-network-helper");
    let work = tempfile::tempdir().expect("tempdir");
    let socket_path = work.path().join("must-not-be-created.sock");
    let state_path = work.path().join("must-not-be-created.json");
    let missing_dir_socket = work.path().join("missing-dir").join("nope.sock");

    for flag in ["--version", "-V"] {
        let out = Command::new(bin)
            .arg(flag)
            .env_clear()
            .env("SILVASONIC_DEVELOPMENT_MODE", "false")
            .env("SILVASONIC_NETWORK_HELPER_SOCKET", &missing_dir_socket)
            .env("SILVASONIC_NETWORK_HELPER_SOCKET_MODE", "not-an-octal-mode")
            .env(
                "SILVASONIC_NETWORK_HELPER_SOCKET_GROUP",
                "nonexistent_group_xyz",
            )
            .env(
                "SILVASONIC_NETWORK_HELPER_ALLOWED_USERS",
                "nonexistent_user_xyz",
            )
            .env("SILVASONIC_NETWORK_HELPER_ALLOWED_UIDS", "not-a-uid")
            .env("SILVASONIC_NETWORK_HELPER_TRIAL_TIMEOUT_S", "0")
            .env("SILVASONIC_NETWORK_HELPER_STATE_PATH", &state_path)
            .env("DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/nonexistent/dbus/bus")
            .env("NOTIFY_SOCKET", "/nonexistent/systemd/notify")
            .output()
            .expect("spawn silvasonic-network-helper");

        assert!(
            out.status.success(),
            "{flag} failed (status={:?}): stdout={:?} stderr={:?}",
            out.status,
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr),
        );
        assert!(
            out.stderr.is_empty(),
            "{flag} must leave stderr empty, got {:?}",
            String::from_utf8_lossy(&out.stderr)
        );
        let stdout = String::from_utf8(out.stdout).expect("utf-8 stdout");
        let expected_version = option_env!("SILVASONIC_RELEASE_VERSION")
            .map(str::trim)
            .filter(|val| !val.is_empty())
            .map(str::to_string)
            .unwrap_or_else(|| format!("{}-dev", env!("CARGO_PKG_VERSION")));
        assert_eq!(
            stdout,
            format!("silvasonic-network-helper {expected_version}\n")
        );
        assert!(!socket_path.exists());
        assert!(!state_path.exists());
        assert!(!missing_dir_socket.exists());
    }
}

/// `--version` prints what `build.rs` hands to the compiler, so the build script itself is
/// compiled and run here with a release id, without one, and with an empty one.
#[test]
fn build_script_hands_the_release_id_to_the_compiler() {
    let work = tempfile::tempdir().expect("tempdir");
    let script = work.path().join("build-script");
    let rustc = std::env::var_os("RUSTC").unwrap_or_else(|| "rustc".into());
    let built = Command::new(rustc)
        .args(["--edition", "2021", "-o"])
        .arg(&script)
        .arg(concat!(env!("CARGO_MANIFEST_DIR"), "/build.rs"))
        .env("CARGO_PKG_VERSION", "1.2.3")
        .status()
        .expect("run rustc");
    assert!(built.success(), "build.rs does not compile: {built:?}");

    for (release_id, expected) in [
        (Some("0.9.6+1a2b3c4d"), "0.9.6+1a2b3c4d"),
        (Some(" "), "1.2.3-dev"),
        (None, "1.2.3-dev"),
    ] {
        let mut run = Command::new(&script);
        run.env_remove("SILVASONIC_RELEASE_VERSION");
        if let Some(id) = release_id {
            run.env("SILVASONIC_RELEASE_VERSION", id);
        }
        let out = run.output().expect("run the build script");
        let stdout = String::from_utf8(out.stdout).expect("utf-8 stdout");
        let handed_over = format!("cargo:rustc-env=SILVASONIC_EFFECTIVE_VERSION={expected}");
        assert!(
            stdout.lines().any(|line| line == handed_over),
            "{release_id:?}: {stdout}"
        );
    }
}
