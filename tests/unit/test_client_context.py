"""Client-context inspectors are simulated on the parse tree, not with regexes.

qna has no running client behind it, so an action's parameters, its id and
exit code, the current site's folder and the download folder all fail there
with "No inspector context". `simulate` replaces each with the literal a
running client would have produced, from a `ClientContext`, and reports what
it couldn't.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from bigfix_actionscript_runner.client_context import (
    NO_CONTEXT_INSPECTORS,
    NO_OBJECT_GLOBALS,
    ClientContext,
    Server,
    simulate,
)

DUMPS = Path(__file__).resolve().parent.parent / "data" / "client_context"


def ctx(**kw):
    defaults = {
        "parameters": {"temp": "/sb/tmp", "q": 'say "hi" 100%', "archive": "yr.tar.gz"},
        "action_id": 12345,
        "exit_code": 0,
        "site_folder": "/sb/site",
        "data_folder": "/sb/__BESData",
        "download_folder": "/sb/site/__Download",
    }
    defaults.update(kw)
    return ClientContext(**defaults)


def text(expr, context=None):
    return simulate(expr, context or ctx()).text


# -- parameters ---------------------------------------------------------------


@pytest.mark.parametrize(
    "expr",
    ['parameter "temp"', 'parameter "temp" of action', 'parameter "temp" of active action'],
)
def test_a_set_parameter_is_its_string(expr):
    assert text(expr) == '"/sb/tmp"'


def test_a_parameter_inside_a_larger_expression():
    assert text('folder (parameter "temp" & "/results")') == 'folder ("/sb/tmp" & "/results")'


def test_a_parameter_value_is_percent_escaped():
    assert text('parameter "q"') == '"say %22hi%22 100%25"'


def test_an_unset_parameter_is_left_as_written_and_reported():
    result = simulate('parameter "nope" & "x"', ctx())
    assert result.text == 'parameter "nope" & "x"'
    assert [u.text for u in result.unresolved] == ['parameter "nope"']
    assert "not set" in result.unresolved[0].reason


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ('exists parameter "temp"', "true"),
        ('exists parameter "nope"', "false"),
        ('not exists parameter "temp"', "false"),
        ('not exists parameter "nope"', "true"),
        ('exists parameter "nope" of action', "false"),
        ('not exists parameter "nope" of active action', "true"),
    ],
)
def test_exists_parameter_is_whether_it_is_set(expr, expected):
    result = simulate(expr, ctx())
    assert result.text == expected
    assert result.unresolved == ()


def test_exists_parameter_inside_a_condition():
    assert text('if exists parameter "nope" then parameter "nope" else "x"') == (
        'if false then parameter "nope" else "x"'
    )


# -- the action ---------------------------------------------------------------


def test_id_and_exit_code_of_the_action():
    assert text("id of action") == "12345"
    assert text("id of active action") == "12345"
    assert text("exit code of action = 0", ctx(exit_code=3)) == "3 = 0"
    assert text("exists (exit codes of active action) whose (it = 0)") == (
        "exists (0) whose (it = 0)"
    )


def test_a_negative_exit_code_is_parenthesized():
    assert text("exit code of action", ctx(exit_code=-1)) == "(-1)"


def test_unknown_action_values_are_left_and_reported():
    result = simulate("id of action", ctx(action_id=None))
    assert result.text == "id of action"
    assert len(result.unresolved) == 1


def test_computer_id_is_simulated_inside_a_larger_expression():
    """#29: the rest of the expression is still qna's."""
    assert text('"/logs/" & computer id as string & ".log"', ctx(computer_id=1)) == (
        '"/logs/" & 1 as string & ".log"'
    )
    assert text("(computer id) = 7", ctx(computer_id=7)) == "(7) = 7"


def test_computer_id_without_a_value_is_left_and_reported():
    result = simulate("computer id", ctx())
    assert result.text == "computer id"
    assert len(result.unresolved) == 1


# -- folders ------------------------------------------------------------------


def test_client_folder_of_current_site():
    assert text('pathname of folder "__Download" of client folder of current site') == (
        'pathname of folder "__Download" of folder "/sb/site"'
    )
    assert text("client folders of current site") == 'folders "/sb/site"'


def test_data_folder_of_client():
    assert text("data folder of client") == 'folder "/sb/__BESData"'
    assert text('pathname of folders "Logs" of data folders of client') == (
        'pathname of folders "Logs" of folders "/sb/__BESData"'
    )


