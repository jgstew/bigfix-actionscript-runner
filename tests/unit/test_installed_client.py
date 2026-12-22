"""What an installed BES Client on the target says about itself (#64).

qna can't answer `name of selected server`, `computer id` or the action lock
state, but on a machine with a real client it reads the client's settings, and
the client keeps its computer ID on disk. These tests use a fake evaluator and
a fake host: the setting names and storage places were read on real macOS and
Windows clients (11.0.7.74).
"""

import plistlib
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from bigfix_actionscript_runner.client_context import Server
from bigfix_actionscript_runner.host import HostError
from bigfix_actionscript_runner.installed_client import (
    MAC_PLIST,
    SETTINGS_QUERY,
    WINDOWS_ID_QUERY,
    InstalledClient,
    from_settings,
    needs_installed_client,
    read_installed_client,
    server_from_url,
)
from bigfix_actionscript_runner.substitution import SubstitutionError

RELAY = "http://relay.example:52311/bfmirror/downloads"
FAILOVER = "https://failover.example:52311/bfmirror/downloads/"
ROOT = "http://root.example:52311/cgi-bin/bfgather.exe/actionsite"
REGISTERED = "http://reg.example:52311"


# -- settings -----------------------------------------------------------------


def test_a_host_name_keeps_its_case():
    # relevance `=` on strings is case-sensitive: the name as the client has it
    assert server_from_url("https://Relay.Example.com:52311/x") == Server(
        "Relay.Example.com", 52311
    )
    assert server_from_url("http://user@Relay:8080/") == Server("Relay", 8080)
    assert server_from_url("http://[fe80::1]:52311/") == Server("fe80::1", 52311)


def test_a_url_without_a_port_has_its_schemes():
    assert server_from_url("http://relay/") == Server("relay", 80)
    assert server_from_url("https://relay/") == Server("relay", 443)


def test_a_url_is_a_host_and_port():
    assert server_from_url(RELAY) == Server("relay.example", 52311)
    assert server_from_url("") is None
    assert server_from_url("not a url") is None


def test_the_selected_server_is_the_relay_then_the_failover_then_the_root():
    settings = {
        "__RelayServer1": RELAY,
        "_BESClient_RelaySelect_FailoverRelay": FAILOVER,
        "__Relay_Control_RootServer": ROOT,
    }
    assert from_settings(settings).selected_server == Server("relay.example", 52311)
    settings["__RelayServer1"] = ""
    assert from_settings(settings).selected_server == Server("failover.example", 52311)
    del settings["_BESClient_RelaySelect_FailoverRelay"]
    assert from_settings(settings).selected_server == Server("root.example", 52311)


def test_the_registration_and_root_servers():
    client = from_settings(
        {"__Relay_Control_Server1": REGISTERED, "__Relay_Control_RootServer": ROOT}
    )
    assert client.registration_server == Server("reg.example", 52311)
    assert client.root_server == Server("root.example", 52311)
    # registered through whichever server it selected, when that's all it says
    assert from_settings({"__RelayServer1": RELAY}).registration_server == Server(
        "relay.example", 52311
    )


@pytest.mark.parametrize(("value", "locked"), [("false", False), ("true", True), ("", None)])
def test_the_lock_state(value, locked):
    assert from_settings({"__LockState": value}).locked is locked


def test_an_unknown_lock_state_is_left_unknown():
    # a timed lock or a future format: not guessed either way
    assert from_settings({"__LockState": "until Sat, 19 Dec 2026"}).locked is None


def test_no_settings_say_nothing():
    assert from_settings({}) == InstalledClient()


# -- reading it from the target -----------------------------------------------


class FakeHost:
    def __init__(self, pure=PurePosixPath, files=None) -> None:
        self.pure = pure
        self.files = files or {}
        self.read = []

    def exists(self, path):
        return path in self.files

    def read_bytes(self, path):
        self.read.append(path)
        return self.files[path]


def evaluator(answers):
    calls = []

    def evaluate(expr):
        calls.append(expr)
        if expr not in answers:
            raise SubstitutionError("No inspector context.")
        return answers[expr]

    evaluate.calls = calls  # type: ignore[attr-defined]
    return evaluate


def mac_plist(computer_id):
    return plistlib.dumps(
        {"Options": {"GlobalOptions": {"ComputerId": {"Value": computer_id, "Date": "x"}}}}
    )


def test_settings_come_from_one_query():
    evaluate = evaluator(
        {SETTINGS_QUERY: [f"__RelayServer1, {RELAY}", "__RelayServer2, ", "__LockState, false"]}
    )
    client = read_installed_client(evaluate, FakeHost())
    assert client.selected_server == Server("relay.example", 52311)
    assert client.locked is False
    assert evaluate.calls[0] == SETTINGS_QUERY


def test_the_macos_computer_id_is_in_the_agent_plist():
    host = FakeHost(files={MAC_PLIST: mac_plist("12345678")})
    assert read_installed_client(evaluator({}), host).computer_id == 12345678


def test_the_windows_computer_id_is_in_the_registry():
    evaluate = evaluator({WINDOWS_ID_QUERY: ["12345678"]})
    client = read_installed_client(evaluate, FakeHost(pure=PureWindowsPath))
    assert client.computer_id == 12345678


@pytest.mark.parametrize(
    "files",
    [{}, {MAC_PLIST: b"not a plist"}, {MAC_PLIST: mac_plist("x")}, {MAC_PLIST: plistlib.dumps({})}],
)
def test_no_readable_computer_id_is_none(files):
    assert read_installed_client(evaluator({}), FakeHost(files=files)).computer_id is None


def test_a_corrupt_plist_is_no_id():
    truncated = b'<?xml version="1.0"?><plist><dict><key>a</key>'
    host = FakeHost(files={MAC_PLIST: truncated})
    assert read_installed_client(evaluator({}), host).computer_id is None


def test_a_setting_without_a_value_does_not_lose_the_others():
    # `value of it | ""`: one setting whose value errors still answers the rest
    assert '| ""' in SETTINGS_QUERY


def test_no_client_is_nothing_at_all():
    assert read_installed_client(evaluator({}), FakeHost()) == InstalledClient()


@pytest.mark.parametrize(
    ("text", "needed"),
    [
        ("{computer id}", True),
        ("{name of selected server}", True),
        ("{host name of root server}", True),
        ("{name of registration server}", True),
        ("{locked of action lock state}", True),
        ('{pathname of folder "x"}', False),
        ("{downloader computer id of it}", False),
    ],
)
def test_the_client_is_read_only_when_the_action_asks(text, needed):
    assert needs_installed_client([text]) is needed


def test_a_url_with_a_bad_port_is_no_server():
    assert server_from_url("http://relay:notaport/") is None
    assert server_from_url("http://relay:99999/") is None


def test_a_windows_client_without_a_stored_id_is_no_id():
    # the registry query fails like any relevance: no ID, the settings still count
    evaluate = evaluator({SETTINGS_QUERY: [f"__RelayServer1, {RELAY}"]})
    client = read_installed_client(evaluate, FakeHost(pure=PureWindowsPath))
    assert client.computer_id is None
    assert client.selected_server == Server("relay.example", 52311)


def test_an_unreadable_plist_is_no_id():
    class Unreadable(FakeHost):
        def read_bytes(self, path):
            raise HostError(f"{path}: Permission denied")

    host = Unreadable(files={MAC_PLIST: b""})
    assert read_installed_client(evaluator({}), host).computer_id is None
