import codecs
from pathlib import Path

import pytest

from tackbox import sources
from tackbox.sources import BASH, POSIX, POWERSHELL

PWSH_SHEBANG = "\ufeff#!/usr/bin/env pwsh\nexit\n"


@pytest.mark.parametrize("name,head,expected", [
    ("a.sh", b"", BASH),
    ("a.bash", b"echo hi\n", BASH),
    ("a.sh", b"#!/bin/sh\n", POSIX),
    ("a.bash", b"#!/bin/dash\n", POSIX),
    ("a.sh", b"#!/usr/bin/env python3\n", None),
    ("a.sh", b"#!/bin/zsh\n", None),
    ("deploy", b"#!/bin/bash", BASH),
    ("deploy", b"#! /bin/sh -e\r\n", POSIX),
    ("deploy", b"echo hi\n", None),
    ("deploy", b"", None),
    ("deploy", b"\n#!/bin/bash\n", None),
    (".githooks/pre-commit", b"#!/bin/sh\n", POSIX),
    ("conf.d/run", b"#!/bin/sh\n", POSIX),
    (".bashrc", b"alias x=y\n", None),
    ("deploy", b"#!/usr/bin/env -S bash -e\n", BASH),
    ("deploy", b"#!/usr/bin/env LANG=C bash\n", BASH),
    ("deploy", b"#!/usr/bin/env -i bash\n", None),
    ("deploy", b"#!/usr/bin/env\n", None),
    ("deploy", b"#!\n", None),
    ("deploy", b"#!/usr/bin/env PwSh\n", POWERSHELL),
    ("a.PS1", b"#!/bin/bash\n", POWERSHELL),
    ("a.PsM1", b"", POWERSHELL),
    ("deploy", codecs.BOM_UTF8 + b"#!/bin/bash\n", BASH),
    ("deploy", PWSH_SHEBANG.encode("utf-16-le"), POWERSHELL),
    ("deploy", PWSH_SHEBANG.encode("utf-16-be"), POWERSHELL),
    ("a.py", b"#!/bin/bash\n", None),
    ("a.sh.txt", b"#!/bin/bash\n", None),
])
def test_language(name, head, expected, tmp_path):
    assert sources.language(name, head) == expected
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(head)
    assert sources.file_language(tmp_path, name) == expected, "the worktree and Git bytes must agree"


def test_the_whole_blob_and_its_head_give_one_language():
    line = "#!/usr/bin/env " + " ".join(f"V{i}=1" for i in range(100)) + " bash\n"
    assert len(line) > sources.HEAD_BYTES
    raw = line.encode()
    assert sources.language("deploy", raw) == sources.language("deploy", raw[:sources.HEAD_BYTES])


def test_classification_reads_a_bounded_head_and_only_where_it_decides(tmp_path, monkeypatch):
    for name in ("blob", "a.py", "a.ps1", "a.png"):
        (tmp_path / name).write_bytes(b"\0" * 4096)
    (tmp_path / "folder").mkdir()
    reads = []
    real_open = Path.open

    def opened(self, *args, **kwargs):
        file = real_open(self, *args, **kwargs)
        read = file.read

        def counted(size=-1):
            data = read(size)
            reads.append((self.name, len(data)))
            return data

        file.read = counted
        return file

    monkeypatch.setattr(Path, "open", opened)
    for name in ("blob", "a.py", "a.ps1", "a.png", "folder", "gone"):
        sources.file_language(tmp_path, name)
    assert reads == [("blob", sources.HEAD_BYTES)]


@pytest.mark.parametrize("codec", ["utf-8", "utf-8-sig", "utf-16"])
def test_powershell_text_has_no_byte_order_mark(codec):
    text = "Write-Output '\u043f'\n"
    assert sources.decode(text.encode(codec), POWERSHELL) == text


def test_a_nul_byte_means_binary_except_in_powershell():
    assert sources.decode(b"a\0b", BASH) is None
    assert sources.decode(b"a\0b", None) is None
    assert sources.decode(b"a\0b", POWERSHELL) == "a\0b"
