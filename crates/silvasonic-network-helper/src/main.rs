//! Entry point for `silvasonic-network-helper` (ADR-0048, ADR-0059).
//!
//! Runs strictly in one OS thread (`tokio` `current_thread` runtime, `zbus` with
//! `internal_executor(false)`), emits structured JSON logs to stdout when
//! `SILVASONIC_DEVELOPMENT_MODE=false`, and exits with code `1` and empty stderr on any
//! configuration or socket setup failure.

#![forbid(unsafe_code)]
#![cfg_attr(
    not(test),
    deny(
        clippy::unwrap_used,
        clippy::expect_used,
        clippy::indexing_slicing,
        clippy::panic,
    )
)]

use std::process::ExitCode;
use std::sync::Arc;

use serde_json::json;
use silvasonic_network_helper::config::{ConfigError, HelperConfig};
use silvasonic_network_helper::dbus_backend::{
    DBusNetworkManagerBackend, DEFAULT_DBUS_CALL_TIMEOUT_S,
};
use silvasonic_network_helper::logging;
use silvasonic_network_helper::server::{bind_and_start_server, serve_until_signal, PeerPolicy};
use silvasonic_network_helper::service::NetworkHelperService;
use silvasonic_network_helper::state::FileCountryStore;
use silvasonic_network_helper::version::format_version_line;

fn main() -> ExitCode {
    let mut args = std::env::args_os();
    let _program = args.next();
    if let Some(first) = args.next() {
        if (first == "--version" || first == "-V") && args.next().is_none() {
            println!("{}", format_version_line());
            return ExitCode::SUCCESS;
        }
    }

    logging::init(logging::development_mode_from_env());

    // Route any unexpected panic to structured JSON on stdout (no raw text or secrets on stderr).
    std::panic::set_hook(Box::new(|_info| {
        logging::error(
            "network_helper.unexpected_error",
            &[("error", json!("Panic"))],
        );
    }));

    let runtime = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(rt) => rt,
        Err(err) => {
            logging::error(
                "network_helper.startup_failed",
                &[
                    ("error", json!("RuntimeInitError")),
                    ("detail", json!(err.to_string())),
                ],
            );
            return ExitCode::from(1);
        }
    };

    runtime.block_on(run())
}

async fn run() -> ExitCode {
    let cfg = match HelperConfig::from_process_env() {
        Ok(c) => c,
        Err(ConfigError::UnknownAllowedUser { username }) => {
            logging::error(
                "network_helper.unknown_allowed_user",
                &[("username", json!(username))],
            );
            return ExitCode::from(1);
        }
        Err(ConfigError::InvalidConfig { detail }) => {
            logging::error("network_helper.invalid_config", &[("error", json!(detail))]);
            return ExitCode::from(1);
        }
    };

    let country_store = FileCountryStore::new(cfg.country_path());
    let call_timeout_s = DEFAULT_DBUS_CALL_TIMEOUT_S.min(f64::from(cfg.trial_timeout_s));
    let backend = Arc::new(DBusNetworkManagerBackend::new(
        country_store,
        call_timeout_s,
    ));
    let service =
        NetworkHelperService::new(backend, Some(cfg.state_path.clone()), cfg.trial_timeout_s);

    let listener = match bind_and_start_server(
        &cfg.socket_path,
        cfg.socket_mode,
        cfg.socket_group.as_deref(),
        &service,
    )
    .await
    {
        Ok(l) => l,
        Err(err) => {
            service.shutdown().await;
            if let Some(group) = err.group {
                logging::error(
                    "network_helper.socket_setup_failed",
                    &[
                        ("socket", json!(cfg.socket_path.display().to_string())),
                        ("group", json!(group)),
                        ("error", json!(err.detail)),
                    ],
                );
            } else {
                logging::error(
                    "network_helper.socket_setup_failed",
                    &[
                        ("socket", json!(cfg.socket_path.display().to_string())),
                        ("error", json!(err.detail)),
                    ],
                );
            }
            return ExitCode::from(1);
        }
    };

    let peer_policy = Arc::new(PeerPolicy {
        allowed_uids: cfg.allowed_uids,
        allowed_gids: cfg.allowed_gids,
    });

    serve_until_signal(listener, cfg.socket_path, peer_policy, service).await;
    ExitCode::SUCCESS
}
