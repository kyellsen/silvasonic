#!/usr/bin/env bash
# Provision the Debian 13 (Trixie) generic cloud image once per content during `just build-vm`.
# Runs inside the QEMU VM as guest root; nothing needs root on the host.
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

ARCH="$(dpkg --print-architecture)"
case "$ARCH" in
  amd64) GRUB_PKG="grub-efi-amd64-bin" ;;
  arm64) GRUB_PKG="grub-efi-arm64-bin" ;;
  *)
    echo "Unsupported Debian architecture: $ARCH" >&2
    exit 1
    ;;
esac

PACKAGES=(
  alsa-utils
  ca-certificates
  caddy
  dbus
  dnsmasq-base
  dosfstools
  e2fsprogs
  flac
  "$GRUB_PKG"
  grub-common
  hostapd
  iproute2
  iw
  libasound2t64
  libflac14
  libsoxr0
  network-manager
  openssh-server
  parted
  procps
  python3
  rsync
  tzdata
  udev
  util-linux
  wpasupplicant
  zstd
)

echo "VM_APT_DOWNLOADS: ${PACKAGES[*]}"
PKG_BEFORE="$(mktemp)"
PKG_AFTER="$(mktemp)"
trap 'rm -f "$PKG_BEFORE" "$PKG_AFTER"' EXIT
dpkg-query -W -f='${Package}=${Version}\n' | sort > "$PKG_BEFORE"
# One download may use another mirror of the Debian archive; signatures are checked as always.
MIRROR_LIST=/etc/apt/mirrors/debian.list
if [ -n "${SILVASONIC_VM_APT_MIRROR:-}" ]; then
  cp -a "$MIRROR_LIST" "$MIRROR_LIST.image"
  echo "$SILVASONIC_VM_APT_MIRROR" > "$MIRROR_LIST"
  echo "VM_APT_DOWNLOADS: mirror $SILVASONIC_VM_APT_MIRROR"
fi
apt-get update -qq
apt-get install -y -qq --no-install-recommends "${PACKAGES[@]}"
dpkg-query -W -f='${Package}=${Version}\n' | sort > "$PKG_AFTER"
comm -13 "$PKG_BEFORE" "$PKG_AFTER" | sed 's/^/VM_APT_INSTALLED: /'
if [ -f "$MIRROR_LIST.image" ]; then
  mv -f "$MIRROR_LIST.image" "$MIRROR_LIST"
fi
apt-get clean
rm -rf /var/lib/apt/lists/*

# Persistent journald storage so boot timings and crash logs survive power cuts.
mkdir -p /var/log/journal /usr/local/lib/silvasonic-vm
chown root:systemd-journal /var/log/journal
chmod 2755 /var/log/journal

# Keep Caddy's secondary API unit and background apt timers off in tests.
systemctl disable --now caddy-api.service >/dev/null 2>&1 || true
systemctl mask apt-daily.timer apt-daily-upgrade.timer dpkg-db-backup.timer >/dev/null 2>&1 || true
systemctl disable systemd-networkd-wait-online.service >/dev/null 2>&1 || true
# Keep NetworkManager off in the base image so existing systemd-networkd cases stay unchanged;
# the legacy-station builder (ADR-0044 §5.6) enables it explicitly.
systemctl disable NetworkManager.service NetworkManager-wait-online.service >/dev/null 2>&1 || true

# Allow root key-only SSH over the QEMU loopback forward.
mkdir -p /etc/ssh/sshd_config.d
cat > /etc/ssh/sshd_config.d/99-silvasonic-vm.conf <<'EOF'
PermitRootLogin prohibit-password
PasswordAuthentication no
UseDNS no
EOF
systemctl enable ssh.service >/dev/null 2>&1 || true

# Prevent cloud-init from re-running network/package tasks on offline test boots.
touch /etc/cloud/cloud-init.disabled

# Record which kernel modules for the virtual USB microphone this kernel ships.
KVER="$(uname -r)"
FOUND_MODULES=()
for mod in vhci_hcd snd_usb_audio; do
  if modinfo "$mod" >/dev/null 2>&1; then
    FOUND_MODULES+=("$mod")
  fi
done
printf '%s\n' "${FOUND_MODULES[*]}" > /usr/local/lib/silvasonic-vm/kernel-sound-modules.txt
echo "VM_KERNEL: ${KVER} usb_mic_modules=[${FOUND_MODULES[*]}]"

sync
