"""Use an isolated process so a non-default folder cannot leak into other tests."""

import os
import subprocess
import sys

import pytest
from test_transfer import MANIFEST, kit  # noqa: F401

from digitakt.drive_target import folder_name


@pytest.mark.parametrize("bad", ["", "/Kit", "Kit/Sub", "..", "  Kit", "Kit.wav", "FaCtOrY", "A" * 33])
def test_plain_folder(bad):
    with pytest.raises(ValueError):
        folder_name(bad)


def test_separate_destination(kit):  # noqa: F811
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import sys
from digitakt import direct, sample_batch, upload_codec
from digitakt.drive_target import TARGET
assert TARGET == '/Test_Kit'
assert upload_codec.sample_path('001 Test.wav') == '/Test_Kit/001 Test'
try:
    upload_codec.load_args('/incoming/001 Test', 1)
except ValueError:
    pass
else:
    raise AssertionError('Cross-folder assignment')
assert direct.check(sys.argv[1],simulate=True)['samples_and_patterns_equal']
plan = sample_batch.preview(sys.argv[1])
assert all(i['path'].startswith('/Test_Kit/') for i in plan['sample_plan'])
""",
            MANIFEST,
        ],
        env={**os.environ, "DIGITAKT_SAMPLE_FOLDER": "Test_Kit"},
        check=True,
    )
