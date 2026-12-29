"""Write a hashed pip lock for exactly the versions installed in a venv.

    VENV/bin/pip freeze --all > freeze.txt
    VENV/bin/python -I make_lock.py freeze.txt --out requirements-server.lock

Run it with the venv's own Python: the lock lists, per pinned version, the
sha256 of every wheel that interpreter can install (its platform tags), read
from the indexes' simple pages. Versions with the local label "+cpu" (torch,
torchaudio) come from the PyTorch CPU index, all others from PyPI. A torch
or torchaudio without "+cpu", or any nvidia-* package, is refused (a CUDA
build). Needs the `packaging` module (in the venv through huggingface_hub
and matplotlib).

Lock a fresh venv made from requirements-server.in, not one with test tools
(pytest) added: everything `pip freeze --all` lists goes into the lock.

The lock is then installed with `pip install --require-hashes -r ...` (README,
"Setup (server)"); pip refuses any file whose hash is not listed.
"""
from __future__ import annotations

import argparse
import html.parser
import platform
import re
import sys
import urllib.parse
import urllib.request

from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

PYPI = "https://pypi.org/simple"
TORCH_CPU = "https://download.pytorch.org/whl/cpu"


class Links(html.parser.HTMLParser):
    """(file name, sha256) of every link on a PEP 503 simple page."""

    def __init__(self):
        super().__init__()
        self.files: list[tuple[str, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href") or ""
        url, _, frag = href.partition("#")
        m = re.fullmatch(r"sha256=([0-9a-f]{64})", frag)
        if m:
            name = urllib.parse.unquote(url.rsplit("/", 1)[-1])
            self.files.append((name, m.group(1)))


def page(index: str, name: str) -> list[tuple[str, str]]:
    url = f"{index}/{canonicalize_name(name)}/"
    req = urllib.request.Request(url, headers={"Accept": "text/html", "User-Agent": "make_lock"})
    with urllib.request.urlopen(req, timeout=60) as r:
        p = Links()
        p.feed(r.read().decode("utf-8", "replace"))
    return p.files


def hashes_for(name: str, version: str, tags: set, index: str) -> list[str]:
    want = Version(version)
    out = []
    for fname, digest in page(index, name):
        if not fname.endswith(".whl"):
            continue
        try:
            wname, wver, _build, wtags = parse_wheel_filename(fname)
        except Exception:
            continue
        if wname == canonicalize_name(name) and wver == want and wtags & tags:
            out.append(digest)
    return sorted(set(out))


def read_pins(path: str) -> list[tuple[str, str]]:
    pins = []
    for line in open(path, encoding="utf-8"):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"([A-Za-z0-9._-]+)==([^\s;]+)", line)
        if not m:
            raise SystemExit(f"not an exact pin: {line!r}")
        pins.append((m.group(1), m.group(2)))
    return sorted(pins, key=lambda p: canonicalize_name(p[0]))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("freeze", help="output of `pip freeze --all` from the venv to lock")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    tags = set(sys_tags())
    py = f"CPython {sys.version_info.major}.{sys.version_info.minor}, {platform.system()} {platform.machine()}"
    lines = [
        "# Prosody check, server venv (CPU): exact versions with the sha256 of every wheel pip may pick,",
        f"# for {py}. Written by make_lock.py from `pip freeze --all` of the venv; install with",
        "#   VENV/bin/pip install --require-hashes -r requirements-server.lock",
        "# (README, \"Setup (server)\"). torch/torchaudio \"+cpu\" come from the PyTorch CPU index only.",
        f"--index-url {PYPI}",
        f"--extra-index-url {TORCH_CPU}",
        "",
    ]
    pins = read_pins(a.freeze)
    cuda = [f"{n}=={v}" for n, v in pins
            if canonicalize_name(n).startswith("nvidia-")
            or (canonicalize_name(n) in ("torch", "torchaudio") and "+cpu" not in v)]
    if cuda:
        print("not a CPU venv (install torch from the PyTorch CPU index): " + ", ".join(cuda), file=sys.stderr)
        return 1
    missing = []
    for name, version in pins:
        index = TORCH_CPU if "+cpu" in version else PYPI
        hs = hashes_for(name, version, tags, index)
        if not hs:
            missing.append(f"{name}=={version}")
            continue
        lines.append(f"{name}=={version} \\")
        lines.extend(f"    --hash=sha256:{h}" + (" \\" if i < len(hs) - 1 else "") for i, h in enumerate(hs))
    if missing:
        print("no installable wheel with a hash for: " + ", ".join(missing), file=sys.stderr)
        return 1
    with open(a.out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"{a.out}: {len(pins)} pins")
    return 0


if __name__ == "__main__":
    sys.exit(main())
