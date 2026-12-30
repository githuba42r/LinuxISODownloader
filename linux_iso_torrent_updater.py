#!/usr/bin/env python3
"""
Linux ISO Torrent Updater for Transmission
Manages torrents for the latest CentOS, Debian, Ubuntu, and Arch Linux ISO images.
"""

import copy
import json
import logging
import os
import re
import sys
import time
import hashlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urljoin
import requests
from bs4 import BeautifulSoup
import transmission_rpc
from dotenv import load_dotenv

# For torrent info hash extraction
try:
    import bencodepy
    BENCODEPY_AVAILABLE = True
except ImportError:
    BENCODEPY_AVAILABLE = False

# Import version
try:
    from __version__ import __version__
except ImportError:
    __version__ = "unknown"

# Logger will be configured in main() after parsing command-line arguments
logger = None

def setup_logging(log_file: Optional[str] = None):
    """
    Setup logging with console output and optional file logging.
    
    Args:
        log_file: Optional path to log file. If None, only logs to console.
    """
    handlers = [logging.StreamHandler(sys.stdout)]
    
    if log_file:
        try:
            # Expand user path and create parent directory if needed
            log_path = Path(log_file).expanduser()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(log_path))
            print(f"Logging to file: {log_path}", file=sys.stderr)
        except (PermissionError, OSError) as e:
            print(f"Warning: Could not write to log file {log_file}: {e}", file=sys.stderr)
            print("Continuing with console-only logging", file=sys.stderr)
    
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=handlers,
        force=True  # Allow reconfiguration
    )
    
    return logging.getLogger(__name__)


class DistroTorrentFinder:
    """Base class for finding distribution torrent URLs."""
    
    def __init__(self, name: str):
        self.name = name
        
    def get_latest_torrent_url(self) -> Optional[str]:
        """Get the URL of the latest torrent file."""
        raise NotImplementedError


class LinuxTrackerFinder(DistroTorrentFinder):
    """Base for finders that scrape LinuxTracker.org search results.

    Results are listed newest first as
    <a class="torrent-name" href="/torrents/<infohash>/">Name</a>, and the
    .torrent file is served from /torrents/<infohash>/download/.
    """

    BASE = "https://linuxtracker.org"

    def __init__(self, name: str, query: str):
        super().__init__(name)
        self.base_url = f"{self.BASE}/torrents/?q={quote_plus(query)}"

    def matches(self, title: str) -> bool:
        """Return True if the lower-cased torrent name is the one we want."""
        raise NotImplementedError

    def find_matches(self) -> List[Tuple[str, str]]:
        """Return (title, download URL) for each matching result, in page order."""
        response = requests.get(self.base_url, timeout=30)
        if response.status_code != 200:
            logger.warning(f"Could not access LinuxTracker for {self.name} torrents")
            return []

        soup = BeautifulSoup(response.text, 'html.parser')
        found = []
        for link in soup.select('a.torrent-name[href]'):
            title = link.get_text(strip=True)
            href = str(link['href'])
            if self.matches(title.lower()) and href.startswith('/torrents/'):
                found.append((title, f"{self.BASE}{href.rstrip('/')}/download/"))
        return found

    def pick(self, matches: List[Tuple[str, str]]) -> Tuple[str, str]:
        """Choose among matches; by default the first (newest) result."""
        return matches[0]

    def get_latest_torrent_url(self) -> Optional[str]:
        try:
            matches = self.find_matches()
            if matches:
                title, torrent_url = self.pick(matches)
                logger.info(f"Found {self.name} torrent on LinuxTracker: {title}")
                return torrent_url
        except Exception as e:
            logger.error(f"Error finding {self.name} torrent: {e}")

        return None


class CentOSTorrentFinder(LinuxTrackerFinder):
    """Find latest CentOS Stream 9 x86_64 DVD torrent from LinuxTracker.org."""

    def __init__(self):
        super().__init__("CentOS", "centos stream 9")

    def matches(self, title: str) -> bool:
        return ('centos stream 9' in title.replace('-', ' ') and
                'x86_64' in title and 'dvd1' in title)


class DebianTorrentFinder(DistroTorrentFinder):
    """Find latest Debian torrent."""
    
    def __init__(self):
        super().__init__("Debian")
        self.base_url = "https://cdimage.debian.org/debian-cd/current/amd64/bt-dvd/"
        
    def get_latest_torrent_url(self) -> Optional[str]:
        try:
            response = requests.get(self.base_url, timeout=30)
            soup = BeautifulSoup(response.text, 'html.parser')
            
            # Find the first DVD torrent (debian-XX.X.X-amd64-DVD-1.iso.torrent)
            for link in soup.find_all('a', href=True):
                href = str(link['href'])
                if href.endswith('.torrent') and 'DVD-1' in href and 'amd64' in href:
                    torrent_url = urljoin(self.base_url, href)
                    logger.info(f"Found Debian torrent: {torrent_url}")
                    return torrent_url
                    
        except Exception as e:
            logger.error(f"Error finding Debian torrent: {e}")
        
        return None


