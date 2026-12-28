import codecs
import json
import re
import subprocess
import sys

import pytest

from conftest import init_repo, run_lint, tackbox_env
from tackbox import scopes


def _lint(root, files):
    """Exit code, (file, rule, line, marker line) per finding, messages, checked files."""
    for name, content in files.items():
        (root / name).write_bytes(content if isinstance(content, bytes) else content.encode())
    (root / "paths").write_text("\n".join(files), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "tackbox.pslint", "--files-from", "paths", "--machine"],
        cwd=root, env=tackbox_env(), capture_output=True, text=True, encoding="utf-8",
    )
    assert result.stderr == ""
    records = [json.loads(line) for line in result.stdout.splitlines()]
    findings = [record for record in records if "rule" in record]
    assert all(finding["suppressed"] == (finding["marker_line"] is not None) for finding in findings)
    return (result.returncode,
            [(f["file"], f["rule"], f["line"], f["marker_line"]) for f in findings],
            [f["message"] for f in findings],
            [record["checked"] for record in records if "checked" in record])


def _markers(name, raw):
    result = scopes.resolve_content(name, raw, re.compile("(?:no-report|check-skip):"))
    assert not result.unresolvable
    return [(marker.address, marker.line) for marker in result.markers]


def test_swallowed_errors_and_disabled_checks(tmp_path):
    code, findings, _, checked = _lint(tmp_path, {"Run.PS1": '''try { Get-Item $x } CATCH {}
try { a } catch [System.IO.IOException] { ; # nothing to do
    ;
} catch { throw } finally {}
trap [Exception] { ; <# go on #> Continue; }
try { a } catch { Write-Error -ErrorRecord $_ }
try { a } catch { try { b } catch {} }
trap {}
trap { break }
trap { Write-Warning $_; continue }; trap { continue; a }
$text = "$x try { a } catch {}"
$table = @{ catch = {}; trap = { continue } }
Invoke-Text catch {}; catch 1
function Get-It {
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSUseApprovedVerbs', '')]
    [CmdletBinding()]
    param (
        [Other.SuppressMessage('A', '')]
        [system.diagnostics.codeanalysis.suppressmessage('A', '')]
        [string]$Name
    )
    [Diagnostics.CodeAnalysis.SuppressMessageAttribute]::new('A', '')
    '[Diagnostics.CodeAnalysis.SuppressMessage()]'
}
'''})
    assert findings == [("Run.PS1", rule, line, None) for rule, line in [
        ("PS001", 1), ("PS001", 2), ("PS002", 5), ("PS001", 7), ("PS003", 15), ("PS003", 19),
    ]]
    assert (code, checked) == (1, ["Run.PS1"])


def test_a_comment_does_not_hide_the_attribute_name(tmp_path):
    name = "Diagnostics.CodeAnalysis.SuppressMessage"
    _, findings, _, _ = _lint(tmp_path, {
        "line.ps1": f'[# cleanup\n{name}("abc", "") ]param()\n',
        "block.ps1": f'[ <# note #> {name}("abc", "") ]param()\n',
        "marked.ps1": f'# check-skip: the names come from the protocol\n[# cleanup\n{name}("abc", "") ]param()\n',
        "other.ps1": f'[ <# {name} #> Other.SuppressMessage("abc", "") ]param()\n',
    })
    assert findings == [("line.ps1", "PS003", 1, None), ("block.ps1", "PS003", 1, None), ("marked.ps1", "PS003", 2, 1)]


def test_expandable_strings_hold_text_and_live_code(tmp_path):
    script = '''$page = @"
made by $(try { Get-Item $name } catch {})
$name
# no-report: this line is text, not a marker
$(try { Get-Item $name } catch {})
$name # no-report: so is this, with `$(5) <# and #> in it
$(
# no-report: the title is optional on this page
try { Get-Item $name } catch {}
)
"@
$line = "$name
# no-report: text again $(try { a } catch {})"
'''
    _, findings, _, _ = _lint(tmp_path, {"page.ps1": script})
    assert findings == [("page.ps1", "PS001", line, marker) for line, marker in
                        [(2, None), (5, None), (9, 8), (13, None)]]
    assert _markers("page.ps1", script.encode()) == [("page.ps1", 8)]