def test_unknown_folders_keep_the_real_inspectors():
    # a remote target's real client folders: left for the client to answer
    unknown = ctx(site_folder=None, data_folder=None)
    assert text("client folder of current site", unknown) == "client folder of current site"
    assert text("data folder of client", unknown) == "data folder of client"


def test_download_folder_and_files():
    assert text("pathname of download folder") == 'pathname of folder "/sb/site/__Download"'
    assert text('download file "a.zip"') == 'file "/sb/site/__Download/a.zip"'
    assert text('pathname of download file (parameter "archive")') == (
        'pathname of file "/sb/site/__Download/yr.tar.gz"'
    )


def test_download_file_of_an_unknown_name_is_reported():
    result = simulate('download file (parameter "nope")', ctx())
    assert result.text == 'download file (parameter "nope")'
    assert {u.text for u in result.unresolved} >= {'download file (parameter "nope")'}


def test_windows_download_folder_uses_its_separator():
    windows = ctx(download_folder="C:\\sb\\site\\__Download")
    assert text('download file "a.zip"', windows) == 'file "C:\\sb\\site\\__Download\\a.zip"'


# -- what is not touched ------------------------------------------------------


def test_string_literals_are_not_rewritten():
    assert text('"id of action" & name of operating system') == (
        '"id of action" & name of operating system'
    )


def test_matching_is_case_insensitive():
    assert text("ID OF ACTION") == "12345"
    assert text('EXISTS PARAMETER "nope"') == "false"


def test_a_parse_error_leaves_the_text_and_says_so():
    result = simulate('exists (parameter "x"', ctx())
    assert result.text == 'exists (parameter "x"'
    assert result.parse_error


def test_an_unsimulated_client_context_inspector_is_reported():
    result = simulate("pending restart", ctx())
    assert result.text == "pending restart"
    assert [u.text for u in result.unresolved] == ["pending restart"]
    assert "running BigFix client" in result.unresolved[0].reason


# -- the evidence -------------------------------------------------------------


def _dump_rows():
    for dump in sorted(DUMPS.glob("qna_*.tsv")):
        for line in dump.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                signature, _probe, outcome, detail = (line.split("\t") + [""])[:4]
                yield signature, outcome, detail


def _dump_outcomes():
    outcomes: dict[str, set[str]] = {}
    for signature, outcome, _detail in _dump_rows():
        outcomes.setdefault(signature, set()).add(outcome)
    return outcomes


def test_the_table_is_exactly_what_qna_reported_as_needing_a_client():
    outcomes = _dump_outcomes()
    assert outcomes, f"no qna dumps in {DUMPS}"
    reported = {sig for sig, seen in outcomes.items() if "no-context" in seen}
    assert set(NO_CONTEXT_INSPECTORS) == reported


# -- from review ----------------------------------------------------------------


def test_a_very_long_expression_does_not_overflow_the_stack():
    # the analyzer parses long flat chains; the walk over them must not recurse per level
    result = simulate(" or ".join(['parameter "temp" = "x"'] * 3000), ctx())
    assert "parameter" not in result.text
    assert result.text.startswith('"/sb/tmp" = "x" or ')


def test_a_grouped_property_is_a_global():
    # `(prop) of obj` evaluates prop against the world, so it is the global parameter
    assert text('(parameter "temp") of file "x"') == '("/sb/tmp") of file "x"'


def test_a_numbered_action_is_not_the_running_one():
    for expr in ("id of action 3", "exit code of action 3", 'parameter "temp" of action 3'):
        result = simulate(expr, ctx())
        assert result.text == expr
        assert result.unresolved, expr


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ('exists parameter "nope" whose (it = "y")', "false"),
        ('not exists parameter "nope" whose (it = "y")', "true"),
        ('exists parameter "nope" as lowercase', "false"),
        ('exists parameter (parameter "archive")', "false"),
        ('exists parameter "temp" whose (it = "y")', 'exists "/sb/tmp" whose (it = "y")'),
        ('exists parameters "nope"', "false"),
        ('parameters "temp"', '"/sb/tmp"'),
    ],
)
def test_exists_over_a_filtered_or_cast_parameter(expr, expected):
    assert text(expr) == expected


def test_a_parameter_name_is_matched_as_written_first():
    # the executor stores names as the script wrote them, escapes and all
    assert text('parameter "x%20y"', ctx(parameters={"x%20y": "RAW"})) == '"RAW"'
    assert text('parameter "x%20y"', ctx(parameters={"x y": "DECODED"})) == '"DECODED"'


