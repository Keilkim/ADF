#!/bin/bash
# Register the existing Developer ID and App Store Connect team key from the maintainer's Mac.
set -euo pipefail
repo=Keilkim/ADF
environment=macos-signing
release_tag=
source_sha=
if [[ ${1:-} == --release ]]; then
  release_tag=${2:?A release tag is required after --release}
  [[ "$release_tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo '버전 태그를 확인하세요.' >&2; exit 1; }
  shift 2
  if [[ ${1:-} == --source-sha ]]; then
    source_sha=${2:?A full commit SHA is required after --source-sha}
    [[ "$source_sha" =~ ^[a-f0-9]{40}$ ]] || { echo '전체 커밋 SHA를 확인하세요.' >&2; exit 1; }
    shift 2
  fi
fi
gh auth status --hostname github.com >/dev/null
gh api "repos/$repo/environments/$environment" --silent

p12=${1:-}
p8=${2:-}
if [[ -z "$p12" ]]; then read -r -p 'Developer ID Application 인증서와 개인 키를 내보낸 .p12 경로: ' p12; fi
if [[ -z "$p8" ]]; then read -r -p 'App Store Connect 팀 API 키 .p8 경로: ' p8; fi
[[ -s "$p12" && -s "$p8" ]] || { echo '두 파일의 경로와 크기를 확인하세요.' >&2; exit 1; }
grep -q '^-----BEGIN PRIVATE KEY-----' "$p8" || { echo 'App Store Connect .p8 파일을 확인하세요.' >&2; exit 1; }
read -r -s -p '.p12 내보내기 암호: ' p12_password
printf '\n'
[[ -n "$p12_password" ]] || { echo '암호를 설정해 내보낸 .p12를 사용하세요.' >&2; exit 1; }
key_file=$(basename "$p8" .p8)
key_id=${key_file#AuthKey_}
read -r -p "App Store Connect Key ID [$key_id]: " entered_key
key_id=${entered_key:-$key_id}
read -r -p 'App Store Connect Issuer ID: ' issuer
[[ "$key_id" =~ ^[A-Z0-9]{10}$ && "$issuer" =~ ^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$ ]] || {
  echo 'Key ID와 팀 API 키의 Issuer ID를 확인하세요.' >&2
  exit 1
}
set_secret() { gh secret set "$1" --repo "$repo" --env "$environment"; }
base64 < "$p12" | tr -d '\r\n' | set_secret MACOS_CERTIFICATE_P12_BASE64
printf '%s' "$p12_password" | set_secret MACOS_CERTIFICATE_PASSWORD
unset p12_password
set_secret APPLE_NOTARY_KEY_P8 < "$p8"
printf '%s' "$key_id" | set_secret APPLE_NOTARY_KEY_ID
printf '%s' "$issuer" | set_secret APPLE_NOTARY_ISSUER_ID
printf '%s\n' 'macos-signing 환경에 서명 및 공증 자격 증명 5개를 등록했습니다.'
if [[ -n "$release_tag" ]]; then
  draft=$(gh release view "$release_tag" --repo "$repo" --json isDraft --jq .isDraft)
  if [[ "$draft" == false ]]; then
    gh workflow run macos-release.yml --repo "$repo" --ref main -f "tag=$release_tag" -f "source_sha=$source_sha"
  else
    printf '%s\n' "$release_tag 공개 후 Mac 서명 워크플로를 실행할 수 있습니다."
  fi
fi
