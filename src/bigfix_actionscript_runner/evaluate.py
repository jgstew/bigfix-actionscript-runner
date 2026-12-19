"""Evaluate client relevance with bigfix-remote-client-relevance (local qna or SSH)."""

import asyncio
import dataclasses
import logging
import re
import sys
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any, Self

from bigfix_remote_client_relevance import (
    ResolvedQna,
    Target,
    TransportSSH,
    evaluate_client_relevance,
    find_qna_path,
)
from bigfix_remote_client_relevance.bootstrap.cache import default_cache_dir
from bigfix_remote_client_relevance.bootstrap.release_site import resolve_version_spec
from bigfix_remote_client_relevance.bootstrap.targets import classify_uname, spec_for
from bigfix_remote_client_relevance.orchestrate import default_resolver

from .substitution import SubstitutionError

logger = logging.getLogger(__name__)

Api = Callable[..., Coroutine[Any, Any, list[Any]]]
ConnectionFactory = Callable[[], Coroutine[Any, Any, Any]]
Resolver = Callable[[str | None, Target], Coroutine[Any, Any, ResolvedQna]]
SpecResolver = Callable[..., str]

# The qna downloaded when this machine has none installed: the stream
# bigfix-remote-client-relevance's own inventory defaults to.
DEFAULT_QNA_VERSION = "11.0"

_FULL_VERSION = re.compile(r"^\d+\.\d+\.\d+\.\d+$")
# what bigfix-remote-client-relevance accepts as a stream: "11.0", or "11"
_STREAM = re.compile(r"^\d+(\.\d+)?$")


