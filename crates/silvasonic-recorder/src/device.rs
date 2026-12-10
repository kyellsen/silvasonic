//! USB sound card identity derivation (`udev-identify`) and sysfs device selector resolution (N-3).

use crate::contracts::DeviceSelector;
use std::fmt;
use std::path::Path;

/// USB parent attributes extracted from sysfs for an ALSA sound card.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UsbIdentity {
    pub vendor_id: Option<String>,
    pub product_id: Option<String>,
    pub serial: Option<String>,
    pub bus_path: Option<String>,
}

/// Resolved ALSA capture device discovered via sysfs or direct ALSA selector.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResolvedDevice {
    pub alsa_device: String,
    pub card_index: Option<u32>,
    pub usb: Option<UsbIdentity>,
}

/// Errors returned during identity derivation or device resolution.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DeviceError {
    NotUsb(String),
    MissingIdentity(String),
    InvalidInstanceId {
        candidate: String,
        offending_char: Option<char>,
        reason: String,
    },
    DeviceMissing(String),
    Io(String),
}

impl fmt::Display for DeviceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NotUsb(m) => write!(f, "not a USB sound card: {m}"),
            Self::MissingIdentity(m) => write!(f, "missing USB identity: {m}"),
            Self::InvalidInstanceId {
                candidate,
                offending_char,
                reason,
            } => match offending_char {
                Some(ch) => write!(
                    f,
                    "refused instance_id '{candidate}': offending character {ch:?} ({reason})"
                ),
                None => write!(f, "refused instance_id '{candidate}': {reason}"),
            },
            Self::DeviceMissing(m) => write!(f, "device missing: {m}"),
            Self::Io(m) => write!(f, "sysfs I/O error: {m}"),
        }
    }
}

impl std::error::Error for DeviceError {}

pub fn derive_instance_id(_id: &UsbIdentity) -> Result<String, DeviceError> {
    Err(DeviceError::Io("not implemented".to_string()))
}

pub fn usb_identity_from_devpath(
    _sysfs_root: &Path,
    _devpath: &str,
) -> Result<UsbIdentity, DeviceError> {
    Err(DeviceError::Io("not implemented".to_string()))
}

pub fn udev_identify_from_sysfs(_sysfs_root: &Path, _devpath: &str) -> Result<String, DeviceError> {
    Err(DeviceError::Io("not implemented".to_string()))
}

pub fn resolve_device_selector(
    _selector: &DeviceSelector,
    _sysfs_root: &Path,
    _strict_alsa_sysfs: bool,
) -> Result<ResolvedDevice, DeviceError> {
    Err(DeviceError::Io("not implemented".to_string()))
}
