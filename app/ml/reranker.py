import logging
import math
from pathlib import Path
from typing import Any

import torch
from sentence_transformers import CrossEncoder

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class Reranker:
    def __init__(self, model_id: str | None = None) -> None:
        settings = get_settings()
        self.model_id = model_id or settings.RERANKER_MODEL
        self.batch_size = max(1, int(settings.ML_RERANK_BATCH_SIZE))
        self.max_seq_length = max(64, int(settings.ML_MAX_SEQ_LENGTH))

        if settings.ML_THREADS > 0:
            torch.set_num_threads(settings.ML_THREADS)

        model_path = self.model_id
        hf_dir = Path(settings.HF_MODELS_DIR)
        candidate = hf_dir / self.model_id
        if candidate.exists() and candidate.is_dir():
            model_path = str(candidate)

        backend = (settings.ML_BACKEND or "torch").strip().lower()
        model_kwargs: dict[str, Any] = {}
        if backend == "onnx" and settings.RERANKER_ONNX_FILE_NAME.strip():
            model_kwargs["file_name"] = settings.RERANKER_ONNX_FILE_NAME.strip()
            model_kwargs["export"] = False

        if backend == "onnx":
            try:
                self._model = CrossEncoder(
                    model_path,
                    max_length=self.max_seq_length,
                    backend="onnx",
                    model_kwargs=model_kwargs or None,
                )
            except Exception as exc:
                logger.warning(
                    "ONNX backend failed for reranker %s (%s); falling back to torch",
                    self.model_id,
                    exc,
                )
                self._model = CrossEncoder(model_path, max_length=self.max_seq_length)
        else:
            self._model = CrossEncoder(model_path, max_length=self.max_seq_length)

    def score(self, query: str, doc: str) -> float:
        with torch.inference_mode():
            logits: Any = self._model.predict([(query, doc)], batch_size=1)
        logit = float(logits[0])
        return 1.0 / (1.0 + math.exp(-logit))

    def score_batch(self, pairs: list[tuple[str, str]]) -> list[float]:
        if not pairs:
            return []
        with torch.inference_mode():
            logits: Any = self._model.predict(pairs, batch_size=self.batch_size)
        return [1.0 / (1.0 + math.exp(-float(logit_val))) for logit_val in logits]
