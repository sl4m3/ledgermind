"""Constants shared by the Local runtime.

This module must not import installer code: the runtime loads it on every start.
"""

# Supervisor-managed local model service (embeddings and the GPU reranker).
# installer/config_writer.py keeps its own copies; tests assert they are equal.
LOCAL_MODEL_SERVICE_ENDPOINT = "http://127.0.0.1:8767"
LOCAL_RERANKER_ENDPOINT = f"{LOCAL_MODEL_SERVICE_ENDPOINT}/rerank"

# The removed 5.0.x CPU reranker.  installer/reranker/validation.py owns the
# canonical code, message and remediation; tests assert these copies stay equal.
LEGACY_CPU_RERANKER_CODE = "LEGACY_CPU_RERANKER"
LEGACY_CPU_RERANKER_MESSAGE = (
    "reranker device=cpu is not supported; switch to cuda/rocm or set "
    "reranker.mode=disabled"
)
LEGACY_CPU_RERANKER_REMEDIATION = (
    "run `ledgermind update` in a terminal to choose a GPU, API or no reranker "
    "(or `ledgermind install --existing-mode reconfigure`); alternatively edit "
    "the configuration or run `ledgermind configure --config <new.json>`, then "
    "`ledgermind doctor`"
)
