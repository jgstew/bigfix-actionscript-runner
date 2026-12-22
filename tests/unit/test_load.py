"""Loading the ActionScript (and relevance) from a .bes file or a plain script file."""

import pytest

from bigfix_actionscript_runner.load import LoadError, is_bes, is_bes_text, load_action

TASK = """<?xml version="1.0" encoding="UTF-8"?>
<BES xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="BES.xsd">
    <Task>
        <Title>My Task</Title>
        <Description>d</Description>
        <Relevance>windows of operating system</Relevance>
        <Relevance><![CDATA[x64 of operating system]]></Relevance>
        <DefaultAction ID="Action1">
            <Description><PreLink>a</PreLink><Link>b</Link><PostLink>c</PostLink></Description>
            <ActionScript MIMEType="application/x-Fixlet-Windows-Shell"><![CDATA[
// default
wait cmd /c echo one
]]></ActionScript>
        </DefaultAction>
        <Action ID="Action2">
            <Description><PreLink>a</PreLink><Link>b</Link><PostLink>c</PostLink></Description>
            <ActionScript MIMEType="application/x-Fixlet-Windows-Shell"><![CDATA[wait cmd /c echo two]]></ActionScript>
        </Action>
        <Action ID="Action3">
            <Description><PreLink>a</PreLink><Link>b</Link><PostLink>c</PostLink></Description>
            <ActionScript MIMEType="application/x-sh"><![CDATA[#!/bin/sh
echo hi]]></ActionScript>
        </Action>
    </Task>
</BES>
"""

SINGLE = """<?xml version="1.0" encoding="UTF-8"?>
<BES xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="BES.xsd">
    <SingleAction>
        <Title>One Off</Title>
        <Relevance>true</Relevance>
        <ActionScript MIMEType="application/x-Fixlet-Windows-Shell">delete __createfile</ActionScript>
    </SingleAction>
</BES>
"""


def write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return p


def test_default_action_is_used(tmp_path):
    a = load_action(write(tmp_path, "t.bes", TASK))
    assert a.title == "My Task"
    assert a.action_id == "Action1"
    assert "echo one" in a.script
    assert a.relevance == ["windows of operating system", "x64 of operating system"]


def test_pick_an_action_by_id(tmp_path):
    a = load_action(write(tmp_path, "t.bes", TASK), action_id="Action2")
    assert a.script == "wait cmd /c echo two"


def test_line_offset_points_into_the_file(tmp_path):
    p = write(tmp_path, "t.bes", TASK)
    a = load_action(p)
    lines = p.read_text().splitlines()
    idx = a.script.splitlines().index("wait cmd /c echo one")
    assert lines[a.first_line - 1 + idx] == "wait cmd /c echo one"


def test_unknown_action_id(tmp_path):
    with pytest.raises(LoadError, match="Action9.*Action1, Action2, Action3"):
        load_action(write(tmp_path, "t.bes", TASK), action_id="Action9")


def test_non_actionscript_mime_type_is_refused(tmp_path):
    with pytest.raises(LoadError, match="application/x-sh"):
        load_action(write(tmp_path, "t.bes", TASK), action_id="Action3")


def test_single_action(tmp_path):
    a = load_action(write(tmp_path, "s.bes", SINGLE))
    assert (a.title, a.action_id, a.script, a.relevance) == (
        "One Off",
        None,
        "delete __createfile",
        ["true"],
    )


def test_analysis_has_no_action(tmp_path):
    analysis = '<?xml version="1.0"?><BES><Analysis><Title>A</Title><Relevance>true</Relevance></Analysis></BES>'
    with pytest.raises(LoadError, match="no action"):
        load_action(write(tmp_path, "a.bes", analysis))


def test_plain_actionscript_file(tmp_path):
    a = load_action(write(tmp_path, "x.bas", "delete __createfile\n"))
    assert (a.title, a.script, a.relevance, a.first_line) == (
        "x.bas",
        "delete __createfile\n",
        [],
        1,
    )