class UbuntuTorrentFinder(DistroTorrentFinder):
    """Find latest Ubuntu LTS torrent."""
    
    def __init__(self):
        super().__init__("Ubuntu")
        self.base_url = "https://releases.ubuntu.com/"
        
    def get_latest_torrent_url(self) -> Optional[str]:
        try:
            # Try to find the latest LTS version
            response = requests.get(self.base_url, timeout=30)
            soup = BeautifulSoup(response.text, 'html.parser')
            
            # Look for LTS releases (e.g., 24.04, 22.04)
            lts_versions = []
            for link in soup.find_all('a', href=True):
                href = str(link['href'])
                if href.endswith('/') and any(char.isdigit() for char in href):
                    # Extract version number
                    version = href.strip('/')
                    if '.' in version:
                        lts_versions.append(version)
            
            # Sort to get latest (assuming higher version numbers are newer)
            lts_versions = sorted(lts_versions, reverse=True)
            
            for version in lts_versions:
                try:
                    version_url = urljoin(self.base_url, f"{version}/")
                    response = requests.get(version_url, timeout=30)
                    soup = BeautifulSoup(response.text, 'html.parser')
                    
                    # Find desktop torrent
                    for link in soup.find_all('a', href=True):
                        href = str(link['href'])
                        if href.endswith('.torrent') and 'desktop-amd64' in href:
                            torrent_url = urljoin(version_url, href)
                            logger.info(f"Found Ubuntu torrent: {torrent_url}")
                            return torrent_url
                except Exception:
                    continue
                    
        except Exception as e:
            logger.error(f"Error finding Ubuntu torrent: {e}")
        
        return None


class ArchTorrentFinder(DistroTorrentFinder):
    """Find latest Arch Linux torrent."""
    
    def __init__(self):
        super().__init__("Arch")
        self.base_url = "https://archlinux.org/releng/releases/"
        
    def get_latest_torrent_url(self) -> Optional[str]:
        try:
            response = requests.get(self.base_url, timeout=30)
            soup = BeautifulSoup(response.text, 'html.parser')
            
            # Find the latest release torrent link
            for link in soup.find_all('a', href=True):
                href = str(link['href'])
                if 'torrent' in href.lower() and 'magnet' not in href.lower():
                    # Construct full URL if relative
                    if not href.startswith('http'):
                        torrent_url = urljoin(self.base_url, href)
                    else:
                        torrent_url = href
                    logger.info(f"Found Arch torrent: {torrent_url}")
                    return torrent_url
            
            # Fallback: Try direct magnet2torrent approach or archlinux.org/download page
            download_page = "https://archlinux.org/download/"
            response = requests.get(download_page, timeout=30)
            soup = BeautifulSoup(response.text, 'html.parser')
            
            for link in soup.find_all('a', href=True):
                href = str(link['href'])
                if href.endswith('.torrent'):
                    torrent_url = href if href.startswith('http') else urljoin(download_page, href)
                    logger.info(f"Found Arch torrent: {torrent_url}")
                    return torrent_url
                    
        except Exception as e:
            logger.error(f"Error finding Arch torrent: {e}")
        
        return None


class RaspberryPiOSTorrentFinder(DistroTorrentFinder):
    """Find latest Raspberry Pi OS torrent."""
    
    def __init__(self):
        super().__init__("Raspberry Pi OS")
        self.base_url = "https://downloads.raspberrypi.com/raspios_arm64/images/"
        
    def get_latest_torrent_url(self) -> Optional[str]:
        try:
            # Get the list of available versions
            response = requests.get(self.base_url, timeout=30)
            soup = BeautifulSoup(response.text, 'html.parser')
            
            # Find all version directories (format: raspios_arm64-YYYY-MM-DD)
            versions = []
            for link in soup.find_all('a', href=True):
                href = str(link['href'])
                if href.startswith('raspios_arm64-') and href.endswith('/'):
                    versions.append(href.strip('/'))
            
            if not versions:
                logger.warning("No Raspberry Pi OS versions found")
                return None
            
            # Sort versions to get the latest (they're in YYYY-MM-DD format)
            latest_version = sorted(versions)[-1]
            version_url = urljoin(self.base_url, f"{latest_version}/")
            
            # Get the torrent from the version directory
            response = requests.get(version_url, timeout=30)
            soup = BeautifulSoup(response.text, 'html.parser')
            
            # Look for the standard arm64 torrent (not lite, not full)
            for link in soup.find_all('a', href=True):
                href = str(link['href'])
                if (href.endswith('.torrent') and 
                    'arm64' in href and 
                    'lite' not in href and 
                    'full' not in href):
                    torrent_url = urljoin(version_url, href)
                    logger.info(f"Found Raspberry Pi OS torrent: {torrent_url}")
                    return torrent_url
                    
        except Exception as e:
            logger.error(f"Error finding Raspberry Pi OS torrent: {e}")
        
        return None


