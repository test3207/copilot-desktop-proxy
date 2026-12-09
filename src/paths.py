"""Installation layout.

ROOT is the installation (repository) root. Runtime state, logs and every
per-installation identity (auth profile, scheduled task, lifecycle mutex)
stay keyed to ROOT, so reorganizing source folders never orphans them.
"""
import hashlib
import json
from pathlib import Path

SRC = Path(__file__).resolve().parent
ROOT = SRC.parent
CONFIG = ROOT / 'config'
SCRIPTS = ROOT / 'scripts'


def private_install_dir(kind, root=ROOT):
    identity = hashlib.sha256(str(root.resolve()).casefold().encode()).hexdigest()[:24]
    return Path.home() / '.copilot-desktop-proxy' / kind / identity


def proxy_port(root=ROOT, default=8787):
    """One installation-wide listener setting, shared with launcher-common.ps1."""
    path = Path(root) / 'proxy-options.json'
    options = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    if not isinstance(options, dict):
        raise ValueError('Invalid proxy-options.json: expected an object')
    port = options.get('port', default)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Invalid proxy option: port')
    return port


def proxy_url(root=ROOT):
    return f'http://127.0.0.1:{proxy_port(root)}'
