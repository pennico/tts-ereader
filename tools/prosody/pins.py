"""Pinned model files for check.py: checked before anything loads them.

MMS_FA (the letter aligner, torchaudio): one checkpoint file, a pickle. It is
checked against MMS_FA_SHA256 and then loaded with weights_only=True, so a
swapped or planted file in the cache is refused, and a file that slips
through still cannot run code while it is unpickled.

Whisper (faster-whisper, server): the Hugging Face repo at one commit,
WHISPER_REVISION, every file checked against its hash. Once those files are
in the cache the model is loaded from the snapshot folder with
HF_HUB_OFFLINE=1, so a check run contacts nobody. HF_HUB_DISABLE_TELEMETRY=1
is always set.

Where the hashes come from (2026-12-29):
- MMS_FA_SHA256: sha256 of the file downloaded from MMS_FA_URL (Last-Modified
  2023-05-16). Its size and the server's multipart S3 ETag (MD5 of the MD5s of
  151 parts of 8 MiB) matched that download. Meta publishes no hash of its own.
- WHISPER_FILES: the Hugging Face API for the repo at WHISPER_REVISION
  (?blobs=true): sha256 of the LFS file model.bin, git blob ids (sha1) of
  the small files.

Known limit: the files are hashed, then torch / faster-whisper open them
again by path, so whoever can write the cache could swap a file in between.
weights_only=True still keeps code from running; swapped weights would only
make a wrong check. The cache should be writable by the check's user only.

With HF_HUB_OFFLINE set, a missing model of either kind is an error, never a
download (the setting for unattended runs, README).

A new pin is a deliberate change: download, check, then edit the constants
here and the table in README.md together.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

MMS_FA_URL = "https://dl.fbaipublicfiles.com/mms/torchaudio/ctc_alignment_mling_uroman/model.pt"
MMS_FA_SHA256 = "20ef12963ab4924bef49ac4fc7f58ad5da2ee43b2c11bc8c853c9b90ecdbc680"
MMS_FA_SIZE = 1262047414
# cached under a name of its own (not the URL's generic "model.pt"), in torch hub's checkpoints folder
MMS_FA_FILE = f"mms-fa-{MMS_FA_SHA256[:12]}.pt"

WHISPER_REPO = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"   # MIT
WHISPER_REVISION = "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"   # main on 2026-12-29 (last change 2025-11-05)
# file -> (kind, hash): "sha256" of the content, or "git" = git blob id (sha1 of "blob <size>\0" + content)
WHISPER_FILES = {
    "config.json": ("git", "0351d1d6870005e865747b781b5d7c23ea0459cd"),
    "preprocessor_config.json": ("git", "931c77a740890c46365c7ae0c9d350ba3cca908f"),
    "tokenizer.json": ("git", "17456db595adc78a973f97d69d8cb50bc87c0b1c"),
    "vocabulary.json": ("git", "0adcd01e7c237205d593b707e66dd5d7bc785d2d"),
    "model.bin": ("sha256", "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da"),
}


class PinError(RuntimeError):
    """A model file is missing or is not the pinned one."""


def offline() -> bool:
    """HF_HUB_OFFLINE set: nothing is fetched, neither Whisper nor the MMS_FA aligner."""
    return os.environ.get("HF_HUB_OFFLINE", "").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- hashes

def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def git_blob_sha1(path: Path) -> str:
    h = hashlib.sha1(usedforsecurity=False)
    h.update(b"blob %d\0" % path.stat().st_size)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_file(path: Path, kind: str, want: str) -> None:
    """Raise PinError unless path exists and has the pinned hash."""
    if not path.is_file():
        raise PinError(f"{path}: missing")
    got = sha256(path) if kind == "sha256" else git_blob_sha1(path)
    if got != want:
        raise PinError(f"{path}: {kind} {got} is not the pinned {want}. Refusing to load it. "
                       "Delete the file to fetch the pinned one again (see tools/prosody/pins.py).")


# ---------------------------------------------------------------- MMS_FA

def torch_checkpoints_dir() -> Path:
    """torch hub's checkpoints folder, as torch.hub.get_dir() finds it (TORCH_HOME etc.)."""
    import torch
    return Path(torch.hub.get_dir()) / "checkpoints"


