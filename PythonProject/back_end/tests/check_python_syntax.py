"""Compile-check backend Python files without importing external services."""
from pathlib import Path
import compileall


BACKEND_DIR = Path(__file__).resolve().parents[1]


def main():
    success = compileall.compile_dir(
        str(BACKEND_DIR),
        maxlevels=3,
        quiet=1,
        force=True,
    )
    if not success:
        raise SystemExit("Python syntax check failed.")
    print("Backend Python syntax: OK")


if __name__ == "__main__":
    main()
