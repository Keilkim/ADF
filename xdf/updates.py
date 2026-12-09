"""Background updates from the ADF releases on GitHub.

ADF asks GitHub which release is the latest. When it is newer, the matching
installer is downloaded in the background and verified against the release's
SHA256SUMS file. Documents and file names are never sent. Windows prefers a
small patch installer built for the running version and falls back to the full
installer; the Mac app downloads the new disk image when the user asks for it.
When the installer cannot run here, the 'manual' state sends the user to the
download page; `reason` says why.

Only one ADF process per user checks and downloads. The others follow its state
through shared settings, including while an update is still being downloaded.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time

from PySide6.QtCore import QLockFile, QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import (QNetworkAccessManager, QNetworkInformation, QNetworkProxyFactory,
                               QNetworkReply, QNetworkRequest)

from . import __version__

RELEASES = 'https://github.com/Keilkim/ADF/releases'
CHECK_DELAY = 5_000               # soon after start, so a new version is offered right away
RECONNECT_DELAY = 5_000           # let a new connection settle before using it
RECHECK = 60*60*1000              # while ADF stays open; also on return after a longer pause
RETRY = 30*60*1000                # offline, behind a login page or GitHub unreachable
LATER = 60*60*1000                # the release is still being assembled, or the disk is full
OWNER_RETRY = 2_000              # share state and user requests; take over when the owner closes
HASH_CHUNK = 8 << 20
SUMS_LIMIT = 256 << 10
SPACE_MARGIN = 512 << 20          # left free beside a download: the installer and Windows need room too
MISMATCHES = 2                    # downloads of one published file that failed its digest before giving up
INSTALLER_START = 15              # seconds for the installer's setup program to start and write its log
KINDS = ('patch', 'setup', 'dmg', 'manual')
_NUMBER = re.compile(r'(\d+)\.(\d+)\.(\d+)')
_ASSET = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')
_STAGED = re.compile(r'(?:ADF-(?:Update-\d+\.\d+\.\d+-to-|Setup-)?(\d+\.\d+\.\d+)(?:-macOS)?\.(?:exe|dmg)(?:\.part)?'
                     r'|install-(\d+\.\d+\.\d+)\.log)')


def parse_version(text):
    match = _NUMBER.fullmatch(text) if isinstance(text, str) else None
    return tuple(map(int, match.groups())) if match else None


def is_newer(candidate, current):
    candidate, current = parse_version(candidate), parse_version(current)
    return bool(candidate and current and candidate > current)


def tag_version(location, releases=RELEASES):
    """The version in GitHub's redirect from releases/latest to releases/tag/vX.Y.Z."""
    url, base = QUrl(location), QUrl(releases.rstrip('/') + '/tag/')
    if (url.scheme(), url.host(), url.port()) != (base.scheme(), base.host(), base.port()):
        return None
    path = url.path()
    if not path.startswith(base.path() + 'v'):
        return None
    version = path[len(base.path())+1:]
    return version if parse_version(version) else None


def parse_sums(text):
    sums = {}
    for line in text.lstrip('﻿').splitlines():
        digest, separator, name = line.strip().partition('  ')
        if separator and re.fullmatch(r'[0-9a-f]{64}', digest) and _ASSET.fullmatch(name):
            sums[name] = digest
    return sums


def sums_name(version, platform=sys.platform):
    return f'SHA256SUMS-{version}-macOS.txt' if platform == 'darwin' else f'SHA256SUMS-{version}.txt'


def staged_version(name):
    """The version a downloaded installer, partial download or install log belongs to."""
    match = _STAGED.fullmatch(name)
    return (match.group(1) or match.group(2)) if match else None


@dataclass(frozen=True)
class Package:
    version: str
    name: str
    sha256: str
    kind: str

    def valid(self):
        return (parse_version(self.version) is not None and self.kind in KINDS[:3]
                and bool(_ASSET.fullmatch(self.name)) and bool(re.fullmatch(r'[0-9a-f]{64}', self.sha256)))

    def url(self, releases=RELEASES):
        return f'{releases.rstrip("/")}/download/v{self.version}/{self.name}'


