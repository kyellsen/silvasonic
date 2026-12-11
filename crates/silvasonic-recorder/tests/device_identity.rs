//! Device identity contract vector tests and sysfs resolver tests (N-3, R2).

use serde_json::Value;
use silvasonic_recorder::contracts::{
    is_valid_instance_id, AlsaDeviceSelector, DeviceSelector, UsbPortSelector, UsbSerialSelector,
};
use silvasonic_recorder::device::{
    derive_instance_id, resolve_device_selector, udev_identify_from_sysfs, DeviceError, UsbIdentity,
};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

fn create_fake_usb_sound_card(
    sysfs_root: &Path,
    card_idx: u32,
    bus_path: &str,
    vendor: &str,
    product: &str,
    serial: Option<&str>,
) -> String {
    let bus_usb_dir = sysfs_root.join("bus/usb");
    fs::create_dir_all(&bus_usb_dir).unwrap();

    let usb_dev_dir = sysfs_root.join("devices/platform/usb1").join(bus_path);
    let iface_dir = usb_dev_dir.join(format!("{bus_path}:1.0"));
    let card_dir = iface_dir.join(format!("sound/card{card_idx}"));
    fs::create_dir_all(&card_dir).unwrap();

    // subsystem symlink on usb_device pointing to bus/usb
    symlink(&bus_usb_dir, usb_dev_dir.join("subsystem")).unwrap();
    fs::write(
        usb_dev_dir.join("uevent"),
        "MAJOR=189\nMINOR=2\nDEVTYPE=usb_device\n",
    )
    .unwrap();
    fs::write(usb_dev_dir.join("idVendor"), format!("{vendor}\n")).unwrap();
    fs::write(usb_dev_dir.join("idProduct"), format!("{product}\n")).unwrap();
    if let Some(s) = serial {
        fs::write(usb_dev_dir.join("serial"), format!("{s}\n")).unwrap();
    }

    let class_sound = sysfs_root.join("class/sound");
    fs::create_dir_all(&class_sound).unwrap();
    symlink(&card_dir, class_sound.join(format!("card{card_idx}"))).unwrap();

    format!("/devices/platform/usb1/{bus_path}/{bus_path}:1.0/sound/card{card_idx}")
}

fn create_fake_non_usb_sound_card(sysfs_root: &Path, card_idx: u32) -> String {
    let bus_pci_dir = sysfs_root.join("bus/pci");
    fs::create_dir_all(&bus_pci_dir).unwrap();

    let pci_dev_dir = sysfs_root.join("devices/pci0000:00/0000:00:1f.3");
    let card_dir = pci_dev_dir.join(format!("sound/card{card_idx}"));
    fs::create_dir_all(&card_dir).unwrap();
    symlink(&bus_pci_dir, pci_dev_dir.join("subsystem")).unwrap();

    let class_sound = sysfs_root.join("class/sound");
    fs::create_dir_all(&class_sound).unwrap();
    symlink(&card_dir, class_sound.join(format!("card{card_idx}"))).unwrap();

    format!("/devices/pci0000:00/0000:00:1f.3/sound/card{card_idx}")
}

#[test]
fn device_identity_vectors_match_rust_derivation_and_cover_required_cases() {
    let path = repo_root().join("contracts/recorder-config/examples/device_identity_vectors.json");
    let doc: Value = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
    let vectors = doc["vectors"].as_array().unwrap();

    let mut has_serial = false;
    let mut has_port_bound = false;
    let mut has_refused_serial = false;
    let mut has_non_usb = false;
    let mut ids_by_vid_pid: BTreeMap<(String, String), BTreeSet<String>> = BTreeMap::new();

    for case in vectors {
        let name = case["name"].as_str().unwrap();
        let vendor = case["usb_vendor_id"].as_str().map(String::from);
        let product = case["usb_product_id"].as_str().map(String::from);
        let serial = case["usb_serial"]
            .as_str()
            .filter(|s| !s.is_empty())
            .map(String::from);
        let bus_path = case["usb_bus_path"].as_str().map(String::from);
        let expected_accepted = case["expected_accepted"].as_bool().unwrap();
        let expected_id = case["expected_instance_id"].as_str();

        let id = UsbIdentity {
            vendor_id: vendor.clone(),
            product_id: product.clone(),
            serial: serial.clone(),
            bus_path: bus_path.clone(),
        };

        let result = derive_instance_id(&id);
        if expected_accepted {
            let got = result.unwrap_or_else(|e| panic!("accepted vector {name} failed: {e}"));
            assert_eq!(Some(got.as_str()), expected_id, "mismatch for {name}");
            assert!(is_valid_instance_id(&got), "invalid pattern for {name}");

            if serial.is_some() {
                has_serial = true;
            } else if bus_path.is_some() {
                has_port_bound = true;
            }
            if let (Some(v), Some(p)) = (vendor, product) {
                ids_by_vid_pid.entry((v, p)).or_default().insert(got);
            }
        } else {
            let err = result.expect_err(&format!("refused vector {name} was accepted"));
            assert!(expected_id.is_none(), "expected null id for {name}");
            if vendor.is_some() && product.is_some() && serial.is_some() {
                has_refused_serial = true;
                match err {
                    DeviceError::InvalidInstanceId { .. } => {}
                    other => panic!("expected InvalidInstanceId for {name}, got {other:?}"),
                }
            }
            if vendor.is_none() && product.is_none() {
                has_non_usb = true;
            }
        }
    }

    assert!(has_serial);
    assert!(has_port_bound);
    assert!(has_refused_serial);
    assert!(has_non_usb);
    assert!(
        ids_by_vid_pid.values().any(|ids| ids.len() >= 2),
        "must cover two identical microphones yielding distinct instance ids"
    );
}

