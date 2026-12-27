//! NetworkManager backend trait, domain errors, and pure NM translation helpers.

use std::collections::HashMap;
use std::fmt;
use std::future::Future;
use std::net::Ipv4Addr;
use std::pin::Pin;

use zbus::zvariant::{OwnedValue, Str, Value};

use crate::secret::WifiPassword;
use crate::types::{
    HelperFieldError, KnownWifiNetwork, NetworkUplink, VisibleWifiNetwork, WifiRadio,
};

// --- NetworkManager 1.52 enum / bitflag constants ----------------------------

pub const NM_DEVICE_TYPE_ETHERNET: u32 = 1;
pub const NM_DEVICE_TYPE_WIFI: u32 = 2;

pub const NM_ACTIVE_CONNECTION_STATE_ACTIVATING: u32 = 1;
pub const NM_ACTIVE_CONNECTION_STATE_ACTIVATED: u32 = 2;

pub const NM_DEVICE_STATE_ACTIVATED: u32 = 100;
pub const NM_DEVICE_STATE_FAILED: u32 = 120;

pub const NM_DEVICE_STATE_REASON_IP_CONFIG_UNAVAILABLE: u32 = 5;
pub const NM_DEVICE_STATE_REASON_NO_SECRETS: u32 = 7;
pub const NM_DEVICE_STATE_REASON_SUPPLICANT_DISCONNECT: u32 = 8;
pub const NM_DEVICE_STATE_REASON_DHCP_START_FAILED: u32 = 15;
pub const NM_DEVICE_STATE_REASON_DHCP_ERROR: u32 = 16;
pub const NM_DEVICE_STATE_REASON_DHCP_FAILED: u32 = 17;
pub const NM_DEVICE_STATE_REASON_SSID_NOT_FOUND: u32 = 53;

pub const NM_CHECKPOINT_CREATE_FLAG_NONE: u32 = 0x00;
pub const NM_CHECKPOINT_CREATE_FLAG_DELETE_NEW_CONNECTIONS: u32 = 0x02;

pub const NM_METERED_YES: u32 = 1;
pub const NM_METERED_GUESS_YES: u32 = 3;

pub const NM_802_11_AP_FLAGS_PRIVACY: u32 = 0x01;
pub const NM_802_11_AP_SEC_KEY_MGMT_PSK: u32 = 0x100;
pub const NM_802_11_AP_SEC_KEY_MGMT_802_1X: u32 = 0x200;
pub const NM_802_11_AP_SEC_KEY_MGMT_SAE: u32 = 0x400;

/// Type alias for a NetworkManager `a{sa{sv}}` profile dictionary preserving exact D-Bus types.
pub type NmSettings = HashMap<String, HashMap<String, OwnedValue>>;

/// Boxed future helper for object-safe async backend trait methods without extra crates.
pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Domain error mapped directly onto a wire `HelperError`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DomainError {
    pub code: &'static str,
    pub detail: String,
    pub errors: Option<Vec<HelperFieldError>>,
    /// Error class name when this represents an unexpected internal failure (equivalent to an
    /// uncaught non-`HelperDomainError` exception in Python) that emits
    /// `network_helper.unexpected_error`.
    pub unexpected_class: Option<&'static str>,
}

impl DomainError {
    pub fn nm_unavailable() -> Self {
        Self {
            code: "networkmanager_unavailable",
            detail: "NetworkManager does not answer on D-Bus".to_string(),
            errors: None,
            unexpected_class: None,
        }
    }

    pub fn not_found() -> Self {
        Self {
            code: "not_found",
            detail: "No Wi-Fi client profile with this id".to_string(),
            errors: None,
            unexpected_class: None,
        }
    }

    pub fn last_uplink() -> Self {
        Self {
            code: "last_uplink",
            detail: "Wi-Fi carries the station's only uplink".to_string(),
            errors: None,
            unexpected_class: None,
        }
    }

