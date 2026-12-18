"""Exercise native ModelFileManager with network and file transfer disabled."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from workersim import native_files as adapter


@pytest.fixture
def files(tmp_path, monkeypatch):
    local = tmp_path / "llama"
    local.mkdir()
    (local / "config.json").write_text('{"model_type":"llama"}')
    monkeypatch.setattr(adapter, "LOCAL_MODEL", local)
    simulation = SimpleNamespace(download_seconds=0)
    ctx = SimpleNamespace(data_dir=tmp_path, config=SimpleNamespace(simulation=simulation))
    return ctx, adapter.VirtualFiles(ctx)


def test_synthetic_io_boundaries(files, tmp_path):
    _, store = files
    target = tmp_path / "keep"
    target.write_text("original")
    model = SimpleNamespace(
        id=42,
        source="huggingface",
        huggingface_repo_id=adapter.FLASH,
        huggingface_filename=None,
        size=None,
        local_dir=str(target),
        resolved_paths=[str(target)],
    )
    cancel = Mock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        store.download(model, huggingface_progress=Mock(), huggingface_cancel_check=cancel)
    assert not store.root.exists()
    store.forget(model)
    assert target.read_text() == "original"
    model.source, model.local_path = "local_path", str(target)
    with pytest.raises(FileNotFoundError):
        store.target(model)
    model.source = "model_scope"
    with pytest.raises(ValueError):
        store.target(model)
    model.source = "huggingface"
    store.root.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        store.target(model)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["local_path", "huggingface"])
async def test_real_watch_to_ready(files, source, monkeypatch):
    pytest.importorskip("gpustack")
    from gpustack.routes.worker import filesystem
    from gpustack.worker import model_file_manager as native

    context, _ = files
    # Record the real module attributes so pytest restores them after install().
    for module, attributes in [
        (native.ModelFileManager, ["_prerun", "_delete_model_file"]),
        (native.ModelFileDownloadTask, ["hijack_tqdm_progress"]),
        (native.downloaders, ["get_model_file_info", "download_model"]),
        (filesystem, ["calculate_local_model_weight_size"]),
    ]:
        for attribute in attributes:
            monkeypatch.setattr(module, attribute, getattr(module, attribute))
    monkeypatch.setattr(native, "setup_logging", Mock())
    monkeypatch.setattr(native.logger, "trace", Mock(), raising=False)
    monkeypatch.setattr(native, "read_worker_token", Mock(return_value="fixture"))
    metadata = dict(id=7, source=source, worker_id=2, cleanup_on_delete=True)
    if source == "huggingface":
        metadata["huggingface_repo_id"] = adapter.FLASH
    else:
        metadata["local_path"] = str(adapter.LOCAL_MODEL)
    record = native.ModelFile.model_validate(metadata)
    reports = []

    def update(id, model_update):
        assert id == record.id
        reports.append(model_update)
        for key, value in model_update.model_dump().items():
            setattr(record, key, value)

    async def watch(callback):
        callback(native.Event(native.EventType.CREATED, {**metadata, "worker_id": 88}))
        assert not manager._active_downloads
        callback(native.Event(native.EventType.CREATED, metadata))
        callback(native.Event(native.EventType.UPDATED, metadata))
        assert list(manager._active_downloads) == [7]
        raise asyncio.CancelledError

    client = SimpleNamespace(
        http_client=Mock(),
        model_files=SimpleNamespace(awatch=watch, get=lambda id: record, update=update),
    )
    monkeypatch.setattr(native, "ClientSet", Mock(return_value=client))
    cfg = SimpleNamespace(
        get_server_url=lambda: "http://localhost",
        debug=False,
        huggingface_token=None,
        data_dir=str(context.data_dir),
        log_dir=str(context.data_dir),
        cache_dir="unused",
    )
    adapter.install(context)
    manager = native.ModelFileManager(worker_id=2, clientset=client, cfg=cfg)
    await manager.watch_model_files()
    try:
        future, _ = manager._active_downloads[7]
        await asyncio.wait_for(asyncio.wrap_future(future), timeout=10)
        assert record.state == "ready", record.state_message
        assert record.download_progress == 100
        assert len([r for r in reports if r.state == "ready"]) == 1
        path = record.resolved_paths[0]
        assert (await filesystem.file_exists(path)).is_dir
        config = await filesystem.read_model_config(path + "/config.json")
        weights = await filesystem.get_model_weight_size(path)
        if source == "huggingface":
            assert config["architectures"] == ["DeepseekV41ForCausalLM"]
            assert record.size == adapter.FLASH_REPO_BYTES
            assert weights["size"] == adapter.FLASH_WEIGHT_BYTES
            assert any(r.download_progress == 99 for r in reports)
        else:
            assert path == str(adapter.LOCAL_MODEL)
            assert weights["size"] == record.size == adapter.DEFAULT_BYTES
        entries = await asyncio.to_thread(lambda: list(Path(path).iterdir()))
        assert entries == [Path(path) / "config.json"]
        await manager._handle_deletion(record)
        assert await asyncio.to_thread(Path(path).exists) == (source == "local_path")
    finally:
        manager._download_pool.shutdown(wait=True)
