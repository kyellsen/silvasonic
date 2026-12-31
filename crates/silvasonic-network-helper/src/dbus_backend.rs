//! Concrete `zbus` NetworkManager 1.52 D-Bus backend (ADR-0048, ADR-0059).
//!
//! Runs strictly on the caller's single-threaded Tokio runtime (`internal_executor(false)`
//! with a local tick task) — never spawns background OS threads and never invokes `nmcli`
//! or `Settings.Connection.GetSecrets`.

use std::collections::{HashMap, HashSet, VecDeque};
use std::net::Ipv4Addr;
use std::pin::Pin;
use std::sync::Arc;
use std::time::{Duration, Instant};

use tokio::sync::Mutex;
use tokio::task::JoinHandle;
use tokio::time::timeout;
use uuid::Uuid;
use zbus::proxy::{CacheProperties, SignalStream};
use zbus::zvariant::{ObjectPath, OwnedObjectPath, OwnedValue, Value};
use zbus::{Connection, Proxy};

use crate::backend::{
    build_replacement_wifi_profile_settings, build_updated_wifi_profile_settings,
    build_wifi_profile_settings, classify_ap_security, decode_ssid, frequency_to_band,
    is_device_metered, is_valid_ipv4_gateway, is_wifi_client_profile, map_failure_reason,
    owned_bool, owned_bytes, owned_i32, owned_str, owned_u32, owned_u64, owned_u8,
    profile_has_password, BoxFuture, DomainError, NetworkManagerBackend, NmSettings, RadioState,
    TrialResult, NM_ACTIVE_CONNECTION_STATE_ACTIVATED, NM_ACTIVE_CONNECTION_STATE_ACTIVATING,
    NM_CHECKPOINT_CREATE_FLAG_DELETE_NEW_CONNECTIONS, NM_CHECKPOINT_CREATE_FLAG_NONE,
    NM_DEVICE_STATE_ACTIVATED, NM_DEVICE_STATE_FAILED, NM_DEVICE_TYPE_WIFI,
};
use crate::secret::WifiPassword;
use crate::state::FileCountryStore;
use crate::types::{KnownWifiNetwork, NetworkUplink, VisibleWifiNetwork, WifiLink, WifiRadio};

const NM_BUS_NAME: &str = "org.freedesktop.NetworkManager";
const NM_OBJECT_PATH: &str = "/org/freedesktop/NetworkManager";
const NM_SETTINGS_PATH: &str = "/org/freedesktop/NetworkManager/Settings";

const NM_IFACE: &str = "org.freedesktop.NetworkManager";
const NM_CHECKPOINT_IFACE: &str = "org.freedesktop.NetworkManager.Checkpoint";
const NM_SETTINGS_IFACE: &str = "org.freedesktop.NetworkManager.Settings";
const NM_CONNECTION_IFACE: &str = "org.freedesktop.NetworkManager.Settings.Connection";
const NM_DEVICE_IFACE: &str = "org.freedesktop.NetworkManager.Device";
const NM_DEVICE_WIRELESS_IFACE: &str = "org.freedesktop.NetworkManager.Device.Wireless";
const NM_AP_IFACE: &str = "org.freedesktop.NetworkManager.AccessPoint";
const NM_ACTIVE_CONN_IFACE: &str = "org.freedesktop.NetworkManager.Connection.Active";
const NM_IP4_CONFIG_IFACE: &str = "org.freedesktop.NetworkManager.IP4Config";
const DBUS_PROPS_IFACE: &str = "org.freedesktop.DBus.Properties";

pub const DEFAULT_DBUS_CALL_TIMEOUT_S: f64 = 10.0;
const POLL_INTERVAL: Duration = Duration::from_millis(500);
/// How long a gateway has to stand in `IP4Config` before it counts as the new network's. The
/// object belongs to the device and shows the network before for up to 0.3 s after `ACTIVATED`.
const IP4_CONFIG_SETTLE: Duration = Duration::from_secs(1);

/// What shows a default route of a Wi-Fi connection in one look.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum WifiRoute {
    /// `ActiveConnection.Default`, which belongs to the connection itself.
    Default,
    /// Only a gateway in `IP4Config`, which belongs to the device.
    Gateway,
}

#[derive(Debug)]
enum BusCallError {
    Unavailable,
    Vanished,
    Other,
}

impl From<BusCallError> for DomainError {
    fn from(err: BusCallError) -> Self {
        match err {
            BusCallError::Unavailable => DomainError::nm_unavailable(),
            BusCallError::Vanished | BusCallError::Other => DomainError::unexpected("DBusError"),
        }
    }
}

fn classify_zbus_error(err: &zbus::Error) -> BusCallError {
    match err {
        zbus::Error::MethodError(name, _, _) => match name.as_str() {
            "org.freedesktop.DBus.Error.ServiceUnknown"
            | "org.freedesktop.DBus.Error.NameHasNoOwner"
            | "org.freedesktop.DBus.Error.NoReply"
            | "org.freedesktop.DBus.Error.Disconnected" => BusCallError::Unavailable,
            "org.freedesktop.DBus.Error.UnknownObject"
            | "org.freedesktop.DBus.Error.UnknownInterface"
            | "org.freedesktop.DBus.Error.UnknownMethod"
            | "org.freedesktop.DBus.Error.UnknownProperty" => BusCallError::Vanished,
            _ => BusCallError::Other,
        },
        zbus::Error::InputOutput(_)
        | zbus::Error::Handshake(_)
        | zbus::Error::Address(_)
        | zbus::Error::ExcessData => BusCallError::Unavailable,
        _ => BusCallError::Other,
    }
}

struct ManagedConnection {
    conn: Connection,
    _tick_task: Option<JoinHandle<()>>,
}

impl Drop for ManagedConnection {
    fn drop(&mut self) {
        if let Some(handle) = self._tick_task.take() {
            handle.abort();
        }
    }
}

struct StateWatcher {
    stream: SignalStream<'static>,
    buffered: VecDeque<(u32, u32, u32)>,
}

/// D-Bus NetworkManager backend talking over the system bus (`DBUS_SYSTEM_BUS_ADDRESS`).
pub struct DBusNetworkManagerBackend {
    conn_slot: Arc<Mutex<Option<ManagedConnection>>>,
    state_watcher: Arc<Mutex<Option<StateWatcher>>>,
    country_store: FileCountryStore,
    call_timeout: Duration,
}

impl DBusNetworkManagerBackend {
    pub fn new(country_store: FileCountryStore, call_timeout_s: f64) -> Self {
        let clamped = if call_timeout_s.is_finite() && call_timeout_s > 0.05 {
            call_timeout_s
        } else {
            DEFAULT_DBUS_CALL_TIMEOUT_S
        };
        Self {
            conn_slot: Arc::new(Mutex::new(None)),
            state_watcher: Arc::new(Mutex::new(None)),
            country_store,
            call_timeout: Duration::from_secs_f64(clamped),
        }
    }

