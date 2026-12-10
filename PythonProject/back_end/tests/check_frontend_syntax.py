"""Syntax-check inline JavaScript in the FAIR frontend with Node.js."""
from pathlib import Path
import re
import subprocess
import tempfile


HTML_FILE = Path(__file__).resolve().parents[2] / "front_end" / "index.html"


def main():
    html = HTML_FILE.read_text(encoding="utf-8")
    scripts = re.findall(
        r"<script(?![^>]*\\bsrc=)[^>]*>(.*?)</script>",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not scripts:
        raise SystemExit("No inline JavaScript blocks found in index.html")

    for index, source in enumerate(scripts, start=1):
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as file:
            file.write(source)
            file.flush()
            subprocess.run(["node", "--check", file.name], check=True)
        print(f"Inline JavaScript block {index}: syntax OK")

    print(f"Checked {len(scripts)} inline JavaScript blocks.")


if __name__ == "__main__":
    main()
