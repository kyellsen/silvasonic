#!/usr/bin/env bash
# Manage a virtual USB UAC2 microphone inside the Debian 13 station VM using
# Linux dummy_hcd + configfs usb_f_uac2 (R2, R3a, R3b).
#
# Exposes a capture-only USB Audio Class 2 microphone (mono, 16-bit S16_LE,
# 384 kHz) carrying a vendor ID, product ID, and serial number matched by
# config/profiles/ultramic_384_evo.yml so the product's own udev rule
# (90-silvasonic-recorder.rules), silvasonic-recorder udev-identify, and
# Controller DeviceScanner/ProfileMatcher enroll and start the real Recorder.
set -euo pipefail

GADGET_NAME="${SILVASONIC_VM_GADGET_NAME:-silvasonic-vm-mic}"
USB_VID="${SILVASONIC_VM_USB_VID:-0869}"
USB_PID="${SILVASONIC_VM_USB_PID:-0389}"
USB_SERIAL="${SILVASONIC_VM_USB_SERIAL:-VM000001}"
USB_MANUFACTURER="${SILVASONIC_VM_USB_MANUFACTURER:-Dodotronic}"
USB_PRODUCT="${SILVASONIC_VM_USB_PRODUCT:-UltraMic 384K}"
SAMPLE_RATE="${SILVASONIC_VM_SAMPLE_RATE:-384000}"
CHMASK="${SILVASONIC_VM_CHMASK:-1}"
SSIZE="${SILVASONIC_VM_SSIZE:-2}"

CONFIGFS_ROOT="/sys/kernel/config"
GADGET_DIR="${CONFIGFS_ROOT}/usb_gadget/${GADGET_NAME}"

find_udc() {
  local udc
  udc="$(ls -1 /sys/class/udc 2>/dev/null | head -n 1 || true)"
  if [[ -z "$udc" ]]; then
    echo "vm_uac2_gadget: no UDC found under /sys/class/udc (is dummy_hcd loaded?)" >&2
    return 1
  fi
  printf '%s\n' "$udc"
}

ensure_configfs() {
  if ! mountpoint -q "$CONFIGFS_ROOT"; then
    mount -t configfs none "$CONFIGFS_ROOT"
  fi
}

wait_for_usb_audio_card() {
  local i
  for i in $(seq 1 30); do
    if [[ -r /proc/asound/cards ]] && grep -q 'USB-Audio' /proc/asound/cards; then
      return 0
    fi
    sleep 0.5
  done
  echo "vm_uac2_gadget: timed out waiting for host USB-Audio card in /proc/asound/cards" >&2
  return 1
}

cmd_up() {
  modprobe dummy_hcd
  modprobe libcomposite
  modprobe snd_usb_audio
  ensure_configfs

  if [[ -f "${GADGET_DIR}/UDC" ]]; then
    local existing_udc
    existing_udc="$(cat "${GADGET_DIR}/UDC" 2>/dev/null || true)"
    if [[ -n "$existing_udc" ]]; then
      udevadm settle --timeout=15 || true
      wait_for_usb_audio_card
      return 0
    fi
  fi

  mkdir -p "${GADGET_DIR}"
  printf '0x0200\n' > "${GADGET_DIR}/bcdUSB"
  printf '0xef\n' > "${GADGET_DIR}/bDeviceClass"
  printf '0x02\n' > "${GADGET_DIR}/bDeviceSubClass"
  printf '0x01\n' > "${GADGET_DIR}/bDeviceProtocol"
  printf '0x%s\n' "$USB_VID" > "${GADGET_DIR}/idVendor"
  printf '0x%s\n' "$USB_PID" > "${GADGET_DIR}/idProduct"
  printf '0x0100\n' > "${GADGET_DIR}/bcdDevice"

  mkdir -p "${GADGET_DIR}/strings/0x409"
  printf '%s\n' "$USB_MANUFACTURER" > "${GADGET_DIR}/strings/0x409/manufacturer"
  printf '%s\n' "$USB_PRODUCT" > "${GADGET_DIR}/strings/0x409/product"
  printf '%s\n' "$USB_SERIAL" > "${GADGET_DIR}/strings/0x409/serialnumber"

  mkdir -p "${GADGET_DIR}/configs/c.1/strings/0x409"
  printf 'UAC2 Microphone\n' > "${GADGET_DIR}/configs/c.1/strings/0x409/configuration"
  printf '250\n' > "${GADGET_DIR}/configs/c.1/MaxPower"

  # In Linux usb_f_uac2, p_* is gadget-side playback -> host-side USB capture (microphone).
  # Setting c_chmask=0 disables the reverse (host playback) direction.
  mkdir -p "${GADGET_DIR}/functions/uac2.usb0"
  printf '0\n' > "${GADGET_DIR}/functions/uac2.usb0/c_chmask"
  printf '%s\n' "$CHMASK" > "${GADGET_DIR}/functions/uac2.usb0/p_chmask"
  printf '%s\n' "$SAMPLE_RATE" > "${GADGET_DIR}/functions/uac2.usb0/p_srate"
  printf '%s\n' "$SSIZE" > "${GADGET_DIR}/functions/uac2.usb0/p_ssize"
  if [[ -e "${GADGET_DIR}/functions/uac2.usb0/function_name" ]]; then
    printf '%s\n' "$USB_PRODUCT" > "${GADGET_DIR}/functions/uac2.usb0/function_name"
  fi

  if [[ ! -L "${GADGET_DIR}/configs/c.1/uac2.usb0" ]]; then
    ln -s "${GADGET_DIR}/functions/uac2.usb0" "${GADGET_DIR}/configs/c.1/uac2.usb0"
  fi

  local udc
  udc="$(find_udc)"
  printf '%s\n' "$udc" > "${GADGET_DIR}/UDC"
  udevadm settle --timeout=15 || true
  wait_for_usb_audio_card
}

cmd_unplug() {
  if [[ -f "${GADGET_DIR}/UDC" ]]; then
    # Write a single newline (not 0 bytes) so configfs gadget_dev_desc_UDC_store fires.
    printf '\n' > "${GADGET_DIR}/UDC"
  fi
  udevadm settle --timeout=15 || true
}

cmd_plug() {
  ensure_configfs
  if [[ ! -d "${GADGET_DIR}" ]]; then
    cmd_up
    return 0
  fi
  local udc
  udc="$(find_udc)"
  printf '%s\n' "$udc" > "${GADGET_DIR}/UDC"
  udevadm settle --timeout=15 || true
  wait_for_usb_audio_card
}

cmd_status() {
  local udc=""
  if [[ -f "${GADGET_DIR}/UDC" ]]; then
    udc="$(cat "${GADGET_DIR}/UDC" 2>/dev/null || true)"
  fi
  printf 'gadget=%s udc=%s\n' "$GADGET_NAME" "${udc:-unbound}"
  if [[ -r /proc/asound/cards ]]; then
    cat /proc/asound/cards
  fi
}

case "${1:-}" in
  up) cmd_up ;;
  unplug) cmd_unplug ;;
  plug) cmd_plug ;;
  status) cmd_status ;;
  *)
    echo "Usage: $0 {up|unplug|plug|status}" >&2
    exit 2
    ;;
esac
