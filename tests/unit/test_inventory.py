"""--host NAME: picking a target from bigfix-remote-client-relevance's inventory.

Each test writes its own remote_clients.toml; host names are placeholders.
"""

import pytest

from bigfix_actionscript_runner.inventory import HostChoice, InventoryChoiceError, host_choice


def choose(tmp_path, toml, name):
    path = tmp_path / "remote_clients.toml"
    path.write_text(toml)
    return host_choice(name, find=lambda: path)


def test_a_posix_ssh_host_with_become(tmp_path):
    toml = '[hosts.mac-test]\nuser = "admin"\nbecome = true\nplatform = "macos"\n'
    assert choose(tmp_path, toml, "mac-test") == HostChoice(
        ssh="admin@mac-test", become=True, qna_version=None
    )


def test_ssh_is_the_default_transport_and_the_user_is_optional(tmp_path):
    assert choose(tmp_path, "[hosts.box-test]\n", "box-test").ssh == "box-test"


def test_become_is_left_off_for_windows(tmp_path):
    toml = '[hosts.win-test]\nuser = "admin"\nbecome = true\nplatform = "windows"\n'
    assert choose(tmp_path, toml, "win-test").become is False


def test_defaults_apply_and_a_hosts_own_keys_win(tmp_path):
    toml = (
        '[defaults]\nuser = "admin"\nqna_version = "11.0"\n'
        "[hosts.a-test]\n"
        '[hosts.b-test]\nuser = "other"\n'
    )
    assert choose(tmp_path, toml, "a-test").ssh == "admin@a-test"
    assert choose(tmp_path, toml, "a-test").qna_version == "11.0"
    assert choose(tmp_path, toml, "b-test").ssh == "other@b-test"


def test_a_local_host_is_this_machine(tmp_path):
    toml = '[hosts.here]\ntransport = "local"\nbecome = true\nqna_version = "11.0"\n'
    assert choose(tmp_path, toml, "here") == HostChoice(ssh=None, become=False, qna_version="11.0")


@pytest.mark.parametrize(
    "entry",
    [
        'transport = "container"\nimage = "debian:12"',
        'transport = "online_evaluator"\nbase_url = "https://example.invalid"',
    ],
)
def test_a_target_without_a_shell_is_refused(tmp_path, entry):
    with pytest.raises(InventoryChoiceError, match="needs a shell and a filesystem"):
        choose(tmp_path, f"[hosts.x-test]\n{entry}\n", "x-test")


def test_a_list_of_qna_versions_is_refused(tmp_path):
    toml = '[hosts.mac-test]\nqna_version = ["11.0", "10.0"]\n'
    with pytest.raises(InventoryChoiceError, match="one qna version per run"):
        choose(tmp_path, toml, "mac-test")


def test_a_list_of_qna_versions_is_fine_when_no_fallback_is_needed(tmp_path):
    """--qna-version or --no-qna-download: the inventory's versions aren't used."""
    path = tmp_path / "remote_clients.toml"
    path.write_text('[hosts.mac-test]\nqna_version = ["11.0", "10.0"]\n')
    choice = host_choice("mac-test", find=lambda: path, need_fallback=False)
    assert choice.ssh == "mac-test" and choice.qna_version is None


def test_verify_host_key_false_is_noted(tmp_path):
    toml = "[hosts.lab-test]\nverify_host_key = false\n"
    assert choose(tmp_path, toml, "lab-test").verify_host_key is False


def test_an_unknown_name_lists_the_known_ones(tmp_path):
    toml = "[hosts.a-test]\n[hosts.b-test]\n"
    with pytest.raises(InventoryChoiceError, match=r"no host 'c-test'.*a-test, b-test"):
        choose(tmp_path, toml, "c-test")


def test_no_inventory_says_where_it_looked():
    with pytest.raises(InventoryChoiceError, match="no remote_clients.toml found"):
        host_choice("a-test", find=lambda: None)


def test_a_broken_inventory_is_reported(tmp_path):
    with pytest.raises(InventoryChoiceError, match="could not parse"):
        choose(tmp_path, "[hosts.a-test\n", "a-test")


@pytest.mark.parametrize("value, expected", [("[]", None), ('["10.0"]', "10.0")])
def test_an_empty_or_one_version_list_is_not_several(tmp_path, value, expected):
    """The library reads [] as the installed qna, and one version as that version."""
    toml = f"[hosts.mac-test]\nqna_version = {value}\n"
    assert choose(tmp_path, toml, "mac-test").qna_version == expected


def test_only_public_library_names_are_imported():
    # The library's submodules can move in any release; its root is its API.
    import ast
    from pathlib import Path

    import bigfix_actionscript_runner.inventory as module

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    sources = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and (node.module or "").startswith("bigfix_remote_client_relevance")
    }
    assert sources == {"bigfix_remote_client_relevance"}