    pub fn trial_running() -> Self {
        Self {
            code: "trial_running",
            detail: "A trial of a network is running".to_string(),
            errors: None,
            unexpected_class: None,
        }
    }

    pub fn internal(detail: impl Into<String>) -> Self {
        Self {
            code: "internal",
            detail: detail.into(),
            errors: None,
            unexpected_class: None,
        }
    }

    pub fn unexpected(error_class: &'static str) -> Self {
        Self {
            code: "internal",
            detail: "Unexpected internal helper error".to_string(),
            errors: None,
            unexpected_class: Some(error_class),
        }
    }

    pub fn is_nm_unavailable(&self) -> bool {
        self.code == "networkmanager_unavailable"
    }

    pub fn is_not_found(&self) -> bool {
        self.code == "not_found"
    }
}

impl fmt::Display for DomainError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.detail)
    }
}

impl std::error::Error for DomainError {}

/// Outcome reported by `wait_for_wifi_activation`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TrialResult {
    pub connected: bool,
    pub reason: Option<&'static str>,
}

/// Host network state returned by the backend (service attaches `last_trial`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RadioState {
    pub uplink: Option<NetworkUplink>,
    pub wifi: WifiRadio,
    pub ethernet_up: bool,
    pub wifi_connected_or_connecting: bool,
}