def local_platform(os_release: str = "/etc/os-release") -> str | None:
    """This Linux machine's distribution family ("debian", "rhel", ...), or None.

    bigfix-remote-client-relevance's local transport answers "ubuntu" for any
    Linux, so a Debian 12 container got an Ubuntu 24 qna too new for its glibc
    (and, on arm64, a fallback that was a 32-bit ARM build). Its SSH and
    container probes read /etc/os-release; this does the same for here, through
    its own classifier. None (macOS, Windows, no os-release) leaves it to the library.
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        text = Path(os_release).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip().strip("\"'")
    return classify_uname(f"Linux\n{fields.get('ID', '')} {fields.get('ID_LIKE', '')}")


def make_target(
    ssh: str | None = None,
    become: bool | None = None,
    *,
    qna_version: str | None = None,
    qna_download: bool = True,
    default_qna_version: str = DEFAULT_QNA_VERSION,
    find_qna: Callable[[], str | None] = find_qna_path,
    platform_of: Callable[[], str | None] = local_platform,
) -> Target:
    """`--local` by default; `ssh="user@host"` evaluates on that machine instead.

    `become=True` runs qna under sudo on the SSH target (macOS qna needs root).
    None leaves it to bigfix-remote-client-relevance (on for --local on macOS).

    `qna_version` (a stream like "11.0" or an exact version) makes
    bigfix-remote-client-relevance download and use that qna, even where one is
    installed. Without it, a local target uses the installed qna, which matches
    the real client on this machine; with none installed (a container, a CI job)
    it downloads `default_qna_version` unless `qna_download` is False. An SSH
    target's installed qna can't be seen from here, so it gets no such default.
    """
    if ssh is not None:
        user, sep, host = ssh.rpartition("@")
        return Target(
            kind="ssh",
            name=host,
            user=user if sep else None,
            become=become,
            qna_version=qna_version,
        )
    if qna_version is None and qna_download and find_qna() is None:
        logger.info("no installed qna; using a downloaded qna %s", default_qna_version)
        qna_version = default_qna_version
    # the platform only picks which build to download
    platform = platform_of() if qna_version is not None else None
    return Target(kind="local", name="local", qna_version=qna_version, platform=platform)


class CachedQnaResolver:
    """bigfix-remote-client-relevance's resolver, without the network where it can.

    Its default resolver fetches the release index and the release's page on
    every call, and the runner makes one library call per expression. This one:

    - remembers each resolution for the rest of the run;
    - resolves a stream ("11.0") through the library's own release-index
      cache, so the index is fetched at most once a day;
    - uses an artifact already in the library's download cache without fetching
      the release's page again;
    - when the network is down, falls back to the newest cached artifact of
      the requested stream.

    Downloading, checksum checking and extracting stay the library's.
    """

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        inner: Resolver = default_resolver,
        resolve_spec: SpecResolver = resolve_version_spec,
    ) -> None:
        self._cache_dir = cache_dir if cache_dir is not None else default_cache_dir()
        self._inner = inner
        self._resolve_spec = resolve_spec
        self._memo: dict[tuple[str | None, str, str], ResolvedQna] = {}
        # A failure is remembered too: offline with nothing cached, every
        # expression would otherwise wait out the index fetch again.
        self._failed: dict[tuple[str | None, str, str], Exception] = {}

    async def __call__(self, spec: str | None, target: Target) -> ResolvedQna:
        # The same fallbacks as the library's default_resolver, for a target
        # whose platform or arch wasn't probed.
        platform_key = target.platform or ("macos" if target.kind == "local" else "ubuntu")
        arch = target.arch or "x86_64"
        key = (spec, platform_key, arch)
        if key in self._failed:
            raise self._failed[key]
        if key not in self._memo:
            try:
                self._memo[key] = await self._resolve(
                    spec, dataclasses.replace(target, platform=platform_key, arch=arch)
                )
            except Exception as exc:
                self._failed[key] = exc
                raise
        return self._memo[key]

    async def _resolve(self, spec: str | None, target: Target) -> ResolvedQna:
        assert target.platform is not None and target.arch is not None  # set by __call__
        folder = f"{spec_for(target.platform).release_platform}-{target.arch}"
        try:
            version = await asyncio.to_thread(self._resolve_spec, spec, cache_dir=self._cache_dir)
            cached = self._cached(version, folder)
            if cached is not None:
                logger.debug("qna %s from the download cache: %s", version, cached)
                return ResolvedQna(version=version, artifact_path=cached)
            # an exact version, so the library doesn't look the spec up again
            return await self._inner(version, target)
        except Exception as exc:
            # A download that failed its checksum is a problem to report, not
            # a reason to quietly use an older build.
            if "checksum mismatch" in str(exc):
                raise
            fallback = self._newest_cached(spec, folder)
            if fallback is None:
                raise
            # One line: with no logging configured, Python prints warnings to
            # stderr, and being offline is expected, not a crash.
            logger.warning(
                "can't look up qna %s (%s); using the cached %s", spec, exc, fallback.version
            )
            logger.debug("qna %s lookup failed", spec, exc_info=True)
            return fallback

    def _cached(self, version: str, folder: str) -> Path | None:
        """The finished download of `version` in the library's cache, if there is one."""
        where = self._cache_dir / "qna" / version / folder
        if not where.is_dir():
            return None
        # The library writes NAME.sha256 only after NAME's checksum matched,
        # which tells a finished download from a .part or a .lock.
        done = [
            p for p in where.iterdir() if p.is_file() and (where / f"{p.name}.sha256").is_file()
        ]
        return done[0] if len(done) == 1 else None

    def _newest_cached(self, spec: str | None, folder: str) -> ResolvedQna | None:
        # Only for a well-formed spec: a malformed one ("11.0.7") is the
        # library's error to report, not a prefix to match cached builds by.
        if spec is None or not (_STREAM.match(spec) or _FULL_VERSION.match(spec)):
            return None
        root = self._cache_dir / "qna"
        if _FULL_VERSION.match(spec):
            versions = [spec]
        elif root.is_dir():
            stream = spec if "." in spec else f"{spec}.0"
            versions = sorted(
                (
                    p.name
                    for p in root.iterdir()
                    if _FULL_VERSION.match(p.name) and p.name.startswith(f"{stream}.")
                ),
                key=lambda v: tuple(int(n) for n in v.split(".")),
                reverse=True,
            )
        else:
            versions = []
        for version in versions:
            cached = self._cached(version, folder)
            if cached is not None:
                return ResolvedQna(version=version, artifact_path=cached)
        return None


