"""Use tiny synthetic packages to exercise the GitHub release checks offline."""

import io
import runpy
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

release = SimpleNamespace(**runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "check_release.py")))
VERSION = "1.2.3b4"
STEM = f"digitakt_mk1_mcp-{VERSION}"
INFO = f"{STEM}.dist-info"


@pytest.fixture
def package(tmp_path):
    root = tmp_path
    files = {path: b"content" for path in release.SDIST_FILES}
    files["pyproject.toml"] = f'[project]\nname = "{release.NAME}"\nversion = "{VERSION}"\n'.encode()
    files["digitakt/server.py"] = b"# server"
    files["tests/test_server.py"] = b"# test"
    for path, data in files.items():
        target = root / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(data)
    licenses = "".join(f"License-File: {name}\n" for name in sorted(release.LICENSES))
    metadata = f"Name: {release.NAME}\nVersion: {VERSION}\n{licenses}".encode()
    wheel = {f"{INFO}/licenses/{name}": files[name] for name in release.LICENSES}
    wheel["digitakt/server.py"] = files["digitakt/server.py"]
    wheel[f"{INFO}/METADATA"] = metadata
    for name in ("WHEEL", "entry_points.txt", "RECORD"):
        wheel[f"{INFO}/{name}"] = b""
    files["PKG-INFO"] = metadata
    (root / "dist").mkdir()
    return root, wheel, files


def verify(root, wheel, files):
    with zipfile.ZipFile(root / "dist" / f"{STEM}-py3-none-any.whl", "w") as archive:
        for path, content in wheel.items():
            archive.writestr(path, content)
    with tarfile.open(root / "dist" / f"{STEM}.tar.gz", "w:gz") as archive:
        for path, content in files.items():
            item = tarfile.TarInfo(f"{STEM}/{path}")
            item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
    release.check_archives(root, VERSION)


def test_archives_and_matching_tag(package):
    root, *_ = package
    assert release.release_version(root, None) == release.release_version(root, f"hw-v{VERSION}") == VERSION
    verify(*package)


@pytest.mark.parametrize("tag", ["v1.2.3b4", "hw-v1.2.3", "hw-v1.2.3b5", ""])
def test_wrong_tag(package, tag):
    with pytest.raises(ValueError, match="Expected tag"):
        release.release_version(package[0], tag)


def test_stale_wheel(package):
    (package[0] / "dist" / "old.whl").touch()
    with pytest.raises(ValueError, match="one wheel"):
        verify(*package)


@pytest.mark.parametrize("kind", ["wheel", "source"])
def test_reject_links(kind):
    if kind == "wheel":
        entry = zipfile.ZipInfo("digitakt/server.py")
        entry.external_attr = 0o120777 << 16
        members = release.wheel_members(SimpleNamespace(infolist=lambda: [entry]))
    else:
        entry = tarfile.TarInfo(f"{STEM}/tests/test_server.py")
        entry.type = tarfile.SYMTYPE
        members = release.source_members([entry])
    with pytest.raises(ValueError, match="Unexpected"):
        list(members)


@pytest.mark.parametrize(
    "index,key,value,message",
    [
        (1, "digitakt/private.wav", b"sample", "Unexpected"),
        (2, "../session.dtprj", b"project", "Unexpected"),
        (1, f"{INFO}/licenses/LICENSE", None, "Missing"),
        (2, "LICENSE.elk-herd", b"changed", "differs"),
        (1, "digitakt/server.py", b"/" + b"Users/example", "Private"),
        (2, "serve.py", b"ghp_" + b"1" * 36, "Private"),
        (2, "docs/cover.svg", b"\x00", "binary"),
        (2, "PKG-INFO", b"Name: other", "metadata"),
        (1, f"{INFO}/METADATA", f"Name: {release.NAME}\nVersion: {VERSION}".encode(), "license"),
    ],
)
def test_reject_bad_package(package, index, key, value, message):
    if value is None:
        del package[index][key]
    else:
        package[index][key] = value
    with pytest.raises(ValueError, match=message):
        verify(*package)