/// Narrow interface between `NetworkHelperService` and NetworkManager.
pub trait NetworkManagerBackend: Send + Sync {
    fn get_radio_state(&self) -> BoxFuture<'_, Result<RadioState, DomainError>>;
    fn set_wifi_enabled(&self, enabled: bool) -> BoxFuture<'_, Result<(), DomainError>>;
    fn set_wifi_country(&self, country: String) -> BoxFuture<'_, Result<(), DomainError>>;
    fn scan_wifi(&self) -> BoxFuture<'_, Result<Vec<VisibleWifiNetwork>, DomainError>>;
    fn list_wifi_profiles(&self) -> BoxFuture<'_, Result<Vec<KnownWifiNetwork>, DomainError>>;
    fn get_wifi_profile(
        &self,
        network_id: String,
    ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>>;
    fn add_wifi_profile(
        &self,
        ssid: String,
        password: Option<WifiPassword>,
        hidden: bool,
        priority: i32,
    ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>>;
    fn clone_wifi_profile(
        &self,
        source_network_id: String,
        password: Option<WifiPassword>,
        hidden: Option<bool>,
        priority: Option<i32>,
    ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>>;
    fn update_wifi_profile(
        &self,
        network_id: String,
        update_password: bool,
        password: Option<WifiPassword>,
        hidden: Option<bool>,
        priority: Option<i32>,
    ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>>;
    fn remove_wifi_profile(&self, network_id: String) -> BoxFuture<'_, Result<(), DomainError>>;
    fn create_wifi_checkpoint(
        &self,
        rollback_timeout_s: u32,
        delete_new_connections: bool,
    ) -> BoxFuture<'_, Result<String, DomainError>>;
    fn destroy_checkpoint(&self, checkpoint_id: String) -> BoxFuture<'_, Result<(), DomainError>>;
    fn rollback_checkpoint(&self, checkpoint_id: String) -> BoxFuture<'_, Result<(), DomainError>>;
    fn list_active_checkpoints(&self) -> BoxFuture<'_, Result<Vec<String>, DomainError>>;
    fn is_wifi_profile_connected(
        &self,
        network_id: String,
    ) -> BoxFuture<'_, Result<bool, DomainError>>;
    fn is_wifi_profile_active_or_activating(
        &self,
        network_id: String,
    ) -> BoxFuture<'_, Result<bool, DomainError>>;
    fn active_wifi_profile(&self) -> BoxFuture<'_, Result<Option<String>, DomainError>>;
    fn last_used_wifi_profile(
        &self,
        exclude: String,
    ) -> BoxFuture<'_, Result<Option<String>, DomainError>>;
    fn activate_wifi_profile(
        &self,
        network_id: String,
        watch_state: bool,
    ) -> BoxFuture<'_, Result<(), DomainError>>;
    fn clear_state_listener(&self) -> BoxFuture<'_, ()> {
        Box::pin(async {})
    }
    fn wait_for_wifi_activation(
        &self,
        network_id: String,
        timeout_s: f64,
    ) -> BoxFuture<'_, Result<TrialResult, DomainError>>;
}

// --- Pure translation helpers ------------------------------------------------

/// Decode raw NetworkManager SSID bytes to UTF-8, replacing invalid bytes with U+FFFD.
pub fn decode_ssid(raw: &[u8]) -> String {
    String::from_utf8_lossy(raw).into_owned()
}

/// Map an 802.11 channel frequency (MHz) to `WifiBand` (§5).
pub fn frequency_to_band(freq_mhz: u32) -> &'static str {
    if (2400..=2500).contains(&freq_mhz) {
        "2.4ghz"
    } else if (4900..=5900).contains(&freq_mhz) {
        "5ghz"
    } else if (5925..=7125).contains(&freq_mhz) {
        "6ghz"
    } else if freq_mhz > 2500 {
        "5ghz"
    } else {
        "2.4ghz"
    }
}

/// Classify an access point's flags into `WifiSecurity` (§5).
pub fn classify_ap_security(flags: u32, wpa_flags: u32, rsn_flags: u32) -> &'static str {
    let combined = wpa_flags | rsn_flags;
    if (combined & NM_802_11_AP_SEC_KEY_MGMT_802_1X) != 0 {
        "enterprise"
    } else if (combined & (NM_802_11_AP_SEC_KEY_MGMT_PSK | NM_802_11_AP_SEC_KEY_MGMT_SAE)) != 0 {
        "personal"
    } else if (flags & NM_802_11_AP_FLAGS_PRIVACY) != 0 || combined != 0 {
        "other"
    } else {
        "open"
    }
}

/// Return `true` iff `raw` parses as a non-unspecified IPv4 address (`!= 0.0.0.0`).
pub fn is_valid_ipv4_gateway(raw: &str) -> bool {
    let cleaned = raw.trim();
    if cleaned.is_empty() {
        return false;
    }
    cleaned
        .parse::<Ipv4Addr>()
        .map(|addr| !addr.is_unspecified())
        .unwrap_or(false)
}

/// Return `true` iff `Device.Metered` is `YES (1)` or `GUESS_YES (3)`.
pub fn is_device_metered(value: u32) -> bool {
    matches!(value, NM_METERED_YES | NM_METERED_GUESS_YES)
}

/// Normalize regulatory country; `"00"`, empty, or non-`^[A-Z]{2}$` becomes `None`.
pub fn normalize_country(raw: Option<&str>) -> Option<String> {
    let cleaned = raw?.trim().to_ascii_uppercase();
    if cleaned.is_empty() || cleaned == "00" {
        return None;
    }
    if cleaned.len() == 2 && cleaned.bytes().all(|b| b.is_ascii_uppercase()) {
        Some(cleaned)
    } else {
        None
    }
}

/// Map libnm `NMDeviceStateReason` to `WifiTrial.reason` (§6).
pub fn map_failure_reason(nm_reason: u32) -> &'static str {
    match nm_reason {
        NM_DEVICE_STATE_REASON_NO_SECRETS | NM_DEVICE_STATE_REASON_SUPPLICANT_DISCONNECT => {
            "wrong_password"
        }
        NM_DEVICE_STATE_REASON_SSID_NOT_FOUND => "not_in_reach",
        NM_DEVICE_STATE_REASON_IP_CONFIG_UNAVAILABLE
        | NM_DEVICE_STATE_REASON_DHCP_START_FAILED
        | NM_DEVICE_STATE_REASON_DHCP_ERROR
        | NM_DEVICE_STATE_REASON_DHCP_FAILED => "no_address",
        _ => "timeout",
    }
}

