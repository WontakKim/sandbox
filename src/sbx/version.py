from pathlib import Path
import re


def is_version(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", value) is not None


def get_version() -> str:
    package_root = Path(__file__).resolve().parents[1]
    if package_root.name in ("src", "libexec"):
        import tomllib

        project_root = package_root.parent if package_root.name == "src" else package_root
        try:
            with (project_root / "pyproject.toml").open("rb") as project:
                installed = tomllib.load(project)["project"]["version"]
        except (OSError, ValueError, KeyError, TypeError):
            raise SystemExit("sbx: cannot read installed version from pyproject.toml; reinstall sbx") from None
    else:
        from importlib.metadata import PackageNotFoundError, version

        try:
            installed = version("sbx")
        except PackageNotFoundError:
            raise SystemExit("sbx: cannot find the installed sbx version; reinstall sbx") from None
    if not is_version(installed):
        raise SystemExit("sbx: invalid installed version; reinstall sbx")
    return installed
