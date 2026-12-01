import logging
from pathlib import Path
from typing import Any

import numpy as np
import torch
from sentence_transformers import SentenceTransformer

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class Embedder:
    def __init__(self, model_id: str | None = None) -> None:
        settings = get_settings()
        self.model_id = model_id or settings.EMBEDDER_MODEL
        self.dim = settings.EMBEDDING_DIM
        self.batch_size = max(1, int(settings.ML_EMBED_BATCH_SIZE))
        self.max_seq_length = max(64, int(settings.ML_MAX_SEQ_LENGTH))
        self._ort_session: Any = None
        self._ort_tokenizer: Any = None
        self._ort_output_name: str = ""
        self._model: Any = None

        if settings.ML_THREADS > 0:
            torch.set_num_threads(settings.ML_THREADS)

        # Resolve model path from local cache if present
        model_path = self.model_id
        hf_dir = Path(settings.HF_MODELS_DIR)
        candidate = hf_dir / self.model_id
        if candidate.exists() and candidate.is_dir():
            model_path = str(candidate)

        backend = (settings.ML_BACKEND or "torch").strip().lower()
        onnx_file = settings.EMBEDDER_ONNX_FILE_NAME.strip()

        if backend == "onnx":
            if onnx_file and self._try_init_direct_onnx(model_path, onnx_file, settings.ML_THREADS):
                return

            model_kwargs: dict[str, Any] = {}
            if onnx_file:
                model_kwargs["file_name"] = onnx_file
                model_kwargs["export"] = False
            try:
                self._model = SentenceTransformer(
                    model_path,
                    backend="onnx",
                    model_kwargs=model_kwargs or None,
                )
            except Exception as exc:
                logger.warning(
                    "ONNX backend failed for embedder %s (%s); falling back to torch",
                    self.model_id,
                    exc,
                )
                self._model = SentenceTransformer(model_path)
        else:
            self._model = SentenceTransformer(model_path)

        # Cap sequence length (e.g. 512 instead of bge-m3's default 8192) to prevent RAM spikes
        self._model.max_seq_length = self.max_seq_length

    def _try_init_direct_onnx(self, model_path: str, onnx_file: str, threads: int) -> bool:
        """
        Loads ONNX Runtime directly for repos whose ONNX graph outputs `dense_vecs`
        or `sentence_embedding` directly (e.g. `gpahal/bge-m3-onnx-int8`), avoiding
        optimum's `KeyError: 'last_hidden_state'` and reducing memory overhead.
        """
        try:
            import onnxruntime as ort
            from huggingface_hub import hf_hub_download
            from transformers import AutoTokenizer

            local_candidate = Path(model_path) / onnx_file
            if local_candidate.is_file():
                resolved_onnx = str(local_candidate)
            else:
                resolved_onnx = hf_hub_download(repo_id=model_path, filename=onnx_file)

            sess_opts = ort.SessionOptions()
            if threads > 0:
                sess_opts.intra_op_num_threads = threads
                sess_opts.inter_op_num_threads = 1

            sess = ort.InferenceSession(
                resolved_onnx,
                sess_options=sess_opts,
                providers=["CPUExecutionProvider"],
            )
            output_names = [o.name for o in sess.get_outputs()]
            for preferred in ("dense_vecs", "sentence_embedding", "last_hidden_state"):
                if preferred in output_names:
                    self._ort_output_name = preferred
                    break
            else:
                return False

            self._ort_tokenizer = AutoTokenizer.from_pretrained(model_path)
            self._ort_session = sess
            logger.info(
                "Loaded direct ONNX embedder %s (%s, output=%s)",
                self.model_id,
                onnx_file,
                self._ort_output_name,
            )
            return True
        except Exception as exc:
            logger.warning(
                "Direct ONNX init skipped for %s (%s); trying SentenceTransformer ONNX",
                self.model_id,
                exc,
            )
            return False

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        if self._ort_session is not None and self._ort_tokenizer is not None:
            all_vecs: list[list[float]] = []
            input_names = {i.name for i in self._ort_session.get_inputs()}
            for i in range(0, len(texts), self.batch_size):
                batch = texts[i : i + self.batch_size]
                encoded = self._ort_tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self.max_seq_length,
                    return_tensors="np",
                )
                ort_inputs = {k: v.astype(np.int64) for k, v in encoded.items() if k in input_names}
                (raw_out,) = self._ort_session.run([self._ort_output_name], ort_inputs)
                vecs = raw_out[:, 0, :] if raw_out.ndim == 3 else raw_out
                norms = np.linalg.norm(vecs, axis=1, keepdims=True)
                norms = np.where(norms == 0.0, 1.0, norms)
                vecs = vecs / norms
                all_vecs.extend(vecs.tolist())
            return all_vecs

        with torch.inference_mode():
            embeddings: Any = self._model.encode(
                texts,
                batch_size=self.batch_size,
                normalize_embeddings=True,
                show_progress_bar=False,
            )
        return embeddings.tolist()