# bigfix-remote-client-relevance's error kinds that mean the qna itself can't
# be used (none installed, provisioning failed, or qna failed to run), as
# opposed to a relevance error or an unreachable target.
_INSTALLED_QNA_FAILED = frozenset({"bootstrap", "qna"})
# ...except these, which the library reports with those kinds too: a
# downloaded qna needs the same sudo or root, so falling back would only bury
# the real advice under a second failure.
_PRIVILEGE_PROBLEMS = ("sudo could not elevate qna", "qna requires root")

# Closing the run's SSH transport is best effort, like any cleanup.
CLOSE_TIMEOUT_S = 10.0


class _RunScopedSSH(TransportSSH):
    """A TransportSSH kept for the whole run, not one call.

    bigfix-remote-client-relevance closes every transport (aclose) at the end
    of each evaluate_client_relevance call, and the runner makes one call per
    expression, so a plain transport would reconnect, and probe the target
    again, for every substitution. This one ignores that aclose; the runner
    closes it once, with close_for_run. A subclass, not a wrapper, because the
    orchestrator finds a transport's optional abilities from its class.

    Keeping it also keeps the library's hang handling (its #98/#99) for the
    run: after a target stops answering, later expressions fail at once
    instead of each waiting out the timeout.
    """

    async def aclose(self) -> None:
        pass

    async def close_for_run(self) -> None:
        await TransportSSH.aclose(self)

    def connection_lost(self) -> bool:
        """Whether the far side closed the connection (sshd keepalive, a NAT timeout).

        The library forgets a connection only after a hang, not after a lost
        one: with a transport per call that didn't matter, but this one is kept.
        """
        runner = self._runner
        conn = getattr(runner, "_connection", runner)  # the library's asyncssh adapter
        is_closed = getattr(conn, "is_closed", None)
        return bool(callable(is_closed) and is_closed())

    async def drop_connection(self) -> None:
        """Forget a lost connection; the next evaluation connects again."""
        runner, self._runner = self._runner, None
        if runner is not None:
            await self._close_quietly(runner, CLOSE_TIMEOUT_S)


