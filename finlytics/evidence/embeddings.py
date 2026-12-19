"""Encode both catalog text and employee questions with the same CPU model."""

from functools import lru_cache
from threading import Lock

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
MODEL_REVISION = "c9745ed1d9f207416be6d2e6f8de32d1f16199bf"
_model_lock = Lock()


@lru_cache(maxsize=1)
def _load_model():
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError
    from sentence_transformers import SentenceTransformer

    try:
        directory = snapshot_download(MODEL_NAME, revision=MODEL_REVISION, local_files_only=True)
    except LocalEntryNotFoundError:
        return SentenceTransformer(MODEL_NAME, revision=MODEL_REVISION, device="cpu")
    return SentenceTransformer(directory, device="cpu")


def encode(texts: list[str]) -> list[list[float]]:
    with _model_lock:
        model = _load_model()
        vectors = model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
    return vectors.tolist()
