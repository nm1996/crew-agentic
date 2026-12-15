"""`crew demo`: a throwaway project with scripted agents (D33)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from crew.application.project import Project, configure, init_project, open_project
from crew.domain.errors import PreconditionError
from crew.providers.demo import write_demo_project

DEMO_IDENTITY = ("-c", "user.name=CREW demo", "-c", "user.email=demo@crew.invalid")


def create_demo_project(path: Path | None, *, mixed: bool, speed: float) -> Project:
    """Create the demo calculator repository with CREW set up for the scripted agents.

    ``path`` must not exist or be an empty directory; by default a new temporary
    directory is used. Nothing outside it is touched.
    """
    if path is None:
        root = Path(tempfile.mkdtemp(prefix="crew-demo-"))
    else:
        root = path.expanduser().resolve()
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            raise PreconditionError(
                f"{root} already exists and is not empty.",
                hint="Give `crew demo` a new or empty directory; it never reuses a project.",
            )
        root.mkdir(parents=True, exist_ok=True)
    write_demo_project(root)
    for args in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-q", "-m", "calc")):
        subprocess.run(["git", *DEMO_IDENTITY, *args], cwd=root, check=True, capture_output=True)
    init_project(root, name="crew-demo", provider="fake", detect=False)
    configure(
        open_project(root),
        [
            "provider.fake.scenario=demo",
            f"provider.fake.mixed={str(mixed).lower()}",
            f"provider.fake.speed={speed}",
            # The tests the demo agents write must pass at the end; one fails on the way.
            f'execution.verification_commands=[["{_yaml_path(sys.executable)}", "-m", "unittest"]]',
            "execution.skip_evaluation_max_lines=null",
        ],
    )
    return open_project(root)


def _yaml_path(path: str) -> str:
    return path.replace("\\", "/")  # a YAML double-quoted string; Windows accepts '/'