// --- OwnedValue extraction & NM settings builders ----------------------------

pub fn owned_str(val: &OwnedValue) -> Option<&str> {
    <&str>::try_from(val).ok()
}

pub fn owned_bool(val: &OwnedValue) -> Option<bool> {
    bool::try_from(val).ok()
}

pub fn owned_i32(val: &OwnedValue) -> Option<i32> {
    i32::try_from(val).ok()
}

pub fn owned_u32(val: &OwnedValue) -> Option<u32> {
    u32::try_from(val).ok()
}

pub fn owned_u64(val: &OwnedValue) -> Option<u64> {
    u64::try_from(val).ok()
}

pub fn owned_u8(val: &OwnedValue) -> Option<u8> {
    u8::try_from(val).ok()
}

pub fn owned_bytes(val: &OwnedValue) -> Option<Vec<u8>> {
    Vec::<u8>::try_from(val.try_clone().ok()?).ok()
}

/// Encode a byte slice as a D-Bus `ay` `OwnedValue`.
pub fn dbus_bytes_value(bytes: &[u8]) -> Result<OwnedValue, DomainError> {
    OwnedValue::try_from(Value::from(bytes.to_vec()))
        .map_err(|_| DomainError::internal("Could not encode D-Bus byte array"))
}

/// Encode a UTF-8 string as a D-Bus `s` `OwnedValue`.
pub fn dbus_str_value(text: &str) -> OwnedValue {
    OwnedValue::from(Str::from(text.to_string()))
}

/// Return `true` iff `settings` is a Wi-Fi client (infrastructure or unset mode) profile.
pub fn is_wifi_client_profile(settings: &NmSettings) -> bool {
    let Some(conn) = settings.get("connection") else {
        return false;
    };
    if conn.get("type").and_then(owned_str) != Some("802-11-wireless") {
        return false;
    }
    let Some(wireless) = settings.get("802-11-wireless") else {
        return false;
    };
    match wireless.get("mode") {
        None => true,
        Some(v) => matches!(owned_str(v), Some("" | "infrastructure")),
    }
}

/// Return `true` iff the profile carries a non-`"none"` Wi-Fi security `key-mgmt`.
pub fn profile_has_password(settings: &NmSettings) -> bool {
    let Some(sec) = settings.get("802-11-wireless-security") else {
        return false;
    };
    match sec.get("key-mgmt").and_then(owned_str) {
        Some(km) => !km.is_empty() && km != "none",
        None => false,
    }
}

/// Build a fresh NetworkManager 1.52 Wi-Fi client profile with exact D-Bus Variant types (§5).
pub fn build_wifi_profile_settings(
    ssid: &str,
    password: Option<&WifiPassword>,
    hidden: bool,
    priority: i32,
    profile_uuid: &str,
) -> Result<NmSettings, DomainError> {
    let mut settings: NmSettings = HashMap::new();

    let mut conn = HashMap::new();
    conn.insert("id".to_string(), dbus_str_value(ssid));
    conn.insert("uuid".to_string(), dbus_str_value(profile_uuid));
    conn.insert("type".to_string(), dbus_str_value("802-11-wireless"));
    conn.insert("autoconnect".to_string(), OwnedValue::from(true));
    conn.insert(
        "autoconnect-priority".to_string(),
        OwnedValue::from(priority),
    );
    settings.insert("connection".to_string(), conn);

    let mut wireless = HashMap::new();
    wireless.insert("ssid".to_string(), dbus_bytes_value(ssid.as_bytes())?);
    wireless.insert("mode".to_string(), dbus_str_value("infrastructure"));
    wireless.insert("hidden".to_string(), OwnedValue::from(hidden));
    settings.insert("802-11-wireless".to_string(), wireless);

    let mut ipv4 = HashMap::new();
    ipv4.insert("method".to_string(), dbus_str_value("auto"));
    settings.insert("ipv4".to_string(), ipv4);

    let mut ipv6 = HashMap::new();
    ipv6.insert("method".to_string(), dbus_str_value("auto"));
    settings.insert("ipv6".to_string(), ipv6);

    if let Some(pw) = password {
        settings.insert(
            "802-11-wireless-security".to_string(),
            build_wpa_psk_section(pw),
        );
    }

    Ok(settings)
}