class QnaEvaluator:
    """Callable(expr) -> answers; raises SubstitutionError like a failed client substitution.

    `overrides` maps an exact expression to a fixed answer (for inspectors the
    evaluating machine doesn't have, e.g. Windows ones when simulating on a Mac).

    An SSH target is evaluated over one connection for the whole run, on one
    event loop; call close() when the run is done.
    """

    def __init__(
        self,
        target: Target,
        *,
        timeout_s: float = 60.0,
        overrides: Mapping[str, str] | None = None,
        api: Api = evaluate_client_relevance,
        connection_factory: ConnectionFactory | None = None,
        fallback_qna_version: str | None = None,
        platform_of: Callable[[], str | None] = local_platform,
    ) -> None:
        self.target = target
        self._platform_of = platform_of
        self.timeout_s = timeout_s
        self.overrides = dict(overrides or {})
        self._api = api
        self._connection_factory = connection_factory
        # The installed qna matches the target's client, so it goes first; this
        # downloaded one is used once that is missing or fails (--host's
        # inventory qna_version).
        self._fallback = fallback_qna_version if target.qna_version is None else None
        # Made on first use: an asyncssh connection belongs to the loop it was
        # opened on, so the run keeps one loop rather than asyncio.run per call.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._transport: _RunScopedSSH | None = None
        # One for the whole run, so a download is looked up once, not per expression.
        self._resolver = CachedQnaResolver() if target.qna_version is not None else None
        self.calls = 0

    def __call__(self, expr: str) -> list[str]:
        if expr in self.overrides:
            return [self.overrides[expr]]
        self.calls += 1
        result = self._evaluate(expr)
        if not result.error:
            # the installed qna works: one expression that crashes it later
            # is that expression's problem, not a reason to switch the run
            self._fallback = None
        elif self._fallback and self._installed_qna_failed(result):
            installed_error, version = result.error, self._fallback
            self._fallback = None
            logger.warning(
                "the installed qna on %s can't be used (%s); using qna %s instead",
                self.target.name,
                installed_error,
                version,
            )
            switched = dataclasses.replace(self.target, qna_version=version)
            if switched.kind == "local" and switched.platform is None:
                # as make_target does for a download: the library's own guess
                # is ubuntu for any Linux, the wrong build on Debian or RHEL
                switched = dataclasses.replace(switched, platform=self._platform_of())
            self.target = switched
            self._resolver = CachedQnaResolver()
            result = self._evaluate(expr)
            if result.error and result.error_kind != "relevance":
                raise SubstitutionError(
                    self._message(result.error, result.error_kind or "error")
                    + f" (after the installed qna failed: {installed_error})"
                )
        if result.error:
            raise SubstitutionError(self._message(result.error, result.error_kind or "error"))
        return list(result.answers)

    @staticmethod
    def _installed_qna_failed(result: Any) -> bool:
        return result.error_kind in _INSTALLED_QNA_FAILED and not any(
            p in result.error for p in _PRIVILEGE_PROBLEMS
        )

    def _evaluate(self, expr: str) -> Any:
        kwargs: dict[str, Any] = {"timeout_s": self.timeout_s}
        if self._resolver is not None:
            kwargs["resolver"] = self._resolver
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
        if self.target.kind != "ssh":
            return self._loop.run_until_complete(self._api(expr, [self.target], **kwargs))[0]
        transport = self._ssh_transport()
        kwargs["transport_factory"] = lambda _target: transport
        if transport.connection_lost():
            self._loop.run_until_complete(transport.drop_connection())
        result = self._loop.run_until_complete(self._api(expr, [self.target], **kwargs))[0]
        if result.error_kind == "transport" and transport.connection_lost():
            # lost while this expression was sent (the close is only noticed
            # then, since nothing runs this loop between expressions): once more
            self._loop.run_until_complete(transport.drop_connection())
            result = self._loop.run_until_complete(self._api(expr, [self.target], **kwargs))[0]
        return result

    def _ssh_transport(self) -> _RunScopedSSH:
        if self._transport is None:
            t = self.target
            # the same arguments bigfix-remote-client-relevance's default
            # transport factory gives an ssh Target
            self._transport = _RunScopedSSH(
                t.name,
                user=t.user,
                become=bool(t.become),
                target=t.platform,
                verify_host_key=t.verify_host_key,
                arch=t.arch,
                connection_factory=self._connection_factory,
            )
        return self._transport

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the run's SSH connection and event loop. Safe to call again."""
        loop, self._loop = self._loop, None
        transport, self._transport = self._transport, None
        if loop is None:
            return
        try:
            if transport is not None:
                loop.run_until_complete(
                    asyncio.wait_for(transport.close_for_run(), CLOSE_TIMEOUT_S)
                )
        except Exception as e:  # noqa: BLE001 - a run that produced its answers must not fail here
            logger.debug("closing the qna connection: %r", e)
        finally:
            loop.close()

    def _message(self, error: str, kind: str) -> str:
        message = error if kind == "relevance" else f"{kind}: {error}"
        if "no inspector context" in error.lower():
            # qna has no running client behind it: client-only inspectors fail
            message += (
                " (this inspector needs a running BigFix client, which qna doesn't "
                "have; give it an answer with --set 'EXPR=>VALUE')"
            )
        elif kind == "transport" and not error.split(":", 1)[-1].strip():
            message += (
                f" (no details: possibly the {self.timeout_s:g} s timeout; "
                "a slow expression may need a larger --timeout)"
            )
        return message
