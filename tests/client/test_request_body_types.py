# Copyright (c) 2026 Khaled Elsayed
# SPDX-License-Identifier: MIT

"""The type checker takes an upload's content alone, ``UploadContent``, where an ``UploadFile`` entry holds it."""

from __future__ import annotations

import asyncio
import sys
from textwrap import dedent
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

_PRELUDE = dedent(
    """
    import io

    from headgate import Multipart, UploadContent


    def upload(name: str, document: UploadContent) -> Multipart:
        return Multipart({"document": (name, document, "application/pdf")}, {"kind": "passport"})

    """
)


async def _check(path: Path, body: str) -> tuple[int | None, str]:
    """Type check a module of the prelude and *body*, and return the checker's exit code and its output."""
    module = path / "probe.py"
    module.write_text(_PRELUDE + dedent(body))
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "ty", "check", str(module), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await process.communicate()
    return process.returncode, stdout.decode() + stderr.decode()


async def test_an_upload_content_goes_in_an_entry_tuple(tmp_path: Path) -> None:
    """Accept bytes, text and a binary file as the content a helper wraps in a ``(filename, file, type)`` entry."""
    code, out = await _check(
        tmp_path,
        """
        upload("a.pdf", b"%PDF-")
        upload("a.txt", "text")
        upload("a.bin", io.BytesIO(b"%PDF-"))
        """,
    )

    assert code == 0, out


async def test_an_upload_content_is_not_a_whole_entry(tmp_path: Path) -> None:
    """Refuse a whole ``(filename, file)`` entry, or a number, where the content alone goes."""
    code, out = await _check(
        tmp_path,
        """
        upload("a.pdf", ("a.pdf", b"%PDF-"))
        upload("a.pdf", 1)
        """,
    )

    assert code != 0, out
    assert out.count("invalid-argument-type") == len(("entry", "number")), out