    async fn connection(&self) -> Result<Connection, BusCallError> {
        let mut was_closed = false;
        {
            let mut guard = self.conn_slot.lock().await;
            if let Some(managed) = guard.as_ref() {
                if !managed.conn.is_closed() {
                    return Ok(managed.conn.clone());
                }
                *guard = None;
                was_closed = true;
            }
        }
        if was_closed {
            self.clear_state_listener().await;
        }

        let mut guard = self.conn_slot.lock().await;
        if let Some(managed) = guard.as_ref() {
            if !managed.conn.is_closed() {
                return Ok(managed.conn.clone());
            }
            *guard = None;
        }
        let builder = zbus::connection::Builder::system()
            .map_err(|_| BusCallError::Unavailable)?
            .internal_executor(false);
        let conn = timeout(self.call_timeout, builder.build())
            .await
            .map_err(|_| BusCallError::Unavailable)?
            .map_err(|_| BusCallError::Unavailable)?;

        // Drive zbus's executor on this single-threaded Tokio runtime (no OS thread spawned).
        let exec = conn.executor().clone();
        let tick_task = tokio::spawn(async move {
            loop {
                exec.tick().await;
            }
        });
        let cloned = conn.clone();
        *guard = Some(ManagedConnection {
            conn,
            _tick_task: Some(tick_task),
        });
        Ok(cloned)
    }

    async fn invalidate_connection(&self) {
        {
            let mut watcher_guard = self.state_watcher.lock().await;
            *watcher_guard = None;
        }
        let mut conn_guard = self.conn_slot.lock().await;
        *conn_guard = None;
    }

    async fn invalidate_connection_on_io(&self, err: &zbus::Error) {
        let disconnected = match err {
            zbus::Error::InputOutput(_) | zbus::Error::Handshake(_) => true,
            zbus::Error::MethodError(name, _, _) => {
                name.as_str() == "org.freedesktop.DBus.Error.Disconnected"
            }
            _ => false,
        };
        if disconnected {
            self.invalidate_connection().await;
        }
    }

