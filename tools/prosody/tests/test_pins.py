"""pins.py: pinned model files are checked before loading. Made-up files in tmp_path only."""
import hashlib
import os
import pickle
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pins


def _h(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Planted:
    """A pickle that runs code when it is unpickled: creates a marker file."""

    def __init__(self, marker):
        self.marker = str(marker)

    def __reduce__(self):
        return (open, (self.marker, "w"))


def test_hash_helpers(tmp_path):
    p = tmp_path / "probe"
    p.write_bytes(b"hello\n")
    assert pins.git_blob_sha1(p) == "ce013625030ba8dba906f756967f9e9ca394464a"  # git hash-object
    assert pins.sha256(p) == _h(b"hello\n")


def test_pinned_constants_are_well_formed():
    assert len(pins.MMS_FA_SHA256) == 64 and int(pins.MMS_FA_SHA256, 16) >= 0
    assert pins.MMS_FA_FILE == f"mms-fa-{pins.MMS_FA_SHA256[:12]}.pt"
    assert len(pins.WHISPER_REVISION) == 40
    assert set(pins.WHISPER_FILES) >= {"config.json", "model.bin", "tokenizer.json"}
    for kind, want in pins.WHISPER_FILES.values():
        assert (kind, len(want)) in (("sha256", 64), ("git", 40))


def test_wrong_hash_is_refused_and_not_loaded(tmp_path):
    marker = tmp_path / "MARKER"
    ckpt = tmp_path / "ckpt"
    ckpt.mkdir()
    (ckpt / pins.MMS_FA_FILE).write_bytes(pickle.dumps(Planted(marker)))
    with pytest.raises(pins.PinError, match="is not the pinned"):
        pins.mms_fa_checkpoint(model_dir=ckpt)          # the real pin: this file is not it
    assert not marker.exists()


def test_planted_pickle_with_matching_hash_does_not_run(tmp_path):
    """Even a file that passes the hash check is unpickled without code (weights_only)."""
    torch = pytest.importorskip("torch")
    marker = tmp_path / "MARKER"
    data = pickle.dumps(Planted(marker), protocol=2)   # torch.save's protocol: refused for the global, not the format
    ckpt = tmp_path / "ckpt"
    ckpt.mkdir()
    (ckpt / "planted.pt").write_bytes(data)
    path = pins.mms_fa_checkpoint(model_dir=ckpt, want=_h(data), file_name="planted.pt")
    kw = pins.mms_fa_dl_kwargs(path)
    assert kw["weights_only"] is True
    with pytest.raises(pickle.UnpicklingError, match=r"Unsupported global.*open"):
        # what torchaudio's get_model(dl_kwargs=kw) calls; the URL is never fetched (the file exists)
        torch.hub.load_state_dict_from_url("https://example.invalid/planted.pt", **kw)
    assert not marker.exists()


def test_planted_payload_really_runs_without_weights_only(tmp_path):
    """Control: the payload works, so the test above fails for the right reason."""
    marker = tmp_path / "MARKER"
    pickle.loads(pickle.dumps(Planted(marker), protocol=2)).close()
    assert marker.exists()


def test_missing_aligner_while_offline_is_not_fetched(monkeypatch, tmp_path):
    src = tmp_path / "src.pt"
    src.write_bytes(b"weights")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with pytest.raises(pins.PinError, match="not in the cache"):
        pins.mms_fa_checkpoint(model_dir=tmp_path / "ckpt", url=src.as_uri(), want=_h(b"weights"), file_name="m.pt")
    assert not (tmp_path / "ckpt" / "m.pt").exists()


def test_real_state_dict_loads_through_the_same_path(tmp_path):
    torch = pytest.importorskip("torch")
    ckpt = tmp_path / "ckpt"
    ckpt.mkdir()
    torch.save({"w": torch.ones(2, 3)}, ckpt / "good.pt")
    path = pins.mms_fa_checkpoint(model_dir=ckpt, want=pins.sha256(ckpt / "good.pt"), file_name="good.pt")
    sd = torch.hub.load_state_dict_from_url("https://example.invalid/good.pt", **pins.mms_fa_dl_kwargs(path))
    assert torch.equal(sd["w"], torch.ones(2, 3))


def test_fetch_once_when_missing(tmp_path):
    src = tmp_path / "src.pt"
    src.write_bytes(b"weights")
    ckpt = tmp_path / "ckpt"
    path = pins.mms_fa_checkpoint(model_dir=ckpt, url=src.as_uri(), want=_h(b"weights"), file_name="m.pt")
    assert path == ckpt / "m.pt" and path.read_bytes() == b"weights"
    src.unlink()                                          # cached now: no second fetch
    assert pins.mms_fa_checkpoint(model_dir=ckpt, url=src.as_uri(), want=_h(b"weights"), file_name="m.pt")


def test_fetch_with_wrong_content_leaves_nothing(tmp_path):
    src = tmp_path / "src.pt"
    src.write_bytes(b"swapped")
    ckpt = tmp_path / "ckpt"
    with pytest.raises(pins.PinError):
        pins.mms_fa_checkpoint(model_dir=ckpt, url=src.as_uri(), want=_h(b"weights"), file_name="m.pt")
    assert list(ckpt.iterdir()) == []                     # no model file, no .part leftover


def _clear_env(monkeypatch, *names):
    """Unset names now and restore them after the test, even after a direct os.environ write by the code."""
    for n in names:
        monkeypatch.setenv(n, "x")   # setenv first: records the old state (absent) for the restore
        monkeypatch.delenv(n)


def _fake_whisper(monkeypatch, tmp_path, files):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    _clear_env(monkeypatch, "HF_HUB_OFFLINE", "HF_HUB_DISABLE_TELEMETRY")
    snap = pins.whisper_snapshot()
    snap.mkdir(parents=True)
    pinned = {}
    for name, data in files.items():
        (snap / name).write_bytes(data)
        pinned[name] = ("sha256", _h(data))
    monkeypatch.setattr(pins, "WHISPER_FILES", pinned)
    return snap


def test_whisper_cached_and_verified_goes_offline(monkeypatch, tmp_path):
    snap = _fake_whisper(monkeypatch, tmp_path, {"config.json": b"{}", "model.bin": b"bin"})
    assert snap == tmp_path / "hub" / "models--mobiuslabsgmbh--faster-whisper-large-v3-turbo" / "snapshots" \
        / pins.WHISPER_REVISION
    assert pins.whisper_model_dir() == snap
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"


def test_whisper_changed_file_is_refused(monkeypatch, tmp_path):
    snap = _fake_whisper(monkeypatch, tmp_path, {"config.json": b"{}", "model.bin": b"bin"})
    (snap / "model.bin").write_bytes(b"other")
    with pytest.raises(pins.PinError, match="model.bin"):
        pins.whisper_model_dir()
    assert "HF_HUB_OFFLINE" not in os.environ


def test_whisper_missing_while_offline_is_a_clear_error(monkeypatch, tmp_path):
    snap = _fake_whisper(monkeypatch, tmp_path, {"config.json": b"{}", "model.bin": b"bin"})
    (snap / "model.bin").unlink()
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with pytest.raises(pins.PinError, match="not in the cache"):
        pins.whisper_model_dir()


def test_hf_hub_cache_rules(monkeypatch, tmp_path):
    _clear_env(monkeypatch, "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE")
    monkeypatch.setenv("PROSODY_T", str(tmp_path))
    monkeypatch.setenv("HF_HOME", "$PROSODY_T/hf")                     # expandvars, as huggingface_hub does
    assert pins.hf_hub_cache() == tmp_path / "hf" / "hub"
    monkeypatch.setenv("HUGGINGFACE_HUB_CACHE", str(tmp_path / "legacy"))
    assert pins.hf_hub_cache() == tmp_path / "legacy"
    monkeypatch.delenv("HUGGINGFACE_HUB_CACHE")
    monkeypatch.delenv("HF_HOME")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert pins.hf_hub_cache() == tmp_path / "xdg" / "huggingface" / "hub"


def test_check_whisper_words_uses_the_pinned_folder(monkeypatch, tmp_path):
    """check.py (server path, no mlx) loads Whisper from the verified folder, not by name."""
    import types

    import check
    seen = {}

    class FakeModel:
        def __init__(self, path, **kw):
            seen["path"] = path

        def transcribe(self, *a, **kw):
            w = types.SimpleNamespace(word=" ciao", start=0.0, end=0.5)
            return [types.SimpleNamespace(words=[w])], None

    monkeypatch.setitem(sys.modules, "mlx_whisper", None)           # import fails: server path
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel))
    monkeypatch.setattr(pins, "whisper_model_dir", lambda: tmp_path / "snap")
    _clear_env(monkeypatch, "HF_HUB_DISABLE_TELEMETRY")
    out = check.whisper_words(tmp_path / "audio.mp3", "auto")
    assert seen["path"] == str(tmp_path / "snap")
    assert out == [{"w": "ciao", "t0": 0.0, "t1": 0.5}]
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"
