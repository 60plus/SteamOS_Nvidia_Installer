#!/bin/bash
# Run as root only in a disposable Arch container. All databases and keys are temporary.
set -euo pipefail
[[ $EUID -eq 0 ]] || exit 2
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
# shellcheck source=lib/pc-support.sh
source "$repo/lib/pc-support.sh"
work=$(mktemp -d /tmp/package-signatures.XXXXXX)
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$work/payload/usr/share/signature-fixture" "$work/optional" "$work/strict" \
  "$work/cache" "$work/hooks" "$work/signing" "$work/verification"
chmod 700 "$work/signing" "$work/verification"
cat > "$work/payload/.PKGINFO" <<'PACKAGE'
pkgname = signature-fixture
pkgbase = signature-fixture
pkgver = 1.0-1
pkgdesc = Disposable signature validation fixture
url = https://example.invalid/
builddate = 1
packager = Fixture signer
size = 7
arch = any
PACKAGE
printf 'fixture' > "$work/payload/usr/share/signature-fixture/value"
package="$work/signature-fixture-1.0-1-any.pkg.tar"
bsdtar -C "$work/payload" -cf "$package" .PKGINFO usr
printf '[options]\nArchitecture = auto\nLocalFileSigLevel = Optional\n' > "$work/optional.conf"
pc_local_package_config "$work/optional.conf" "$work/strict.conf"
pacman-conf --config "$work/strict.conf" LocalFileSigLevel | grep -q Required
install_fixture() {
  local policy="$1" root="$2"
  mkdir -p "$root/db"
  pacman --config "$work/$policy.conf" --root "$root" --dbpath "$root/db" \
    --gpgdir "$work/verification" --cachedir "$work/cache" --logfile "$work/pacman.log" \
    --hookdir "$work/hooks" --noscriptlet -U --noconfirm --needed "$package"
}
install_fixture optional "$work/optional" > "$work/optional.log" 2>&1
if install_fixture strict "$work/strict" > "$work/missing.log" 2>&1; then
  echo 'FAIL: unsigned local package was accepted' >&2; exit 1
fi
grep -qi 'signature' "$work/missing.log"
if install_fixture strict "$work/optional" > "$work/resume.log" 2>&1; then
  echo 'FAIL: --needed bypassed signature validation for an installed version' >&2; exit 1
fi
gpg --homedir "$work/signing" --batch --pinentry-mode loopback --passphrase '' \
  --quick-generate-key 'Fixture signer <fixture@example.invalid>' ed25519 sign 0 > "$work/gpg.log" 2>&1
fingerprint=$(gpg --homedir "$work/signing" --batch --with-colons --list-keys 2>/dev/null | awk -F: '$1=="fpr" {print $10; exit}')
gpg --homedir "$work/signing" --batch --export > "$work/public.key"
gpg --homedir "$work/verification" --batch --import "$work/public.key" >> "$work/gpg.log" 2>&1
gpg --homedir "$work/signing" --batch --pinentry-mode loopback --passphrase '' \
  --detach-sign --output "$package.sig" "$package"
if install_fixture strict "$work/strict" > "$work/untrusted.log" 2>&1; then
  echo 'FAIL: an untrusted signing key was accepted' >&2; exit 1
fi
grep -Eqi 'signature|trust' "$work/untrusted.log"
printf '%s:6:\n' "$fingerprint" | gpg --homedir "$work/verification" --batch --import-ownertrust >> "$work/gpg.log" 2>&1
install_fixture strict "$work/strict" > "$work/verified.log" 2>&1
printf 'modified' > "$work/payload/usr/share/signature-fixture/value"
bsdtar -C "$work/payload" -cf "$package" .PKGINFO usr
if install_fixture strict "$work/strict" > "$work/modified.log" 2>&1; then
  echo 'FAIL: a modified package with an old signature was accepted' >&2; exit 1
fi
grep -qi 'signature' "$work/modified.log"
echo 'PASS: Optional reproduces unsigned installation; Required rejects missing/modified/untrusted signatures (including --needed) and accepts a trusted signed package.'