    async fn call_method_raw<B>(
        &self,
        path: &str,
        iface: &str,
        method: &str,
        body: &B,
    ) -> Result<zbus::Message, BusCallError>
    where
        B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        let conn = self.connection().await?;
        let obj_path = ObjectPath::try_from(path).map_err(|_| BusCallError::Other)?;
        let fut = conn.call_method(Some(NM_BUS_NAME), obj_path, Some(iface), method, body);
        match timeout(self.call_timeout, fut).await {
            Ok(Ok(reply)) => Ok(reply),
            Ok(Err(err)) => {
                self.invalidate_connection_on_io(&err).await;
                Err(classify_zbus_error(&err))
            }
            Err(_) => {
                // Drop the cached connection on timeout so a wedged or half-open D-Bus
                // connection cannot poison subsequent requests permanently.
                self.invalidate_connection().await;
                Err(BusCallError::Unavailable)
            }
        }
    }

    async fn get_property_raw(
        &self,
        path: &str,
        iface: &str,
        prop: &str,
    ) -> Result<OwnedValue, BusCallError> {
        let msg = self
            .call_method_raw(path, DBUS_PROPS_IFACE, "Get", &(iface, prop))
            .await?;
        msg.body()
            .deserialize::<OwnedValue>()
            .map_err(|_| BusCallError::Other)
    }

    async fn set_property_raw(
        &self,
        path: &str,
        iface: &str,
        prop: &str,
        value: Value<'_>,
    ) -> Result<(), BusCallError> {
        let _ = self
            .call_method_raw(path, DBUS_PROPS_IFACE, "Set", &(iface, prop, value))
            .await?;
        Ok(())
    }

    async fn get_all_properties_raw(
        &self,
        path: &str,
        iface: &str,
    ) -> Result<HashMap<String, OwnedValue>, BusCallError> {
        let msg = self
            .call_method_raw(path, DBUS_PROPS_IFACE, "GetAll", &(iface,))
            .await?;
        msg.body()
            .deserialize::<HashMap<String, OwnedValue>>()
            .map_err(|_| BusCallError::Other)
    }

    async fn clear_state_listener(&self) {
        let mut guard = self.state_watcher.lock().await;
        *guard = None;
    }

    async fn attach_state_listener(&self, wifi_dev: &str) {
        let Ok(conn) = self.connection().await else {
            return;
        };
        let Ok(obj_path) = OwnedObjectPath::try_from(wifi_dev.to_string()) else {
            return;
        };
        let Ok(builder) = zbus::proxy::Builder::<Proxy<'static>>::new(&conn)
            .destination(NM_BUS_NAME)
            .and_then(|b| b.path(obj_path))
            .and_then(|b| b.interface(NM_DEVICE_IFACE))
        else {
            return;
        };
        let builder = builder.cache_properties(CacheProperties::No);
        let Ok(Ok(proxy)) = timeout(self.call_timeout, builder.build()).await else {
            return;
        };
        let Ok(Ok(stream)) = timeout(self.call_timeout, proxy.receive_signal("StateChanged")).await
        else {
            return;
        };
        let mut guard = self.state_watcher.lock().await;
        *guard = Some(StateWatcher {
            stream,
            buffered: VecDeque::new(),
        });
    }

    async fn find_wifi_device(&self) -> Result<Option<String>, DomainError> {
        let msg = self
            .call_method_raw(NM_OBJECT_PATH, NM_IFACE, "GetDevices", &())
            .await
            .map_err(|_| DomainError::nm_unavailable())?;
        let devices: Vec<OwnedObjectPath> = msg
            .body()
            .deserialize()
            .map_err(|_| DomainError::nm_unavailable())?;

        for dev_path in devices {
            let path_str = dev_path.as_str();
            match self
                .get_property_raw(path_str, NM_DEVICE_IFACE, "DeviceType")
                .await
            {
                Ok(val) => {
                    let dev_type =
                        owned_u32(&val).ok_or_else(|| invalid_dbus_prop("DeviceType"))?;
                    if dev_type == NM_DEVICE_TYPE_WIFI {
                        return Ok(Some(path_str.to_string()));
                    }
                }
                Err(BusCallError::Vanished) => continue,
                Err(err) => return Err(err.into()),
            }
        }
        Ok(None)
    }

    async fn find_connection_path(
        &self,
        network_id: &str,
    ) -> Result<(String, NmSettings), DomainError> {
        let msg = self
            .call_method_raw(NM_SETTINGS_PATH, NM_SETTINGS_IFACE, "ListConnections", &())
            .await
            .map_err(|_| DomainError::nm_unavailable())?;
        let paths: Vec<OwnedObjectPath> = msg
            .body()
            .deserialize()
            .map_err(|_| DomainError::nm_unavailable())?;

        for path in paths {
            let path_str = path.as_str();
            let settings = match self
                .call_method_raw(path_str, NM_CONNECTION_IFACE, "GetSettings", &())
                .await
            {
                Ok(m) => m
                    .body()
                    .deserialize::<NmSettings>()
                    .map_err(|_| BusCallError::Other)?,
                Err(BusCallError::Vanished) => continue,
                Err(err) => return Err(err.into()),
            };
            if !is_wifi_client_profile(&settings) {
                continue;
            }
            let uuid = settings
                .get("connection")
                .and_then(|c| c.get("uuid"))
                .and_then(owned_str);
            if uuid == Some(network_id) {
                return Ok((path_str.to_string(), settings));
            }
        }
        Err(DomainError::not_found())
    }

    async fn wifi_client_settings(&self) -> Result<Vec<NmSettings>, DomainError> {
        let msg = self
            .call_method_raw(NM_SETTINGS_PATH, NM_SETTINGS_IFACE, "ListConnections", &())
            .await
            .map_err(|_| DomainError::nm_unavailable())?;
        let paths: Vec<OwnedObjectPath> = msg
            .body()
            .deserialize()
            .map_err(|_| DomainError::nm_unavailable())?;

        let mut found = Vec::new();
        for path in paths {
            let path_str = path.as_str();
            let settings = match self
                .call_method_raw(path_str, NM_CONNECTION_IFACE, "GetSettings", &())
                .await
            {
                Ok(m) => m
                    .body()
                    .deserialize::<NmSettings>()
                    .map_err(|_| BusCallError::Other)?,
                Err(BusCallError::Vanished) => continue,
                Err(err) => return Err(err.into()),
            };
            if is_wifi_client_profile(&settings) {
                found.push(settings);
            }
        }
        Ok(found)
    }

    async fn active_wifi_connection(
        &self,
        network_id: Option<&str>,
    ) -> Result<Option<(String, bool, String)>, DomainError> {
        let raw_active = self
            .get_property_raw(NM_OBJECT_PATH, NM_IFACE, "ActiveConnections")
            .await?;
        let active_paths = extract_object_paths(&raw_active)?;

        for active_path in active_paths {
            let props = match self
                .get_all_properties_raw(&active_path, NM_ACTIVE_CONN_IFACE)
                .await
            {
                Ok(p) => p,
                Err(BusCallError::Vanished) => continue,
                Err(err) => return Err(err.into()),
            };
            if prop_opt_str(&props, "Type")? != Some("802-11-wireless") {
                continue;
            }
            let state =
                prop_opt_u32(&props, "State")?.unwrap_or(NM_ACTIVE_CONNECTION_STATE_ACTIVATED);
            if state != NM_ACTIVE_CONNECTION_STATE_ACTIVATED {
                continue;
            }
            let Some(conn_uuid) = prop_opt_str(&props, "Uuid")?.filter(|s| !s.is_empty()) else {
                continue;
            };
            if let Some(wanted) = network_id {
                if conn_uuid != wanted {
                    continue;
                }
            }
            let is_default = prop_opt_bool(&props, "Default")?.unwrap_or(false);
            let ip4_path =
                prop_opt_object_path(&props, "Ip4Config")?.unwrap_or_else(|| "/".to_string());
            return Ok(Some((conn_uuid.to_string(), is_default, ip4_path)));
        }
        Ok(None)
    }

    async fn read_ipv4_and_gateway(
        &self,
        ip4_path: &str,
    ) -> Result<(Option<String>, bool), DomainError> {
        if ip4_path.is_empty() || ip4_path == "/" {
            return Ok((None, false));
        }
        let props = match self
            .get_all_properties_raw(ip4_path, NM_IP4_CONFIG_IFACE)
            .await
        {
            Ok(p) => p,
            Err(BusCallError::Vanished) => return Ok((None, false)),
            Err(err) => return Err(err.into()),
        };

        let mut addr: Option<String> = None;
        if let Some(addr_data_val) = props.get("AddressData") {
            if let Ok(entries) = Vec::<HashMap<String, OwnedValue>>::try_from(
                addr_data_val
                    .try_clone()
                    .map_err(|_| DomainError::internal("Could not clone AddressData"))?,
            ) {
                if let Some(first) = entries.first() {
                    if let Some(raw_ip) = first.get("address").and_then(owned_str) {
                        if let Ok(parsed) = raw_ip.parse::<Ipv4Addr>() {
                            addr = Some(parsed.to_string());
                        }
                    }
                }
            }
        }
        let has_gateway = prop_opt_str(&props, "Gateway")?.is_some_and(is_valid_ipv4_gateway);
        Ok((addr, has_gateway))
    }

    async fn read_devices_metered(&self, device_paths: &[String]) -> Result<bool, DomainError> {
        for dev_path in device_paths {
            match self
                .get_property_raw(dev_path, NM_DEVICE_IFACE, "Metered")
                .await
            {
                Ok(val) => {
                    let metered = owned_u32(&val).ok_or_else(|| invalid_dbus_prop("Metered"))?;
                    if is_device_metered(metered) {
                        return Ok(true);
                    }
                }
                Err(BusCallError::Vanished) => continue,
                Err(err) => return Err(err.into()),
            }
        }
        Ok(false)
    }

    async fn read_connection_mode(&self, conn_path: &str) -> Result<String, DomainError> {
        if conn_path.is_empty() || conn_path == "/" {
            return Ok("infrastructure".to_string());
        }
        let settings = match self
            .call_method_raw(conn_path, NM_CONNECTION_IFACE, "GetSettings", &())
            .await
        {
            Ok(m) => m
                .body()
                .deserialize::<NmSettings>()
                .map_err(|_| BusCallError::Other)?,
            Err(BusCallError::Vanished) => return Ok("infrastructure".to_string()),
            Err(err) => return Err(err.into()),
        };
        let mode = settings
            .get("802-11-wireless")
            .and_then(|w| w.get("mode"))
            .and_then(owned_str)
            .unwrap_or("infrastructure");
        Ok(mode.to_string())
    }

    async fn read_wifi_link_metrics(
        &self,
        device_paths: &[String],
    ) -> Result<(String, Option<u8>, Option<String>, Option<u64>), DomainError> {
        for dev_path in device_paths {
            let props = match self
                .get_all_properties_raw(dev_path, NM_DEVICE_WIRELESS_IFACE)
                .await
            {
                Ok(p) => p,
                Err(BusCallError::Vanished) => continue,
                Err(err) => return Err(err.into()),
            };
            let bitrate_bps =
                prop_opt_u32(&props, "Bitrate")?.map(|kbps| u64::from(kbps).saturating_mul(1000));
            let ap_path = prop_opt_object_path(&props, "ActiveAccessPoint")?
                .unwrap_or_else(|| "/".to_string());
            if !ap_path.is_empty() && ap_path != "/" {
                let ap_props = match self.get_all_properties_raw(&ap_path, NM_AP_IFACE).await {
                    Ok(p) => p,
                    Err(BusCallError::Vanished) => {
                        return Ok((String::new(), None, None, bitrate_bps));
                    }
                    Err(err) => return Err(err.into()),
                };
                let ssid = prop_opt_bytes(&ap_props, "Ssid")?
                    .map(|b| decode_ssid(&b))
                    .unwrap_or_default();
                let signal_pct = prop_opt_u8(&ap_props, "Strength")?.map(|s| s.min(100));
                let band =
                    prop_opt_u32(&ap_props, "Frequency")?.map(|f| frequency_to_band(f).to_string());
                return Ok((ssid, signal_pct, band, bitrate_bps));
            }
            return Ok((String::new(), None, None, bitrate_bps));
        }
        Ok((String::new(), None, None, None))
    }

    /// Whether Wi-Fi is activated on `network_id` with an IPv4 address and a default route.
    ///
    /// `ActiveConnection.Default` counts at once. A gateway alone counts when a second look
    /// after `IP4_CONFIG_SETTLE` still finds a route.
    async fn check_wifi_connected(
        &self,
        network_id: &str,
        wifi_dev: &str,
        dev_props: &HashMap<String, OwnedValue>,
    ) -> Result<bool, DomainError> {
        match self.wifi_route(network_id, dev_props).await? {
            None => return Ok(false),
            Some(WifiRoute::Default) => return Ok(true),
            Some(WifiRoute::Gateway) => {}
        }
        tokio::time::sleep(IP4_CONFIG_SETTLE).await;
        let settled = self
            .get_all_properties_raw(wifi_dev, NM_DEVICE_IFACE)
            .await?;
        Ok(self.wifi_route(network_id, &settled).await?.is_some())
    }

    async fn wifi_route(
        &self,
        network_id: &str,
        dev_props: &HashMap<String, OwnedValue>,
    ) -> Result<Option<WifiRoute>, DomainError> {
        if prop_opt_u32(dev_props, "State")? != Some(NM_DEVICE_STATE_ACTIVATED) {
            return Ok(None);
        }
        let Some((_uuid, is_default, active_ip4_path)) =
            self.active_wifi_connection(Some(network_id)).await?
        else {
            return Ok(None);
        };
        let dev_ip4 =
            prop_opt_object_path(dev_props, "Ip4Config")?.unwrap_or_else(|| "/".to_string());
        let ip4_path = if !dev_ip4.is_empty() && dev_ip4 != "/" {
            dev_ip4
        } else {
            active_ip4_path
        };
        let (ipv4, has_gateway) = self.read_ipv4_and_gateway(&ip4_path).await?;
        Ok(match (ipv4, is_default, has_gateway) {
            (None, _, _) | (_, false, false) => None,
            (Some(_), true, _) => Some(WifiRoute::Default),
            (Some(_), false, true) => Some(WifiRoute::Gateway),
        })
    }

    async fn pop_failed_signal(&self) -> Option<TrialResult> {
        let mut stream_ended = false;
        let result = {
            let mut guard = self.state_watcher.lock().await;
            let watcher = guard.as_mut()?;

            // Drain any already-arrived signals without waiting.
            loop {
                match timeout(Duration::ZERO, next_signal(&mut watcher.stream)).await {
                    Ok(Some(msg)) => {
                        if let Ok(triple) = msg.body().deserialize::<(u32, u32, u32)>() {
                            watcher.buffered.push_back(triple);
                        }
                    }
                    Ok(None) => {
                        stream_ended = true;
                        break;
                    }
                    Err(_) => break,
                }
            }
            let mut failed: Option<TrialResult> = None;
            while let Some((new_state, _old_state, reason_code)) = watcher.buffered.pop_front() {
                if new_state == NM_DEVICE_STATE_FAILED {
                    failed = Some(TrialResult {
                        connected: false,
                        reason: Some(map_failure_reason(reason_code)),
                    });
                    break;
                }
            }
            if stream_ended {
                *guard = None;
            }
            failed
        };
        if stream_ended {
            let mut conn_guard = self.conn_slot.lock().await;
            *conn_guard = None;
        }
        result
    }

    async fn wait_for_signal_or_sleep(&self, wait_dur: Duration) {
        let started = Instant::now();
        let mut stream_ended = false;
        {
            let mut guard = self.state_watcher.lock().await;
            if let Some(watcher) = guard.as_mut() {
                if !watcher.buffered.is_empty() {
                    return;
                }
                match timeout(wait_dur, next_signal(&mut watcher.stream)).await {
                    Ok(Some(msg)) => {
                        if let Ok(triple) = msg.body().deserialize::<(u32, u32, u32)>() {
                            watcher.buffered.push_back(triple);
                        }
                        return;
                    }
                    Ok(None) => {
                        // Bus connection dropped; drop dead stream so we sleep and reattach.
                        *guard = None;
                        stream_ended = true;
                    }
                    Err(_) => return,
                }
            }
        }
        if stream_ended {
            let mut conn_guard = self.conn_slot.lock().await;
            *conn_guard = None;
        }
        let remaining = wait_dur.saturating_sub(started.elapsed());
        if !remaining.is_zero() {
            tokio::time::sleep(remaining).await;
        }
    }
}

