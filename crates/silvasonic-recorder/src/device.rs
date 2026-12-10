//! USB sound card identity derivation (`udev-identify`) and sysfs device selector resolution (N-3).
//!
//! Matches `services/controller/src/silvasonic/controller/device_scanner.py` line-for-line on
//! sysfs USB parent discovery and instance ID formatting, preserving case and rejecting any
//! candidate outside `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`.

use crate::contracts::{first_invalid_instance_id_char, is_valid_instance_id, DeviceSelector};
use std::fmt;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

/// Environment variable overriding `/sys` in tests (N-1, R3).
pub const TEST_SYSFS_ROOT_ENV: &str = "SILVASONIC_RECORDER_TEST_SYSFS_ROOT";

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

/// Return the effective sysfs root (`/sys` in production, or `SILVASONIC_RECORDER_TEST_SYSFS_ROOT`).
pub fn effective_sysfs_root() -> (PathBuf, bool) {
    match std::env::var(TEST_SYSFS_ROOT_ENV) {
        Ok(val) if !val.trim().is_empty() => (PathBuf::from(val.trim()), true),
        _ => (PathBuf::from("/sys"), false),
    }
}

/// Derive a Recorder instance ID from USB attributes identically to `DeviceInfo.stable_device_id`.
///
/// Case is preserved verbatim (never folded). Candidates outside
/// `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` are refused with the offending character identified.
pub fn derive_instance_id(id: &UsbIdentity) -> Result<String, DeviceError> {
    let vendor = id
        .vendor_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let product = id
        .product_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let serial = id
        .serial
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let bus_path = id
        .bus_path
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());

    if vendor.is_none() && product.is_none() {
        return Err(DeviceError::NotUsb(
            "no USB vendor/product identity".to_string(),
        ));
    }

    let (Some(v), Some(p)) = (vendor, product) else {
        return Err(DeviceError::MissingIdentity(
            "incomplete USB vendor/product pair".to_string(),
        ));
    };

    let candidate = if let Some(s) = serial {
        format!("{v}-{p}-{s}")
    } else if let Some(bp) = bus_path {
        format!("{v}-{p}-port{bp}")
    } else {
        return Err(DeviceError::MissingIdentity(
            "neither USB serial nor USB bus path available".to_string(),
        ));
    };

    if !is_valid_instance_id(&candidate) {
        let offending_char = first_invalid_instance_id_char(&candidate);
        let reason = if candidate.len() > 128 {
            format!("length {} exceeds 128-character limit", candidate.len())
        } else {
            "does not match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$".to_string()
        };
        return Err(DeviceError::InvalidInstanceId {
            candidate,
            offending_char,
            reason,
        });
    }

    Ok(candidate)
}