pub fn build_wpa_psk_section(password: &WifiPassword) -> HashMap<String, OwnedValue> {
    let mut sec = HashMap::new();
    sec.insert("key-mgmt".to_string(), dbus_str_value("wpa-psk"));
    sec.insert(
        "psk".to_string(),
        dbus_str_value(password.expose_for_dbus()),
    );
    sec.insert("psk-flags".to_string(), OwnedValue::from(0u32));
    sec
}

/// Deep-clone an `NmSettings` map preserving every `OwnedValue` and its exact D-Bus signature.
pub fn clone_nm_settings(source: &NmSettings) -> Result<NmSettings, DomainError> {
    let mut out = HashMap::with_capacity(source.len());
    for (section, props) in source {
        let mut sec_out = HashMap::with_capacity(props.len());
        for (key, val) in props {
            let cloned = val
                .try_clone()
                .map_err(|_| DomainError::internal("Could not copy stored profile settings"))?;
            sec_out.insert(key.clone(), cloned);
        }
        out.insert(section.clone(), sec_out);
    }
    Ok(out)
}

/// Build replacement settings copied from `source_settings` for an active-profile password trial.
///
/// Preserves every untouched setting with its original D-Bus type, replaces `connection.uuid`,
/// strips `connection.timestamp`, `802-11-wireless.seen-bssids`, and `802-1x`, updates or removes
/// `802-11-wireless-security`, and applies any explicit `priority` or `hidden` overrides (§5).
pub fn build_replacement_wifi_profile_settings(
    source_settings: &NmSettings,
    profile_uuid: &str,
    password: Option<&WifiPassword>,
    hidden: Option<bool>,
    priority: Option<i32>,
) -> Result<NmSettings, DomainError> {
    let mut copied = clone_nm_settings(source_settings)?;

    let conn = copied.entry("connection".to_string()).or_default();
    conn.insert("uuid".to_string(), dbus_str_value(profile_uuid));
    conn.remove("timestamp");
    if let Some(prio) = priority {
        conn.insert("autoconnect-priority".to_string(), OwnedValue::from(prio));
    }

    let wireless = copied.entry("802-11-wireless".to_string()).or_default();
    wireless.remove("seen-bssids");
    if let Some(h) = hidden {
        wireless.insert("hidden".to_string(), OwnedValue::from(h));
    }

    copied.remove("802-1x");
    match password {
        Some(pw) => {
            copied.insert(
                "802-11-wireless-security".to_string(),
                build_wpa_psk_section(pw),
            );
        }
        None => {
            copied.remove("802-11-wireless-security");
        }
    }

    Ok(copied)
}

/// Build an updated copy of `source_settings` for an in-place `update_network` call.
pub fn build_updated_wifi_profile_settings(
    source_settings: &NmSettings,
    update_password: bool,
    password: Option<&WifiPassword>,
    hidden: Option<bool>,
    priority: Option<i32>,
) -> Result<NmSettings, DomainError> {
    let mut updated = clone_nm_settings(source_settings)?;
    if let Some(h) = hidden {
        updated
            .entry("802-11-wireless".to_string())
            .or_default()
            .insert("hidden".to_string(), OwnedValue::from(h));
    }
    if let Some(prio) = priority {
        updated
            .entry("connection".to_string())
            .or_default()
            .insert("autoconnect-priority".to_string(), OwnedValue::from(prio));
    }
    if update_password {
        match password {
            Some(pw) => {
                updated.insert(
                    "802-11-wireless-security".to_string(),
                    build_wpa_psk_section(pw),
                );
            }
            None => {
                updated.remove("802-11-wireless-security");
            }
        }
    }
    Ok(updated)
}

