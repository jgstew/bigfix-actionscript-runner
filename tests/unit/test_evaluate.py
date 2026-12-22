"""Relevance evaluation through bigfix-remote-client-relevance (local or SSH)."""

import asyncio
import time
from types import SimpleNamespace

import asyncssh
import pytest
from bigfix_remote_client_relevance import ResolvedQna, Target, evaluate_client_relevance

from bigfix_actionscript_runner.evaluate import (
    DEFAULT_QNA_VERSION,
    CachedQnaResolver,
    QnaEvaluator,
    local_platform,
    make_target,
)
from bigfix_actionscript_runner.substitution import SubstitutionError


def test_local_target():
    t = make_target(find_qna=lambda: "/usr/local/bin/qna")
    assert (t.kind, t.name, t.qna_version) == ("local", "local", None)


def test_ssh_target_splits_user_and_host():
    t = make_target(ssh="admin@192.0.2.10")
    assert (t.kind, t.name, t.user) == ("ssh", "192.0.2.10", "admin")


def test_ssh_target_without_user():
    t = make_target(ssh="winbox")
    assert (t.kind, t.name, t.user) == ("ssh", "winbox", None)


def test_ssh_target_with_at_sign_in_user():
    t = make_target(ssh="me@corp.com@host")
    assert (t.name, t.user) == ("host", "me@corp.com")


def fake_api(answers=None, error=None, error_kind=None, calls=None):
    async def evaluate_client_relevance(expr, targets, **kw):
        if calls is not None:
            calls.append((expr, targets, kw))
        return [SimpleNamespace(answers=answers or [], error=error, error_kind=error_kind)]

    return evaluate_client_relevance


def test_evaluator_returns_answers_and_passes_target_and_timeout():
    calls = []
    ev = QnaEvaluator(make_target(), timeout_s=12, api=fake_api(["macOS"], calls=calls))
    assert ev("name of operating system") == ["macOS"]
    expr, targets, kw = calls[0]
    assert expr == "name of operating system"
    assert targets[0].kind == "local"
    assert kw["timeout_s"] == 12


def test_evaluator_raises_on_relevance_error():
    ev = QnaEvaluator(
        make_target(),
        api=fake_api(error='The operator "x" is not defined.', error_kind="relevance"),
    )
    with pytest.raises(SubstitutionError, match='operator "x" is not defined'):
        ev("x")


def test_evaluator_raises_on_transport_error_with_kind():
    ev = QnaEvaluator(
        make_target(ssh="h"), api=fake_api(error="connection refused", error_kind="transport")
    )
    with pytest.raises(SubstitutionError, match="transport: connection refused"):
        ev("1")


def test_evaluator_counts_calls():
    ev = QnaEvaluator(make_target(), api=fake_api(["1"]))
    ev("a")
    ev("b")
    assert ev.calls == 2


def test_overrides_short_circuit_qna():
    calls = []
    ev = QnaEvaluator(
        make_target(),
        api=fake_api(["real"], calls=calls),
        overrides={"pathname of system folder": "C:\\Windows\\System32"},
    )
    assert ev("pathname of system folder") == ["C:\\Windows\\System32"]
    assert ev("other") == ["real"]
    assert [c[0] for c in calls] == ["other"]


def test_become_for_ssh_targets_that_need_root():
    assert make_target(ssh="user@mini", become=True).become is True
    assert make_target(ssh="user@mini").become is None  # left to bigfix-remote-client-relevance


def test_no_inspector_context_explains_itself():
    ev = QnaEvaluator(
        make_target(), api=fake_api(error="No inspector context.", error_kind="relevance")
    )
    with pytest.raises(SubstitutionError, match="needs a running BigFix client.*--set"):
        ev('value of setting "x" of client')


def test_a_transport_error_without_details_mentions_the_timeout():
    ev = QnaEvaluator(
        make_target(ssh="u@h"), timeout_s=7, api=fake_api(error="h: ", error_kind="transport")
    )
    with pytest.raises(SubstitutionError, match="7 s.*--timeout"):
        ev('descendants of folder "/"')


