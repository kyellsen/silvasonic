//! `silvasonic-network-helper` — native Rust host daemon for station Wi-Fi management (ADR-0048, ADR-0059).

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

pub mod backend;
pub mod config;
pub mod dbus_backend;
pub mod json_strict;
pub mod logging;
pub mod protocol;
pub mod sd_notify;
pub mod secret;
pub mod server;
pub mod service;
pub mod state;
pub mod types;
pub mod version;