#[cfg(test)]
mod tests {
    use super::*;
    use zbus::zvariant::{Dict, Signature};

    #[test]
    fn classifies_ap_security_and_frequency_band() {
        assert_eq!(classify_ap_security(0, 0, 0), "open");
        assert_eq!(
            classify_ap_security(NM_802_11_AP_FLAGS_PRIVACY, 0, 0),
            "other"
        );
        assert_eq!(
            classify_ap_security(NM_802_11_AP_FLAGS_PRIVACY, NM_802_11_AP_SEC_KEY_MGMT_PSK, 0),
            "personal"
        );
        assert_eq!(
            classify_ap_security(NM_802_11_AP_FLAGS_PRIVACY, 0, NM_802_11_AP_SEC_KEY_MGMT_SAE),
            "personal"
        );
        assert_eq!(
            classify_ap_security(
                NM_802_11_AP_FLAGS_PRIVACY,
                NM_802_11_AP_SEC_KEY_MGMT_PSK,
                NM_802_11_AP_SEC_KEY_MGMT_802_1X
            ),
            "enterprise"
        );
        assert_eq!(classify_ap_security(0, 0x001, 0), "other");

        assert_eq!(frequency_to_band(2400), "2.4ghz");
        assert_eq!(frequency_to_band(2500), "2.4ghz");
        assert_eq!(frequency_to_band(2399), "2.4ghz");
        assert_eq!(frequency_to_band(2501), "5ghz");
        assert_eq!(frequency_to_band(4900), "5ghz");
        assert_eq!(frequency_to_band(5900), "5ghz");
        assert_eq!(frequency_to_band(5925), "6ghz");
        assert_eq!(frequency_to_band(7125), "6ghz");
        assert_eq!(frequency_to_band(7200), "5ghz");
    }

    #[test]
    fn validates_gateways_metered_country_and_failure_reasons() {
        assert!(is_valid_ipv4_gateway("192.0.2.1"));
        assert!(!is_valid_ipv4_gateway("0.0.0.0"));
        assert!(!is_valid_ipv4_gateway(""));
        assert!(!is_valid_ipv4_gateway("not-an-ip"));

        assert!(!is_device_metered(0));
        assert!(is_device_metered(1));
        assert!(!is_device_metered(2));
        assert!(is_device_metered(3));
        assert!(!is_device_metered(4));

        assert_eq!(normalize_country(Some("de\n")), Some("DE".to_string()));
        assert_eq!(normalize_country(Some("00")), None);
        assert_eq!(normalize_country(Some("123")), None);
        assert_eq!(normalize_country(None), None);

        assert_eq!(map_failure_reason(7), "wrong_password");
        assert_eq!(map_failure_reason(8), "wrong_password");
        assert_eq!(map_failure_reason(53), "not_in_reach");
        assert_eq!(map_failure_reason(5), "no_address");
        assert_eq!(map_failure_reason(15), "no_address");
        assert_eq!(map_failure_reason(16), "no_address");
        assert_eq!(map_failure_reason(17), "no_address");
        assert_eq!(map_failure_reason(99), "timeout");
    }