/// Poll the next message from a `zbus::proxy::SignalStream` without extra crates.
async fn next_signal(stream: &mut SignalStream<'static>) -> Option<zbus::Message> {
    use zbus::export::futures_core::Stream;
    std::future::poll_fn(|cx| Pin::new(&mut *stream).poll_next(cx)).await
}

fn owned_object_path_str(val: &OwnedValue) -> Option<String> {
    val.downcast_ref::<ObjectPath<'_>>()
        .ok()
        .map(|p| p.to_string())
}

fn invalid_dbus_prop(_key: &str) -> DomainError {
    DomainError::unexpected("ValueError")
}

fn prop_opt_u32(
    props: &HashMap<String, OwnedValue>,
    key: &str,
) -> Result<Option<u32>, DomainError> {
    match props.get(key) {
        None => Ok(None),
        Some(v) => owned_u32(v).map(Some).ok_or_else(|| invalid_dbus_prop(key)),
    }
}

fn prop_opt_u8(props: &HashMap<String, OwnedValue>, key: &str) -> Result<Option<u8>, DomainError> {
    match props.get(key) {
        None => Ok(None),
        Some(v) => owned_u8(v).map(Some).ok_or_else(|| invalid_dbus_prop(key)),
    }
}

fn prop_opt_bool(
    props: &HashMap<String, OwnedValue>,
    key: &str,
) -> Result<Option<bool>, DomainError> {
    match props.get(key) {
        None => Ok(None),
        Some(v) => owned_bool(v)
            .map(Some)
            .ok_or_else(|| invalid_dbus_prop(key)),
    }
}

fn prop_opt_str<'a>(
    props: &'a HashMap<String, OwnedValue>,
    key: &str,
) -> Result<Option<&'a str>, DomainError> {
    match props.get(key) {
        None => Ok(None),
        Some(v) => owned_str(v).map(Some).ok_or_else(|| invalid_dbus_prop(key)),
    }
}

fn prop_opt_bytes(
    props: &HashMap<String, OwnedValue>,
    key: &str,
) -> Result<Option<Vec<u8>>, DomainError> {
    match props.get(key) {
        None => Ok(None),
        Some(v) => owned_bytes(v)
            .map(Some)
            .ok_or_else(|| invalid_dbus_prop(key)),
    }
}