class LinuxMintTorrentFinder(LinuxTrackerFinder):
    """Find latest Linux Mint Cinnamon 64-bit torrent from LinuxTracker.org."""

    def __init__(self):
        super().__init__("Linux Mint", "linuxmint")

    def matches(self, title: str) -> bool:
        return (('linuxmint' in title or 'linux mint' in title) and 'cinnamon' in title and
                ('64bit' in title or '64-bit' in title) and 'beta' not in title)


class FedoraTorrentFinder(DistroTorrentFinder):
    """Find latest Fedora Workstation torrent."""
    
    def __init__(self):
        super().__init__("Fedora")
        self.base_url = "https://torrent.fedoraproject.org/"
        
    def get_latest_torrent_url(self) -> Optional[str]:
        try:
            response = requests.get(self.base_url, timeout=30)
            if response.status_code != 200:
                logger.warning("Could not access Fedora torrent server")
                return None
            
            soup = BeautifulSoup(response.text, 'html.parser')
            
            # Find the latest Fedora Workstation Live x86_64 torrent
            # Look for links with 'Workstation' and 'x86_64' in the filename
            latest_version = None
            latest_url = None
            
            for link in soup.find_all('a', href=True):
                href = str(link['href'])
                
                if ('Fedora-Workstation-Live-x86_64' in href and 
                    href.endswith('.torrent')):
                    
                    # Extract version number (e.g., Fedora-Workstation-Live-x86_64-43.torrent)
                    try:
                        version = int(href.split('-')[-1].replace('.torrent', ''))
                        if latest_version is None or version > latest_version:
                            latest_version = version
                            latest_url = urljoin(self.base_url, href)
                    except ValueError:
                        continue
            
            if latest_url:
                logger.info(f"Found Fedora Workstation torrent: {latest_url}")
                return latest_url
                        
        except Exception as e:
            logger.error(f"Error finding Fedora torrent: {e}")
        
        return None


class PopOSTorrentFinder(LinuxTrackerFinder):
    """Find latest Pop!_OS AMD64/Intel torrent from LinuxTracker.org."""

    def __init__(self):
        super().__init__("Pop!_OS", "pop-os")

    def matches(self, title: str) -> bool:
        return (title.startswith('pop') and 'amd64' in title and
                'nvidia' not in title)


class RockyLinuxTorrentFinder(LinuxTrackerFinder):
    """Find latest Rocky Linux x86_64 DVD torrent from LinuxTracker.org."""

    def __init__(self):
        super().__init__("Rocky Linux", "rocky")

    def matches(self, title: str) -> bool:
        return 'rocky' in title and 'x86_64' in title and 'dvd' in title


class AlmaLinuxTorrentFinder(LinuxTrackerFinder):
    """Find latest AlmaLinux x86_64 DVD torrent from LinuxTracker.org."""

    def __init__(self):
        super().__init__("AlmaLinux", "almalinux")

    def matches(self, title: str) -> bool:
        return ('almalinux' in title and 'x86_64' in title and 'dvd' in title and
                'x86_64_v2' not in title and 'beta' not in title)


class ManjaroTorrentFinder(LinuxTrackerFinder):
    """Find latest Manjaro KDE torrent from LinuxTracker.org."""

    def __init__(self):
        super().__init__("Manjaro", "manjaro kde")

    def matches(self, title: str) -> bool:
        return ('manjaro' in title and 'kde' in title and
                'minimal' not in title and 'rc' not in title)


class ElementaryOSTorrentFinder(LinuxTrackerFinder):
    """Find latest elementary OS torrent from LinuxTracker.org."""

    def __init__(self):
        super().__init__("elementary OS", "elementary")

    def matches(self, title: str) -> bool:
        return ('elementary' in title and 'beta' not in title and
                'arm64' not in title)


class ZorinOSTorrentFinder(LinuxTrackerFinder):
    """Find latest Zorin OS Core torrent from LinuxTracker.org."""

    def __init__(self):
        super().__init__("Zorin OS", "zorin")

    def matches(self, title: str) -> bool:
        return 'zorin' in title and 'core' in title and '64' in title


class EndeavourOSTorrentFinder(LinuxTrackerFinder):
    """Find latest EndeavourOS torrent from LinuxTracker.org."""

    def __init__(self):
        super().__init__("EndeavourOS", "endeavouros")

    def matches(self, title: str) -> bool:
        return 'endeavour' in title


