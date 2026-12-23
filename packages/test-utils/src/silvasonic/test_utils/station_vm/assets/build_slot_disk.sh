#!/usr/bin/env bash
# Build the ADR-0056 §6.3 A/B slot GPT disk image onto /dev/vdb inside the builder VM.
# Layout:
#   p1 SILVA_ESP    (512 MiB, FAT32, EFI System Partition + GRUB + grubenv)
#   p2 SILVA_ROOT_A (3072 MiB, ext4, root slot A)
#   p3 SILVA_ROOT_B (3072 MiB, ext4, root slot B)
#   p4 SILVA_DATA   (remaining space, ext4, shared /var/lib/silvasonic & /etc/silvasonic)
set -euo pipefail

TARGET_DISK="${1:-/dev/vdb}"
GRUB_CFG_SRC="${2:-/usr/local/lib/silvasonic-vm/slot-grub.cfg}"
GRUBENV_SRC="${3:-/usr/local/lib/silvasonic-vm/slot-grubenv}"

if [ ! -b "$TARGET_DISK" ]; then
  echo "Target block device not found: $TARGET_DISK" >&2
  exit 1
fi

ARCH="$(dpkg --print-architecture)"
case "$ARCH" in
  amd64)
    GRUB_FORMAT="x86_64-efi"
    EFI_FALLBACK="BOOTX64.EFI"
    ;;
  arm64)
    GRUB_FORMAT="arm64-efi"
    EFI_FALLBACK="BOOTAA64.EFI"
    ;;
  *)
    echo "Unsupported architecture for slot disk: $ARCH" >&2
    exit 1
    ;;
esac

parted --script "$TARGET_DISK" \
  mklabel gpt \
  mkpart SILVA_ESP fat32 1MiB 513MiB \
  set 1 esp on \
  mkpart SILVA_ROOT_A ext4 513MiB 3585MiB \
  mkpart SILVA_ROOT_B ext4 3585MiB 6657MiB \
  mkpart SILVA_DATA ext4 6657MiB 100%

partprobe "$TARGET_DISK" || true
udevadm settle --timeout=15 || true

P1="${TARGET_DISK}1"
P2="${TARGET_DISK}2"
P3="${TARGET_DISK}3"
P4="${TARGET_DISK}4"

mkfs.vfat -F 32 -n SILVA_ESP "$P1" >/dev/null
mkfs.ext4 -q -F -L SILVA_ROOT_A "$P2"
mkfs.ext4 -q -F -L SILVA_ROOT_B "$P3"
mkfs.ext4 -q -F -L SILVA_DATA "$P4"

WORK="/mnt/slot-build"
mkdir -p "$WORK/esp" "$WORK/root_a" "$WORK/root_b" "$WORK/data"
cleanup() {
  for mp in "$WORK/esp" "$WORK/root_a" "$WORK/root_b" "$WORK/data"; do
    mountpoint -q "$mp" && umount "$mp" || true
  done
}
trap cleanup EXIT

mount "$P1" "$WORK/esp"
mount "$P2" "$WORK/root_a"
mount "$P3" "$WORK/root_b"
mount "$P4" "$WORK/data"

# Initialize shared data partition directories (ADR-0056 §2.1 & §6.3).
mkdir -p "$WORK/data/var-lib" "$WORK/data/etc-silvasonic"
chmod 0755 "$WORK/data/var-lib" "$WORK/data/etc-silvasonic"

# Copy the prepared Debian 13 OS root into both slots A and B.
RSYNC_EXCLUDES=(
  --exclude=/dev/*
  --exclude=/proc/*
  --exclude=/sys/*
  --exclude=/tmp/*
  --exclude=/run/*
  --exclude=/mnt/*
  --exclude=/media/*
  --exclude=/lost+found
  --exclude=/boot/efi/*
)

KIMG="$(ls -1 /boot/vmlinuz-* | sort -V | tail -n 1)"
INITRD="$(ls -1 /boot/initrd.img-* | sort -V | tail -n 1)"
if [ ! -f "$KIMG" ] || [ ! -f "$INITRD" ]; then
  echo "Kernel or initrd missing under /boot" >&2
  exit 1
fi

for SLOT in A B; do
  if [ "$SLOT" = "A" ]; then
    DST="$WORK/root_a"
    ROOT_LABEL="SILVA_ROOT_A"
  else
    DST="$WORK/root_b"
    ROOT_LABEL="SILVA_ROOT_B"
  fi

  rsync -aAX --one-file-system "${RSYNC_EXCLUDES[@]}" / "$DST/"
  mkdir -p "$DST/dev" "$DST/proc" "$DST/sys" "$DST/run" "$DST/tmp" \
    "$DST/boot/efi" "$DST/mnt/silvasonic-data" "$DST/var/lib/silvasonic" "$DST/etc/silvasonic"
  chmod 1777 "$DST/tmp"

  # Stable kernel/initrd paths loaded by the attempt-counting grub.cfg.
  cp -f "$KIMG" "$DST/boot/vmlinuz-slot"
  cp -f "$INITRD" "$DST/boot/initrd.img-slot"

  printf '%s\n' "$SLOT" > "$DST/etc/silvasonic-slot"
  chmod 0644 "$DST/etc/silvasonic-slot"

  cat > "$DST/etc/fstab" <<EOF
LABEL=${ROOT_LABEL} / ext4 errors=remount-ro 0 1
LABEL=SILVA_ESP /boot/efi vfat umask=0077 0 2
LABEL=SILVA_DATA /mnt/silvasonic-data ext4 defaults,nofail 0 2
/mnt/silvasonic-data/var-lib /var/lib/silvasonic none bind,x-systemd.requires-mounts-for=/mnt/silvasonic-data 0 0
/mnt/silvasonic-data/etc-silvasonic /etc/silvasonic none bind,x-systemd.requires-mounts-for=/mnt/silvasonic-data 0 0
EOF
done

# Build standalone GRUB EFI binary that always reads ($root)/EFI/debian/grub.cfg on SILVA_ESP.
mkdir -p "$WORK/esp/EFI/debian" "$WORK/esp/EFI/BOOT"
cp -f "$GRUB_CFG_SRC" "$WORK/esp/EFI/debian/grub.cfg"
cp -f "$GRUBENV_SRC" "$WORK/esp/EFI/debian/grubenv"

cat > "$WORK/early-grub.cfg" <<'EOF'
search --no-floppy --label --set=root SILVA_ESP
set prefix=($root)/EFI/debian
configfile ($root)/EFI/debian/grub.cfg
EOF

grub-mkstandalone \
  --format="$GRUB_FORMAT" \
  --output="$WORK/esp/EFI/BOOT/${EFI_FALLBACK}" \
  --modules="part_gpt fat ext2 search search_label normal configfile loadenv linux echo test sleep" \
  "boot/grub/grub.cfg=$WORK/early-grub.cfg"

cp -f "$WORK/esp/EFI/BOOT/${EFI_FALLBACK}" "$WORK/esp/EFI/debian/${EFI_FALLBACK}"
rm -f "$WORK/early-grub.cfg"

sync
echo "SLOT_DISK_READY: ${TARGET_DISK} arch=${ARCH}"