fn prop_opt_object_path(
    props: &HashMap<String, OwnedValue>,
    key: &str,
) -> Result<Option<String>, DomainError> {
    match props.get(key) {
        None => Ok(None),
        Some(v) => owned_object_path_str(v)
            .map(Some)
            .ok_or_else(|| invalid_dbus_prop(key)),
    }
}

fn extract_object_paths(val: &OwnedValue) -> Result<Vec<String>, DomainError> {
    let cloned = val
        .try_clone()
        .map_err(|_| DomainError::internal("Could not decode object path list"))?;
    let paths: Vec<OwnedObjectPath> = Vec::<OwnedObjectPath>::try_from(cloned)
        .map_err(|_| DomainError::internal("Invalid D-Bus object path list"))?;
    Ok(paths.into_iter().map(|p| p.to_string()).collect())
}

fn known_from_settings(
    network_id: String,
    settings: &NmSettings,
    active_uuid: Option<&str>,
) -> KnownWifiNetwork {
    let conn = settings.get("connection");
    let wireless = settings.get("802-11-wireless");
    let raw_priority = conn
        .and_then(|c| c.get("autoconnect-priority"))
        .and_then(owned_i32)
        .unwrap_or(0);
    let ssid = wireless
        .and_then(|w| w.get("ssid"))
        .and_then(owned_bytes)
        .map(|b| decode_ssid(&b))
        .unwrap_or_default();
    let hidden = wireless
        .and_then(|w| w.get("hidden"))
        .and_then(owned_bool)
        .unwrap_or(false);
    KnownWifiNetwork {
        active: active_uuid == Some(network_id.as_str()),
        id: network_id,
        ssid,
        hidden,
        priority: raw_priority.clamp(-999, 999),
        has_password: profile_has_password(settings),
    }
}

