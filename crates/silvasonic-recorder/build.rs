fn main() {
    println!("cargo:rerun-if-env-changed=PKG_CONFIG_PATH");
    pkg_config::Config::new()
        .probe("flac")
        .expect("libFLAC development library (pkg-config 'flac') is required");
    pkg_config::Config::new()
        .probe("soxr")
        .expect("libsoxr development library (pkg-config 'soxr') is required");
}