# --- qna: the installed one, else a downloaded 11.0 (issue #28) --------------


def test_local_target_without_installed_qna_downloads_the_default_version():
    t = make_target(find_qna=lambda: None)
    assert t.qna_version == DEFAULT_QNA_VERSION == "11.0"


def test_local_target_without_installed_qna_downloads_the_inventory_version():
    """--host for a local inventory host: its qna_version replaces the default."""
    t = make_target(find_qna=lambda: None, default_qna_version="10.0")
    assert t.qna_version == "10.0"
    assert make_target(find_qna=lambda: "/q", default_qna_version="10.0").qna_version is None


def test_local_target_with_installed_qna_uses_it():
    """An installed qna matches the real client on this machine, so it wins."""
    t = make_target(find_qna=lambda: "/opt/BESClient/bin/qna")
    assert t.qna_version is None


def test_no_download_keeps_to_the_installed_qna():
    assert make_target(qna_download=False, find_qna=lambda: None).qna_version is None


def test_an_explicit_qna_version_wins_over_an_installed_qna():
    def installed():
        raise AssertionError("no need to look for an installed qna")

    assert make_target(qna_version="11.0.7.61", find_qna=installed).qna_version == "11.0.7.61"


def test_ssh_target_passes_an_explicit_qna_version_through():
    assert make_target(ssh="u@h", qna_version="11.0").qna_version == "11.0"
    # an SSH target's installed qna can't be seen from here, so no default
    assert make_target(ssh="u@h", find_qna=lambda: None).qna_version is None


def test_evaluator_gives_a_caching_resolver_only_when_downloading():
    calls = []
    QnaEvaluator(Target(kind="local", name="local"), api=fake_api(["1"], calls=calls))("a")
    assert "resolver" not in calls[0][2]
    target = Target(kind="local", name="local", qna_version="11.0")
    ev = QnaEvaluator(target, api=fake_api(["1"], calls=calls))
    ev("b")
    ev("c")
    assert isinstance(calls[1][2]["resolver"], CachedQnaResolver)
    # one resolver for the whole run, so its memo spans every expression
    assert calls[1][2]["resolver"] is calls[2][2]["resolver"]


def cache_artifact(cache_dir, version, platform="debian", arch="x86_64", name=None):
    """Lay out an artifact the way bigfix-remote-client-relevance's cache does."""
    folder = cache_dir / "qna" / version / f"{platform}-{arch}"
    folder.mkdir(parents=True)
    artifact = folder / (name or f"BESAgent-{version}-debian10.amd64.deb")
    artifact.write_bytes(b"deb")
    # written only after the checksum matched: the mark of a finished download
    (folder / f"{artifact.name}.sha256").write_text("x  y\n")
    return artifact


def resolver(cache_dir, *, resolve_spec=None, inner=None):
    def no_network_spec(spec, *, cache_dir):
        raise AssertionError("unexpected release index lookup")

    async def no_network_inner(spec, target):
        raise AssertionError("unexpected download")

    return CachedQnaResolver(
        cache_dir=cache_dir,
        resolve_spec=resolve_spec or no_network_spec,
        inner=inner or no_network_inner,
    )


LINUX = Target(kind="local", name="local", platform="debian", arch="x86_64")


def test_resolver_uses_a_cached_artifact_without_downloading(tmp_path):
    artifact = cache_artifact(tmp_path, "11.0.7.61")
    seen = []

    def resolve_spec(spec, *, cache_dir):
        seen.append((spec, cache_dir))
        return "11.0.7.61"

    r = resolver(tmp_path, resolve_spec=resolve_spec)
    got = asyncio.run(r("11.0", LINUX))
    assert (got.version, got.artifact_path) == ("11.0.7.61", artifact)
    # the stream lookup goes through the library's own (24 h) release-index cache
    assert seen == [("11.0", tmp_path)]