impl NetworkManagerBackend for DBusNetworkManagerBackend {
    fn get_radio_state(&self) -> BoxFuture<'_, Result<RadioState, DomainError>> {
        Box::pin(async move {
            let nm_props = self
                .get_all_properties_raw(NM_OBJECT_PATH, NM_IFACE)
                .await
                .map_err(|_| DomainError::nm_unavailable())?;

            let wifi_enabled = prop_opt_bool(&nm_props, "WirelessEnabled")?.unwrap_or(false);
            let country = self.country_store.get_country();
            let active_paths = match nm_props.get("ActiveConnections") {
                Some(val) => extract_object_paths(val)?,
                None => Vec::new(),
            };

            let mut uplink: Option<NetworkUplink> = None;
            let mut wifi_link: Option<WifiLink> = None;
            let mut ethernet_up = false;
            let mut access_point_open = false;
            let mut wifi_connected_or_connecting = false;

            for active_path in active_paths {
                let props = match self
                    .get_all_properties_raw(&active_path, NM_ACTIVE_CONN_IFACE)
                    .await
                {
                    Ok(p) => p,
                    Err(BusCallError::Vanished) => continue,
                    Err(err) => return Err(err.into()),
                };
                let conn_state =
                    prop_opt_u32(&props, "State")?.unwrap_or(NM_ACTIVE_CONNECTION_STATE_ACTIVATED);
                let conn_type = prop_opt_str(&props, "Type")?.unwrap_or("");

                if conn_type == "802-11-wireless"
                    && matches!(
                        conn_state,
                        NM_ACTIVE_CONNECTION_STATE_ACTIVATING
                            | NM_ACTIVE_CONNECTION_STATE_ACTIVATED
                    )
                {
                    let conn_path = prop_opt_object_path(&props, "Connection")?
                        .unwrap_or_else(|| "/".to_string());
                    let mode = self.read_connection_mode(&conn_path).await?;
                    if mode == "ap" {
                        if conn_state == NM_ACTIVE_CONNECTION_STATE_ACTIVATED {
                            access_point_open = true;
                        }
                        continue;
                    }
                    wifi_connected_or_connecting = true;
                    if conn_state != NM_ACTIVE_CONNECTION_STATE_ACTIVATED {
                        continue;
                    }
                    let is_default = prop_opt_bool(&props, "Default")?.unwrap_or(false);
                    let conn_uuid = prop_opt_str(&props, "Uuid")?.unwrap_or("").to_string();
                    let conn_id = prop_opt_str(&props, "Id")?.unwrap_or("").to_string();
                    let ip4_path = prop_opt_object_path(&props, "Ip4Config")?
                        .unwrap_or_else(|| "/".to_string());
                    let device_paths = match props.get("Devices") {
                        Some(v) => extract_object_paths(v)?,
                        None => Vec::new(),
                    };
                    let (ipv4, _) = self.read_ipv4_and_gateway(&ip4_path).await?;
                    let (ssid, signal_pct, band, bitrate) =
                        self.read_wifi_link_metrics(&device_paths).await?;
                    wifi_link = Some(WifiLink {
                        network_id: conn_uuid,
                        ssid: if ssid.is_empty() { conn_id } else { ssid },
                        connected_at: None,
                        signal_percent: signal_pct,
                        band,
                        link_rate_bits_per_s: bitrate,
                    });
                    if is_default {
                        let metered = self.read_devices_metered(&device_paths).await?;
                        uplink = Some(NetworkUplink {
                            kind: "wifi".to_string(),
                            connected_at: None,
                            ipv4_address: ipv4,
                            metered,
                        });
                    }
                } else if conn_type == "802-3-ethernet"
                    && conn_state == NM_ACTIVE_CONNECTION_STATE_ACTIVATED
                {
                    ethernet_up = true;
                    let is_default = prop_opt_bool(&props, "Default")?.unwrap_or(false);
                    if is_default {
                        let ip4_path = prop_opt_object_path(&props, "Ip4Config")?
                            .unwrap_or_else(|| "/".to_string());
                        let device_paths = match props.get("Devices") {
                            Some(v) => extract_object_paths(v)?,
                            None => Vec::new(),
                        };
                        let (ipv4, _) = self.read_ipv4_and_gateway(&ip4_path).await?;
                        let metered = self.read_devices_metered(&device_paths).await?;
                        uplink = Some(NetworkUplink {
                            kind: "ethernet".to_string(),
                            connected_at: None,
                            ipv4_address: ipv4,
                            metered,
                        });
                    }
                }
            }

            let radio = WifiRadio {
                enabled: wifi_enabled,
                country,
                access_point_open,
                link: if wifi_enabled { wifi_link } else { None },
            };
            Ok(RadioState {
                uplink,
                wifi: radio,
                ethernet_up,
                wifi_connected_or_connecting: wifi_enabled && wifi_connected_or_connecting,
            })
        })
    }

    fn set_wifi_enabled(&self, enabled: bool) -> BoxFuture<'_, Result<(), DomainError>> {
        Box::pin(async move {
            self.set_property_raw(
                NM_OBJECT_PATH,
                NM_IFACE,
                "WirelessEnabled",
                Value::from(enabled),
            )
            .await
            .map_err(|_| DomainError::nm_unavailable())
        })
    }

    fn set_wifi_country(&self, country: String) -> BoxFuture<'_, Result<(), DomainError>> {
        Box::pin(async move { self.country_store.set_country(&country) })
    }

    fn scan_wifi(&self) -> BoxFuture<'_, Result<Vec<VisibleWifiNetwork>, DomainError>> {
        Box::pin(async move {
            let Some(wifi_dev) = self.find_wifi_device().await? else {
                return Err(DomainError::internal("No Wi-Fi device available"));
            };
            let empty_opts: HashMap<&str, Value<'_>> = HashMap::new();
            self.call_method_raw(
                &wifi_dev,
                NM_DEVICE_WIRELESS_IFACE,
                "RequestScan",
                &(empty_opts,),
            )
            .await
            .map_err(|e| match e {
                BusCallError::Unavailable => DomainError::nm_unavailable(),
                _ => DomainError::internal("The scan did not finish"),
            })?;

            let ap_msg = self
                .call_method_raw(
                    &wifi_dev,
                    NM_DEVICE_WIRELESS_IFACE,
                    "GetAllAccessPoints",
                    &(),
                )
                .await
                .map_err(|e| match e {
                    BusCallError::Unavailable => DomainError::nm_unavailable(),
                    _ => DomainError::internal("The scan did not finish"),
                })?;
            let ap_paths: Vec<OwnedObjectPath> = ap_msg
                .body()
                .deserialize()
                .map_err(|_| DomainError::internal("The scan did not finish"))?;

            let known_ssids: HashSet<String> = self
                .list_wifi_profiles()
                .await?
                .into_iter()
                .map(|p| p.ssid)
                .collect();

            let mut items: Vec<VisibleWifiNetwork> = Vec::new();
            let mut index_by_ssid: HashMap<String, usize> = HashMap::new();
            for ap_path in ap_paths {
                let ap_props = match self
                    .get_all_properties_raw(ap_path.as_str(), NM_AP_IFACE)
                    .await
                {
                    Ok(p) => p,
                    Err(BusCallError::Vanished) => continue,
                    Err(err) => return Err(err.into()),
                };
                let ssid = prop_opt_bytes(&ap_props, "Ssid")?
                    .map(|b| decode_ssid(&b))
                    .unwrap_or_default();
                if ssid.is_empty() {
                    continue;
                }
                let strength = prop_opt_u8(&ap_props, "Strength")?.unwrap_or(0).min(100);
                let freq = prop_opt_u32(&ap_props, "Frequency")?.unwrap_or(2412);
                let flags = prop_opt_u32(&ap_props, "Flags")?.unwrap_or(0);
                let wpa_flags = prop_opt_u32(&ap_props, "WpaFlags")?.unwrap_or(0);
                let rsn_flags = prop_opt_u32(&ap_props, "RsnFlags")?.unwrap_or(0);
                let known = known_ssids.contains(&ssid);
                let candidate = VisibleWifiNetwork {
                    ssid: ssid.clone(),
                    signal_percent: strength,
                    band: frequency_to_band(freq).to_string(),
                    security: classify_ap_security(flags, wpa_flags, rsn_flags).to_string(),
                    known,
                };
                if let Some(&idx) = index_by_ssid.get(&ssid) {
                    if let Some(prev) = items.get_mut(idx) {
                        if candidate.signal_percent > prev.signal_percent {
                            *prev = candidate;
                        }
                    }
                } else {
                    let idx = items.len();
                    index_by_ssid.insert(ssid, idx);
                    items.push(candidate);
                }
            }

            items.sort_by_key(|a| std::cmp::Reverse(a.signal_percent));
            Ok(items)
        })
    }

    fn list_wifi_profiles(&self) -> BoxFuture<'_, Result<Vec<KnownWifiNetwork>, DomainError>> {
        Box::pin(async move {
            let active_uuid = self.active_wifi_connection(None).await?.map(|a| a.0);
            let mut rows: Vec<(i32, u64, KnownWifiNetwork)> = Vec::new();
            for settings in self.wifi_client_settings().await? {
                let conn = settings.get("connection");
                let pid = conn
                    .and_then(|c| c.get("uuid"))
                    .and_then(owned_str)
                    .unwrap_or("")
                    .to_string();
                let priority = conn
                    .and_then(|c| c.get("autoconnect-priority"))
                    .and_then(owned_i32)
                    .unwrap_or(0);
                let timestamp = conn
                    .and_then(|c| c.get("timestamp"))
                    .and_then(owned_u64)
                    .unwrap_or(0);
                let item = known_from_settings(pid, &settings, active_uuid.as_deref());
                rows.push((priority, timestamp, item));
            }
            rows.sort_by_key(|a| std::cmp::Reverse((a.0, a.1)));
            Ok(rows.into_iter().map(|r| r.2).collect())
        })
    }

    fn get_wifi_profile(
        &self,
        network_id: String,
    ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
        Box::pin(async move {
            let (_path, settings) = self.find_connection_path(&network_id).await?;
            let active_uuid = self.active_wifi_connection(None).await?.map(|a| a.0);
            Ok(known_from_settings(
                network_id,
                &settings,
                active_uuid.as_deref(),
            ))
        })
    }

    fn add_wifi_profile(
        &self,
        ssid: String,
        password: Option<WifiPassword>,
        hidden: bool,
        priority: i32,
    ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
        Box::pin(async move {
            let profile_uuid = Uuid::new_v4().to_string();
            let settings = build_wifi_profile_settings(
                &ssid,
                password.as_ref(),
                hidden,
                priority,
                &profile_uuid,
            )?;
            self.call_method_raw(
                NM_SETTINGS_PATH,
                NM_SETTINGS_IFACE,
                "AddConnection",
                &(settings,),
            )
            .await
            .map_err(|e| match e {
                BusCallError::Unavailable => DomainError::nm_unavailable(),
                _ => DomainError::internal("Could not store Wi-Fi profile"),
            })?;
            Ok(KnownWifiNetwork {
                id: profile_uuid,
                ssid,
                hidden,
                priority,
                has_password: password.is_some(),
                active: false,
            })
        })
    }

    fn clone_wifi_profile(
        &self,
        source_network_id: String,
        password: Option<WifiPassword>,
        hidden: Option<bool>,
        priority: Option<i32>,
    ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
        Box::pin(async move {
            let (_path, source_settings) = self.find_connection_path(&source_network_id).await?;
            let profile_uuid = Uuid::new_v4().to_string();
            let replacement = build_replacement_wifi_profile_settings(
                &source_settings,
                &profile_uuid,
                password.as_ref(),
                hidden,
                priority,
            )?;
            let item = known_from_settings(profile_uuid, &replacement, None);
            self.call_method_raw(
                NM_SETTINGS_PATH,
                NM_SETTINGS_IFACE,
                "AddConnection",
                &(replacement,),
            )
            .await
            .map_err(|e| match e {
                BusCallError::Unavailable => DomainError::nm_unavailable(),
                _ => DomainError::internal("Could not store Wi-Fi profile"),
            })?;
            Ok(item)
        })
    }

    fn update_wifi_profile(
        &self,
        network_id: String,
        update_password: bool,
        password: Option<WifiPassword>,
        hidden: Option<bool>,
        priority: Option<i32>,
    ) -> BoxFuture<'_, Result<KnownWifiNetwork, DomainError>> {
        Box::pin(async move {
            let (conn_path, settings) = self.find_connection_path(&network_id).await?;
            let updated = build_updated_wifi_profile_settings(
                &settings,
                update_password,
                password.as_ref(),
                hidden,
                priority,
            )?;
            self.call_method_raw(&conn_path, NM_CONNECTION_IFACE, "Update", &(&updated,))
                .await
                .map_err(|e| match e {
                    BusCallError::Unavailable => DomainError::nm_unavailable(),
                    _ => DomainError::internal("Could not update Wi-Fi profile"),
                })?;
            let active_uuid = self.active_wifi_connection(None).await?.map(|a| a.0);
            Ok(known_from_settings(
                network_id,
                &updated,
                active_uuid.as_deref(),
            ))
        })
    }

    fn remove_wifi_profile(&self, network_id: String) -> BoxFuture<'_, Result<(), DomainError>> {
        Box::pin(async move {
            let (conn_path, _) = self.find_connection_path(&network_id).await?;
            self.call_method_raw(&conn_path, NM_CONNECTION_IFACE, "Delete", &())
                .await
                .map_err(|e| match e {
                    BusCallError::Unavailable => DomainError::nm_unavailable(),
                    _ => DomainError::internal("Could not delete Wi-Fi profile"),
                })?;
            Ok(())
        })
    }

    fn create_wifi_checkpoint(
        &self,
        rollback_timeout_s: u32,
        delete_new_connections: bool,
    ) -> BoxFuture<'_, Result<String, DomainError>> {
        Box::pin(async move {
            let Some(wifi_dev) = self.find_wifi_device().await? else {
                return Err(DomainError::internal("No Wi-Fi device available"));
            };
            let dev_path = OwnedObjectPath::try_from(wifi_dev)
                .map_err(|_| DomainError::internal("Invalid Wi-Fi device object path"))?;
            let flags = if delete_new_connections {
                NM_CHECKPOINT_CREATE_FLAG_DELETE_NEW_CONNECTIONS
            } else {
                NM_CHECKPOINT_CREATE_FLAG_NONE
            };
            let msg = self
                .call_method_raw(
                    NM_OBJECT_PATH,
                    NM_IFACE,
                    "CheckpointCreate",
                    &(vec![dev_path], rollback_timeout_s, flags),
                )
                .await
                .map_err(|e| match e {
                    BusCallError::Unavailable => DomainError::nm_unavailable(),
                    _ => DomainError::internal("Could not create NetworkManager checkpoint"),
                })?;
            let cp: OwnedObjectPath = msg
                .body()
                .deserialize()
                .map_err(|_| DomainError::internal("Could not create NetworkManager checkpoint"))?;
            Ok(cp.to_string())
        })
    }

    fn destroy_checkpoint(&self, checkpoint_id: String) -> BoxFuture<'_, Result<(), DomainError>> {
        Box::pin(async move {
            let cp_path = ObjectPath::try_from(checkpoint_id.as_str()).map_err(|_| {
                DomainError::internal("Could not destroy NetworkManager checkpoint")
            })?;
            self.call_method_raw(NM_OBJECT_PATH, NM_IFACE, "CheckpointDestroy", &(cp_path,))
                .await
                .map_err(|e| match e {
                    BusCallError::Unavailable => DomainError::nm_unavailable(),
                    _ => DomainError::internal("Could not destroy NetworkManager checkpoint"),
                })?;
            Ok(())
        })
    }

    fn rollback_checkpoint(&self, checkpoint_id: String) -> BoxFuture<'_, Result<(), DomainError>> {
        Box::pin(async move {
            let cp_path = ObjectPath::try_from(checkpoint_id.as_str()).map_err(|_| {
                DomainError::internal("Could not roll back NetworkManager checkpoint")
            })?;
            self.call_method_raw(NM_OBJECT_PATH, NM_IFACE, "CheckpointRollback", &(cp_path,))
                .await
                .map_err(|e| match e {
                    BusCallError::Unavailable => DomainError::nm_unavailable(),
                    _ => DomainError::internal("Could not roll back NetworkManager checkpoint"),
                })?;
            Ok(())
        })
    }

    fn list_active_checkpoints(&self) -> BoxFuture<'_, Result<Vec<String>, DomainError>> {
        Box::pin(async move {
            let Some(wifi_dev) = self.find_wifi_device().await? else {
                return Ok(Vec::new());
            };
            let raw = self
                .get_property_raw(NM_OBJECT_PATH, NM_IFACE, "Checkpoints")
                .await
                .map_err(|_| DomainError::nm_unavailable())?;
            let cp_paths = extract_object_paths(&raw).map_err(|_| DomainError::nm_unavailable())?;

            let mut wifi_cps = Vec::new();
            for cp_path in cp_paths {
                let devices_val = match self
                    .get_property_raw(&cp_path, NM_CHECKPOINT_IFACE, "Devices")
                    .await
                {
                    Ok(v) => v,
                    Err(BusCallError::Vanished) => continue,
                    Err(err) => return Err(err.into()),
                };
                let devices = extract_object_paths(&devices_val)?;
                if devices.iter().any(|d| d == &wifi_dev) {
                    wifi_cps.push(cp_path);
                }
            }
            Ok(wifi_cps)
        })
    }

    fn is_wifi_profile_connected(
        &self,
        network_id: String,
    ) -> BoxFuture<'_, Result<bool, DomainError>> {
        Box::pin(async move {
            let Some(wifi_dev) = self.find_wifi_device().await? else {
                return Ok(false);
            };
            let props = self
                .get_all_properties_raw(&wifi_dev, NM_DEVICE_IFACE)
                .await?;
            self.check_wifi_connected(&network_id, &wifi_dev, &props)
                .await
        })
    }

    fn is_wifi_profile_active_or_activating(
        &self,
        network_id: String,
    ) -> BoxFuture<'_, Result<bool, DomainError>> {
        Box::pin(async move {
            let raw_active = self
                .get_property_raw(NM_OBJECT_PATH, NM_IFACE, "ActiveConnections")
                .await?;
            let active_paths = extract_object_paths(&raw_active)?;
            for active_path in active_paths {
                let props = match self
                    .get_all_properties_raw(&active_path, NM_ACTIVE_CONN_IFACE)
                    .await
                {
                    Ok(p) => p,
                    Err(BusCallError::Vanished) => continue,
                    Err(err) => return Err(err.into()),
                };
                if prop_opt_str(&props, "Type")? != Some("802-11-wireless") {
                    continue;
                }
                let state = prop_opt_u32(&props, "State")?.unwrap_or(0);
                if !matches!(
                    state,
                    NM_ACTIVE_CONNECTION_STATE_ACTIVATING | NM_ACTIVE_CONNECTION_STATE_ACTIVATED
                ) {
                    continue;
                }
                if prop_opt_str(&props, "Uuid")? == Some(network_id.as_str()) {
                    return Ok(true);
                }
            }
            Ok(false)
        })
    }

    fn active_wifi_profile(&self) -> BoxFuture<'_, Result<Option<String>, DomainError>> {
        Box::pin(async move { Ok(self.active_wifi_connection(None).await?.map(|a| a.0)) })
    }

    fn last_used_wifi_profile(
        &self,
        exclude: String,
    ) -> BoxFuture<'_, Result<Option<String>, DomainError>> {
        Box::pin(async move {
            let mut best: Option<(u64, String)> = None;
            for settings in self.wifi_client_settings().await? {
                let conn = settings.get("connection");
                let ts = conn
                    .and_then(|c| c.get("timestamp"))
                    .and_then(owned_u64)
                    .unwrap_or(0);
                let uuid = conn
                    .and_then(|c| c.get("uuid"))
                    .and_then(owned_str)
                    .unwrap_or("")
                    .to_string();
                if ts > 0 && uuid != exclude {
                    let replace = match &best {
                        None => true,
                        Some((best_ts, best_uuid)) => (ts, &uuid) > (*best_ts, best_uuid),
                    };
                    if replace {
                        best = Some((ts, uuid));
                    }
                }
            }
            Ok(best.map(|(_, id)| id))
        })
    }

    fn activate_wifi_profile(
        &self,
        network_id: String,
        watch_state: bool,
    ) -> BoxFuture<'_, Result<(), DomainError>> {
        Box::pin(async move {
            let Some(wifi_dev) = self.find_wifi_device().await? else {
                return Err(DomainError::internal("No Wi-Fi device available"));
            };
            let (conn_path, _) = self.find_connection_path(&network_id).await?;
            // Always drop any prior listener; only attach Device.StateChanged when the caller
            // will immediately poll wait_for_wifi_activation (leaving an unpolled zbus stream
            // attached blocks zbus's socket reader once its 64-message queue fills).
            self.clear_state_listener().await;
            if watch_state {
                self.attach_state_listener(&wifi_dev).await;
            }

            let conn_obj = ObjectPath::try_from(conn_path.as_str())
                .map_err(|_| DomainError::internal("Could not activate Wi-Fi profile"))?;
            let dev_obj = ObjectPath::try_from(wifi_dev.as_str())
                .map_err(|_| DomainError::internal("Could not activate Wi-Fi profile"))?;
            let root_obj = ObjectPath::try_from("/")
                .map_err(|_| DomainError::internal("Could not activate Wi-Fi profile"))?;

            let res = self
                .call_method_raw(
                    NM_OBJECT_PATH,
                    NM_IFACE,
                    "ActivateConnection",
                    &(conn_obj, dev_obj, root_obj),
                )
                .await;
            if let Err(err) = res {
                self.clear_state_listener().await;
                return Err(match err {
                    BusCallError::Unavailable => DomainError::nm_unavailable(),
                    _ => DomainError::internal("Could not activate Wi-Fi profile"),
                });
            }
            Ok(())
        })
    }

    fn clear_state_listener(&self) -> BoxFuture<'_, ()> {
        Box::pin(async move {
            DBusNetworkManagerBackend::clear_state_listener(self).await;
        })
    }

    fn wait_for_wifi_activation(
        &self,
        network_id: String,
        timeout_s: f64,
    ) -> BoxFuture<'_, Result<TrialResult, DomainError>> {
        Box::pin(async move {
            let mut wifi_dev: Option<String> = None;
            let deadline = Instant::now() + Duration::from_secs_f64(timeout_s.max(0.05));

            let outcome = loop {
                if Instant::now() >= deadline {
                    break TrialResult {
                        connected: false,
                        reason: Some("timeout"),
                    };
                }

                if let Some(failed) = self.pop_failed_signal().await {
                    break failed;
                }

                if wifi_dev.is_none() {
                    let budget = deadline
                        .saturating_duration_since(Instant::now())
                        .max(Duration::from_millis(50));
                    match timeout(budget, self.find_wifi_device()).await {
                        Ok(Ok(None)) => {
                            break TrialResult {
                                connected: false,
                                reason: Some("not_in_reach"),
                            };
                        }
                        Ok(Ok(Some(dev))) => {
                            let has_watcher = self.state_watcher.lock().await.is_some();
                            if !has_watcher {
                                self.attach_state_listener(&dev).await;
                            }
                            wifi_dev = Some(dev);
                        }
                        // Not logged: it is asked again at the next look, until the trial's limit.
                        Ok(Err(_)) | Err(_) => {}
                    }
                }

                if let Some(dev) = wifi_dev.as_deref() {
                    let has_watcher = self.state_watcher.lock().await.is_some();
                    if !has_watcher {
                        self.attach_state_listener(dev).await;
                    }
                    let budget = deadline
                        .saturating_duration_since(Instant::now())
                        .max(Duration::from_millis(50));
                    let poll_res = timeout(budget, async {
                        let props = self
                            .get_all_properties_raw(dev, NM_DEVICE_IFACE)
                            .await
                            .map_err(DomainError::from)?;
                        let state = prop_opt_u32(&props, "State")?.unwrap_or(0);
                        if state == NM_DEVICE_STATE_ACTIVATED
                            && self.check_wifi_connected(&network_id, dev, &props).await?
                        {
                            return Ok::<Option<TrialResult>, DomainError>(Some(TrialResult {
                                connected: true,
                                reason: None,
                            }));
                        }
                        if state == NM_DEVICE_STATE_FAILED {
                            let reason_code = props
                                .get("StateReason")
                                .and_then(|v| {
                                    v.try_clone()
                                        .ok()
                                        .and_then(|c| <(u32, u32)>::try_from(c).ok())
                                })
                                .map(|(_, r)| r)
                                .unwrap_or(0);
                            return Ok(Some(TrialResult {
                                connected: false,
                                reason: Some(map_failure_reason(reason_code)),
                            }));
                        }
                        Ok(None)
                    })
                    .await;
                    match poll_res {
                        Ok(Ok(Some(done))) => break done,
                        Ok(Ok(None)) => {}
                        // Unreadable is not failed: asked again at the next look.
                        Ok(Err(_)) | Err(_) => {}
                    }
                }

                if let Some(failed) = self.pop_failed_signal().await {
                    break failed;
                }

                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    break TrialResult {
                        connected: false,
                        reason: Some("timeout"),
                    };
                }
                let wait_dur = POLL_INTERVAL.min(remaining);
                self.wait_for_signal_or_sleep(wait_dur).await;
            };

            self.clear_state_listener().await;
            Ok(outcome)
        })
    }
}