# Distros defined as data rather than code. Each entry's "source" is one of:
#   linuxtracker: search LinuxTracker.org for `query`; the first (newest) result
#                 whose lower-cased name contains every `include` term and none
#                 of the `exclude` terms wins.
#   index:        fetch the page at `url` and take the highest-versioned link
#                 whose href matches the regex `pattern`.
#   url:          a fixed .torrent URL (e.g. a rolling "current" torrent).
# `pick` (linuxtracker only): "newest" (default, first result) or "highest"
# (highest version in the name).
# `patterns` are the lower-cased substrings used to recognise the distro's
# torrent in Transmission. `name`, `logo` and `color` are for the web UI.
# Operators can add to, override or disable (`"enabled": false`) entries without
# rebuilding the image via CUSTOM_DISTROS (JSON) or CUSTOM_DISTROS_FILE
# (default /config/distros.json, then ~/.config/linux-iso-updater/distros.json).
BUILTIN_DISTROS = {
    'kali': {
        'name': 'Kali Linux', 'source': 'index',
        'url': 'https://cdimage.kali.org/current/',
        'pattern': r'kali-linux-[\d.]+-installer-amd64\.iso\.torrent',
        'patterns': ['kali-linux'],
        'logo': 'https://cdn.simpleicons.org/kalilinux/557C94', 'color': '#557C94',
    },
    'opensuse': {
        'name': 'openSUSE Tumbleweed', 'source': 'url',
        'url': 'https://download.opensuse.org/tumbleweed/iso/openSUSE-Tumbleweed-DVD-x86_64-Current.iso.torrent',
        'patterns': ['opensuse'],
        'logo': 'https://cdn.simpleicons.org/opensuse/73BA25', 'color': '#73BA25',
    },
    'tails': {
        'name': 'Tails', 'source': 'linuxtracker', 'query': 'tails-amd64',
        'include': ['tails-amd64', '.iso'], 'patterns': ['tails'],
        'logo': 'https://cdn.simpleicons.org/tails/56347C', 'color': '#56347C',
    },
    'proxmox': {
        'name': 'Proxmox VE', 'source': 'linuxtracker', 'query': 'proxmox-ve',
        'include': ['proxmox-ve', '.iso'], 'exclude': ['arm64'], 'patterns': ['proxmox-ve'],
        'logo': 'https://cdn.simpleicons.org/proxmox/E57000', 'color': '#E57000',
    },
    'alpine': {
        'name': 'Alpine Linux', 'source': 'linuxtracker', 'query': 'alpine-standard',
        'include': ['alpine-standard', 'x86_64', '.iso'], 'patterns': ['alpine-standard'],
        'logo': 'https://cdn.simpleicons.org/alpinelinux/0D597F', 'color': '#0D597F',
    },
    'cachyos': {
        'name': 'CachyOS', 'source': 'linuxtracker', 'query': 'cachyos-desktop',
        'include': ['cachyos-desktop', '.iso'], 'patterns': ['cachyos'],
        'logo': 'https://cdn.simpleicons.org/cachyos/52B788', 'color': '#52B788',
    },
    'garuda': {
        'name': 'Garuda Linux', 'source': 'linuxtracker', 'query': 'garuda-dr460nized',
        'include': ['garuda-dr460nized-linux-garuda'], 'exclude': ['gaming'], 'patterns': ['garuda'],
        'logo': 'https://cdn.simpleicons.org/garudalinux/5E3AA8', 'color': '#5E3AA8',
    },
    'truenas': {
        'name': 'TrueNAS', 'source': 'linuxtracker', 'query': 'truenas',
        'include': ['truenas', '.iso'], 'exclude': ['beta', 'rc'], 'patterns': ['truenas'],
        'logo': 'https://cdn.simpleicons.org/truenas/0095D5', 'color': '#0095D5',
    },
    'gentoo': {
        'name': 'Gentoo', 'source': 'linuxtracker', 'query': 'gentoo',
        'include': ['gentoo', 'amd64'], 'patterns': ['gentoo'],
        'logo': 'https://cdn.simpleicons.org/gentoo/54487A', 'color': '#54487A',
    },
    'nobara': {
        'name': 'Nobara', 'source': 'linuxtracker', 'query': 'nobara',
        'include': ['nobara', 'kde'], 'exclude': ['-nv-'], 'patterns': ['nobara'],
        'logo': 'https://cdn.simpleicons.org/fedora/51A2DA', 'color': '#4F5D95',
    },
}


def _natural_key(text: str):
    """Sort key that orders embedded numbers numerically (2026.10 > 2026.9)."""
    return [int(t) if t.isdigit() else t for t in re.findall(r'\d+|\D+', text)]