def test_crlf_is_normalized(tmp_path):
    p = tmp_path / "x.bas"
    p.write_bytes(b"delete a\r\ndelete b\r\n")
    assert load_action(p).script == "delete a\ndelete b\n"


# --- malformed content -----------------------------------------------------------


def test_invalid_xml(tmp_path):
    with pytest.raises(LoadError, match="not valid XML"):
        load_action(write(tmp_path, "x.bes", "<BES><Task>"))


def test_bes_without_content(tmp_path):
    with pytest.raises(LoadError, match="no Task, Fixlet or SingleAction"):
        load_action(write(tmp_path, "x.bes", "<BES><Property/></BES>"))


def test_single_action_without_actionscript(tmp_path):
    with pytest.raises(LoadError, match="SingleAction has no ActionScript"):
        load_action(
            write(tmp_path, "x.bes", "<BES><SingleAction><Title>t</Title></SingleAction></BES>")
        )


def test_action_without_actionscript(tmp_path):
    bes = "<BES><Task><Title>t</Title><DefaultAction ID='Action1'/></Task></BES>"
    with pytest.raises(LoadError, match="Action1 has no ActionScript"):
        load_action(write(tmp_path, "x.bes", bes))


def test_fixlet_actions_load_like_task_actions(tmp_path):
    a = load_action(write(tmp_path, "f.bes", TASK.replace("Task>", "Fixlet>")), "Action2")
    assert a.script.strip() == "wait cmd /c echo two"


def test_bes_content_is_recognized_whatever_the_extension(tmp_path):
    """Exports are sometimes saved as .bes.xml or .xml."""
    for name in ("t.bes.xml", "t.xml", "T.BES"):
        a = load_action(write(tmp_path, name, TASK))
        assert (a.title, a.action_id) == ("My Task", "Action1")


# -- characterization (#68): pinned before this code moves upstream -----------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<BES>", True),
        ("<bes>", True),
        ("\ufeff \t\r\n<BES>", True),  # a BOM and whitespace before the root
        ('<?xml version="1.0"?>\n<BES>', True),
        ('<?xml version="1.0"?>\n<Other/>', False),
        ("<?xml version='1.0'?>" + " " * 1990 + "<BES>", False),  # past the first 2000 chars
        ("wait cmd /c echo <BES>", False),
        ("", False),
        ("<BESAPI>", True),  # any root that starts with "<bes"
    ],
)
def test_is_bes_text(text, expected):
    assert is_bes_text(text) is expected


def test_is_bes_trusts_the_bes_extension_without_reading(tmp_path):
    assert is_bes(tmp_path / "missing.BES") is True  # never opened


def test_is_bes_sniffs_other_extensions(tmp_path):
    assert is_bes(write(tmp_path, "t.xml", TASK)) is True
    assert is_bes(write(tmp_path, "t.txt", "wait cmd /c echo hi")) is False
    bom = tmp_path / "bom.xml"
    bom.write_bytes(b"\xef\xbb\xbf" + TASK.encode())
    assert is_bes(bom) is True
    binary = tmp_path / "bin.dat"
    binary.write_bytes(b"\xff\xfe<BES>")  # undecodable bytes are replaced, not an error
    assert is_bes(binary) is False


def test_a_utf8_bom_is_dropped(tmp_path):
    bes = tmp_path / "t.bes"
    bes.write_bytes(b"\xef\xbb\xbf" + TASK.encode())
    assert load_action(bes).title == "My Task"
    plain = tmp_path / "t.txt"
    plain.write_bytes(b"\xef\xbb\xbfwait cmd /c echo hi\r\n")
    assert load_action(plain).script == "wait cmd /c echo hi\n"


def test_the_mime_type_defaults_to_actionscript(tmp_path):
    no_mime = TASK.replace(' MIMEType="application/x-Fixlet-Windows-Shell"', "")
    assert load_action(write(tmp_path, "t.bes", no_mime)).action_id == "Action1"


