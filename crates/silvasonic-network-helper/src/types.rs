//! Wire protocol DTOs and domain request/response shapes (contract v1.0.0).
//!
//! Matches `packages/core/src/silvasonic/core/schemas/network.py` and
//! `contracts/network-helper/schema.json`. Passwords live strictly inside
//! `crate::secret::WifiPassword` and are never serializable.

use serde::{Deserialize, Deserializer, Serialize, Serializer};
use time::format_description::well_known::Rfc3339;
use time::{OffsetDateTime, UtcOffset};

use crate::secret::WifiPassword;

pub const PROTOCOL_VERSION: i64 = 1;
pub const MAX_MESSAGE_BYTES: usize = 64 * 1024;
pub const MAX_FIELD_ERRORS: usize = 20;

mod rfc3339_utc {
    use super::*;

    pub fn serialize<S>(dt: &OffsetDateTime, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        let utc = dt.to_offset(UtcOffset::UTC);
        let formatted = utc
            .format(&Rfc3339)
            .map_err(|e| serde::ser::Error::custom(format!("timestamp format error: {e}")))?;
        serializer.serialize_str(&formatted)
    }

    pub fn deserialize<'de, D>(deserializer: D) -> Result<OffsetDateTime, D::Error>
    where
        D: Deserializer<'de>,
    {
        let raw = String::deserialize(deserializer)?;
        OffsetDateTime::parse(&raw, &Rfc3339)
            .map(|dt| dt.to_offset(UtcOffset::UTC))
            .map_err(|e| serde::de::Error::custom(format!("invalid RFC 3339 timestamp: {e}")))
    }
}

mod rfc3339_utc_opt {
    use super::*;

    pub fn serialize<S>(dt: &Option<OffsetDateTime>, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        match dt {
            Some(ts) => rfc3339_utc::serialize(ts, serializer),
            None => serializer.serialize_none(),
        }
    }

