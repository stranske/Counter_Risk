"""Pipeline test configuration.

Automatically marks ``test_run_pipeline_*`` tests as *slow* because every one
of them calls :func:`run_pipeline` with real Excel fixture files, making each
invocation take 100-170 s on CI runners.  The PR gate excludes ``slow``-marked
tests so feedback stays under five minutes; the full suite still runs on main.
"""

from __future__ import annotations

import re
from io import BytesIO
from zipfile import ZipFile

import pytest


@pytest.fixture
def strip_worksheet_dimensions():
    """Return an XLSX copy with only its worksheet dimension elements removed."""

    def strip_dimensions(source: bytes) -> bytes:
        result = BytesIO()
        with ZipFile(BytesIO(source)) as original, ZipFile(result, "w") as stripped:
            for entry in original.infolist():
                data = original.read(entry)
                if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", entry.filename):
                    data, count = re.subn(rb"<dimension\b[^>]*/>", b"", data)
                    assert count == 1
                stripped.writestr(entry, data)
        return result.getvalue()

    return strip_dimensions


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    slow = pytest.mark.slow
    for item in items:
        if (
            item.fspath is not None
            and item.fspath.basename == "test_run_pipeline.py"
            and item.name.startswith("test_run_pipeline_")
        ):
            item.add_marker(slow)