def test_a_single_action_with_another_mime_type_is_refused(tmp_path):
    other = SINGLE.replace("application/x-Fixlet-Windows-Shell", "application/x-sh")
    with pytest.raises(LoadError, match=r"^the SingleAction is a application/x-sh script"):
        load_action(write(tmp_path, "s.bes", other))


def test_the_mime_error_names_the_action(tmp_path):
    with pytest.raises(LoadError, match=r"^Action3 is a application/x-sh script, not ActionScript"):
        load_action(write(tmp_path, "t.bes", TASK), "Action3")


def test_without_a_default_action_the_first_action_is_used(tmp_path):
    no_default = TASK.replace("DefaultAction", "Action")
    assert load_action(write(tmp_path, "t.bes", no_default)).action_id == "Action1"


def test_an_unknown_id_lists_ids_with_a_placeholder_for_a_missing_one(tmp_path):
    no_id = TASK.replace('<Action ID="Action2">', "<Action>")
    with pytest.raises(LoadError, match=r"it has Action1, \?, Action3$"):
        load_action(write(tmp_path, "t.bes", no_id), "Action9")


def test_empty_script_and_title(tmp_path):
    bare = """<BES><Task><Relevance/><DefaultAction ID="A"><ActionScript/></DefaultAction></Task></BES>"""
    a = load_action(write(tmp_path, "t.bes", bare))
    assert (a.title, a.script, a.relevance, a.first_line) == ("", "", [""], 1)


def test_the_first_content_element_wins(tmp_path):
    two = """<BES><Analysis><Title>A</Title></Analysis><Task><Title>T</Title></Task></BES>"""
    with pytest.raises(LoadError, match="this Analysis has no action"):
        load_action(write(tmp_path, "t.bes", two))


@pytest.mark.parametrize("name", ["t.txt", "t.bes"])
def test_a_file_that_is_not_utf8_is_a_decode_error_not_a_load_error(tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"x \xe9 y")  # a Latin-1 byte, not UTF-8
    with pytest.raises(UnicodeDecodeError):
        load_action(path)


def test_only_crlf_is_normalized_a_lone_cr_stays(tmp_path):
    path = tmp_path / "t.txt"
    path.write_bytes(b"a\rb\r\nc")
    assert load_action(path).script == "a\rb\nc"


def test_the_title_is_stripped(tmp_path):
    bes = TASK.replace("<Title>My Task</Title>", "<Title>  My Task \n</Title>")
    assert load_action(write(tmp_path, "t.bes", bes)).title == "My Task"


def test_messages_for_an_action_without_an_id(tmp_path):
    other = """<BES><Task><DefaultAction><ActionScript MIMEType="application/x-sh">x</ActionScript>
</DefaultAction></Task></BES>"""
    with pytest.raises(LoadError, match=r"^the action is a application/x-sh script"):
        load_action(write(tmp_path, "m.bes", other))
    missing = "<BES><Task><DefaultAction></DefaultAction></Task></BES>"
    with pytest.raises(LoadError, match=r"^None has no ActionScript$"):
        load_action(write(tmp_path, "n.bes", missing))


@pytest.mark.parametrize(("start", "expected"), [(1996, True), (1997, False)])
def test_is_bes_text_looks_for_bes_in_the_first_2000_chars(start, expected):
    # "<bes" at 1996 ends exactly at char 2000; at 1997 it is cut off
    assert is_bes_text("<?xml?>" + " " * (start - 7) + "<BES>") is expected


def test_first_line_is_where_the_script_text_first_appears(tmp_path):
    """Found with raw.find(script): text equal to the script earlier in the
    file (here the Title) wins over the ActionScript itself (line 3)."""
    bes = """<BES><Task><Title>wait x</Title>
<DefaultAction ID="A"><ActionScript>
wait x</ActionScript></DefaultAction></Task></BES>"""
    assert load_action(write(tmp_path, "t.bes", bes)).first_line == 1
    assert (
        load_action(write(tmp_path, "u.bes", bes.replace("<Title>wait x", "<Title>T"))).first_line
        == 3
    )