    pub fn deserialize<'de, D>(deserializer: D) -> Result<Option<OffsetDateTime>, D::Error>
    where
        D: Deserializer<'de>,
    {
        let opt = Option::<String>::deserialize(deserializer)?;
        match opt {
            Some(raw) => OffsetDateTime::parse(&raw, &Rfc3339)
                .map(|dt| Some(dt.to_offset(UtcOffset::UTC)))
                .map_err(|e| serde::de::Error::custom(format!("invalid RFC 3339 timestamp: {e}"))),
            None => Ok(None),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct NetworkUplink {
    #[serde(rename = "type")]
    pub kind: String,
    pub connected_at: Option<String>,
    pub ipv4_address: Option<String>,
    pub metered: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct WifiLink {
    pub network_id: String,
    pub ssid: String,
    pub connected_at: Option<String>,
    pub signal_percent: Option<u8>,
    pub band: Option<String>,
    pub link_rate_bits_per_s: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct WifiRadio {
    pub enabled: bool,
    pub country: Option<String>,
    pub access_point_open: bool,
    pub link: Option<WifiLink>,
}

/// Trial metadata persisted in `last_trial.json` and returned on the wire.
/// Unknown fields on disk are ignored (B-2 forward compatibility).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WifiTrial {
    pub network_id: String,
    #[serde(default)]
    pub replaces_network_id: Option<String>,
    pub ssid: String,
    pub outcome: String,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(with = "rfc3339_utc")]
    pub started_at: OffsetDateTime,
    #[serde(default, with = "rfc3339_utc_opt")]
    pub finished_at: Option<OffsetDateTime>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct NetworkStatus {
    pub uplink: Option<NetworkUplink>,
    pub wifi: WifiRadio,
    pub last_trial: Option<WifiTrial>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct KnownWifiNetwork {
    pub id: String,
    pub ssid: String,
    pub hidden: bool,
    pub priority: i32,
    pub has_password: bool,
    pub active: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct VisibleWifiNetwork {
    pub ssid: String,
    pub signal_percent: u8,
    pub band: String,
    pub security: String,
    pub known: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ScanResult {
    pub items: Vec<VisibleWifiNetwork>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct NetworkList {
    pub items: Vec<KnownWifiNetwork>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NetworkUpdated {
    Network(KnownWifiNetwork),
    Trial(WifiTrial),
}

impl Serialize for NetworkUpdated {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        #[derive(Serialize)]
        struct NetworkOnly<'a> {
            network: &'a KnownWifiNetwork,
        }
        #[derive(Serialize)]
        struct TrialOnly<'a> {
            trial: &'a WifiTrial,
        }
        match self {
            Self::Network(net) => NetworkOnly { network: net }.serialize(serializer),
            Self::Trial(trial) => TrialOnly { trial }.serialize(serializer),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct HelperFieldError {
    pub field: String,
    pub code: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct HelperError {
    pub code: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub detail: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub errors: Option<Vec<HelperFieldError>>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct HelperResponse {
    pub v: i64,
    pub id: Option<String>,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<HelperError>,
}

// --- Validated incoming request arguments ------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UpdateWifiArgs {
    pub enabled: Option<bool>,
    pub country: Option<String>,
    pub confirm: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AddNetworkArgs {
    pub ssid: String,
    pub password: Option<WifiPassword>,
    pub hidden: bool,
    pub priority: i32,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PasswordUpdate {
    Unchanged,
    Set(Option<WifiPassword>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UpdateNetworkArgs {
    pub network_id: String,
    pub password: PasswordUpdate,
    pub hidden: Option<bool>,
    pub priority: Option<i32>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RemoveNetworkArgs {
    pub network_id: String,
    pub confirm: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConnectArgs {
    pub network_id: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ValidatedOp {
    Status,
    UpdateWifi(UpdateWifiArgs),
    Scan,
    ListNetworks,
    AddNetwork(AddNetworkArgs),
    UpdateNetwork(UpdateNetworkArgs),
    RemoveNetwork(RemoveNetworkArgs),
    Connect(ConnectArgs),
}

impl ValidatedOp {
    pub fn name(&self) -> &'static str {
        match self {
            Self::Status => "status",
            Self::UpdateWifi(_) => "update_wifi",
            Self::Scan => "scan",
            Self::ListNetworks => "list_networks",
            Self::AddNetwork(_) => "add_network",
            Self::UpdateNetwork(_) => "update_network",
            Self::RemoveNetwork(_) => "remove_network",
            Self::Connect(_) => "connect",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValidatedRequest {
    pub id: String,
    pub op: ValidatedOp,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn trial_timestamp_preserves_compact_utc_format_and_ignores_unknown_fields() {
        let raw = r#"{
            "network_id": "2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2",
            "replaces_network_id": null,
            "ssid": "example-guest",
            "outcome": "connected",
            "reason": null,
            "started_at": "2026-12-06T10:15:00Z",
            "finished_at": "2026-12-06T10:15:09Z",
            "future_extra_field": 42
        }"#;
        let trial: WifiTrial = serde_json::from_str(raw).expect("parse WifiTrial");
        let serialized = serde_json::to_value(&trial).expect("serialize WifiTrial");
        assert_eq!(serialized["started_at"], "2026-12-06T10:15:00Z");
        assert_eq!(serialized["finished_at"], "2026-12-06T10:15:09Z");
        assert!(serialized.get("future_extra_field").is_none());
    }

    #[test]
    fn trial_rejects_naive_timestamp() {
        let raw = r#"{
            "network_id": "2e4f6a8b-0c1d-4e3f-a5b6-c7d8e9f0a1b2",
            "ssid": "example-guest",
            "outcome": "running",
            "started_at": "2026-12-06T10:15:00",
            "finished_at": null
        }"#;
        assert!(serde_json::from_str::<WifiTrial>(raw).is_err());
    }
}
