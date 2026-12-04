#!/bin/bash
# Run in the release source worktree on an ephemeral macOS Actions runner.
set -euo pipefail
: "${MACOS_CERTIFICATE_P12_BASE64:?Missing signing certificate}"
: "${MACOS_CERTIFICATE_PASSWORD:?Missing certificate password}"
: "${APPLE_NOTARY_KEY_P8:?Missing App Store Connect private key}"
: "${APPLE_NOTARY_KEY_ID:?Missing App Store Connect key ID}"
: "${APPLE_NOTARY_ISSUER_ID:?Missing App Store Connect issuer ID}"

umask 077
tmp=$(mktemp -d "${RUNNER_TEMP:?}/xdf-signing.XXXXXXXX")
keychain="$tmp/signing.keychain-db"
cert="$tmp/identity.p12"
api_key="$tmp/notary.p8"
keychain_password=$(openssl rand -hex 32)
profile=xdf-ci-notary
old_default=$(security default-keychain -d user | sed -E 's/^[[:space:]]*"//;s/"$//')
old_keychains=()
while IFS= read -r path; do old_keychains+=("$path"); done < <(security list-keychains -d user | sed -E 's/^[[:space:]]*"//;s/"$//')
cleanup() {
  security default-keychain -d user -s "$old_default" || true
  security list-keychains -d user -s "${old_keychains[@]}" || true
  security delete-keychain "$keychain" >/dev/null 2>&1 || true
  rm -f -- "$cert" "$api_key"
  rmdir "$tmp" 2>/dev/null || true
}
trap cleanup EXIT
printf '%s' "$MACOS_CERTIFICATE_P12_BASE64" | base64 -D > "$cert"
printf '%s\n' "$APPLE_NOTARY_KEY_P8" > "$api_key"
security create-keychain -p "$keychain_password" "$keychain"
security set-keychain-settings -lut 14400 "$keychain"
security unlock-keychain -p "$keychain_password" "$keychain"
security list-keychains -d user -s "$keychain" "${old_keychains[@]}"
security default-keychain -d user -s "$keychain"
security import "$cert" -P "$MACOS_CERTIFICATE_PASSWORD" -k "$keychain" -T /usr/bin/codesign >/dev/null
security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$keychain_password" "$keychain" >/dev/null
identity=$(security find-identity -v -p codesigning "$keychain" | sed -nE 's/.*"(Developer ID Application: [^"]+)".*/\1/p')
[[ -n "$identity" && "$identity" != *$'\n'* ]] || { echo 'Expected one valid Developer ID Application signing identity.' >&2; exit 1; }
xcrun notarytool store-credentials "$profile" --key "$api_key" \
  --key-id "$APPLE_NOTARY_KEY_ID" --issuer "$APPLE_NOTARY_ISSUER_ID"
rm -f -- "$cert" "$api_key"
unset MACOS_CERTIFICATE_P12_BASE64 MACOS_CERTIFICATE_PASSWORD APPLE_NOTARY_KEY_P8 APPLE_NOTARY_KEY_ID APPLE_NOTARY_ISSUER_ID keychain_password
umask 022
ADF_CODESIGN_IDENTITY="$identity" ADF_NOTARY_PROFILE="$profile" bash scripts/build-macos.sh