class ConfigurableTorrentFinder(LinuxTrackerFinder):
    """Finder driven by a distro definition dict (see BUILTIN_DISTROS)."""

    def __init__(self, key: str, spec: Dict):
        self.spec = spec
        self.source = spec.get('source', 'linuxtracker')
        super().__init__(spec.get('name', key), spec.get('query', key))
        self.include = [t.lower() for t in spec.get('include', [])]
        self.exclude = [t.lower() for t in spec.get('exclude', [])]

    def matches(self, title: str) -> bool:
        return (all(t in title for t in self.include) and
                not any(t in title for t in self.exclude))

    def pick(self, matches: List[Tuple[str, str]]) -> Tuple[str, str]:
        # "highest" suits results that aren't listed newest-first (e.g. NixOS)
        if self.spec.get('pick') == 'highest':
            return max(matches, key=lambda m: _natural_key(m[0].lower()))
        return matches[0]

    def get_latest_torrent_url(self) -> Optional[str]:
        if self.source == 'url':
            return self.spec.get('url')
        if self.source == 'index':
            return self._find_in_index()
        return super().get_latest_torrent_url()

    def _find_in_index(self) -> Optional[str]:
        try:
            page_url = self.spec['url']
            response = requests.get(page_url, timeout=30)
            if response.status_code != 200:
                logger.warning(f"Could not access {page_url} for {self.name} torrents")
                return None
            pattern = re.compile(self.spec['pattern'])
            soup = BeautifulSoup(response.text, 'html.parser')
            hrefs = [str(a['href']) for a in soup.find_all('a', href=True)
                     if pattern.fullmatch(str(a['href']).rsplit('/', 1)[-1])]
            if hrefs:
                best = max(hrefs, key=_natural_key)
                logger.info(f"Found {self.name} torrent: {best}")
                return urljoin(page_url, best)
        except Exception as e:
            logger.error(f"Error finding {self.name} torrent: {e}")
        return None


def load_distro_definitions() -> Dict[str, Dict]:
    """Merge built-in distro definitions with operator-supplied overrides.

    Later sources win: built-ins, then the distros file, then CUSTOM_DISTROS.
    An entry with "enabled": false removes that distro. Entries for a built-in
    key are merged field-by-field, so e.g. {"alpine": {"include": [...]}} only
    changes the match terms.
    """
    defs = copy.deepcopy(BUILTIN_DISTROS)
    sources = []

    candidates = [os.getenv('CUSTOM_DISTROS_FILE'), '/config/distros.json',
                  os.path.expanduser('~/.config/linux-iso-updater/distros.json')]
    for path in candidates:
        if path and os.path.exists(path):
            try:
                with open(path, 'r') as f:
                    sources.append((path, json.load(f)))
                break
            except Exception as e:
                logger.warning(f"Failed to load distros file {path}: {e}")

    env_json = os.getenv('CUSTOM_DISTROS')
    if env_json:
        try:
            sources.append(('CUSTOM_DISTROS', json.loads(env_json)))
        except Exception as e:
            logger.warning(f"Failed to parse CUSTOM_DISTROS: {e}")

    for origin, custom in sources:
        if not isinstance(custom, dict):
            logger.warning(f"Ignoring {origin}: expected a JSON object keyed by distro id")
            continue
        for key, spec in custom.items():
            key = key.lower()
            if not isinstance(spec, dict):
                logger.warning(f"Ignoring distro '{key}' in {origin}: expected an object")
            elif spec.get('enabled') is False:
                defs[key] = {'disabled': True}
            else:
                merged = {**defs.get(key, {}), **spec}
                merged.pop('disabled', None)
                defs[key] = merged
                logger.info(f"Loaded distro definition '{key}' from {origin}")
    return defs


