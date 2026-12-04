"""Build the exact sources before freezing, so every installer includes them."""
import hashlib
import json
from pathlib import Path
import re
import zipfile

from release_common import SOURCE_ARCHIVE_ROOT, notice_dir, source_files, version, write_third_party_archive

ROOT = Path(__file__).resolve().parents[1]
VERSION = version(ROOT)
DEST = ROOT/'build/source-bundle'


def main():
    if not DEST.resolve().is_relative_to(ROOT.resolve()):
        raise RuntimeError('Source bundle directory must be inside the workspace')
    DEST.mkdir(parents=True, exist_ok=True)
    source = DEST/f'ADF-Source-{VERSION}.zip'
    third_party = DEST/f'ADF-ThirdParty-Sources-{VERSION}.zip'
    with zipfile.ZipFile(source, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, path in source_files(ROOT).items():
            archive.write(path, f'{SOURCE_ARCHIVE_ROOT}/{name}')
    manifest_path = notice_dir(ROOT)/'build-manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if manifest['version'] != VERSION:
        raise RuntimeError('Collect matching licenses before packaging sources')
    write_third_party_archive(third_party, manifest, ROOT/'.tools/sources')
    hashes = []
    for path in (source, third_party):
        with path.open('rb') as stream:
            hashes.append(hashlib.file_digest(stream, 'sha256').hexdigest()+'  '+path.name)
    (DEST/'SHA256SUMS.txt').write_text('\n'.join(hashes)+'\n', encoding='utf-8')
    for path in DEST.iterdir():
        if path not in (source, third_party) and re.fullmatch(r'ADF-(Source|ThirdParty-Sources)-\d+\.\d+\.\d+\.zip', path.name):
            if path.is_symlink() or not path.resolve().is_relative_to(DEST.resolve()):
                raise RuntimeError('Unexpected source archive link')
            path.unlink()
    print('Corresponding source archives ready for inclusion in the application.')


if __name__ == '__main__':
    main()
