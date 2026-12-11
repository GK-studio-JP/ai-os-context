"""AIOS shared OSS embedding contract. Canonical: ai-os-memory/scripts/oss_embedding.py.
The Context service vendors this file byte-for-byte. No remote inference or API key.
"""
from __future__ import annotations

import os
import tempfile
import threading

MODEL_REPO = "Xenova/multilingual-e5-small"
MODEL_REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
MODEL_ID = "e5-small-onnx-q8:" + MODEL_REVISION + ":window-v1"
DIMENSIONS = 384
MAX_TOKENS = 512
_BATCH_WINDOWS = 4
_runtime_instance = None
_runtime_lock = threading.Lock()


def _runtime():
    global _runtime_instance
    with _runtime_lock:
        if _runtime_instance is not None:
            return _runtime_instance
        import onnxruntime as ort
        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer

        # Only public, revision-pinned model assets are downloaded. User text
        # never leaves this process for embedding. No HF/OpenAI token is used.
        cache_dir = os.getenv("AIOS_EMBEDDING_CACHE_DIR") or os.path.join(
            tempfile.gettempdir(), "aios-embedding-models"
        )
        def asset(filename):
            return hf_hub_download(
                repo_id=MODEL_REPO, filename=filename, revision=MODEL_REVISION,
                cache_dir=cache_dir, token=False
            )
        tokenizer = Tokenizer.from_file(asset("tokenizer.json"))
        tokenizer.no_truncation()
        tokenizer.no_padding()
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(4, os.cpu_count() or 1)
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(
            asset("onnx/model_quantized.onnx"),
            sess_options=options, providers=["CPUExecutionProvider"]
        )
        _runtime_instance = tokenizer, session
        return _runtime_instance


def embedding_for(text: str, *, query: bool = False) -> list[float]:
    """E5 query/passage prefixes, masked mean pooling, normalized window mean.

    Split long text by actual tokenizer IDs, so every source token contributes
    and no content is silently truncated at the model's 512-token boundary.
    """
    import numpy as np

    if not isinstance(text, str) or not text.strip():
        raise ValueError("embedding text must be non-empty")
    tokenizer, session = _runtime()
    prefix = tokenizer.encode("query:" if query else "passage:", add_special_tokens=False).ids
    tokens = tokenizer.encode(text, add_special_tokens=False).ids
    if not tokens:
        raise ValueError("embedding text has no tokens")
    special = tokenizer.encode("", add_special_tokens=True).ids
    pad = tokenizer.token_to_id("<pad>")
    if pad is None:
        pad = tokenizer.token_to_id("[PAD]")
    if len(special) != 2 or pad is None:
        raise RuntimeError("unexpected E5 tokenizer special tokens")
    bos, eos = special
    capacity = MAX_TOKENS - len(prefix) - 2
    windows = [tokens[i:i + capacity] for i in range(0, len(tokens), capacity)]
    total = np.zeros(DIMENSIONS, dtype=np.float64)
    input_names = {item.name: item.type for item in session.get_inputs()}
    if not {"input_ids", "attention_mask"}.issubset(input_names) or set(input_names) - {"input_ids", "attention_mask", "token_type_ids"}:
        raise RuntimeError("unexpected E5 ONNX input contract")
    output_names = {item.name for item in session.get_outputs()}
    if "last_hidden_state" not in output_names:
        raise RuntimeError("unexpected E5 ONNX output contract")

    for start in range(0, len(windows), _BATCH_WINDOWS):
        group = windows[start:start + _BATCH_WINDOWS]
        sequences = [[bos, *prefix, *window, eos] for window in group]
        width = max(map(len, sequences))
        ids = np.full((len(group), width), pad, dtype=np.int64)
        mask = np.zeros_like(ids)
        for i, sequence in enumerate(sequences):
            ids[i, :len(sequence)] = sequence
            mask[i, :len(sequence)] = 1
        tensors = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
        feed = {name: tensors[name].astype(np.int32 if kind == "tensor(int32)" else np.int64, copy=False)
                for name, kind in input_names.items()}
        hidden = session.run(["last_hidden_state"], feed)[0]
        if hidden.shape != (len(group), width, DIMENSIONS):
            raise RuntimeError("unexpected E5 hidden-state shape")
        pooled = (hidden * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1)[:, None]
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        if not np.isfinite(pooled).all() or not np.isfinite(norms).all() or (norms <= 0).any():
            raise RuntimeError("invalid E5 pooled embedding")
        total += ((pooled / norms) * np.asarray([len(w) for w in group])[:, None]).sum(axis=0)
    norm = np.linalg.norm(total)
    if not np.isfinite(total).all() or not np.isfinite(norm) or norm <= 0:
        raise RuntimeError("invalid E5 embedding")
    return (total / norm).tolist()


def smoke_test() -> None:
    """Real model, Japanese and English query/passage relevance, no user data."""
    import json
    import numpy as np
    passage = embedding_for("Reusable cross-project knowledge belongs in Global Memory. プロジェクト横断の再利用知識はグローバルメモリに保存する。")
    unrelated = embedding_for("A recipe for baking an apple pie. りんごのパイをオーブンで焼く。")
    scores = []
    for query in ("Where should knowledge shared across projects be kept?", "複数のプロジェクトで使える知識を保存する場所は？"):
        vector = embedding_for(query, query=True)
        relevant, other = float(np.dot(vector, passage)), float(np.dot(vector, unrelated))
        if len(vector) != DIMENSIONS or not np.isclose(np.linalg.norm(vector), 1.0) or not relevant > other:
            raise RuntimeError("E5 bilingual relevance smoke test failed")
        scores.append({"relevant": relevant, "unrelated": other})
    # Exercise a multi-window input, not a truncated prefix.
    long_vector = embedding_for(("長い文書の知識。 " * 800) + "記憶検索")
    if len(long_vector) != DIMENSIONS or not np.isclose(np.linalg.norm(long_vector), 1.0):
        raise RuntimeError("E5 multi-window smoke test failed")
    print(json.dumps({"ok": True, "model": MODEL_ID, "dimensions": DIMENSIONS, "scores": scores}))


if __name__ == "__main__":
    smoke_test()
