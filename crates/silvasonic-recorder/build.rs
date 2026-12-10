fn main() {
    println!("cargo:rerun-if-env-changed=PKG_CONFIG_PATH");
    println!("cargo:rerun-if-env-changed=SILVASONIC_RELEASE_VERSION");

    let effective_version = match std::env::var("SILVASONIC_RELEASE_VERSION") {
        Ok(val) if !val.trim().is_empty() => val.trim().to_string(),
        _ => format!("{}-dev", env!("CARGO_PKG_VERSION")),
    };
    println!("cargo:rustc-env=SILVASONIC_EFFECTIVE_VERSION={effective_version}");

    pkg_config::Config::new()
        .probe("flac")
        .expect("libFLAC development library (pkg-config 'flac') is required");
    pkg_config::Config::new()
        .probe("soxr")
        .expect("libsoxr development library (pkg-config 'soxr') is required");
}