def download(url: str, dest: Path, want_sha256: str) -> None:
    """Fetch url into dest; dest appears only when the content has the pinned hash."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=dest.name + ".", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(url, timeout=60) as r:
            shutil.copyfileobj(r, out, 1 << 20)
        check_file(Path(tmp), "sha256", want_sha256)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def mms_fa_checkpoint(model_dir: Path | None = None, url: str = MMS_FA_URL,
                      want: str = MMS_FA_SHA256, file_name: str = MMS_FA_FILE) -> Path:
    """The verified MMS_FA checkpoint: fetched once when the cache has none, checked every time."""
    model_dir = torch_checkpoints_dir() if model_dir is None else model_dir
    path = model_dir / file_name
    if not path.exists():
        if offline():
            raise PinError(f"{path}: the pinned MMS_FA aligner is not in the cache and HF_HUB_OFFLINE is set; "
                           "run once without HF_HUB_OFFLINE to fetch it")
        print(f"prosody: fetching the MMS_FA aligner (1.2 GB) into {model_dir}", flush=True)
        download(url, path, want)
    check_file(path, "sha256", want)
    return path


def mms_fa_dl_kwargs(path: Path) -> dict:
    """torchaudio get_model(dl_kwargs=...) for the verified file: no download, no pickle code."""
    return {"model_dir": str(path.parent), "file_name": path.name, "weights_only": True, "progress": False}


# ---------------------------------------------------------------- Whisper

def _path(value: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(value)))


def hf_hub_cache() -> Path:
    """The Hugging Face hub cache, by huggingface_hub's own rules (read without importing it):
    HF_HUB_CACHE, else HUGGINGFACE_HUB_CACHE, else HF_HOME/hub, else XDG_CACHE_HOME/huggingface/hub."""
    for var in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        if os.environ.get(var):
            return _path(os.environ[var])
    if os.environ.get("HF_HOME"):
        return _path(os.environ["HF_HOME"]) / "hub"
    xdg = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return _path(xdg) / "huggingface" / "hub"


def whisper_snapshot(cache: Path | None = None) -> Path:
    cache = hf_hub_cache() if cache is None else cache
    return cache / ("models--" + WHISPER_REPO.replace("/", "--")) / "snapshots" / WHISPER_REVISION


def check_whisper(snap: Path) -> None:
    for name, (kind, want) in WHISPER_FILES.items():
        check_file(snap / name, kind, want)


def whisper_model_dir() -> Path:
    """The verified local folder of the pinned Whisper model.

    Cached: HF_HUB_OFFLINE=1 is set and nothing is fetched. Not cached: the pinned
    revision is downloaded once (unless HF_HUB_OFFLINE is already set), then checked.
    """
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    snap = whisper_snapshot()
    if not all((snap / n).is_file() for n in WHISPER_FILES):
        if offline():
            raise PinError(f"{snap}: the pinned Whisper model is not in the cache and HF_HUB_OFFLINE is set; "
                           "run once without HF_HUB_OFFLINE to fetch it")
        print(f"prosody: fetching {WHISPER_REPO}@{WHISPER_REVISION[:12]} (1.6 GB) into {hf_hub_cache()}",
              flush=True)
        from faster_whisper.utils import download_model
        got = Path(download_model(WHISPER_REPO, revision=WHISPER_REVISION, cache_dir=str(hf_hub_cache())))
        if got.resolve() != snap.resolve():
            raise PinError(f"download landed in {got}, expected {snap}")
    check_whisper(snap)
    os.environ["HF_HUB_OFFLINE"] = "1"
    return snap