#[test]
fn udev_identify_reads_raw_sysfs_and_reports_offending_char() {
    let tmp = tempfile::tempdir().unwrap();
    let sysfs = tmp.path();

    let devpath_serial =
        create_fake_usb_sound_card(sysfs, 0, "1-1.2", "0869", "0389", Some("00000000CAFE"));
    let out = udev_identify_from_sysfs(sysfs, &devpath_serial).unwrap();
    assert_eq!(out, "SILVASONIC_DEVICE_ID=0869-0389-00000000CAFE");

    let devpath_port = create_fake_usb_sound_card(sysfs, 1, "1-3.2", "19f7", "0003", None);
    let out_port = udev_identify_from_sysfs(sysfs, &devpath_port).unwrap();
    assert_eq!(out_port, "SILVASONIC_DEVICE_ID=19f7-0003-port1-3.2");

    let devpath_bad =
        create_fake_usb_sound_card(sysfs, 2, "1-1.3", "0869", "0389", Some("SN:00 12"));
    let err = udev_identify_from_sysfs(sysfs, &devpath_bad).unwrap_err();
    match &err {
        DeviceError::InvalidInstanceId {
            offending_char: Some(':'),
            ..
        } => {}
        other => panic!("expected offending char ':', got {other:?}"),
    }
    assert!(err.to_string().contains(':'));

    let devpath_pci = create_fake_non_usb_sound_card(sysfs, 3);
    assert!(matches!(
        udev_identify_from_sysfs(sysfs, &devpath_pci),
        Err(DeviceError::NotUsb(_))
    ));

    // Root hub (usb1) must be rejected
    let devpath_hub = create_fake_usb_sound_card(sysfs, 4, "usb1", "1d6b", "0002", None);
    assert!(udev_identify_from_sysfs(sysfs, &devpath_hub).is_err());
}

#[test]
fn resolve_device_selector_finds_usb_serial_usb_port_and_alsa() {
    let tmp = tempfile::tempdir().unwrap();
    let sysfs = tmp.path();

    create_fake_usb_sound_card(sysfs, 2, "1-1.2", "0869", "0389", Some("00000000CAFE"));
    create_fake_usb_sound_card(sysfs, 5, "1-3.2", "19f7", "0003", None);
    create_fake_usb_sound_card(sysfs, 6, "1-3.3", "19f7", "0003", None);

    let sel_serial = DeviceSelector::UsbSerial(UsbSerialSelector {
        usb_vendor_id: "0869".to_string(),
        usb_product_id: "0389".to_string(),
        usb_serial: "00000000CAFE".to_string(),
        alsa_subdevice: 0,
    });
    let resolved = resolve_device_selector(&sel_serial, sysfs, true).unwrap();
    assert_eq!(resolved.alsa_device, "hw:2,0");
    assert_eq!(resolved.card_index, Some(2));

    let sel_port_b = DeviceSelector::UsbPort(UsbPortSelector {
        usb_vendor_id: "19f7".to_string(),
        usb_product_id: "0003".to_string(),
        usb_bus_path: "1-3.3".to_string(),
        alsa_subdevice: 1,
    });
    let resolved_b = resolve_device_selector(&sel_port_b, sysfs, true).unwrap();
    assert_eq!(resolved_b.alsa_device, "hw:6,1");
    assert_eq!(resolved_b.card_index, Some(6));

    // Missing USB device returns DeviceMissing
    let sel_missing = DeviceSelector::UsbSerial(UsbSerialSelector {
        usb_vendor_id: "0869".to_string(),
        usb_product_id: "0389".to_string(),
        usb_serial: "NOT_PLUGGED".to_string(),
        alsa_subdevice: 0,
    });
    assert!(matches!(
        resolve_device_selector(&sel_missing, sysfs, true),
        Err(DeviceError::DeviceMissing(_))
    ));

    // ALSA selector respects sysfs card presence when strict
    let sel_alsa_ok = DeviceSelector::Alsa(AlsaDeviceSelector {
        alsa_device: "hw:2,0".to_string(),
    });
    assert_eq!(
        resolve_device_selector(&sel_alsa_ok, sysfs, true)
            .unwrap()
            .alsa_device,
        "hw:2,0"
    );

    let sel_alsa_missing = DeviceSelector::Alsa(AlsaDeviceSelector {
        alsa_device: "hw:9,0".to_string(),
    });
    assert!(matches!(
        resolve_device_selector(&sel_alsa_missing, sysfs, true),
        Err(DeviceError::DeviceMissing(_))
    ));
}