def test_the_current_site_is_reported_when_not_simulated():
    # qna has no current site ("nonexistent object"), so leaving it is a failure to come
    unknown = ctx(site_folder=None)
    for expr in ("client folder of current site", "name of current site"):
        result = simulate(expr, unknown)
        assert result.text == expr
        assert [u.text for u in result.unresolved] == ["current site"], expr


def test_the_untaken_branch_keeps_an_unset_parameter():
    # qna evaluates lazily: `if false then parameter "nope" else ...` answers the
    # else branch (checked against qna 10.0.16.61 on macOS), so it is left alone
    result = simulate('if exists parameter "nope" then parameter "nope" else "d"', ctx())
    assert result.text == 'if false then parameter "nope" else "d"'


def test_the_absent_objects_are_exactly_what_qna_had_no_object_for():
    # "no-object" rows name their object path; one that is itself no-context
    # is already covered by the table above
    absent = {
        detail.split(":")[0] for _sig, outcome, detail in _dump_rows() if outcome == "no-object"
    }
    assert absent - set(NO_CONTEXT_INSPECTORS) == set(NO_OBJECT_GLOBALS)


def test_computer_ids_plural_is_simulated_too():
    assert text("computer ids", ctx(computer_id=7)) == "7"


# -- #64: the running action's own state --------------------------------------

START = datetime(2026, 12, 19, 22, 28, 52, tzinfo=UTC)


@pytest.mark.parametrize("prop", ["active start time", "last active time", "last change time"])
def test_the_action_times_are_the_run_start(prop):
    # the format `action issue date` already uses, which qna reads `as time`
    assert text(f"{prop} of active action", ctx(start_time=START)) == (
        '("Sat, 19 Dec 2026 22:28:52 +0000" as time)'
    )
    assert text(f"now - {prop} of action < 1 * hour", ctx(start_time=START)) == (
        'now - ("Sat, 19 Dec 2026 22:28:52 +0000" as time) < 1 * hour'
    )


def test_the_action_times_without_a_start_are_reported():
    result = simulate("active start time of action", ctx())
    assert result.text == "active start time of action"
    assert len(result.unresolved) == 1


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("active of action", "true"),
        ("pending of active action", "false"),
        ("waiting for download of action", "false"),
        ("download failure of action", "false"),
        ("group leader of action", "false"),
        ("locked of action lock state", "false"),
        ("pending login of action", "false"),
        ("pending restart of action", "false"),
        ("pending restart", "false"),
        ('pending restart "kb123"', "false"),
    ],
)
def test_a_running_actions_state(expr, expected):
    assert text(expr, ctx(running=True)) == expected


def test_a_running_actions_state_is_unknown_outside_one():
    for expr in ("active of action", "group leader of action", "pending restart"):
        result = simulate(expr, ctx())
        assert result.text == expr, expr
        assert result.unresolved, expr


def test_a_restart_the_script_asked_for_is_pending():
    asked = ctx(running=True, restart_pending=True, restart_names=("kb123",))
    assert text("pending restart", asked) == "true"
    assert text("pending restart of action", asked) == "true"
    assert text('pending restart "kb123"', asked) == "true"
    assert text('pending restart "other"', asked) == "false"
    assert text("pending restart names", asked) == '("kb123")'


def test_no_restart_names_is_an_empty_set_of_strings():
    # relevance has no empty literal; a filtered-out list is a typed, plural empty set
    # (one filtered string is singular: `concatenation of` it errors in qna)
    assert text("number of pending restart names", ctx(running=True)) == (
        'number of ((""; "") whose (false))'
    )


def test_a_login_the_script_asked_for_is_pending():
    assert text("pending login of action", ctx(running=True, login_pending=True)) == "true"


def test_the_global_pending_login_is_left_to_qna():
    # qna answers it (from the machine), unlike `pending login of <action>`
    result = simulate("pending login", ctx(running=True))
    assert (result.text, result.unresolved) == ("pending login", ())


def test_a_numbered_action_keeps_its_state_inspectors():
    result = simulate("active of action 3", ctx(running=True))
    assert result.text == "active of action 3"


# -- #64: download path ---------------------------------------------------------


