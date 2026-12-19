"""--host NAME: a target from bigfix-remote-client-relevance's inventory.

The inventory (remote_clients.toml) is the user's own list of test machines,
read with the library's loader so `[defaults]` apply exactly as they do for
its other users. The runner needs a shell and a filesystem on the target, so
only `ssh` and `local` hosts can be used.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bigfix_remote_client_relevance import InventoryError, Target, load_inventory
from bigfix_remote_client_relevance.inventory_paths import find_inventory_path


class InventoryChoiceError(Exception):
    """The named host can't be used; the message says why."""


@dataclass(frozen=True)
class HostChoice:
    ssh: str | None  # USER@NAME for --ssh, or None for this machine
    become: bool
    # The fallback qna: used when the target's installed qna is missing or fails.
    qna_version: str | None
    verify_host_key: bool = True


def host_choice(
    name: str,
    *,
    find: Callable[[], Path | None] = find_inventory_path,
    load: Callable[[Path], list[Target]] = load_inventory,
    need_fallback: bool = True,
) -> HostChoice:
    """The runner flags for inventory host `name`.

    `need_fallback=False` (the command line picked the qna with --qna-version
    or --no-qna-download) leaves the host's qna_version out, so a host that
    lists several versions can still be used.
    """
    path = find()
    if path is None:
        raise InventoryChoiceError(
            "no remote_clients.toml found (searched ./remote_clients.toml, "
            "~/.bigfix/remote_clients.toml and the all-users folder)"
        )
    try:
        targets = load(path)
    except InventoryError as e:
        raise InventoryChoiceError(str(e)) from e
    by_name = {t.name: t for t in targets}
    if name not in by_name:
        known = ", ".join(sorted(by_name)) or "none"
        raise InventoryChoiceError(f"no host {name!r} in {path} (hosts: {known})")
    t = by_name[name]
    if t.kind not in ("ssh", "local"):
        raise InventoryChoiceError(
            f"host {name!r} is a {t.kind} target; the runner needs a shell and a "
            "filesystem on the target, so only ssh and local hosts can be used"
        )
    qna_version = t.qna_version if need_fallback else None
    if isinstance(qna_version, list | tuple) and len(qna_version) <= 1:
        # the library reads [] as "the installed qna", ["x"] as "x"
        qna_version = qna_version[0] if qna_version else None
    if qna_version is not None and not isinstance(qna_version, str):
        raise InventoryChoiceError(
            f"host {name!r} lists several qna versions; the runner uses one qna version per run "
            "(pass --qna-version SPEC, or --no-qna-download for the installed qna only)"
        )
    if t.kind == "local":
        return HostChoice(ssh=None, become=False, qna_version=qna_version)
    return HostChoice(
        ssh=f"{t.user}@{t.name}" if t.user else t.name,
        # --become is POSIX-only (sudo -n); a Windows host elevates its own way
        become=bool(t.become) and t.platform != "windows",
        qna_version=qna_version,
        verify_host_key=t.verify_host_key,
    )
