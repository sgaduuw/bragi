"""The images wait until PyPI lists the version they install."""

import os
import re
import subprocess
from pathlib import Path

import pytest

DOCKER = Path(__file__).parents[2] / "docker"


def test_the_local_stack_passes_the_version() -> None:
    """Both Dockerfiles stop without it."""
    text = (DOCKER / "compose.dev.yml").read_text()
    builds = re.findall(r"^    build:\n((?:      .*\n)+)", text, re.M)
    assert len(builds) == 3
    assert all("BRAGI_VERSION: ${BRAGI_VERSION:?" in build for build in builds)


@pytest.mark.parametrize("image", ["admin", "delivery"])
@pytest.mark.parametrize(("missing", "status", "tries"), [(0, 0, 1), (2, 0, 3), (999, 1, 120)])
def test_install_is_retried(
    tmp_path: Path, image: str, missing: int, status: int, tries: int
) -> None:
    """`missing`: how many times pip doesn't find the version yet."""
    text = (DOCKER / f"{image}.Dockerfile").read_text().replace("\\\n", "")
    [command] = re.findall(r"^RUN (.*pip install.*)$", text, re.M)
    log = tmp_path / "log"
    pip = f'#!/bin/sh\necho "$@" >> {log}\n[ $(wc -l < {log}) -gt {missing} ]\n'
    sleep = f'#!/bin/sh\necho "$@" >> {tmp_path}/waits\n'
    for name, script in {"pip": pip, "sleep": sleep}.items():
        (tmp_path / name).write_text(script)
        (tmp_path / name).chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "BRAGI_VERSION": "1.2.3"}

    result = subprocess.run(["/bin/sh", "-c", command], env=env, check=False)

    assert result.returncode == status
    calls = log.read_text().splitlines()
    assert calls == ["install --no-cache-dir bragi-cms==1.2.3"] * tries
    waits = tmp_path / "waits"
    waited = waits.read_text().split() if waits.exists() else []
    assert waited == ["15"] * min(missing, tries)