def test_download_path_is_the_download_folder_and_name_as_a_string():
    assert text('download path "setup.exe"') == '"/sb/site/__Download/setup.exe"'
    assert text('download path "a.zip"', ctx(download_folder="C:\\sb\\__Download")) == (
        '"C:\\sb\\__Download\\a.zip"'
    )


def test_download_path_of_an_unknown_name_is_reported():
    result = simulate("download path (name of file 1)", ctx())
    assert result.unresolved


# -- #64 review: what stays as written -----------------------------------------


def test_an_indexed_state_property_is_not_the_plain_one():
    # `pending restart "x" of action` asks about one name; the plain answer is wrong
    asked = ctx(running=True, restart_pending=True)
    for expr in ('pending restart "x" of action', 'active "x" of action'):
        assert text(expr, asked) == expr, expr


def test_plural_action_times_are_simulated_too():
    assert text("active start times of action", ctx(start_time=START)) == (
        '("Sat, 19 Dec 2026 22:28:52 +0000" as time)'
    )


def test_a_restart_name_matches_as_written_or_decoded():
    # like a parameter name: the script stored it as written, relevance decodes %xx
    asked = ctx(running=True, restart_pending=True, restart_names=("a%20b",))
    assert text('pending restart "a%20b"', asked) == "true"
    assert text('pending restart "a b"', ctx(running=True, restart_names=("a b",))) == "true"


# -- characterization (#68): pinned before this code moves upstream -----------


def test_relevance_string_escapes_only_percent_and_quote():
    from bigfix_actionscript_runner.client_context import relevance_string

    assert relevance_string("") == '""'
    assert relevance_string('100% "x"') == '"100%25 %22x%22"'
    assert relevance_string("%22") == '"%2522"'
    # control characters and non-ASCII pass through as they are (not %xx-escaped)
    assert relevance_string("a\nb\tc\x00\x1f\x7fé") == '"a\nb\tc\x00\x1f\x7fé"'


def test_a_literal_name_is_tried_as_written_then_utf8_decoded():
    """%xx escapes are decoded with urllib.parse.unquote: UTF-8, so a lone
    byte that isn't UTF-8 becomes U+FFFD rather than one Latin-1 character."""
    assert text('parameter "a%20b"', ctx(parameters={"a b": "v"})) == '"v"'
    assert text('parameter "a%20b"', ctx(parameters={"a%20b": "raw"})) == '"raw"'
    both = ctx(parameters={"a%20b": "raw", "a b": "decoded"})
    assert text('parameter "a%20b"', both) == '"raw"'  # as written wins
    assert text('parameter "%C3%A9"', ctx(parameters={"é": "u"})) == '"u"'
    assert text('parameter "%E9"', ctx(parameters={"é": "l"})) == 'parameter "%E9"'
    assert text('parameter "%E9"', ctx(parameters={"\ufffd": "r"})) == '"r"'
    # unquote, not unquote_plus: `+` stays a plus
    assert text('parameter "a+b"', ctx(parameters={"a b": "space"})) == 'parameter "a+b"'
    assert text('parameter "a+b"', ctx(parameters={"a+b": "plus"})) == '"plus"'
    # decoded once: %25 becomes a `%` that is not decoded again
    assert text('parameter "%2541"', ctx(parameters={"%41": "once"})) == '"once"'
    assert text('parameter "%2541"', ctx(parameters={"A": "twice"})) == 'parameter "%2541"'
    # a malformed escape is kept as written while the rest is decoded
    assert text('parameter "%zz%41"', ctx(parameters={"%zzA": "v"})) == '"v"'
    assert text('parameter "5%%41"', ctx(parameters={"5%A": "v"})) == '"v"'


def test_download_names_are_utf8_decoded_too():
    assert text('download path "%C3%A9"', ctx(download_folder="/d")) == '"/d/é"'
    assert text('download path "%E9"', ctx(download_folder="/d")) == '"/d/\ufffd"'


def test_an_unset_parameter_of_the_running_action_is_reported_once():
    result = simulate('parameter "zz" of action', ctx())
    assert result.text == 'parameter "zz" of action'
    assert [u.reason for u in result.unresolved] == [
        "the parameter is not set (a client fails on it too)"
    ]


def test_a_parameter_named_by_an_expression():
    assert text('parameter (parameter "archive")', ctx(parameters={"archive": "n", "n": "v"})) == (
        '"v"'
    )
    result = simulate('parameter ("a" & "b")', ctx())
    assert result.text == 'parameter ("a" & "b")'
    assert [u.text for u in result.unresolved] == ['parameter ("a" & "b")']