class TransmissionTorrentManager:
    """Manage torrents in Transmission."""
    
    def __init__(self, host: str, port: int, username: str, password: str, dry_run: bool = False):
        self.dry_run = dry_run
        if dry_run:
            logger.info("DRY-RUN MODE: No changes will be made to Transmission")
            self.client = None
        else:
            self.client = transmission_rpc.Client(
                host=host,
                port=port,
                username=username,
                password=password
            )
        self.distro_finders = {
            'centos': CentOSTorrentFinder(),
            'debian': DebianTorrentFinder(),
            'ubuntu': UbuntuTorrentFinder(),
            'arch': ArchTorrentFinder(),
            'raspberrypi': RaspberryPiOSTorrentFinder(),
            'linuxmint': LinuxMintTorrentFinder(),
            'fedora': FedoraTorrentFinder(),
            'popos': PopOSTorrentFinder(),
            'rocky': RockyLinuxTorrentFinder(),
            'alma': AlmaLinuxTorrentFinder(),
            'manjaro': ManjaroTorrentFinder(),
            'elementary': ElementaryOSTorrentFinder(),
            'zorin': ZorinOSTorrentFinder(),
            'endeavour': EndeavourOSTorrentFinder(),
        }
        # Data-driven distros (built-in extras plus operator config); these can
        # also override or disable the finders above.
        self.distro_defs: Dict[str, Dict] = {}
        self.extra_patterns: Dict[str, List[str]] = {}
        for key, spec in load_distro_definitions().items():
            if spec.get('disabled'):
                self.distro_finders.pop(key, None)
            elif 'source' in spec:
                self.distro_defs[key] = spec
                self.distro_finders[key] = ConfigurableTorrentFinder(key, spec)
                self.extra_patterns[key] = [p.lower() for p in spec.get('patterns', [key])]
            else:
                logger.warning(f"Distro '{key}' has no 'source'; ignoring")
        
    def get_torrent_hash(self, torrent_url: str) -> Optional[str]:
        """Download torrent file and compute its hash for identification."""
        try:
            response = requests.get(torrent_url, timeout=30)
            if response.status_code == 200:
                return hashlib.sha256(response.content).hexdigest()
        except Exception as e:
            logger.error(f"Error computing torrent hash for {torrent_url}: {e}")
        return None
    
    def get_torrent_info_hash(self, torrent_data: bytes) -> Optional[str]:
        """Extract info hash from torrent data."""
        if not BENCODEPY_AVAILABLE:
            # Fallback: if bencodepy is not available, we can't extract info hash
            logger.warning("bencodepy not available, cannot extract info hash for comparison")
            return None
            
        try:
            torrent_dict = bencodepy.decode(torrent_data)
            info = torrent_dict[b'info']
            info_encoded = bencodepy.encode(info)
            info_hash = hashlib.sha1(info_encoded).hexdigest()
            return info_hash
        except Exception as e:
            logger.error(f"Error extracting info hash from torrent: {e}")
            return None
    
    def find_existing_torrent(self, distro_name: str) -> Optional[transmission_rpc.Torrent]:
        """Find existing torrent for a distribution by name pattern."""
        if self.dry_run:
            logger.info(f"[DRY-RUN] Would search for existing {distro_name} torrent")
            return None
            
        try:
            torrents = self.client.get_torrents()
            name_patterns = {
                'centos': ['centos', 'CentOS'],
                'debian': ['debian'],
                'ubuntu': ['ubuntu'],
                'arch': ['arch', 'archlinux'],
                'raspberrypi': ['raspios', 'raspberry', 'raspberrypi'],
                'linuxmint': ['linuxmint', 'mint'],
                'fedora': ['fedora'],
                'popos': ['pop-os', 'pop_os', 'popos'],
                'rocky': ['rocky'],
                'alma': ['alma', 'almalinux'],
                'manjaro': ['manjaro'],
                'elementary': ['elementary'],
                'zorin': ['zorin'],
                'endeavour': ['endeavour', 'endeavouros'],
            }
            
            patterns = (self.extra_patterns.get(distro_name.lower()) or
                        name_patterns.get(distro_name.lower(), [distro_name]))
            
            for torrent in torrents:
                torrent_name_lower = torrent.name.lower()
                if any(pattern.lower() in torrent_name_lower for pattern in patterns):
                    logger.info(f"Found existing {distro_name} torrent: {torrent.name} (ID: {torrent.id})")
                    return torrent
                    
        except Exception as e:
            logger.error(f"Error finding existing torrent for {distro_name}: {e}")
        
        return None
    
    def update_torrent(self, distro_name: str):
        """Update torrent for a specific distribution."""
        logger.info(f"Checking {distro_name} torrent...")
        
        # Get the latest torrent URL
        finder = self.distro_finders.get(distro_name.lower())
        if not finder:
            logger.error(f"No finder configured for {distro_name}")
            return
        
        latest_url = finder.get_latest_torrent_url()
        if not latest_url:
            logger.warning(f"Could not find latest torrent for {distro_name}")
            return
        
        if self.dry_run:
            logger.info(f"[DRY-RUN] Found latest {distro_name} torrent URL: {latest_url}")
        
        # Check if we already have this torrent
        existing_torrent = self.find_existing_torrent(distro_name)
        
        # Download the new torrent file to check if it's different
        try:
            response = requests.get(latest_url, timeout=30)
            if response.status_code != 200:
                logger.error(f"Failed to download torrent from {latest_url}")
                return
            
            new_torrent_data = response.content
            new_hash = hashlib.sha256(new_torrent_data).hexdigest()
            
            if self.dry_run:
                logger.info(f"[DRY-RUN] Downloaded torrent (hash: {new_hash[:16]}...)")
            
            # If we have an existing torrent, check if it's the same
            if existing_torrent:
                if self.dry_run:
                    logger.info(f"[DRY-RUN] Existing {distro_name} torrent found: {existing_torrent.name}")
                    logger.info(f"[DRY-RUN] Would check if new torrent is different")
                    logger.info(f"[DRY-RUN] Actions that would be taken:")
                    logger.info(f"[DRY-RUN]   1. Compare info hashes")
                    logger.info(f"[DRY-RUN]   2. If different, remove old torrent: {existing_torrent.name} (ID: {existing_torrent.id})")
                    logger.info(f"[DRY-RUN]   3. Add new torrent from {latest_url}")
                    return
                
                logger.info(f"Existing {distro_name} torrent found, checking if update is needed...")
                
                # Extract info hash from new torrent and compare with existing
                new_info_hash = self.get_torrent_info_hash(new_torrent_data)
                
                if new_info_hash and hasattr(existing_torrent, 'hashString'):
                    existing_info_hash = existing_torrent.hashString
                    
                    if new_info_hash.lower() == existing_info_hash.lower():
                        logger.info(f"{distro_name} torrent is already up to date (same info hash)")
                        return
                    else:
                        logger.info(f"New version detected for {distro_name}")
                        logger.info(f"  Existing hash: {existing_info_hash}")
                        logger.info(f"  New hash:      {new_info_hash}")
                        logger.info(f"Removing old torrent and adding new one...")
                        self.client.remove_torrent(existing_torrent.id, delete_data=True)
                        self.client.add_torrent(new_torrent_data)
                        logger.info(f"Successfully updated {distro_name} torrent")
                        return
                
                # Fallback: if we can't compare hashes, use the old method
                logger.warning(f"Could not extract info hash for comparison, using fallback method")
                try:
                    new_torrent = self.client.add_torrent(new_torrent_data)
                    
                    # If we get here and it's a different torrent ID, remove the old one
                    if new_torrent.id != existing_torrent.id:
                        logger.info(f"New version detected for {distro_name}, removing old torrent...")
                        self.client.remove_torrent(existing_torrent.id, delete_data=True)
                        logger.info(f"Successfully updated {distro_name} torrent")
                    else:
                        logger.info(f"{distro_name} torrent is already up to date")
                        
                except transmission_rpc.error.TransmissionError as e:
                    if "duplicate" in str(e).lower():
                        logger.info(f"{distro_name} torrent is already up to date")
                    else:
                        raise
            else:
                # No existing torrent, just add it
                if self.dry_run:
                    logger.info(f"[DRY-RUN] No existing {distro_name} torrent found")
                    logger.info(f"[DRY-RUN] Would add new torrent from {latest_url}")
                    logger.info(f"[DRY-RUN] Torrent hash: {new_hash[:16]}...")
                    return
                
                logger.info(f"Adding new {distro_name} torrent...")
                self.client.add_torrent(new_torrent_data)
                logger.info(f"Successfully added {distro_name} torrent")
                
        except Exception as e:
            logger.error(f"Error updating {distro_name} torrent: {e}")
    
    def update_all_torrents(self):
        """Update all distribution torrents."""
        logger.info("Starting torrent update check...")
        
        for distro_name in self.distro_finders.keys():
            try:
                self.update_torrent(distro_name)
                time.sleep(2)  # Be nice to the servers
            except Exception as e:
                logger.error(f"Failed to update {distro_name}: {e}")
                continue
        
        logger.info("Torrent update check completed")