def test_resolver_downloads_when_not_cached_and_remembers_it(tmp_path):
    downloads = []

    async def inner(spec, target):
        downloads.append((spec, target.platform, target.arch))
        return ResolvedQna(version=spec, artifact_path=tmp_path / "a.deb")

    r = resolver(tmp_path, resolve_spec=lambda spec, *, cache_dir: "11.0.7.61", inner=inner)
    first = asyncio.run(r("11.0", LINUX))
    second = asyncio.run(r("11.0", LINUX))  # a later expression: a new event loop
    assert first == second
    # an exact version, so the library skips its own release-index fetch
    assert downloads == [("11.0.7.61", "debian", "x86_64")]


def test_resolver_offline_falls_back_to_the_newest_cached_artifact(tmp_path):
    cache_artifact(tmp_path, "11.0.6.137")
    newest = cache_artifact(tmp_path, "11.0.7.61")
    cache_artifact(tmp_path, "10.0.9.21")
    cache_artifact(tmp_path, "11.0.8.1", arch="arm64")  # another arch doesn't count

    def offline(spec, *, cache_dir):
        raise OSError("no network")

    got = asyncio.run(resolver(tmp_path, resolve_spec=offline)("11.0", LINUX))
    assert (got.version, got.artifact_path) == ("11.0.7.61", newest)


def test_resolver_ignores_an_unfinished_download(tmp_path):
    folder = tmp_path / "qna" / "11.0.7.61" / "debian-x86_64"
    folder.mkdir(parents=True)
    (folder / "BESAgent.deb.part").write_bytes(b"half")

    def offline(spec, *, cache_dir):
        raise OSError("no network")

    with pytest.raises(OSError, match="no network"):
        asyncio.run(resolver(tmp_path, resolve_spec=offline)("11.0", LINUX))


def test_resolver_remembers_a_failure_instead_of_retrying_every_expression(tmp_path):
    lookups = []

    def offline(spec, *, cache_dir):
        lookups.append(spec)
        raise OSError("no network")

    r = resolver(tmp_path, resolve_spec=offline)
    for _ in range(2):
        with pytest.raises(OSError, match="no network"):
            asyncio.run(r("11.0", LINUX))
    assert lookups == ["11.0"]


def test_resolver_does_not_hide_a_malformed_spec_behind_the_cache(tmp_path):
    cache_artifact(tmp_path, "11.0.7.61")

    def malformed(spec, *, cache_dir):
        raise ValueError(f"{spec!r} is not a version spec")

    with pytest.raises(ValueError, match="not a version spec"):
        asyncio.run(resolver(tmp_path, resolve_spec=malformed)("11.0.7", LINUX))


def test_resolver_does_not_fall_back_past_a_checksum_mismatch(tmp_path):
    from bigfix_remote_client_relevance.bootstrap.cache import ArtifactCacheError

    cache_artifact(tmp_path, "11.0.6.137")

    async def bad_download(spec, target):
        raise ArtifactCacheError("checksum mismatch for BESAgent.deb")

    r = resolver(tmp_path, resolve_spec=lambda spec, *, cache_dir: "11.0.7.61", inner=bad_download)
    with pytest.raises(ArtifactCacheError, match="checksum mismatch"):
        asyncio.run(r("11.0", LINUX))


# --- the local platform, for picking the right download -----------------------


@pytest.mark.parametrize(
    ("os_release", "expected"),
    [
        ('ID=debian\nVERSION_ID="12"\n', "debian"),
        ("ID=ubuntu\nID_LIKE=debian\n", "ubuntu"),
        ('ID="rocky"\nID_LIKE="rhel centos fedora"\n', "rhel"),
        ('ID=opensuse-leap\nID_LIKE="suse opensuse"\n', "suse"),
    ],
)
def test_local_linux_platform_comes_from_os_release(tmp_path, monkeypatch, os_release, expected):
    """bigfix-remote-client-relevance's local transport always guesses "ubuntu",
    which gave a Debian 12 container a qna too new for its glibc."""
    monkeypatch.setattr("sys.platform", "linux")
    path = tmp_path / "os-release"
    path.write_text(os_release)
    assert local_platform(str(path)) == expected