fn read_sysfs_attr(path: &Path) -> Result<Option<String>, DeviceError> {
    match fs::read_to_string(path) {
        Ok(content) => {
            let trimmed = content.trim();
            if trimmed.is_empty() {
                Ok(None)
            } else {
                Ok(Some(trimmed.to_string()))
            }
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(DeviceError::Io(format!("{}: {e}", path.display()))),
    }
}

fn is_usb_subsystem(dir: &Path) -> bool {
    let subsys = dir.join("subsystem");
    match fs::read_link(&subsys) {
        Ok(target) => target.file_name().and_then(|n| n.to_str()) == Some("usb"),
        Err(_) => false,
    }
}

fn has_devtype_usb_device(uevent: &str) -> bool {
    uevent
        .lines()
        .any(|line| line.trim() == "DEVTYPE=usb_device")
}

/// Walk up a resolved sysfs card directory to find its USB parent (`subsystem=usb`, `DEVTYPE=usb_device`).
pub fn usb_identity_from_card_dir(real_path: &Path) -> Result<UsbIdentity, DeviceError> {
    if !real_path.exists() {
        return Err(DeviceError::DeviceMissing(format!(
            "{} does not exist",
            real_path.display()
        )));
    }

    let mut current = real_path;
    loop {
        if is_usb_subsystem(current) {
            if let Some(uevent) = read_sysfs_attr(&current.join("uevent"))? {
                if has_devtype_usb_device(&uevent) {
                    let vendor_id = read_sysfs_attr(&current.join("idVendor"))?;
                    let product_id = read_sysfs_attr(&current.join("idProduct"))?;
                    let serial = read_sysfs_attr(&current.join("serial"))?;
                    let bus_path = current
                        .file_name()
                        .and_then(|n| n.to_str())
                        .map(String::from);

                    if vendor_id.is_none()
                        || product_id.is_none()
                        || !current.exists()
                        || !real_path.exists()
                    {
                        return Err(DeviceError::MissingIdentity(format!(
                            "USB device at {} disappeared or lacks vendor/product IDs",
                            current.display()
                        )));
                    }

                    if let Some(bp) = &bus_path {
                        if bp.starts_with("usb") {
                            return Err(DeviceError::NotUsb(format!(
                                "walk reached USB root hub '{bp}'"
                            )));
                        }
                    }

                    return Ok(UsbIdentity {
                        vendor_id,
                        product_id,
                        serial,
                        bus_path,
                    });
                }
            }
        }

        match current.parent() {
            Some(parent) if parent != current => current = parent,
            _ => break,
        }
    }

    Err(DeviceError::NotUsb(format!(
        "no USB parent device above {}",
        real_path.display()
    )))
}

/// Extract USB identity for a udev `DEVPATH` relative to `sysfs_root` (default `/sys`).
pub fn usb_identity_from_devpath(
    sysfs_root: &Path,
    devpath: &str,
) -> Result<UsbIdentity, DeviceError> {
    let rel = devpath.trim().trim_start_matches('/');
    if rel.is_empty() {
        return Err(DeviceError::MissingIdentity("empty DEVPATH".to_string()));
    }
    let joined = sysfs_root.join(rel);
    let real_path = fs::canonicalize(&joined)
        .map_err(|e| DeviceError::DeviceMissing(format!("{}: {e}", joined.display())))?;
    usb_identity_from_card_dir(&real_path)
}

/// Implementation of `silvasonic-recorder udev-identify` for udev `IMPORT{program}`.
///
/// Returns `"SILVASONIC_DEVICE_ID=<id>"` on success, or an error (never printing a partial ID).
pub fn udev_identify_from_sysfs(sysfs_root: &Path, devpath: &str) -> Result<String, DeviceError> {
    let usb = usb_identity_from_devpath(sysfs_root, devpath)?;
    let id = derive_instance_id(&usb)?;
    Ok(format!("SILVASONIC_DEVICE_ID={id}"))
}

fn parse_card_index_from_name(name: &str) -> Option<u32> {
    let suffix = name.strip_prefix("card")?;
    if suffix.is_empty() || !suffix.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    suffix.parse::<u32>().ok()
}

fn parse_numeric_alsa_card_index(alsa_device: &str) -> Option<u32> {
    let rest = alsa_device
        .strip_prefix("hw:")
        .or_else(|| alsa_device.strip_prefix("plughw:"))?;
    let card_part = rest.split(',').next()?;
    if card_part.is_empty() || !card_part.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    card_part.parse::<u32>().ok()
}

fn enumerate_sound_cards(sysfs_root: &Path) -> Result<Vec<(u32, PathBuf)>, DeviceError> {
    let sound_class = sysfs_root.join("class/sound");
    let entries = match fs::read_dir(&sound_class) {
        Ok(rd) => rd,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => {
            return Err(DeviceError::Io(format!(
                "read_dir {}: {e}",
                sound_class.display()
            )));
        }
    };

    let mut cards = Vec::new();
    for entry in entries.flatten() {
        let fname = entry.file_name();
        let Some(name) = fname.to_str() else {
            continue;
        };
        let Some(idx) = parse_card_index_from_name(name) else {
            continue;
        };
        if let Ok(real_path) = fs::canonicalize(entry.path()) {
            cards.push((idx, real_path));
        }
    }
    cards.sort_by_key(|(idx, _)| *idx);
    Ok(cards)
}

/// Resolve a `recorder-config` `DeviceSelector` against sysfs into an ALSA capture string.
///
/// When `strict_alsa_sysfs` is `true`, an `Alsa` selector with a numeric card index (e.g. `hw:2,0`)
/// is checked for presence under `<sysfs_root>/class/sound/card<N>`.
pub fn resolve_device_selector(
    selector: &DeviceSelector,
    sysfs_root: &Path,
    strict_alsa_sysfs: bool,
) -> Result<ResolvedDevice, DeviceError> {
    match selector {
        DeviceSelector::Alsa(a) => {
            let card_index = parse_numeric_alsa_card_index(&a.alsa_device);
            if strict_alsa_sysfs {
                if let Some(idx) = card_index {
                    let card_entry = sysfs_root.join(format!("class/sound/card{idx}"));
                    if fs::canonicalize(&card_entry).is_err() {
                        return Err(DeviceError::DeviceMissing(format!(
                            "ALSA card {idx} not present under {}",
                            sysfs_root.display()
                        )));
                    }
                }
            }
            Ok(ResolvedDevice {
                alsa_device: a.alsa_device.clone(),
                card_index,
                usb: None,
            })
        }
        DeviceSelector::UsbSerial(sel) => {
            for (idx, real_path) in enumerate_sound_cards(sysfs_root)? {
                let Ok(usb) = usb_identity_from_card_dir(&real_path) else {
                    continue;
                };
                if usb.vendor_id.as_deref() == Some(sel.usb_vendor_id.as_str())
                    && usb.product_id.as_deref() == Some(sel.usb_product_id.as_str())
                    && usb.serial.as_deref() == Some(sel.usb_serial.as_str())
                {
                    return Ok(ResolvedDevice {
                        alsa_device: format!("hw:{idx},{}", sel.alsa_subdevice),
                        card_index: Some(idx),
                        usb: Some(usb),
                    });
                }
            }
            Err(DeviceError::DeviceMissing(format!(
                "USB serial device {}:{} serial '{}' not found in {}",
                sel.usb_vendor_id,
                sel.usb_product_id,
                sel.usb_serial,
                sysfs_root.display()
            )))
        }
        DeviceSelector::UsbPort(sel) => {
            for (idx, real_path) in enumerate_sound_cards(sysfs_root)? {
                let Ok(usb) = usb_identity_from_card_dir(&real_path) else {
                    continue;
                };
                if usb.vendor_id.as_deref() == Some(sel.usb_vendor_id.as_str())
                    && usb.product_id.as_deref() == Some(sel.usb_product_id.as_str())
                    && usb.bus_path.as_deref() == Some(sel.usb_bus_path.as_str())
                {
                    return Ok(ResolvedDevice {
                        alsa_device: format!("hw:{idx},{}", sel.alsa_subdevice),
                        card_index: Some(idx),
                        usb: Some(usb),
                    });
                }
            }
            Err(DeviceError::DeviceMissing(format!(
                "USB port device {}:{} at '{}' not found in {}",
                sel.usb_vendor_id,
                sel.usb_product_id,
                sel.usb_bus_path,
                sysfs_root.display()
            )))
        }
    }
}