def load_dotenv_files():
    """
    Load environment variables from .env files in priority order.
    
    Priority (highest to lowest):
    1. .env.local (local overrides, never commit)
    2. .env.development (development settings)
    3. .env (default/production settings)
    
    Each file overrides the previous one.
    """
    # Determine the base directory (where the script is located)
    script_dir = Path(__file__).parent.resolve()
    
    # List of env files to load in order (lowest to highest priority)
    env_files = [
        script_dir / '.env',
        script_dir / '.env.development',
        script_dir / '.env.local',
    ]
    
    loaded_files = []
    for env_file in env_files:
        if env_file.exists():
            load_dotenv(env_file, override=True)
            loaded_files.append(str(env_file))
            if logger:
                logger.debug(f"Loaded environment from: {env_file}")
    
    if loaded_files and logger:
        logger.info(f"Loaded {len(loaded_files)} .env file(s): {', '.join([Path(f).name for f in loaded_files])}")
    
    return loaded_files


def load_config() -> Dict:
    """Load configuration from file or environment variables."""
    # First, load .env files (if they exist)
    load_dotenv_files()
    
    config_file = os.path.expanduser('~/.config/linux-iso-updater/config.json')
    
    # Try to load from config file
    if os.path.exists(config_file):
        try:
            with open(config_file, 'r') as f:
                logger.info(f"Loading config from: {config_file}")
                return json.load(f)
        except Exception as e:
            logger.warning(f"Failed to load config file: {e}")
    
    # Fall back to environment variables (including those from .env files)
    logger.info("Loading config from environment variables")
    
    # Parse distros from environment variable
    distros_env = os.getenv('DISTROS', '')
    distros = []
    if distros_env:
        # Support comma-separated list: "debian,ubuntu" or "debian, ubuntu"
        distros = [d.strip() for d in distros_env.split(',') if d.strip()]
    
    config = {
        'host': os.getenv('TRANSMISSION_HOST', 'localhost'),
        'port': int(os.getenv('TRANSMISSION_PORT', '9091')),
        'username': os.getenv('TRANSMISSION_USER', ''),
        'password': os.getenv('TRANSMISSION_PASS', ''),
    }
    
    if distros:
        config['distros'] = distros
    
    return config