def test_download_path_and_file_without_a_name():
    for expr in ("download path", "download file"):
        result = simulate(expr, ctx())
        assert result.text == expr
        assert [u.reason for u in result.unresolved] == [
            "no download folder or file name to simulate it with"
        ]


def test_a_pending_restart_named_by_a_parameter():
    asked = ctx(running=True, parameters={"n": "kb123"}, restart_names=("kb123",))
    assert text('pending restart (parameter "n")', asked) == "true"
    assert text('pending restart (parameter "n")', ctx(running=True, parameters={"n": "x"})) == (
        "false"
    )


def test_a_pending_restart_name_that_needs_evaluating_is_unresolved():
    result = simulate('pending restart ("kb" & "123")', ctx(running=True))
    assert result.text == 'pending restart ("kb" & "123")'
    assert [u.reason for u in result.unresolved] == [
        "no restart name to look up without evaluating"
    ]
    unset = simulate('pending restart (parameter "missing")', ctx(running=True))
    assert [u.text for u in unset.unresolved] == [
        'pending restart (parameter "missing")',
        '(parameter "missing")',  # the index node, parentheses included
    ]


def test_a_pending_restart_literal_is_decoded_like_a_parameter_name():
    asked = ctx(running=True, restart_names=("kb 1",))
    assert text('pending restart "kb%201"', asked) == "true"


def test_simulate_without_an_expression_or_with_a_parse_error():
    empty = simulate("", ctx())
    assert (empty.text, empty.replaced, empty.unresolved) == ("", (), ())
    assert empty.parse_error
    broken = simulate('parameter "temp" &', ctx())
    assert broken.text == 'parameter "temp" &'
    assert broken.parse_error and not broken.replaced


def test_simulate_reports_replacements_in_order():
    result = simulate('parameter "archive" & parameter "temp"', ctx())
    assert result.text == '"yr.tar.gz" & "/sb/tmp"'
    assert [(r.start, r.end, r.text) for r in result.replaced] == [
        (0, 19, '"yr.tar.gz"'),
        (22, 38, '"/sb/tmp"'),
    ]


def test_a_parameter_without_a_name_is_left_to_the_evaluator():
    result = simulate("x & parameter", ctx())
    assert result.text == "x & parameter"
    assert [(u.text, u.reason) for u in result.unresolved] == [
        ("parameter", "needs a running BigFix client; no value to simulate it with")
    ]


# -- #64: what an installed client says ------------------------------------------

SERVERS = {
    "selected_server": Server("relay.example", 52311),
    "registration_server": Server("reg.example", 52311),
    "root_server": Server("root.example", None),
}


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("name of selected server", '"relay.example"'),
        ("port number of selected server", "52311"),
        ("name of registration server", '"reg.example"'),
        ("host name of root server", '"root.example"'),
        (
            'name of selected server & ":" & port number of selected server as string',
            '"relay.example" & ":" & 52311 as string',
        ),
    ],
)
def test_the_servers_the_installed_client_names(expr, expected):
    assert text(expr, ctx(**SERVERS)) == expected


def test_an_unknown_server_is_reported():
    result = simulate("name of selected server", ctx())
    assert result.text == "name of selected server"
    assert result.unresolved


def test_other_server_properties_are_left_as_written():
    for expr in ("id of root server", "version of registration server"):
        assert text(expr, ctx(**SERVERS)) == expr, expr


def test_a_server_without_a_port_leaves_the_port():
    result = simulate("port number of selected server", ctx(selected_server=Server("r", None)))
    assert result.text == "port number of selected server"
    assert result.unresolved


def test_a_running_action_is_never_locked():
    # a locked client wouldn't run the action at all
    assert text("locked of action lock state", ctx(running=True, locked=True)) == "false"


def test_the_installed_clients_lock_answers_outside_an_action():
    # the item's relevance: the lock is the client's, not the action's
    assert text("locked of action lock state", ctx(locked=True)) == "true"
    assert text("locked of action lock state", ctx(locked=False)) == "false"


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("names of selected server", '"relay.example"'),
        ("port number of registration server", "52311"),
        ("port numbers of root server", "443"),
    ],
)
def test_plural_and_port_forms_of_the_servers(expr, expected):
    servers = {**SERVERS, "root_server": Server("root.example", 443)}
    assert text(expr, ctx(**servers)) == expected
