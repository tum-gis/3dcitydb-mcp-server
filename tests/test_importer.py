"""Importer: uploaded files must be readable by the citydb-tool container."""

import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "production"))

from webui import importer  # noqa: E402

posix_only = pytest.mark.skipif(
    os.name == "nt", reason="Windows has no POSIX file modes")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix_only
@pytest.mark.parametrize("before, after", [
    (0o600, 0o644),  # what Gradio's upload leaves behind
    (0o644, 0o644),
    (0o755, 0o755),
])
def test_make_readable(tmp_path, before, after):
    f = tmp_path / "city.gml"
    f.write_text("<CityModel/>")
    f.chmod(before)
    importer.make_readable(f)
    assert _mode(f) == after


def test_make_readable_ignores_missing_file(tmp_path):
    importer.make_readable(tmp_path / "missing.gml")


@posix_only
@pytest.mark.parametrize("run, name", [
    (importer.import_city_file, "city.gml"),
    (importer.convert_ifc_to_citygml, "house.ifc"),
])
def test_file_is_readable_before_docker_is_touched(
        tmp_path, monkeypatch, run, name):
    docker = pytest.importorskip("docker")
    seen: dict = {}

    def fake_from_env():
        # Measure the mode at the exact moment Docker is about to be used:
        # if importer made the file readable first, it is already 0o644.
        seen["mode"] = _mode(tmp_path / name)
        raise RuntimeError("stop before any container work")

    monkeypatch.setattr(docker, "from_env", fake_from_env)
    monkeypatch.setattr(importer, "DATA_DIR", tmp_path)
    f = tmp_path / name
    f.write_text("x")
    f.chmod(0o600)

    out = "".join(run(name))

    assert seen["mode"] == 0o644  # readable before Docker was touched
    assert "ERROR" in out  # and the run aborted cleanly


def test_tiler_image_is_pinned():
    """The viz compose file pre-pulls the version the importer runs."""
    compose = (Path(importer.__file__).parents[1]
               / "docker-compose.fullstack.viz.yml").read_text(encoding="utf-8")
    assert not importer.TILER_IMAGE.endswith(":latest")
    assert f"image: {importer.TILER_IMAGE}\n" in compose
