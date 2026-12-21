"""What an installed BES Client on the target says about itself (#64).

qna can't answer `name of selected server`, `computer id` or `locked of action
lock state`: they need a running client. But on a machine where a real client
is installed, qna does read that client's settings, and the client keeps its
computer ID on disk. Read once at the start of a run, these stand in for what
the running client would answer:

- the relay it gets content from (``__RelayServer1``, then its failover relay,
  then the root server), the one it registered through and the root server,
  from ``settings of client``;
- its action lock, from the ``__LockState`` setting;
- its computer ID: the ``ComputerId`` value in the registry on Windows, in the
  agent's preferences plist on macOS. (Linux keeps it in ``besclient.config``,
  not read yet: its format hasn't been checked on a real client.)

The setting names and storage places were read on real macOS and Windows
clients (11.0.7.74). Everything here is read-only relevance and file reads,
so it is the same in a dry run.
"""

from __future__ import annotations

import logging
import plistlib
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import PureWindowsPath
from urllib.parse import urlsplit
from xml.parsers.expat import ExpatError

from .client_context import Server
from .host import Host, HostError
from .substitution import SubstitutionError

log = logging.getLogger(__name__)

# the settings a client keeps about its servers and its lock
_RELAY = "__RelayServer1"
_FAILOVER = "_BESClient_RelaySelect_FailoverRelay"
_ROOT = "__Relay_Control_RootServer"
_REGISTERED = "__Relay_Control_Server1"
_LOCK = "__LockState"
_SETTINGS = (_RELAY, _FAILOVER, _ROOT, _REGISTERED, _LOCK)

# `| ""`: a setting whose value errors mustn't take every other answer with it
SETTINGS_QUERY = (
    '(name of it, (value of it | "")) of settings whose ('
    + " or ".join(f'name of it = "{name}"' for name in _SETTINGS)
    + ") of client"
)
WINDOWS_ID_QUERY = (
    '(value "ComputerId" of key "HKLM\\Software\\BigFix\\EnterpriseClient\\GlobalOptions"'
    " of registry) as string"
)
MAC_PLIST = "/Library/Preferences/com.bigfix.BESAgent.plist"

# what makes reading the client worth it: the inspectors its answers stand in for
# (`downloader computer id of <peer>` is another inspector)
_NEEDS = re.compile(
    r"\bcomputer\s+ids?\b(?!\s+of\b)|\b(?:selected|registration|root)\s+servers?\b"
    r"|\baction\s+lock\s+state\b",
    re.IGNORECASE,
)

Evaluate = Callable[[str], list[str]]


@dataclass(frozen=True)
class InstalledClient:
    """What the installed client said; None is "it didn't say"."""

    computer_id: int | None = None
    selected_server: Server | None = None
    registration_server: Server | None = None
    root_server: Server | None = None
    locked: bool | None = None


def needs_installed_client(texts: Iterable[str]) -> bool:
    """Whether the action uses anything the installed client could answer."""
    return any(_NEEDS.search(t) for t in texts)


_DEFAULT_PORTS = {"http": 80, "https": 443}


def server_from_url(url: str) -> Server | None:
    """`http://relay:52311/bfmirror/downloads` is the server `relay`, port 52311.

    The host keeps its case (urlsplit's `hostname` lowercases it, and relevance
    compares strings case-sensitively); no port is the scheme's.
    """
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return None
    host = parts.netloc.rpartition("@")[2]
    if host.startswith("["):  # an IPv6 literal
        host = host[1 : host.index("]")]
    else:
        host = host.partition(":")[0]
    return Server(host, port if port is not None else _DEFAULT_PORTS.get(parts.scheme.lower()))


def _lock(value: str | None) -> bool | None:
    if value is None or not value.strip():
        return None
    if value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    log.debug("unknown %s value %r; not guessed", _LOCK, value)
    return None


def from_settings(settings: dict[str, str]) -> InstalledClient:
    """The client's servers and lock, from its settings (name -> value)."""

    def server(*names: str) -> Server | None:
        for name in names:
            found = server_from_url(settings.get(name, ""))
            if found is not None:
                return found
        return None

    return InstalledClient(
        selected_server=server(_RELAY, _FAILOVER, _ROOT),
        registration_server=server(_REGISTERED, _RELAY, _FAILOVER, _ROOT),
        root_server=server(_ROOT),
        locked=_lock(settings.get(_LOCK)),
    )


def _computer_id(value: object) -> int | None:
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _read_computer_id(evaluate: Evaluate, host: Host) -> int | None:
    if host.pure is PureWindowsPath:
        answers = evaluate(WINDOWS_ID_QUERY)
        return _computer_id(answers[0]) if answers else None
    if not host.exists(MAC_PLIST):
        return None
    try:
        agent = plistlib.loads(host.read_bytes(MAC_PLIST))
        return _computer_id(agent["Options"]["GlobalOptions"]["ComputerId"]["Value"])
    except (plistlib.InvalidFileException, ExpatError, KeyError, TypeError, ValueError):
        log.debug("no ComputerId in %s", MAC_PLIST, exc_info=True)
        return None


def read_installed_client(evaluate: Evaluate, host: Host) -> InstalledClient:
    """Ask the target's installed client; nothing installed says nothing."""
    settings: dict[str, str] = {}
    try:
        for answer in evaluate(SETTINGS_QUERY):
            name, _, value = answer.partition(", ")
            settings[name] = value
    except SubstitutionError as e:
        log.debug("no client settings: %s", e)
    try:
        computer_id = _read_computer_id(evaluate, host)
    except (SubstitutionError, HostError) as e:
        log.debug("no stored computer id: %s", e)
        computer_id = None
    client = from_settings(settings)
    return InstalledClient(
        computer_id,
        client.selected_server,
        client.registration_server,
        client.root_server,
        client.locked,
    )
