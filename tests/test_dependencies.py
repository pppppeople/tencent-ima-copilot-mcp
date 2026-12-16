from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


def test_requirements_delegates_to_project_metadata():
    root = Path(__file__).resolve().parents[1]
    with (root / "pyproject.toml").open("rb") as metadata_file:
        assert tomllib.load(metadata_file)["project"]["dependencies"]

    requirements = (root / "requirements.txt").read_text(encoding="utf-8")
    entries = [
        line
        for line in map(str.strip, requirements.splitlines())
        if line and not line.startswith("#")
    ]
    assert entries == ["-e ."]
