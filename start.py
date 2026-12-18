"""One command to start the Monday List.

    python start.py

What it does, in order:
  1. checks Python is 3.10 or newer, and installs requirements.txt if Flask or pydantic is missing
  2. finds the Exa key: the EXA_API_KEY environment variable, else the .env file in this folder,
     else it asks once (typing is hidden) and offers to save it in .env, which git ignores
  3. opens the review page in your browser. The page shows a loading screen while this week's
     research runs (seed list once a week, job boards, roles, news, ranking, messages, reports),
     then turns into the list by itself

Options (passed on to the page):
    --no-run       open the last finished list without new research
    --no-news      run without the Exa news search
    --lan          also open it from a phone on the same Wi-Fi
    --port 5001    use another port
    --no-browser   do not open the browser

Keys stay out of the repository: .env is listed in .gitignore.
"""
from __future__ import annotations

import getpass
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
NEEDED = ("flask", "pydantic")


def missing_packages() -> list[str]:
    return [m for m in NEEDED if importlib.util.find_spec(m) is None]


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=value lines; blank lines and # comments are skipped; quotes around the value are removed."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.lower().startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            out[key] = value
    return out


def save_key(path: Path, name: str, value: str) -> None:
    """Write name=value into the .env file, replacing an older line for the same name."""
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    lines = [ln for ln in lines if ln.split("=", 1)[0].strip() != name]
    lines.append(f"{name}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if sys.version_info < (3, 10):
        print(f"Python 3.10 or newer is needed; this is {sys.version.split()[0]}.")
        return 1
    os.chdir(ROOT)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    # 1. packages
    if missing_packages():
        print(f"Installing the requirements ({', '.join(missing_packages())} missing)...")
        subprocess.call([sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")])
        importlib.invalidate_caches()
        if missing_packages():
            print("The install did not finish. Try:  python -m pip install --user -r requirements.txt")
            return 1

    # 2. keys: the environment wins, then .env
    for name, value in read_env_file(ENV_FILE).items():
        if value and not os.environ.get(name):
            os.environ[name] = value
    wants_news = "--no-run" not in argv and "--no-news" not in argv
    if wants_news and not os.environ.get("EXA_API_KEY", "").strip() and sys.stdin.isatty():
        print("No Exa key found (EXA_API_KEY or the .env file).")
        try:
            key = getpass.getpass("Paste your Exa API key (hidden), or press Enter to run without the news search: ").strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if key:
            os.environ["EXA_API_KEY"] = key
            try:
                answer = input("Save it in .env so you are not asked again? .env is git-ignored. [y/N]: ")
            except (EOFError, KeyboardInterrupt):
                answer = ""
            if answer.strip().lower() in ("y", "yes"):
                save_key(ENV_FILE, "EXA_API_KEY", key)
                print("Saved to .env")

    # 3. the page and the research
    from monday import app
    try:
        return app.main(argv)
    except KeyboardInterrupt:
        print("\nStopped.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