def main():
    """Main entry point."""
    import argparse
    
    parser = argparse.ArgumentParser(
        description='Linux ISO Torrent Updater for Transmission',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Normal run - update all configured torrents
  %(prog)s
  
  # Dry-run - show what would be done
  %(prog)s --dry-run
  
  # Update specific distribution only (overrides config)
  %(prog)s --distro debian
  
  # Update multiple distributions (overrides config)
  %(prog)s --distros debian,ubuntu
  
  # Dry-run for specific distribution
  %(prog)s --dry-run --distro ubuntu
  
  # Log to file
  %(prog)s --log-file /var/log/linux-iso-updater.log

Environment Variables:
  DISTROS - Comma-separated list of distributions to update
            (e.g., "debian,ubuntu,arch,raspberrypi")
  LOG_FILE - Path to log file (default: console only)
  TRANSMISSION_HOST - Transmission server hostname
  TRANSMISSION_PORT - Transmission RPC port
  TRANSMISSION_USER - Transmission username
  TRANSMISSION_PASS - Transmission password
        """
    )
    parser.add_argument(
        '--version', '-v',
        action='version',
        version=f'%(prog)s {__version__}',
        help='Show version number and exit'
    )
    parser.add_argument(
        '--dry-run', '-n',
        action='store_true',
        help='Show what would be done without making any changes'
    )
    parser.add_argument(
        '--distro', '-d',
        help='Update specific distribution only (overrides config/env)'
    )
    parser.add_argument(
        '--distros',
        help='Comma-separated list of distributions (overrides config/env). Example: debian,ubuntu,arch,raspberrypi'
    )
    parser.add_argument(
        '--log-file', '-l',
        help='Path to log file (default: console only). Can also be set via LOG_FILE environment variable.'
    )
    
    args = parser.parse_args()
    
    # Setup logging after parsing arguments
    log_file = args.log_file or os.getenv('LOG_FILE')
    global logger
    logger = setup_logging(log_file)
    
    try:
        config = load_config()
        
        if not config.get('username') or not config.get('password'):
            if args.dry_run:
                logger.warning("Transmission credentials not configured (OK for dry-run)")
                config['username'] = 'dummy_user'
                config['password'] = 'dummy_pass'
            else:
                logger.error("Transmission credentials not configured!")
                logger.error("Set TRANSMISSION_USER and TRANSMISSION_PASS environment variables")
                logger.error(f"or create config file at ~/.config/linux-iso-updater/config.json")
                sys.exit(1)
        
        manager = TransmissionTorrentManager(
            host=config['host'],
            port=config['port'],
            username=config['username'],
            password=config['password'],
            dry_run=args.dry_run
        )
        
        # Determine which distributions to update
        # Priority: command-line args > config file/env variable > all distributions
        distros_to_update = []
        
        if args.distro:
            # Single distro from command line (highest priority)
            distros_to_update = [args.distro]
            logger.info(f"Command-line override: updating {args.distro} only")
        elif args.distros:
            # Multiple distros from command line
            distros_to_update = [d.strip() for d in args.distros.split(',') if d.strip()]
            # Validate distros
            valid_distros = list(manager.distro_finders.keys())
            invalid = [d for d in distros_to_update if d not in valid_distros]
            if invalid:
                logger.error(f"Invalid distributions: {', '.join(invalid)}")
                logger.error(f"Valid choices: {', '.join(valid_distros)}")
                sys.exit(1)
            logger.info(f"Command-line override: updating {', '.join(distros_to_update)}")
        elif 'distros' in config and config['distros']:
            # Distros from config file or environment variable
            distros_to_update = config['distros']
            # Validate distros
            valid_distros = list(manager.distro_finders.keys())
            invalid = [d for d in distros_to_update if d not in valid_distros]
            if invalid:
                logger.warning(f"Invalid distributions in config: {', '.join(invalid)} (skipping)")
                distros_to_update = [d for d in distros_to_update if d in valid_distros]
            
            if not distros_to_update:
                logger.error("No valid distributions configured")
                sys.exit(1)
            logger.info(f"Config/environment: updating {', '.join(distros_to_update)}")
        else:
            # No distros specified, update all
            distros_to_update = list(manager.distro_finders.keys())
            logger.info(f"No distros configured, updating all: {', '.join(distros_to_update)}")
        
        # Update the specified distributions
        if len(distros_to_update) == 1:
            manager.update_torrent(distros_to_update[0])
        else:
            for distro in distros_to_update:
                try:
                    manager.update_torrent(distro)
                    time.sleep(2)  # Be nice to the servers
                except Exception as e:
                    logger.error(f"Failed to update {distro}: {e}")
                    continue
            logger.info("Torrent update check completed")
        
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == '__main__':
    main()