    #[test]
    fn replacement_settings_preserve_unknown_dbus_types_and_strip_metadata() {
        let mut source = build_wifi_profile_settings(
            "example-static",
            Some(&WifiPassword::new("old-secret-1".to_string())),
            true,
            10,
            "old-uuid",
        )
        .expect("build base");
        source
            .get_mut("connection")
            .expect("conn")
            .insert("timestamp".to_string(), OwnedValue::from(1_700_000_000u64));
        source
            .get_mut("connection")
            .expect("conn")
            .insert("autoconnect".to_string(), OwnedValue::from(false));
        source
            .get_mut("connection")
            .expect("conn")
            .insert("metered".to_string(), OwnedValue::from(1i32));
        source.get_mut("802-11-wireless").expect("wifi").insert(
            "seen-bssids".to_string(),
            OwnedValue::try_from(Value::from(vec!["02:00:00:00:00:01".to_string()]))
                .expect("as value"),
        );
        source
            .get_mut("802-11-wireless")
            .expect("wifi")
            .insert("powersave".to_string(), OwnedValue::from(2u32));

        let mut eap = HashMap::new();
        eap.insert("identity".to_string(), dbus_str_value("station-user"));
        source.insert("802-1x".to_string(), eap);

        // Nested aa{sv} address-data and a{ss} user.data and raw ay custom blob
        let mut addr_entry: HashMap<String, Value<'_>> = HashMap::new();
        addr_entry.insert("address".to_string(), Value::from("192.0.2.50"));
        addr_entry.insert("prefix".to_string(), Value::from(24u32));
        let addr_data = OwnedValue::try_from(Value::from(vec![addr_entry])).expect("aa{sv}");
        source
            .get_mut("ipv4")
            .expect("ipv4")
            .insert("address-data".to_string(), addr_data);
        source
            .get_mut("ipv4")
            .expect("ipv4")
            .insert("route-metric".to_string(), OwnedValue::from(600i64));
        source.get_mut("ipv4").expect("ipv4").insert(
            "custom-bytes".to_string(),
            dbus_bytes_value(&[0xDE, 0xAD]).expect("ay"),
        );

        let mut user_dict = Dict::new(&Signature::Str, &Signature::Str);
        user_dict
            .append(Value::from("silvasonic.note"), Value::from("keep-me"))
            .expect("append");
        let mut user_sec = HashMap::new();
        user_sec.insert(
            "data".to_string(),
            OwnedValue::try_from(Value::Dict(user_dict)).expect("a{ss}"),
        );
        source.insert("user".to_string(), user_sec);

        let replaced = build_replacement_wifi_profile_settings(
            &source,
            "new-uuid",
            Some(&WifiPassword::new("new-secret-2".to_string())),
            None,
            None,
        )
        .expect("replacement");

        assert_eq!(
            replaced["connection"]["uuid"].value_signature().to_string(),
            "s"
        );
        assert_eq!(owned_str(&replaced["connection"]["uuid"]), Some("new-uuid"));
        assert!(!replaced["connection"].contains_key("timestamp"));
        assert!(!replaced["802-11-wireless"].contains_key("seen-bssids"));
        assert!(!replaced.contains_key("802-1x"));

        // Exact signatures preserved
        assert_eq!(
            replaced["802-11-wireless"]["ssid"]
                .value_signature()
                .to_string(),
            "ay"
        );
        assert_eq!(
            replaced["connection"]["autoconnect"]
                .value_signature()
                .to_string(),
            "b"
        );
        assert_eq!(
            owned_bool(&replaced["connection"]["autoconnect"]),
            Some(false)
        );
        assert_eq!(
            replaced["802-11-wireless"]["powersave"]
                .value_signature()
                .to_string(),
            "u"
        );
        assert_eq!(
            replaced["ipv4"]["address-data"]
                .value_signature()
                .to_string(),
            "aa{sv}"
        );
        assert_eq!(
            replaced["ipv4"]["route-metric"]
                .value_signature()
                .to_string(),
            "x"
        );
        assert_eq!(
            replaced["ipv4"]["custom-bytes"]
                .value_signature()
                .to_string(),
            "ay"
        );
        assert_eq!(
            replaced["user"]["data"].value_signature().to_string(),
            "a{ss}"
        );
        assert_eq!(
            replaced["802-11-wireless-security"]["psk-flags"]
                .value_signature()
                .to_string(),
            "u"
        );
        assert_eq!(
            owned_u32(&replaced["802-11-wireless-security"]["psk-flags"]),
            Some(0)
        );
    }
}
