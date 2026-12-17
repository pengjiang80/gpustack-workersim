"""Offline file I/O for one native GPUStack 2.3.1 Worker process.

Keep ModelFileManager's watch, task scheduling, cancellation and ClientSet
updates. The download task still runs GPUStack's progress and READY/ERROR
logic. No file from a model repository is fetched or mounted.
"""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LOCAL_MODEL = Path("/models/workersim-llama")
FLASH = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
# Hugging Face metadata at 08c8657f02291e11b6f6b63e0e16014f8e748518.
FLASH_REPO_BYTES = 510_311_062_017
FLASH_WEIGHT_BYTES = 510_296_708_312
DEFAULT_BYTES = 2 * 1024**3


class VirtualFiles:
    def __init__(self, context):
        self.root = Path(context.data_dir).resolve() / "workersim-models"
        self.duration = context.config.simulation.download_seconds

    def target(self, model):
        if model.source == "local_path":
            if model.local_path != str(LOCAL_MODEL) or not (LOCAL_MODEL / "config.json").is_file():
                raise FileNotFoundError("WorkerSim local model fixture unavailable")
            return LOCAL_MODEL, DEFAULT_BYTES
        if model.source != "huggingface" or not model.huggingface_repo_id:
            raise ValueError("Native WorkerSim supports local fixtures and Hugging Face models")
        if model.huggingface_filename:
            raise ValueError("Native WorkerSim simulates complete model repositories only")
        # Never use repo names, local_dir or resolved_paths supplied via the API
        # as filesystem targets. Each ModelFile ID owns one tiny config.
        directory = self.root / str(int(model.id))
        if directory.resolve() != directory or (directory / "config.json").is_symlink():
            raise ValueError("Unexpected symlink in WorkerSim model path")
        size = FLASH_REPO_BYTES if model.huggingface_repo_id == FLASH else DEFAULT_BYTES
        return directory, model.size or size

    def download(self, model, *, huggingface_progress, huggingface_cancel_check, **kwargs):
        directory, size = self.target(model)
        is_hf = model.source == "huggingface"
        huggingface_cancel_check()
        for step in range(1, 5):
            time.sleep(self.duration / 4)
            huggingface_cancel_check()
            if is_hf:
                huggingface_progress("model.safetensors", size * step // 4)
        if is_hf:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            config = {"workersim": True, "architectures": ["LlamaForCausalLM"]}
            if model.huggingface_repo_id == FLASH:
                config.update(architectures=["DeepseekV41ForCausalLM"], model_type="deepseek_v41")
            # The unmodified file-exists and model-config routes read this fixture.
            path = directory / "config.json"
            if not path.exists():
                with path.open("x", encoding="utf-8") as output:
                    json.dump(config, output)
        return [str(directory)]

    def weight_size(self, path, is_diffusion=False):
        directory = Path(path)
        if directory == LOCAL_MODEL:
            return DEFAULT_BYTES
        if (
            directory.parent != self.root
            or not directory.name.isdecimal()
            or directory.resolve() != directory
            or (directory / "config.json").is_symlink()
        ):
            raise FileNotFoundError("Unknown WorkerSim model")
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        if config.get("model_type") == "deepseek_v41":
            return FLASH_WEIGHT_BYTES
        return DEFAULT_BYTES

    def forget(self, model):
        if model.source == "huggingface":
            directory = self.root / str(int(model.id))
            if directory.resolve() == directory and directory.is_dir():
                (directory / "config.json").unlink(missing_ok=True)
                if not any(directory.iterdir()):
                    directory.rmdir()


def _prerun(manager):
    # Spawned interpreters would import the real downloaders. Threads keep the
    # adapter in scope and avoid a SyncManager process per simulated Worker.
    manager._mp_manager = threading
    manager._download_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sim-file")


def _patch(context, native, filesystem):
    files = VirtualFiles(context)

    def manifest(model, **kwargs):
        directory, size = files.target(model)
        # The native hub helper derives resolved_paths from this local copy.
        model.local_dir = str(directory)
        return [native.downloaders.FileEntry("model.safetensors", size)]

    async def delete(manager, model):
        # Preserve the manager's cancellation path. Never glob/delete real
        # weights, chase incomplete files, or request ETags during cleanup.
        await asyncio.to_thread(files.forget, model)
        await asyncio.to_thread(native._cleanup_download_log, manager._config.log_dir, model.id)

    native.ModelFileManager._prerun = _prerun
    native.ModelFileManager._delete_model_file = delete
    # The real task hooks process-global tqdm for its isolated subprocess.
    # Our synthetic callbacks already drive the native HF progress reporter.
    native.ModelFileDownloadTask.hijack_tqdm_progress = lambda self: None
    native.downloaders.get_model_file_info = manifest
    native.downloaders.download_model = files.download
    filesystem.calculate_local_model_weight_size = files.weight_size


def install(context):
    """Install only inside a dedicated simulated Worker, before starting its watch."""
    from gpustack.routes.worker import filesystem
    from gpustack.worker import model_file_manager

    _patch(context, model_file_manager, filesystem)