def test_local_platform_is_left_to_the_library_off_linux(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    assert local_platform(str(tmp_path / "missing")) is None


def test_local_platform_without_os_release_is_left_to_the_library(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    assert local_platform(str(tmp_path / "missing")) is None


def test_a_downloading_local_target_carries_the_platform():
    t = make_target(find_qna=lambda: None, platform_of=lambda: "debian")
    assert (t.qna_version, t.platform) == ("11.0", "debian")


def test_an_installed_qna_needs_no_platform():
    t = make_target(find_qna=lambda: "/usr/bin/qna", platform_of=lambda: "debian")
    assert t.platform is None


def test_the_offline_fallback_warns_in_one_line(tmp_path, caplog):
    """Being offline is expected: one line saying so, not a traceback."""
    cache_artifact(tmp_path, "11.0.7.61")

    def offline(spec, *, cache_dir):
        raise OSError("Failed to resolve 'support.bigfix.com'")

    asyncio.run(resolver(tmp_path, resolve_spec=offline)("11.0", LINUX))
    (warning,) = (r for r in caplog.records if r.levelname == "WARNING")
    assert warning.exc_info is None
    assert "11.0.7.61" in warning.getMessage()
    assert "support.bigfix.com" in warning.getMessage()


# -- one SSH connection for the run's relevance (#51 part 2) ------------------------
#
# These drive the real bigfix-remote-client-relevance orchestrator and
# TransportSSH; only the connection is fake.


class FakeSSHConnection:
    """The SSHRunner slice TransportSSH uses: answers the probes and `n + 1` as qna would."""

    def __init__(self, *, qna_hangs=False) -> None:
        self.qna_hangs = qna_hangs
        self.commands = []
        self.closed = False
        self.dropped = False  # by the far side: sshd keepalive, a NAT timeout
        self.drops_when_used = False  # dropped, but only noticed on the next command

    def is_closed(self):
        return self.dropped

    async def run(self, command, *, input=None, timeout=None):
        if self.drops_when_used:
            self.dropped = True
        if self.dropped:
            raise asyncssh.ConnectionLost("Connection lost")
        self.commands.append(command)
        if command.startswith("uname"):
            return "Linux\ndebian debian\n", "", 0
        if "-showtypes" in command:
            if self.qna_hangs:
                await asyncio.sleep(5)  # finite, so a regression can't hang the suite
            return "".join(f"A: {int(x.split()[0]) + 1}\n" for x in input.split("\n") if x), "", 0
        if "command -v qna" in command:  # qna discovery
            return "/opt/BESClient/bin/qna\n", "", 0
        return "", "", 0

    async def put_file(self, local, remote):
        pass

    async def close(self):
        self.closed = True


def ssh_evaluator(conn, connects, **kwargs):
    async def connect():
        connects.append(1)
        return conn

    return QnaEvaluator(
        Target(kind="ssh", name="h", user="u"), connection_factory=connect, **kwargs
    )


def test_one_ssh_connection_for_the_run():
    conn, connects = FakeSSHConnection(), []
    ev = ssh_evaluator(conn, connects)
    try:
        assert [ev("1 + 1"), ev("2 + 1"), ev("3 + 1")] == [["2"], ["3"], ["4"]]
        assert len(connects) == 1
        assert not conn.closed  # still open for the rest of the run
    finally:
        ev.close()


def test_a_dropped_connection_is_opened_again():
    """A long `wait` leaves the qna connection idle, and the far side may drop
    it; the next expression connects again rather than failing the run."""
    conns = []

    async def connect():
        conns.append(FakeSSHConnection())
        return conns[-1]

    ev = QnaEvaluator(Target(kind="ssh", name="h"), connection_factory=connect)
    try:
        assert ev("1 + 1") == ["2"]
        conns[0].dropped = True
        assert ev("2 + 1") == ["3"]
        assert ev("3 + 1") == ["4"]
        assert len(conns) == 2
    finally:
        ev.close()


def test_a_drop_noticed_only_while_sending_is_retried_once():
    conns = []

    async def connect():
        conns.append(FakeSSHConnection())
        return conns[-1]

    ev = QnaEvaluator(Target(kind="ssh", name="h"), connection_factory=connect)
    try:
        assert ev("1 + 1") == ["2"]
        conns[0].drops_when_used = True
        assert ev("2 + 1") == ["3"]
        assert len(conns) == 2
    finally:
        ev.close()


def test_the_platform_is_probed_once_for_the_run():
    conn = FakeSSHConnection()
    ev = ssh_evaluator(conn, [])
    try:
        for i in range(3):
            ev(f"{i} + 1")
        assert sum(c.startswith("uname") for c in conn.commands) == 1
    finally:
        ev.close()


def test_close_closes_the_connection_once():
    conn = FakeSSHConnection()
    ev = ssh_evaluator(conn, [])
    ev("1 + 1")
    ev.close()
    assert conn.closed
    ev.close()  # again: a no-op


def test_close_without_any_evaluation_is_a_no_op():
    ssh_evaluator(FakeSSHConnection(), []).close()


def test_a_target_that_stops_answering_fails_fast_for_the_rest_of_the_run():
    """The reused transport keeps bigfix-remote-client-relevance's #98 state:
    after two expressions in a row time out, the target is given up on."""
    ev = ssh_evaluator(FakeSSHConnection(qna_hangs=True), [], timeout_s=0.5)
    try:
        for expr in ("1 + 1", "2 + 1"):
            with pytest.raises(SubstitutionError):
                ev(expr)
        started = time.monotonic()
        with pytest.raises(SubstitutionError, match="nothing more is sent"):
            ev("3 + 1")
        assert time.monotonic() - started < 0.4  # no waiting out the timeout again
    finally:
        ev.close()


def test_the_library_releases_a_given_transport_after_every_call():
    """Why the runner's transport defers aclose: the orchestrator calls it at the
    end of every evaluate_client_relevance call. If that ever stops, the
    deferral can go."""
    from bigfix_remote_client_relevance import TransportSSH

    closes = []

    class Counting(TransportSSH):
        async def aclose(self):
            closes.append(1)

    async def connect():
        return FakeSSHConnection()

    transport = Counting("h", connection_factory=connect)

    async def two_calls():
        for expr in ("1 + 1", "2 + 1"):
            await evaluate_client_relevance(
                expr, [Target(kind="ssh", name="h")], transport_factory=lambda _t: transport
            )

    asyncio.run(two_calls())
    assert len(closes) == 2


def test_a_local_target_still_uses_the_api_as_before():
    calls = []
    ev = QnaEvaluator(make_target(), api=fake_api(["1"], calls=calls))
    ev("a")
    assert "transport_factory" not in calls[0][2]
    ev.close()


# -- installed qna first, then the inventory's qna_version (--host, #51 part 3) ------


def scripted_api(results, calls):
    """Answers each call with the next (answers, error, error_kind)."""

    async def evaluate_client_relevance(expr, targets, **kw):
        calls.append((expr, targets[0], kw))
        answers, error, kind = results.pop(0)
        return [SimpleNamespace(answers=answers, error=error, error_kind=kind)]

    return evaluate_client_relevance


SSH = Target(kind="ssh", name="mac-test", user="admin")


@pytest.mark.parametrize(
    "error, kind",
    [
        ("no qna binary found on mac-test; pass qna_path or a qna version", "bootstrap"),
        ("qna exited 139 with no output", "qna"),
    ],
)
def test_the_fallback_qna_is_used_when_the_installed_one_is_missing_or_fails(error, kind, caplog):
    calls = []
    api = scripted_api([([], error, kind), (["2"], None, None), (["3"], None, None)], calls)
    ev = QnaEvaluator(SSH, fallback_qna_version="11.0", api=api)
    with caplog.at_level("WARNING"):
        assert ev("1 + 1") == ["2"]
    assert calls[0][1].qna_version is None  # the installed qna first
    assert calls[1][1].qna_version == "11.0"  # then the fallback
    assert isinstance(calls[1][2]["resolver"], CachedQnaResolver)
    assert ev("2 + 1") == ["3"]
    assert calls[2][1].qna_version == "11.0"  # and for the rest of the run
    assert len(caplog.records) == 1 and "11.0" in caplog.records[0].getMessage()


def test_a_relevance_error_is_not_a_reason_to_fall_back():
    calls = []
    api = scripted_api([([], "The operator x is not defined.", "relevance")], calls)
    ev = QnaEvaluator(SSH, fallback_qna_version="11.0", api=api)
    with pytest.raises(SubstitutionError, match="not defined"):
        ev("x")
    assert len(calls) == 1


def test_when_the_fallback_fails_too_both_reasons_are_given():
    calls = []
    results = [([], "no qna binary found", "bootstrap"), ([], "could not download", "resolve")]
    ev = QnaEvaluator(SSH, fallback_qna_version="11.0", api=scripted_api(results, calls))
    with pytest.raises(SubstitutionError, match=r"could not download.*no qna binary found"):
        ev("1 + 1")


def test_without_a_fallback_the_installed_qnas_error_stands():
    calls = []
    api = scripted_api([([], "no qna binary found", "bootstrap")], calls)
    with pytest.raises(SubstitutionError, match="no qna binary found"):
        QnaEvaluator(SSH, api=api)("1 + 1")
    assert len(calls) == 1


def test_a_local_fallback_downloads_the_build_for_this_machine():
    """Review of #60: with qna installed, the local target had no platform, and
    the library's own guess is ubuntu for any Linux."""
    calls = []
    results = [([], "qna exited 139 with no output", "qna"), (["2"], None, None)]
    local = Target(kind="local", name="local")
    ev = QnaEvaluator(
        local,
        fallback_qna_version="11.0",
        api=scripted_api(results, calls),
        platform_of=lambda: "debian",
    )
    assert ev("1 + 1") == ["2"]
    assert (calls[1][1].qna_version, calls[1][1].platform) == ("11.0", "debian")


@pytest.mark.parametrize(
    "error",
    [
        "sudo could not elevate qna: a password is required; grant passwordless sudo",
        "qna exited -6; qna requires root on macOS and aborts without it",
    ],
)
def test_a_privilege_problem_is_not_a_reason_to_fall_back(error):
    """A downloaded qna needs the same sudo or root: say so, don't hide it."""
    calls = []
    api = scripted_api([([], error, "bootstrap")], calls)
    ev = QnaEvaluator(SSH, fallback_qna_version="11.0", api=api)
    with pytest.raises(SubstitutionError) as e:
        ev("1 + 1")
    assert len(calls) == 1 and "after the installed qna failed" not in str(e.value)


def test_once_the_installed_qna_has_answered_it_is_kept():
    """One expression that crashes qna doesn't switch the whole run."""
    calls = []
    results = [(["2"], None, None), ([], "qna exited 139 with no output", "qna")]
    ev = QnaEvaluator(SSH, fallback_qna_version="11.0", api=scripted_api(results, calls))
    assert ev("1 + 1") == ["2"]
    with pytest.raises(SubstitutionError, match="exited 139"):
        ev("crash")
    assert len(calls) == 2


def test_a_relevance_error_after_the_switch_is_just_the_expressions():
    calls = []
    results = [([], "no qna binary found", "bootstrap"), ([], "x is not defined", "relevance")]
    ev = QnaEvaluator(SSH, fallback_qna_version="11.0", api=scripted_api(results, calls))
    with pytest.raises(SubstitutionError) as e:
        ev("x")
    assert "not defined" in str(e.value) and "after the installed qna" not in str(e.value)


def test_local_platform_skips_lines_without_an_equals_sign(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    path = tmp_path / "os-release"
    path.write_text("# a comment\n\nID = 'debian' \n")
    assert local_platform(str(path)) == "debian"