def choose_package(current, latest, sums, platform=sys.platform, patch=True):
    """The smallest published installer that updates this version, if any."""
    if platform == 'darwin':
        candidates = [('dmg', f'ADF-{latest}-macOS.dmg')]
    else:
        candidates = [('patch', f'ADF-Update-{current}-to-{latest}.exe')] if patch else []
        candidates.append(('setup', f'ADF-Setup-{latest}.exe'))
    for kind, name in candidates:
        if name in sums:
            return Package(latest, name, sums[name], kind)
    return None


def installer_arguments(package, executable, document=None, log=None):
    """Show progress only. Installing ADF already required reading the notice."""
    arguments = ['/SILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-',
                 f'/ADFACKNOTICE={package.version}', f'/ADFRELAUNCH={executable}']
    if document:
        arguments.append(f'/ADFOPEN={document}')
    if log:
        arguments.append(f'/LOG={log}')
    return arguments


def file_sha256(path):
    with open(path, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def smart_app_control_blocks_updates(platform=sys.platform):
    """Smart App Control in enforce mode stops programs that are neither signed nor widely known.

    ADF's installers are not code-signed yet, so Windows would stop them after ADF
    has closed. Such PCs get the download page instead. Once releases are signed,
    return False here.
    """
    if platform != 'win32':
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\CI\Policy') as key:
            state, _ = winreg.QueryValueEx(key, 'VerifiedAndReputablePolicyState')
    except (ImportError, OSError):
        return False
    return state == 1  # 0 off, 1 on, 2 evaluation


class _Transfer:
    def __init__(self, file, hasher, offset):
        self.file, self.hasher, self.offset = file, hasher, offset
        self.checked = self.rejected = self.failed = False


class UpdateService(QObject):
    """Check, download and stage updates for the current user."""
    changed = Signal()
    notify = Signal()
    found = Signal()                      # a check found a newer release that this PC can install

    def __init__(self, settings, folder, current=__version__, platform=sys.platform,
                 releases=RELEASES, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.folder = Path(folder)
        self.current = current
        self.platform = platform
        self.releases = releases.rstrip('/')
        self.state = 'idle'
        self.package = None
        self.reason = None                # why the state is 'manual': failed, blocked, security or mismatch
        self.percent = 0
        self.requested = False            # the user asked for this download
        self.download_pending = False     # another process is accepting that request
        self.checked_at = None            # wall-clock time of the last check; timers stop while the PC sleeps
        self.lock = None
        self.network = None
        self.reply = None
        self.busy = False
        self.pending = False
        self.paused = False
        self.closed = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.check)
        self.owner_timer = QTimer(self)
        self.owner_timer.setInterval(OWNER_RETRY)
        self.owner_timer.timeout.connect(self._sync_owner)

    @property
    def enabled(self):
        return self.settings.value('updates/auto', True, type=bool)

    def set_enabled(self, enabled):
        self.settings.setValue('updates/auto', bool(enabled))
        if not enabled:
            self.stop()
        self.start()

    def start(self):
        if self.closed or self.paused:
            return
        self.owner_timer.start()
        if not self.enabled:
            return
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        owned = self.lock is not None and self.lock.isLocked()
        if not self._own():
            if not self._load_shared():
                self._load_ready(announce=False)
            return
        if not owned:
            # A former owner's unfinished download is checked again by the new
            # owner; a copied 'downloading' state must not suppress that check.
            self.package, self.reason, self.percent = None, None, 0
            self._set('idle')
        self._review_attempt()
        self._clean()
        self._load_ready(announce=True)
        self._publish()
        if self.network is None:
            self.network = QNetworkAccessManager(self)
            # Corporate networks often configure a proxy or PAC file for all apps.
            QNetworkProxyFactory.setUseSystemConfiguration(True)
            if QNetworkInformation.loadBackendByFeatures(QNetworkInformation.Feature.Reachability):
                QNetworkInformation.instance().reachabilityChanged.connect(self._reachability)
        if not self.busy:
            self.timer.start(CHECK_DELAY)

    def stop(self):
        self.timer.stop()
        self.owner_timer.stop()
        if self.reply is not None:
            self.reply.abort()
        if self.lock is not None:
            self.lock.unlock()
            self.lock = None

    def shutdown(self):
        self.closed = True
        self.stop()

    def pause(self):
        """Leave the staged package alone while ADF closes to install it."""
        self.paused = True
        self.timer.stop()
        self.owner_timer.stop()
        if self.reply is not None:
            self.reply.abort()  # A newer release found now must not replace the package being installed.

    def resume(self):
        if self.paused:
            self.paused = False
            self.start()

    def check(self):
        if not self.enabled or self.closed or self.paused or self.network is None:
            return
        if self.lock is None or not self.lock.isLocked():
            return
        if self.busy:
            return self.timer.start(RETRY)
        self.busy = True
        self.checked_at = time.time()
        request = self._request(self.releases + '/latest')
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        reply = self.reply = self.network.head(request)
        reply.finished.connect(lambda: self._checked(reply))

    def check_if_stale(self):
        """Check now when the last check is older than RECHECK, as after the PC wakes."""
        if (self.checked_at is None or self.busy or self.closed or self.paused
                or time.time() - self.checked_at < RECHECK/1000):
            return
        self.check()

    def download(self):
        package = self.package
        if package is None or package.kind == 'manual' or self.busy or self.closed or self.paused:
            return
        if not self._own():
            # The checking process owns the files too; ask it instead of writing
            # the same partial download from a second process.
            self.settings.setValue('updates/download_requested', json.dumps(asdict(package)))
            self.settings.sync()
            self.download_pending = True
            return
        if self.network is None:
            self.start()
        if self.network is None:
            return
        self.download_pending = False
        self.busy = True
        for path in self.folder.glob('ADF-*'):
            if path.name not in (package.name, package.name + '.part'):
                self._remove(path)
        self.percent = 0
        self._set('downloading')
        part = self.folder/(package.name + '.part')
        hasher = hashlib.sha256()
        try:
            stream = part.open('rb') if part.is_file() and part.stat().st_size else None
        except OSError:
            stream = None
        if stream is None:
            return self._get(package, part, hasher, 0)

        def step():
            # Resume after rehashing what is already on disk, a slice per event loop turn.
            if self.closed:
                return stream.close()
            chunk = stream.read(HASH_CHUNK)
            if chunk:
                hasher.update(chunk)
                return QTimer.singleShot(0, step)
            offset = stream.tell()
            stream.close()
            self._get(package, part, hasher, offset)
        step()

    def staged(self, package=None):
        return self.folder/(package or self.package).name

    def verify_staged(self, package, done):
        """Hash the staged installer again right before running it, then call done(valid).

        A full installer is over a gigabyte, so a worker thread hashes it while the
        window keeps painting. done runs on the GUI thread.
        """
        result = []

        def work():
            try:
                result.append(file_sha256(self.staged(package)) == package.sha256)
            except OSError:
                result.append(False)

        worker = threading.Thread(target=work, name='ADF update check', daemon=True)
        worker.start()

        def finish():
            if worker.is_alive():
                return QTimer.singleShot(40, finish)
            valid = bool(result and result[0])
            if not valid:
                self._remove(self.staged(package))
                self.settings.remove('updates/ready')
                if self.package == package:
                    self.package = None
                    self._set('idle')
                self._retry(RECONNECT_DELAY)
            done(valid)
        QTimer.singleShot(40, finish)

    def give_up(self, package, reason):
        """The installer did not run on this PC; offer the download page for its version."""
        self.settings.setValue('updates/failed', package.version)
        self.clear_attempt()
        self.settings.remove('updates/ready')
        self._remove(self.staged(package))
        self._manual(package.version, reason, announce=False)

    def mark_attempt(self, package):
        self.settings.setValue('updates/attempt', json.dumps({'version': package.version, 'kind': package.kind}))
        self.settings.sync()

    def clear_attempt(self):
        self.settings.remove('updates/attempt')
        self.settings.sync()

    def installer_log(self, package):
        """A log path for the next installer run, with any earlier log removed.

        The setup program that the installer unpacks writes this log as it starts,
        so the file proves that Windows let it run.
        """
        path = self.folder/f'install-{package.version}.log'
        self._remove(path)
        return path

    @property
    def owner(self):
        """True in the one XDF process that checks and downloads for this user."""
        return self.lock is not None and self.lock.isLocked()

    def _own(self):
        if self.lock is not None and self.lock.isLocked():
            return True
        self.lock = QLockFile(str(self.folder/'update.lock'))
        # Only a lock whose process has ended is stale, however long ADF stays open.
        self.lock.setStaleLockTime(0)
        if self.lock.tryLock(0):
            return True
        self.lock = None
        return False

    def _sync_owner(self):
        """Keep windows and the background agent current without duplicate requests."""
        self.settings.sync()
        if self.closed or self.paused:
            return
        if not self.enabled:
            if self.lock is not None or self.busy:
                self.stop()
                self.owner_timer.start()
            return
        if self.lock is None:
            self.start()
            return
        if self.state == 'ready' and not self.staged().is_file():
            # A window discarded a damaged staged file after verifying it.
            self.package, self.reason = None, None
            self._set('idle')
            self._retry(RECONNECT_DELAY)
        requested = self._stored('updates/download_requested')
        if requested is not None and self.package is not None:
            self.settings.remove('updates/download_requested')
            self.settings.sync()
            if requested == asdict(self.package) and self.state == 'available':
                self.requested = True
                self.download()

    def _publish(self):
        if self.lock is None or not self.lock.isLocked():
            return
        self.settings.setValue('updates/status', json.dumps({
            'state': self.state, 'package': asdict(self.package) if self.package else None,
            'reason': self.reason, 'percent': self.percent,
        }))
        self.settings.sync()

    def _load_shared(self):
        stored = self._stored('updates/status')
        if stored is None:
            return False
        state = stored.get('state')
        if state not in ('idle', 'available', 'downloading', 'ready', 'manual'):
            return False
        try:
            package = Package(**stored['package']) if stored.get('package') is not None else None
        except (TypeError, KeyError):
            return False
        if state != 'idle':
            if package is None or not is_newer(package.version, self.current):
                return False
            if state == 'manual':
                if package.kind != 'manual' or package.name or package.sha256:
                    return False
            elif not package.valid():
                return False
            if state == 'ready' and not self.staged(package).is_file():
                return False
        percent = stored.get('percent', 0)
        if not isinstance(percent, int) or not 0 <= percent <= 100:
            return False
        reason = stored.get('reason')
        if state != 'available' or package != self.package:
            self.download_pending = False
        if (self.state, self.package, self.reason, self.percent) != (state, package, reason, percent):
            self.package, self.reason, self.percent = package, reason, percent
            self._set(state)
        return True

    def _stored(self, key):
        self.settings.sync()
        try:
            value = json.loads(str(self.settings.value(key, '') or 'null'))
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def _review_attempt(self):
        """An installer that ran without changing the version failed; do not repeat it."""
        attempt = self._stored('updates/attempt')
        if attempt is None:
            return
        self.clear_attempt()
        version = attempt.get('version')
        if not is_newer(version, self.current):
            return
        ready = self._stored('updates/ready')
        if ready is not None:
            self._remove(self.folder/str(ready.get('name', '')))
            self.settings.remove('updates/ready')
        # A patch falls back to the full installer; a failed full installer is left to the user.
        self.settings.setValue('updates/no_patch' if attempt.get('kind') == 'patch' else 'updates/failed', version)

    def _clean(self):
        for path in self.folder.iterdir():
            version = staged_version(path.name)
            if version and not is_newer(version, self.current):
                self._remove(path)

    def _load_ready(self, announce):
        stored = self._stored('updates/ready')
        try:
            package = Package(**stored) if stored else None
        except TypeError:
            package = None
        if (package is not None and package.valid() and is_newer(package.version, self.current)
                and (self.folder/package.name).is_file()):
            if smart_app_control_blocks_updates(self.platform):
                if self.lock is not None:
                    # Windows would stop this installer; do not keep a gigabyte for nothing.
                    self.settings.remove('updates/ready')
                    self._remove(self.folder/package.name)
                self._manual(package.version, 'blocked', announce)
            elif self.state != 'ready' or self.package != package:
                self.package, self.reason = package, None
                self._set('ready', announce)
        elif self.state == 'ready' and self.lock is None:
            # Another window installed or discarded the staged update.
            self.package = None
            self._set('idle')

    def _checked(self, reply):
        self.reply = None
        reply.deleteLater()
        self.busy = False
        if self.closed or self.paused:
            return
        location = reply.header(QNetworkRequest.KnownHeaders.LocationHeader)
        version = None
        if isinstance(location, QUrl) and location.isValid():
            version = tag_version(reply.url().resolved(location).toString(), self.releases)
        if version is None:
            # Offline, a login page, a proxy error or no published release.
            return self._retry()
        self.pending = False
        if self.package is not None and is_newer(self.package.version, version):
            self._withdrawn(version)
        if not is_newer(version, self.current):
            return self.timer.start(RECHECK)
        # After failed digests, keep reading SHA256SUMS: a corrected upload changes it.
        if (self.package is not None and self.package.version == version and self.state != 'idle'
                and self.reason != 'mismatch'):
            return self.timer.start(RECHECK)
        # Smart App Control first: it is the likelier reason an earlier installer failed.
        if smart_app_control_blocks_updates(self.platform):
            self._manual(version, 'blocked')
            return self.timer.start(RECHECK)
        if self.settings.value('updates/failed', '') == version:
            self._manual(version, 'failed')
            return self.timer.start(RECHECK)
        self.busy = True
        reply = self.reply = self.network.get(self._request(f'{self.releases}/download/v{version}/{sums_name(version, self.platform)}'))
        reply.finished.connect(lambda: self._sums(reply, version))

    def _sums(self, reply, version):
        self.reply = None
        reply.deleteLater()
        self.busy = False
        if self.closed or self.paused:
            return
        data = bytes(reply.read(SUMS_LIMIT)) if reply.error() == QNetworkReply.NetworkError.NoError else b''
        if not data:
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            return self._retry(LATER if status == 404 else RETRY)
        patch = self.settings.value('updates/no_patch', '') != version
        package = choose_package(self.current, version, parse_sums(data.decode('utf-8', 'replace')), self.platform, patch)
        if package is None:
            return self._retry(LATER)
        self.timer.start(RECHECK)
        if self._mismatches(package) >= MISMATCHES:
            return self._manual(version, 'mismatch')
        self.package, self.reason = package, None
        self.found.emit()
        if self._stored('updates/ready') == asdict(package) and self.staged().is_file():
            return self._set('ready', announce=True)
        # A disk image must be installed by hand. A full installer waits on metered networks.
        if package.kind == 'dmg' or (package.kind == 'setup' and self._metered()):
            return self._set('available', announce=True)
        self.download()

    def _withdrawn(self, latest):
        """GitHub's latest release moved back below the staged one, which was withdrawn."""
        try:
            paths = list(self.folder.iterdir())
        except OSError:
            paths = []
        for path in paths:
            version = staged_version(path.name)
            if version and is_newer(version, latest):
                self._remove(path)
        ready = self._stored('updates/ready')
        if ready is not None and is_newer(ready.get('version'), latest):
            self.settings.remove('updates/ready')
        self.package, self.reason = None, None
        self._set('idle')

    def _manual(self, version, reason, announce=True):
        """ADF cannot install this version itself; the button opens its download page."""
        package = Package(version, '', '', 'manual')
        changed = self.state != 'manual' or self.package != package or self.reason != reason
        self.package, self.reason = package, reason
        self._set('manual', announce and changed)

    def _mismatches(self, package):
        """How often this exact published file arrived with a different digest."""
        stored = self._stored('updates/mismatch') or {}
        count = stored.get('count')
        same = all(stored.get(key) == getattr(package, key) for key in ('version', 'name', 'sha256'))
        return count if same and isinstance(count, int) else 0

    def _get(self, package, part, hasher, offset):
        try:
            file = part.open('ab' if offset else 'wb')
        except OSError:
            self.busy = False
            self._set(self._waiting())
            return self._retry(LATER)
        transfer = _Transfer(file, hasher, offset)
        request = self._request(package.url(self.releases))
        if offset:
            request.setRawHeader(b'Range', b'bytes=%d-' % offset)
        reply = self.reply = self.network.get(request)
        reply.readyRead.connect(lambda: self._receive(reply, transfer))
        reply.downloadProgress.connect(lambda received, total: self._progress(transfer, received, total))
        reply.finished.connect(lambda: self._downloaded(reply, package, part, transfer))

    def _receive(self, reply, transfer):
        if not transfer.checked:
            transfer.checked = True
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if status not in (200, 206):
                transfer.rejected = True
                return reply.abort()
            if transfer.offset and status == 200:
                # The server ignored the range and sends the whole file again.
                transfer.file.seek(0)
                transfer.file.truncate()
                transfer.hasher = hashlib.sha256()
                transfer.offset = 0
            if not self._room_for(reply.header(QNetworkRequest.KnownHeaders.ContentLengthHeader)):
                transfer.failed = True
                return reply.abort()
        data = bytes(reply.readAll())
        try:
            transfer.file.write(data)
        except OSError:
            transfer.failed = True
            return reply.abort()
        transfer.hasher.update(data)

    def _progress(self, transfer, received, total):
        if total > 0:
            percent = min(99, int(100*(transfer.offset+received)/(transfer.offset+total)))
            if percent != self.percent:
                self.percent = percent
                self._publish()
                self.changed.emit()

    def _downloaded(self, reply, package, part, transfer):
        self.busy = False
        self.reply = None
        reply.deleteLater()
        try:
            transfer.file.close()
        except OSError:
            transfer.failed = True  # The last buffered bytes did not fit on the disk.
        if transfer.rejected or transfer.failed:
            self._remove(part)
        if self.closed:
            return
        if transfer.failed:
            # A full disk rarely frees up within minutes.
            self._set(self._waiting())
            return self._retry(LATER)
        if reply.error() != QNetworkReply.NetworkError.NoError or transfer.rejected:
            # Keep a partial download; the next attempt continues from it.
            self._set(self._waiting())
            return self._retry()
        if transfer.hasher.hexdigest() != package.sha256:
            self._remove(part)
            count = self._mismatches(package)+1
            self.settings.setValue('updates/mismatch', json.dumps(dict(asdict(package), count=count)))
            if count >= MISMATCHES:
                # Something between GitHub and this PC changes the file; downloading again will not help.
                return self._manual(package.version, 'mismatch')
            self._set(self._waiting())
            return self._retry(LATER)
        try:
            os.replace(part, self.folder/package.name)
        except OSError:
            self._set(self._waiting())
            return self._retry()
        self.settings.remove('updates/mismatch')
        self.settings.setValue('updates/ready', json.dumps(asdict(package)))
        self.settings.sync()
        # Also after a click on '새 버전 받기': installing waits for the next click.
        self.requested = False
        self._set('ready', announce=True)

    def _room_for(self, length):
        """Whether a download of this many bytes still leaves a margin on the disk."""
        if not isinstance(length, int) or length <= 0:
            return True  # Unknown size: a full disk shows up as a failed write instead.
        try:
            return shutil.disk_usage(self.folder).free >= length+SPACE_MARGIN
        except OSError:
            return True

    def _waiting(self):
        """The state after an unfinished download: ask again only if the user had to ask."""
        package = self.package
        if package is not None and (package.kind == 'dmg' or self.requested or (package.kind == 'setup' and self._metered())):
            return 'available'
        return 'idle'

    def _metered(self):
        info = QNetworkInformation.instance()
        return bool(info is not None and info.supports(QNetworkInformation.Feature.Metered) and info.isMetered())

    def _reachability(self, reachability):
        if (reachability == QNetworkInformation.Reachability.Online and self.pending
                and not self.busy and not self.paused):
            self.timer.start(RECONNECT_DELAY)

    def _retry(self, delay=RETRY):
        self.pending = True
        self.timer.start(delay)

    def _request(self, url):
        request = QNetworkRequest(QUrl(url))
        request.setHeader(QNetworkRequest.KnownHeaders.UserAgentHeader, f'ADF/{self.current}')
        # Abort only when nothing arrives for this long, so slow links still finish.
        request.setTransferTimeout(60_000)
        return request

    def _set(self, state, announce=False):
        self.state = state
        self._publish()
        self.changed.emit()
        if announce:
            self.notify.emit()

    @staticmethod
    def _remove(path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _windows_api():
    import ctypes
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback, wintypes.LPARAM]
    user.EnumWindows.restype = wintypes.BOOL
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.IsWindowVisible.restype = wintypes.BOOL
    user.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowThreadProcessId.restype = wintypes.DWORD
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user.PostMessageW.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    return ctypes, wintypes, user, kernel, callback


def other_windows(executable):
    """Main windows of other processes started from this ADF executable, by process ID.

    Dialogs are owned windows and are skipped: closing the main window lets it
    ask about unsaved changes, and Qt ignores the request while a dialog is modal.
    """
    ctypes, wintypes, user, kernel, callback = _windows_api()
    target = os.path.normcase(os.path.abspath(executable))
    images, found = {}, {}

    def image(pid):
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            size = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            return buffer.value if kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)) else None
        finally:
            kernel.CloseHandle(handle)

    def visit(hwnd, _):
        if user.IsWindowVisible(hwnd) and not user.GetWindow(hwnd, 4):  # GW_OWNER
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pid = pid.value
            if pid != os.getpid():
                if pid not in images:
                    images[pid] = image(pid)
                if images[pid] and os.path.normcase(images[pid]) == target:
                    found.setdefault(pid, []).append(hwnd)
        return True

    user.EnumWindows(callback(visit), 0)
    return found


# Another XDF closing windows for an update leaves this mark first, so the
# windows it closes skip the "this tab or every tab" question (an answer of
# one tab would keep the window open and stall the update).
UPDATE_CLOSING_AGE = 150


def update_closing_mark():
    import tempfile
    return Path(tempfile.gettempdir())/'xdf-update-closing'


def closing_for_update():
    try:
        return time.time() - update_closing_mark().stat().st_mtime < UPDATE_CLOSING_AGE
    except OSError:
        return False


def close_windows(windows):
    try:
        update_closing_mark().write_text(str(os.getpid()), encoding='utf-8')
    except OSError:
        pass  # Windows that ask still close on 모든 탭 닫기.
    _, _, user, _, _ = _windows_api()
    for handles in windows.values():
        for hwnd in handles:
            user.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE


def running(pids):
    _, _, _, kernel, _ = _windows_api()
    alive = set()
    for pid in pids:
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if handle:
            try:
                if kernel.WaitForSingleObject(handle, 0) == 258:  # WAIT_TIMEOUT
                    alive.add(pid)
            finally:
                kernel.CloseHandle(handle)
    return alive
