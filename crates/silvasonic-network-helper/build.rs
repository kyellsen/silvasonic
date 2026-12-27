fn main() {
    println!("cargo:rerun-if-env-changed=SILVASONIC_RELEASE_VERSION");

    let effective_version = match std::env::var("SILVASONIC_RELEASE_VERSION") {
        Ok(val) if !val.trim().is_empty() => val.trim().to_string(),
        _ => format!("{}-dev", env!("CARGO_PKG_VERSION")),
    };
    println!("cargo:rustc-env=SILVASONIC_EFFECTIVE_VERSION={effective_version}");
}