def test_a_command_named_catch_is_not_a_lost_handler(tmp_path):
    script = '''param([string]$x = (catch 1))
function catch { 1 }
$x = try { a } catch { throw }; catch 1
catch { b }
$y = try { a } finally { b }
catch [int] { }
if ($x) { $z = try { a } catch {} }
catch 1
$w = try { a } catch { throw }
a | catch
class Box { [string]$x = (catch 1) }
function f([string]$y = (catch 1)) {
    # no-report: the cache is optional here
    try { a } catch {}
}
'''
    code, findings, _, checked = _lint(tmp_path, {"catch.ps1": script})
    assert (code, checked) == (1, ["catch.ps1"])
    assert findings == [("catch.ps1", "PS001", 7, None), ("catch.ps1", "PS001", 14, 13)]
    assert _markers("catch.ps1", script.encode()) == [("catch.ps1#f", 13)]


def test_a_marker_covers_one_construct_right_below_it(tmp_path):
    _, findings, _, _ = _lint(tmp_path, {"clean.ps1": '''try { a }
# no-report: the cache is optional here
# and the next run rebuilds it
catch {}
try {
    a
    # no-report: the cache is optional here
} catch [IO.IOException] {} catch {}
# no-report: too short
trap { continue }
<# no-report: a block comment is no marker #>
trap { continue }
# no-report: a blank line ends the comment block

trap { continue }
a # no-report: this comment trails other code
trap { continue }
# check-skip: this kind is for the attributes
trap { continue }
# no-report: a block comment ends the marker block
<# other #>
trap { continue }
function f {
    # check-skip: the names come from the protocol
    [Diagnostics.CodeAnalysis.SuppressMessage('A', '')][Diagnostics.CodeAnalysis.SuppressMessage('B', '')]
    param()
}
'''})
    assert [finding[1:] for finding in findings] == [
        ("PS001", 4, 2), ("PS001", 8, 7), ("PS001", 8, None),
        *(("PS002", line, None) for line in (10, 12, 15, 17, 19, 22)),
        ("PS003", 25, 24), ("PS003", 25, None),
    ]


