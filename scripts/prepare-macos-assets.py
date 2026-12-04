"""Prepare the checksummed public files from a verified, notarized XDF build."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import unicodedata
from xml.etree import ElementTree


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def prepare(source, version, output):
    if not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('Invalid release version')
    release = source/'release'
    records = source/'.tools/verification'
    suffix = f'{version}-macOS'
    sums = f'SHA256SUMS-{suffix}.txt'
    build_hashes = {}
    for line in (release/sums).read_text(encoding='utf-8').splitlines():
        checksum, name = line.split('  ', 1)
        build_hashes[unicodedata.normalize('NFC', name)] = checksum
    build_name = 'XDF' if f'XDF-{suffix}.dmg' in build_hashes else 'ADF'
    # Published names are read by the update channel for existing installations.
    files = {f'ADF-{name}': f'{build_name}-{name}' for name in
             (f'{suffix}.dmg', f'Source-{suffix}.zip', f'ThirdParty-Sources-{suffix}.zip')}
    files[f'ADF-Guide-{suffix}.html'] = f'사용안내-{version}.html'
    checks = {}
    for name, original in files.items():
        checksum = digest(release/original)
        if checksum != build_hashes.get(original):
            raise ValueError(f'File differs from the verified build: {original}')
        checks[name] = checksum

    def read_report(name):
        return json.loads((records/name).read_text(encoding='utf-8'))

    reports = {key: read_report(name) for key, name in (
        ('bundle', f'release-macos-{version}.json'), ('finder_copy', f'copy-macos-{version}.json'),
        ('app', 'smoke-macos/smoke.json'), ('worker', 'worker-macos.json'), ('hwpx', 'hwpx-macos.json'))}
    if not all(report.get('ok') is True for report in reports.values()):
        raise ValueError('Packaged Mac application verification failed')
    if reports['app']['version'] != version or reports['bundle']['version'] != version:
        raise ValueError('App version differs from release tag')
    if not reports['hwpx'].get('public_build_without_gemini_key'):
        raise ValueError('Missing public-build key check')
    notarizations = {kind: read_report(f'notarization-{kind}-{version}.json') for kind in ('app', 'dmg')}
    if not all(report.get('status') == 'Accepted' for report in notarizations.values()):
        raise ValueError('Both the app and DMG need an accepted Apple notarization')
    suite = ElementTree.parse(records/'tests.xml').getroot().find('testsuite')
    if suite is None or int(suite.attrib['tests']) < 1 or any(int(suite.attrib[k]) for k in ('errors', 'failures')):
        raise ValueError('Source tests did not pass')
    commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    report = dict(ok=True, version=version, source_commit=commit, platform='macOS', architecture='arm64',
                  source_tests={k: int(suite.attrib[k]) for k in ('tests', 'skipped', 'errors', 'failures')},
                  notarization=notarizations, checks=reports)
    output.mkdir(parents=True, exist_ok=False)
    for name, original in files.items():
        shutil.copyfile(release/original, output/name)
    record = f'ADF-Verification-{suffix}.json'
    (output/record).write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    checks[record] = digest(output/record)
    (output/sums).write_text(''.join(f'{checks[name]}  {name}\n' for name in sorted(checks)), encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('version')
    parser.add_argument('output', type=Path)
    opts = parser.parse_args()
    prepare(Path.cwd(), opts.version, opts.output)
