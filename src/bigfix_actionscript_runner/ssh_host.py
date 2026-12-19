"""A target machine over SSH: the action's file operations and commands run there.

Everything is a command on one SSH connection (plus SFTP for putting
prefetched files), so the sandbox, the files the action changes and the
commands it runs all live on the target, where relevance (qna) sees them.

POSIX targets get `sh -c` scripts, under `sudo -n` with `become=True` (a
BigFix client runs actions as root). Windows targets get PowerShell, wrapped
by bigfix-remote-client-relevance's powershell_command, because Windows
OpenSSH's login shell is cmd.exe unless someone changed it.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import shlex
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any, Protocol

from bigfix_remote_client_relevance.transports.ssh import connect_kwargs, powershell_command

from .host import HostError

logger = logging.getLogger(__name__)

# printed by our own wrappers, so "program not found" can be told apart from a
# program that itself exits 127
_MARK = "bfasr:"

_WINDOWS_UNAMES = (b"MINGW", b"MSYS", b"CYGWIN", b"WINDOWS")

# Every file operation gets a timeout, so a stuck one (a Windows PowerShell
# once sat in its stdin read for good, issue #27) fails with an error naming
# the step instead of hanging the run: this much, plus time for the payload at
# a deliberately slow rate.
FILE_OP_TIMEOUT_S = 120.0
_SLOW_BYTES_PER_S = 100_000
# Operations whose time grows with a file this side can't size cheaply
# (hashing a multi-GB prefetch, deleting a big tree): bounded, but generously.
LONG_FILE_OP_TIMEOUT_S = 3600.0

# Connecting (TCP, key exchange and login together) and closing are bounded
# too: asyncssh's connect_timeout defaults to none unless ~/.ssh/config sets
# ConnectTimeout, and wait_closed() can wait for good on a stuck connection.
CONNECT_TIMEOUT_S = 30.0
CLEANUP_TIMEOUT_S = 10.0

# Each Windows write sends at most this much base64 on stdin: the first chunk
# replaces the file and the rest append. 48 KiB of data is 64 KiB of base64,
# the stdin size bigfix-remote-client-relevance found safe for Windows OpenSSH.
_WINDOWS_WRITE_CHUNK = 48 * 1024


class CommandRunner(Protocol):
    """The slice of an SSH connection SSHHost uses. Raises TimeoutError on timeout."""

    def run(
        self, command: str, *, input: bytes | None = None, timeout: float | None = None
    ) -> tuple[bytes, bytes, int]: ...

    def put_file(self, local: Path | str, remote: str) -> None: ...

    def close(self) -> None: ...


class AsyncsshRunner:
    """One asyncssh connection, driven synchronously from its own event loop."""

    def __init__(
        self,
        destination: str,
        *,
        port: int = 22,
        key: str | None = None,
        verify_host_key: bool = True,
    ) -> None:
        user, _, host = destination.rpartition("@")
        self._connect_args = (host, user or None, key, port, verify_host_key)
        self._loop = asyncio.new_event_loop()
        self._conn: Any = None
        try:
            self._connection()
        except Exception:
            self._loop.close()
            raise

    def _connection(self) -> Any:
        """The connection, opened again if a stuck one was dropped."""
        if self._conn is None:
            self._conn = self._loop.run_until_complete(self._connect(*self._connect_args))
        return self._conn

    def _drop_connection(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()  # no wait_closed: the far side isn't answering

    @staticmethod
    async def _connect(
        host: str, user: str | None, key: str | None, port: int, verify: bool
    ) -> object:
        import asyncssh

        bound = asyncio.timeout(CONNECT_TIMEOUT_S)
        try:
            async with bound:
                return await asyncssh.connect(
                    host, **connect_kwargs(user, key, port, verify_host_key=verify, host=host)
                )
        except TimeoutError as e:
            if bound.expired():
                raise HostError(
                    f"could not connect to {host}: no answer within {CONNECT_TIMEOUT_S:g} seconds"
                ) from e
            # asyncssh's own connect timeout (ConnectTimeout in ~/.ssh/config)
            # or the OS's ETIMEDOUT: report it as it is
            raise HostError(f"could not connect to {host}: {e}") from e
        except (OSError, asyncssh.Error) as e:
            raise HostError(f"could not connect to {host}: {e}") from e

    def run(
        self, command: str, *, input: bytes | None = None, timeout: float | None = None
    ) -> tuple[bytes, bytes, int]:
        import asyncssh

        opened = False

        async def go() -> tuple[bytes, bytes, int]:
            # Not conn.run(timeout=...): in asyncssh 2.24.1 that timeout covers
            # only the wait for an exit status, not opening the session (a
            # Windows OpenSSH session request once went unanswered for good,
            # bigfix-remote-client-relevance #99), and on expiry it leaves the
            # channel open on this connection, which the next command reuses.
            nonlocal opened
            process = None
            try:
                async with asyncio.timeout(timeout):
                    process = await conn.create_process(command, input=input, encoding=None)
                    opened = True
                    r = await process.wait(check=False)
            except BaseException:
                # a timeout or any other error while waiting: close the
                # channel rather than leave it open on a reused connection
                if process is not None:
                    process.close()
                raise
            code = r.exit_status if r.exit_status is not None else -1
            return r.stdout or b"", r.stderr or b"", int(code)

        conn = self._connection()
        try:
            return self._loop.run_until_complete(go())
        except (TimeoutError, asyncssh.TimeoutError) as e:
            if not opened:
                # The session request was never answered: its half-open
                # channel can't be closed on its own, and a connection in that
                # state won't answer the next request either (#99). Drop it;
                # the next command connects again.
                self._drop_connection()
            raise TimeoutError(command) from e
        except (OSError, asyncssh.Error) as e:  # connection lost, channel refused, ...
            raise HostError(f"SSH command failed: {e}") from e

    def put_file(self, local: Path | str, remote: str) -> None:
        import asyncssh

        conn = self._connection()

        async def go() -> None:
            async with conn.start_sftp_client() as sftp:
                await sftp.put(str(local), remote)

        timeout = FILE_OP_TIMEOUT_S + Path(local).stat().st_size / _SLOW_BYTES_PER_S
        try:
            self._loop.run_until_complete(asyncio.wait_for(go(), timeout))
        except TimeoutError as e:
            raise HostError(f"SFTP put to {remote} timed out after {timeout:g} seconds") from e
        except (OSError, asyncssh.Error) as e:
            raise HostError(f"SFTP put to {remote} failed: {e}") from e

    def close(self) -> None:
        if self._loop.is_closed():
            return
        conn, self._conn = self._conn, None
        try:
            if conn is not None:
                conn.close()
                self._loop.run_until_complete(
                    asyncio.wait_for(conn.wait_closed(), CLEANUP_TIMEOUT_S)
                )
        except Exception as e:  # noqa: BLE001 - the connection is being dropped anyway
            logger.debug("closing the connection: %r", e)
        finally:
            self._loop.close()


# PowerShell ends a single-quoted string at any of these, not only at '
_PS_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


def _ps(text: str) -> str:
    """A PowerShell single-quoted literal: nothing inside is expanded."""
    for q in _PS_QUOTES:
        text = text.replace(q, q * 2)
    return "'" + text + "'"


class SSHHost:
    def __init__(
        self,
        destination: str,
        *,
        become: bool = False,
        runner: CommandRunner | None = None,
        windows: bool | None = None,
    ) -> None:
        self.name = destination
        self.become = become
        self._runner = runner if runner is not None else AsyncsshRunner(destination)
        if windows is None:
            try:
                out, _, code = self._runner.run("uname -s")
            except BaseException:
                self._runner.close()
                raise
            # Git for Windows / MSYS2 / Cygwin put a GNU uname on PATH, but the
            # login shell is still cmd.exe (or PowerShell), so they are Windows
            windows = code != 0 or out.strip().upper().startswith(_WINDOWS_UNAMES)
            logger.debug("%s is %s", destination, "Windows" if windows else "POSIX")
        self.windows = windows

    @property
    def pure(self) -> type[PurePath]:
        return PureWindowsPath if self.windows else PurePosixPath

    # -- sending commands ----------------------------------------------------------

    def _exec(
        self, command: str, *, input: bytes | None = None, timeout: float | None = None
    ) -> tuple[bytes, bytes, int]:
        logger.debug("%s: %s", self.name, command)
        try:
            return self._runner.run(command, input=input, timeout=timeout)
        except TimeoutError as e:
            raise HostError(f"timed out after {timeout:g} seconds") from e

    def _sh(self, script: str, *args: str, sudo: bool = True) -> str:
        line = shlex.join(["sh", "-c", script, "sh", *args])
        return f"sudo -n {line}" if sudo and self.become else line

    @staticmethod
    def _file_op_timeout(input: bytes | None) -> float:
        return FILE_OP_TIMEOUT_S + len(input or b"") / _SLOW_BYTES_PER_S

    def _do(
        self, command: str, *, input: bytes | None = None, timeout: float | None = None
    ) -> bytes:
        if timeout is None:
            timeout = self._file_op_timeout(input)
        out, err, code = self._exec(command, input=input, timeout=timeout)
        if code != 0:
            raise HostError(err.decode(errors="replace").strip() or f"exit code {code}")
        return out

    def _posix(
        self,
        script: str,
        *args: str,
        input: bytes | None = None,
        sudo: bool = True,
        timeout: float | None = None,
    ) -> bytes:
        return self._do(self._sh(script, *args, sudo=sudo), input=input, timeout=timeout)

    def _win(
        self, source: str, *, input: bytes | None = None, timeout: float | None = None
    ) -> bytes:
        return self._do(powershell_command(source), input=input, timeout=timeout)

    def _test(self, flag: str, ps_type: str, path: str) -> bool:
        if self.windows:
            source = (
                f"if (Test-Path -LiteralPath {_ps(path)}{ps_type}) {{ exit 0 }} else {{ exit 1 }}"
            )
            command = powershell_command(source)
        else:
            command = self._sh(f'test {flag} "$1"', path)
        return self._exec(command, timeout=self._file_op_timeout(None))[2] == 0

    # -- Host ------------------------------------------------------------------------

    def temp_dir(self, prefix: str) -> str:
        if self.windows:
            out = self._win(
                "$p = Join-Path ([IO.Path]::GetTempPath()) "
                f"({_ps(prefix)} + [guid]::NewGuid().ToString('N').Substring(0, 8)); "
                "New-Item -ItemType Directory -Path $p | Out-Null; Write-Output $p"
            )
        else:
            # as the SSH user even with become, so SFTP can put files into it
            out = self._posix('mktemp -d "${TMPDIR:-/tmp}/$1XXXXXXXX"', prefix, sudo=False)
        return out.decode().strip()

    def mkdir(self, path: str) -> None:
        if self.windows:
            # .NET, not New-Item -Path: -Path treats [ and ] as wildcards
            self._win(f"[IO.Directory]::CreateDirectory({_ps(path)}) | Out-Null")
        else:
            self._posix('mkdir -p -- "$1"', path)

    def exists(self, path: str) -> bool:
        return self._test("-e", "", path)

    def is_file(self, path: str) -> bool:
        return self._test("-f", " -PathType Leaf", path)

    def is_dir(self, path: str) -> bool:
        return self._test("-d", " -PathType Container", path)

    def read_bytes(self, path: str) -> bytes:
        if self.windows:
            out = self._win(
                f"[Convert]::ToBase64String([IO.File]::ReadAllBytes({_ps(path)}))",
                timeout=LONG_FILE_OP_TIMEOUT_S,
            )
            return base64.b64decode(out.strip())
        return self._posix('cat -- "$1"', path, timeout=LONG_FILE_OP_TIMEOUT_S)

    def write_bytes(self, path: str, data: bytes, *, append: bool = False) -> None:
        if self.windows:
            # range(0, 0, n) is empty, but an empty write must still create the file
            for start in range(0, len(data), _WINDOWS_WRITE_CHUNK) or [0]:
                chunk = data[start : start + _WINDOWS_WRITE_CHUNK]
                self._windows_write(path, chunk, append=append or start > 0)
        else:
            self._posix('cat >> "$1"' if append else 'cat > "$1"', path, input=data)

    def _windows_write(self, path: str, data: bytes, *, append: bool) -> None:
        read = "$d = [Convert]::FromBase64String([Console]::In.ReadToEnd()); "
        if append:
            source = (
                f"{read}$f = [IO.File]::Open({_ps(path)}, [IO.FileMode]::Append); "
                "$f.Write($d, 0, $d.Length); $f.Close()"
            )
        else:
            source = f"{read}[IO.File]::WriteAllBytes({_ps(path)}, $d)"
        self._win(source, input=base64.b64encode(data))

    def copy_file(self, src: str, dst: str) -> None:
        if self.windows:
            self._win(
                f"Copy-Item -LiteralPath {_ps(src)} -Destination {_ps(dst)}",
                timeout=LONG_FILE_OP_TIMEOUT_S,
            )
        else:
            self._posix('cp -- "$1" "$2"', src, dst, timeout=LONG_FILE_OP_TIMEOUT_S)

    def move(self, src: str, dst: str) -> None:
        if self.windows:
            # across volumes a move is a copy
            self._win(
                f"Move-Item -LiteralPath {_ps(src)} -Destination {_ps(dst)}",
                timeout=LONG_FILE_OP_TIMEOUT_S,
            )
        else:
            self._posix('mv -f -- "$1" "$2"', src, dst, timeout=LONG_FILE_OP_TIMEOUT_S)

    def delete_file(self, path: str) -> None:
        if self.windows:
            # missing is fine (like rm -f); access denied is not
            self._win(
                f"if (Test-Path -LiteralPath {_ps(path)}) "
                f"{{ Remove-Item -LiteralPath {_ps(path)} -Force }}"
            )
        else:
            self._posix('rm -f -- "$1"', path)

    def delete_tree(self, path: str) -> None:
        if self.windows:
            self._win(
                f"if (Test-Path -LiteralPath {_ps(path)}) "
                f"{{ Remove-Item -LiteralPath {_ps(path)} -Recurse -Force }}",
                timeout=LONG_FILE_OP_TIMEOUT_S,
            )
        else:
            self._posix('rm -rf -- "$1"', path, timeout=LONG_FILE_OP_TIMEOUT_S)

    def put_file(self, local: Path | str, dst: str) -> None:
        if self.windows:
            # Windows OpenSSH's SFTP server takes C:/x/y
            self._runner.put_file(local, dst.replace("\\", "/"))
        elif self.become:
            # SFTP writes as the SSH user; a root-owned destination needs sudo mv
            stage = self._posix('mktemp "${TMPDIR:-/tmp}/bfasr-put.XXXXXXXX"', sudo=False)
            stage_path = stage.decode().strip()
            self._runner.put_file(local, stage_path)
            self._posix('mv -f -- "$1" "$2"', stage_path, dst)
        else:
            self._runner.put_file(local, dst)

    def sha256(self, path: str) -> str:
        if self.windows:
            out = self._win(
                f"(Get-FileHash -Algorithm SHA256 -LiteralPath {_ps(path)}).Hash",
                timeout=LONG_FILE_OP_TIMEOUT_S,
            )
        else:
            out = self._posix(
                '{ sha256sum -- "$1" 2>/dev/null || shasum -a 256 -- "$1"; } | awk \'{print $1}\'',
                path,
                timeout=LONG_FILE_OP_TIMEOUT_S,
            )
        digest = out.decode().strip().lower()
        if not re.fullmatch(r"[0-9a-f]+", digest):
            raise HostError(f"can't hash {path}")
        return digest

    def run(self, argv: list[str], *, cwd: str, wait: bool, timeout: float | None = None) -> int:
        if self.windows:
            command = powershell_command(self._windows_run(argv, cwd, wait))
        else:
            command = self._sh(self._posix_run(wait), cwd, *argv)
        _, err, code = self._exec(command, timeout=timeout)
        text = err.decode(errors="replace")
        if code == 127 and _MARK in text:
            raise HostError("can't run: " + text.split(_MARK, 1)[1].strip())
        return 0 if not wait else code

    @staticmethod
    def _posix_run(wait: bool) -> str:
        script = (
            f'cd -- "$1" 2>/dev/null || {{ echo "{_MARK} no such folder: $1" >&2; exit 127; }}; '
            "shift; "
            f'command -v -- "$1" >/dev/null 2>&1 || {{ echo "{_MARK} not found: $1" >&2; exit 127; }}; '
        )
        if wait:
            return script + 'exec "$@"'
        # detached, with nothing left holding the SSH channel open
        return script + 'nohup "$@" </dev/null >/dev/null 2>&1 & exit 0'

    @staticmethod
    def _windows_run(argv: list[str], cwd: str, wait: bool) -> str:
        if not wait:
            return SSHHost._windows_start(argv, cwd)
        # Start-Process hands -ArgumentList to CreateProcess as one command line,
        # which is how a client starts a program too
        start = f"Start-Process -FilePath {_ps(argv[0])}"
        if argv[1:]:
            # argv[1:] are command-line tokens as written (see executor._argv)
            start += f" -ArgumentList {_ps(' '.join(argv[1:]))}"
        start += f" -WorkingDirectory {_ps(cwd)}"
        body = f"$p = {start} -NoNewWindow -Wait -PassThru; exit $p.ExitCode"
        return (
            f"try {{ {body} }} catch {{ "
            f"[Console]::Error.WriteLine('{_MARK} ' + $_.Exception.Message); exit 127 }}"
        )

    @staticmethod
    def _windows_start(argv: list[str], cwd: str) -> str:
        """A `run`: started and not waited for, and still running after the SSH session ends.

        Windows OpenSSH puts a session's processes in a job object that is
        terminated when the session closes (issue #26), and Start-Process
        children inherit it. A client's `run` keeps going, so the process is
        created by WMI's Win32_Process.Create instead: as the same user, but
        outside the session's job, and with WMI's environment for that user
        rather than the SSH session's, which is closer to a client's.

        CreateProcess looks for a relative program in the caller's folder
        (WMI's), not in CurrentDirectory, so one found in the site folder
        (`run __Download\\setup.exe`) is made absolute first, as a client
        resolves it against the site folder.
        """
        rest = "".join(f" {a}" for a in argv[1:])  # as written (see executor._argv)
        return (
            f"if (-not (Test-Path -LiteralPath {_ps(cwd)} -PathType Container)) {{ "
            f"[Console]::Error.WriteLine('{_MARK} no such folder: ' + {_ps(cwd)}); exit 127 }}; "
            f"$exe = {_ps(argv[0])}; "
            "if (-not [IO.Path]::IsPathRooted($exe)) { "
            f"$c = [IO.Path]::Combine({_ps(cwd)}, $exe); "
            "if (Test-Path -LiteralPath $c -PathType Leaf) { $exe = $c } }; "
            "try { "
            "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
            f"@{{ CommandLine = '\"' + $exe + '\"' + {_ps(rest)}; CurrentDirectory = {_ps(cwd)} }} "
            "-ErrorAction Stop } catch { "
            f"[Console]::Error.WriteLine('{_MARK} ' + $_.Exception.Message); exit 127 }}; "
            # 0 is success; 2 access denied, 9 path not found, 21 invalid parameter
            "if ($r.ReturnValue -ne 0) { "
            f"[Console]::Error.WriteLine('{_MARK} can''t start ' + {_ps(argv[0])} + "
            "' (Win32_Process.Create returned ' + $r.ReturnValue + ')'); exit 127 }; exit 0"
        )

    def close(self) -> None:
        self._runner.close()