@pytest.mark.parametrize("bom, encoding", [
    (b"", "utf-8"), (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"),
])
def test_findings_and_markers_agree_in_every_encoding(tmp_path, bom, encoding):
    name = "\u0427\u0438\u0441\u0442\u043a\u0430"
    raw = bom + (f"# {name}\r\nfunction {name} {{\r\n    try {{ a }}\r\n"
                 "    # no-report: the cache is optional here\r\n    catch {}\r\n}\r\n").encode(encoding)
    code, findings, _, checked = _lint(tmp_path, {"clean.ps1": raw})
    assert (code, findings, checked) == (0, [("clean.ps1", "PS001", 5, 4)], ["clean.ps1"])
    assert _markers("clean.ps1", raw) == [(f"clean.ps1#{name}", 4)]


def test_markers_resolve_to_powershell_scopes():
    markers = _markers("Store.psm1", b'''# no-report: 1
function global:Get-It {
    # no-report: 3
    filter Select-It {
        # no-report: 5
    }
}
class Store {
    # no-report: 9
    [int] Read([int]$id) {
        # no-report: 11
        return 1
    }
    [int] Read([string]$id) {
        # no-report: 15
        return 1
    }
}
1 | ForEach-Object {
    # no-report: 20
}
function Set-It
{
    [CmdletBinding()]
    param (
        [Parameter()]
        # no-report: 27
        [string]$Name
    )
}
''')
    assert [(re.sub("<h[0-9a-f]{8}>", "<h>", address), line) for address, line in markers] == [
        ("Store.psm1", 1),
        (r"Store.psm1#global\:Get-It", 3),
        (r"Store.psm1#global\:Get-It.Select-It", 5),
        ("Store.psm1#Store", 9),
        ("Store.psm1#Store.Read", 11),
        ("Store.psm1#Store.Read@2", 15),
        ("Store.psm1#<h>", 20),
        ("Store.psm1#Set-It", 27),
    ]


UNSUPPORTED = ("File not checked: the parser does not support the syntax near this line. "
               "It may be valid PowerShell; write it another way so the rules can run")
LOST = ("File not checked: the parser does not see this handler of the assigned `try`. "
        "Put `catch` on the line where the block before it closes")
HIDDEN = ("File not checked: the parser takes `#` in here-string text for a comment and does not see the code here. "
          "Move the text or its `$(...)` into a variable set before the string")
SAVE_AS = "; save it as UTF-8, or as UTF-16 with a byte order mark"


@pytest.mark.parametrize("raw, line, message", [
    (b"a\n${x}?.Name\ntry { a } catch {}\n", 2, UNSUPPORTED),
    (b"# no-report: a marker cannot excuse this\ntry { a } catch {\n", 2, UNSUPPORTED),
    (b"$x = try\n{\n a\n}\ncatch\n{\n}\n", 5, LOST),
    (b"$x = try { a } catch [IO.IOException] { throw }\n# c\ncatch [Exception] {}\n", 3, LOST),
    (b"param([string]$x = (catch 1))\n$x = try { a }\ncatch {}\n", 3, LOST),
    (b'$x = @"\n$a\n# made by $(try { a } catch {})\n"@\n', 3, HIDDEN),
    (b'$x = @"\n$a <#\n"@\ntry { a } catch {}\n$y = @"\n#>\n"@\n', 3, HIDDEN),
    ("# \u043a\u044d\u0448\ntry { a } catch {}\n".encode("cp1251"), 1,
     "File not checked: 'utf-8' codec can't decode byte 0xea in position 2: invalid continuation byte" + SAVE_AS),
    ("try { a } catch {}\n".encode("utf-16-le"), 1, "File not checked: it contains NUL characters" + SAVE_AS),
])
def test_a_file_without_a_reliable_tree_is_reported_as_not_checked(tmp_path, raw, line, message):
    clean = "try { a } catch { throw }\n"
    code, findings, messages, checked = _lint(tmp_path, {"odd.ps1": raw, "clean.ps1": clean})
    assert (findings, messages) == ([("odd.ps1", "PS000", line, None)], [message])
    assert (code, checked) == (1, ["clean.ps1"])


def test_lint_reports_unchecked_files_beside_findings(tmp_path):
    marker = "# no-report: the cache is optional here\n"
    (tmp_path / "found.ps1").write_text("try { a } catch {}\n")
    (tmp_path / "odd.ps1").write_text(marker + "${x}?.Name\n")
    (tmp_path / "unused.ps1").write_text(marker + "try { a } catch { throw }\n")
    (tmp_path / ".tackbox").mkdir()
    (tmp_path / ".tackbox" / "approvals").write_text(marker.replace("#", "unused.ps1:", 1))
    init_repo(tmp_path)
    report = tmp_path.parent / f"{tmp_path.name}.json"
    for _ in range(2):  # the second run reads the cache
        result = run_lint(tmp_path, tmp_path / "cache", "--codequality", str(report))
        assert result.returncode == 1, (result.stdout, result.stderr)
        assert f"odd.ps1:2: PS000: {UNSUPPORTED}\n" in result.stdout
        issues = [(issue["location"]["path"], issue["location"]["lines"]["begin"], issue["check_name"])
                  for issue in json.loads(report.read_text())]
        assert sorted(issues) == [("found.ps1", 1, "PS001"), ("odd.ps1", 1, "tackbox-approvals"),
                                  ("odd.ps1", 2, "PS000"), ("unused.ps1", 1, "MARK001")]
