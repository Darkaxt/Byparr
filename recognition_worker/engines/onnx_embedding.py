"""CLIP image and text embeddings on the CPU through onnxruntime."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from recognition_worker.engines import (
    BadImageError,
    ModelError,
    UnsupportedTaskError,
)
from recognition_worker.engines.images import load_square

if TYPE_CHECKING:
    import threading

    import numpy as np

MODEL_DESCRIPTION: Final = Path(__file__).parents[1] / "model.json"
DEFAULT_MODEL_DIR: Final = "/models"
DEFAULT_THREADS: Final = 2
MAX_THREADS: Final = 4

# The model's own preprocessing values.
_INPUT_SIDE: Final = 224
_MEAN: Final = (0.48145466, 0.4578275, 0.40821073)
_DEVIATION: Final = (0.26862954, 0.26130258, 0.27577711)
_MAX_TOKENS: Final = 77


def read_description() -> dict[str, Any]:
    """Return the pinned model: its files, their hashes and its constants."""
    return json.loads(MODEL_DESCRIPTION.read_text(encoding="utf-8"))


def file_matches(path: Path, entry: dict[str, Any]) -> bool:
    """Tell whether a model file is there with its pinned size and SHA-256."""
    try:
        if path.stat().st_size != entry["size"]:
            return False
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest() == entry["sha256"]
    except OSError:
        return False


class OnnxEmbeddingEngine:
    """Compare a picture with labels, or with other pictures, by their embeddings."""

    name: str = "onnx"
    tasks: tuple[str, ...] = ("classify", "similarity")

    def __init__(self, model_dir: Path, threads: int = DEFAULT_THREADS) -> None:
        """Verify every file, then load both halves of the model."""
        description = read_description()
        self.model: str = description["name"]
        self._prompt: str = description["prompt"]
        self._logit_scale: float = description["logitScale"]
        self._zero: float = description["similarity"]["zero"]
        self._one: float = description["similarity"]["one"]

        paths: dict[str, Path] = {}
        for entry in description["files"]:
            path = model_dir / entry["path"]
            if not file_matches(path, entry):
                raise ModelError(path.name)
            paths[entry["role"]] = path

        self._image = _load(paths["image"], lambda path: _session(path, threads))
        self._text = _load(paths["text"], lambda path: _session(path, threads))
        self._tokenizer = _load(paths["tokenizer"], _tokenizer)

    @classmethod
    def from_environment(cls) -> OnnxEmbeddingEngine:
        """Build the engine from WORKER_MODEL_DIR and WORKER_THREADS."""
        threads = int(os.environ.get("WORKER_THREADS", DEFAULT_THREADS))
        if not 1 <= threads <= MAX_THREADS:
            raise ValueError("WORKER_THREADS")
        return cls(Path(os.environ.get("WORKER_MODEL_DIR", DEFAULT_MODEL_DIR)), threads)

    def scores(
        self,
        task: str,
        images: list[bytes],
        labels: list[str],
        cancelled: threading.Event,
    ) -> list[float]:
        """Return one score per label or candidate, or nothing once cancelled."""
        if task not in self.tasks:
            raise UnsupportedTaskError("unknown_task")
        if not images:
            raise BadImageError("empty_images")
        first = self._embed_image(images[0])
        cosines: list[float] = []
        for item in labels if task == "classify" else images[1:]:
            if cancelled.is_set():
                return []
            other = (
                self._embed_text(item)
                if isinstance(item, str)
                else self._embed_image(item)
            )
            cosines.append(float(first @ other))
        if task == "classify":
            return _softmax([self._logit_scale * cosine for cosine in cosines])
        span = self._one - self._zero
        return [min(1.0, max(0.0, (c - self._zero) / span)) for c in cosines]

    def _embed_image(self, data: bytes) -> np.ndarray:
        import numpy as np  # noqa: PLC0415

        pixels = np.asarray(load_square(data, _INPUT_SIDE), dtype=np.float32) / 255
        pixels = (pixels - np.float32(_MEAN)) / np.float32(_DEVIATION)
        batch = pixels.transpose(2, 0, 1)[np.newaxis]
        return _unit(self._image.run(None, {"pixel_values": batch})[0][0])

    def _embed_text(self, label: str) -> np.ndarray:
        import numpy as np  # noqa: PLC0415

        text = self._prompt.format(label=label)
        # A label is plain text, also when it spells one of the model's own tokens.
        ids = self._tokenizer.encode(text, encode_special_tokens=True).ids
        if len(ids) > _MAX_TOKENS:
            ids = [*ids[: _MAX_TOKENS - 1], ids[-1]]
        batch = np.array([ids], dtype=np.int64)
        return _unit(self._text.run(None, {"input_ids": batch})[0][0])


def _load(path: Path, loader: Any) -> Any:  # noqa: ANN401 - three native types
    try:
        return loader(path)
    except ImportError:
        raise
    except Exception:
        raise ModelError(path.name) from None


def _session(path: Path, threads: int) -> Any:  # noqa: ANN401
    import onnxruntime  # noqa: PLC0415

    options = onnxruntime.SessionOptions()
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    # Idle threads must not spin: the worker shares its machine with a browser.
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    return onnxruntime.InferenceSession(
        str(path), options, providers=["CPUExecutionProvider"]
    )


def _tokenizer(path: Path) -> Any:  # noqa: ANN401
    from tokenizers import Tokenizer  # noqa: PLC0415

    return Tokenizer.from_file(str(path)).compile()


def _unit(vector: np.ndarray) -> np.ndarray:
    import numpy as np  # noqa: PLC0415

    return vector / np.linalg.norm(vector)


def _softmax(values: list[float]) -> list[float]:
    import numpy as np  # noqa: PLC0415

    powers = np.exp(np.array(values) - max(values))
    return (powers / powers.sum()).tolist()
