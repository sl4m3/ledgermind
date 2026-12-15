#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../../../.." && pwd)"
ARTIFACTS_DIR="${LEDGERMIND_RELEASE_ARTIFACTS:-/tmp/ledgermind-release-artifacts}"

for required in \
    "$ARTIFACTS_DIR/install-manifest.json" \
    "$ARTIFACTS_DIR/ledgermind-linux-x86_64.tar.zst" \
    "$ARTIFACTS_DIR/ledgermind_inference-0.1.0-cp310-abi3-linux_x86_64.whl"
do
    if [[ ! -f "$required" ]]; then
        printf 'Missing required release artifact: %s\n' "$required" >&2
        exit 2
    fi
done

docker build -t ledgermind-e2e -f "${SCRIPT_DIR}/Dockerfile" "${SCRIPT_DIR}"

docker run --rm \
    -e E2E_LOCAL_EMBEDDINGS="${E2E_LOCAL_EMBEDDINGS:-0}" \
    --security-opt seccomp=unconfined \
    --security-opt apparmor=unconfined \
    -v "${REPO_ROOT}:/workspace:ro" \
    -v "${ARTIFACTS_DIR}:/artifacts:ro" \
    ledgermind-e2e bash -lc '
set -euo pipefail

echo "=== 1. Unit tests & lint ==="
cp -r /workspace/protocol/python /tmp/proto
cp -r /workspace/integrations /tmp/integ
cp -r /workspace/local /tmp/local_pkg
pip install -q --no-deps /tmp/proto /artifacts/ledgermind_inference-0.1.0-cp310-abi3-linux_x86_64.whl /tmp/integ /tmp/local_pkg
(cd /tmp/local_pkg && pytest tests/unit/installer/)
(cd /tmp/local_pkg && ruff check src/ledgermind_local/bootstrap.py src/ledgermind_local/installer/web_wizard.py src/ledgermind_local/installer/cli.py src/ledgermind_local/installer/config_writer.py src/ledgermind_local/installer/models.py src/ledgermind_local/installer/openrouter.py src/ledgermind_local/installer/provider_profiles.py src/ledgermind_local/installer/profiles/generation.py src/ledgermind_local/installer/profiles/probes.py src/ledgermind_local/installer/operations/common.py src/ledgermind_local/installer/operations/configure.py src/ledgermind_local/installer/operations/doctor.py src/ledgermind_local/installer/operations/import_config.py src/ledgermind_local/installer/operations/install.py src/ledgermind_local/installer/operations/repair.py tests/unit/installer/test_web_wizard.py tests/unit/installer/test_install_experience.py tests/unit/installer/test_provider_probes.py tests/unit/installer/test_openrouter_discovery.py tests/unit/installer/test_embedding_identity.py tests/unit/installer/test_model_defaults.py)
cmp -s /workspace/local/scripts/install.sh /workspace/local/install.sh

echo "=== 2. Prepare TLS trust & build test-signed release (released Core + workspace Local/WebUI) ==="
mkdir -p /tmp/certs
openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout /tmp/certs/openrouter.key \
    -out /tmp/certs/openrouter.crt \
    -days 2 \
    -subj "/CN=openrouter.ai" \
    -addext "subjectAltName=DNS:openrouter.ai" >/dev/null 2>&1
cp /tmp/certs/openrouter.crt /usr/local/share/ca-certificates/mock-openrouter.crt
update-ca-certificates >/dev/null
CERTIFI_CA=$(python3 -c "import certifi; print(certifi.where())")
cat /tmp/certs/openrouter.crt >> "$CERTIFI_CA"
echo "127.0.0.1 openrouter.ai" >> /etc/hosts

python3 /workspace/local/tests/container/e2e/build_test_release.py \
    --artifacts /artifacts \
    --workspace /workspace \
    --output /tmp/test-release \
    --extra-ca-cert /tmp/certs/openrouter.crt

echo "=== 3. Start local TLS + HTTP mock inference & release HTTP server ==="

python3 /workspace/local/tests/container/e2e/mock_inference_server.py \
    --http-port 18080 \
    --https-port 443 \
    --cert /tmp/certs/openrouter.crt \
    --key /tmp/certs/openrouter.key \
    --dimensions 64 \
    --log /tmp/mock-inference-requests.jsonl &
MOCK_PID=$!

python3 -m http.server 18090 --bind 127.0.0.1 --directory /tmp/test-release >/dev/null 2>&1 &
REL_PID=$!
trap "kill $MOCK_PID $REL_PID 2>/dev/null || true" EXIT

sleep 1
curl -fsS http://127.0.0.1:18090/install-manifest.json >/dev/null

echo "=== 4. Test 1-command install.sh -> Web UI wizard (non-root user e2e) ==="
PUB_B64=$(cat /tmp/test-release/public_key.b64)
su - e2e -c "
set -euo pipefail
mkdir -p ~/.codex ~/.claude
export LEDGERMIND_RELEASE_BASE_URL=\"http://127.0.0.1:18090\"
export LEDGERMIND_INSTALLER_PUBLIC_KEY=\"${PUB_B64}\"
export LEDGERMIND_INSTALLER_UI=web

sh /tmp/test-release/install.sh --web --web-port 18765 --no-browser > /tmp/web-install.log 2>&1 &
INST_PID=\$!

URL=\"\"
for _ in \$(seq 1 60); do
    if grep -q \"http://127.0.0.1:18765/?token=\" /tmp/web-install.log 2>/dev/null; then
        URL=\$(grep -oE \"http://127\\.0\\.0\\.1:18765/\\?token=[A-Za-z0-9_-]+\" /tmp/web-install.log | head -n1)
        break
    fi
    sleep 0.25
done
test -n \"\$URL\"
TOKEN=\"\${URL#*token=}\"
BASE=\"http://127.0.0.1:18765\"

curl -fsS \"\$URL\" | grep -q \"LedgerMind Setup\"
curl -fsS -H \"X-LedgerMind-Setup-Token: \$TOKEN\" \"\$BASE/api/preflight\" | jq -e \".preflight.bubblewrap == true and ([.agents[] | select(.detected == true)] | length) >= 2\" >/dev/null

MOCK_ENDPOINT=\"http://127.0.0.1:18080/v1\"
DIMS=\$(curl -fsS -X POST -H \"X-LedgerMind-Setup-Token: \$TOKEN\" -H \"Content-Type: application/json\" \
    -d \"{\\\"endpoint\\\":\\\"\$MOCK_ENDPOINT\\\",\\\"model\\\":\\\"mock-embed\\\",\\\"token\\\":\\\"mock-emb-key\\\"}\" \
    \"\$BASE/api/embedding/dimensions\" | jq -r .dimensions)
test \"\$DIMS\" -eq 64

echo \"=== 4a. Local model capabilities, reranker API check, early validation ===\"
curl -fsS -H \"X-LedgerMind-Setup-Token: \$TOKEN\" \"\$BASE/api/preflight\" > /tmp/preflight.json
# No GPU in this container: the local GPU reranker is unavailable with a reason,
# local embeddings remain available on CPU.
jq -e \".local_capabilities.reranker_local_reason == \\\"no_gpu\\\" and .local_capabilities.reranker_devices == [] and (.local_capabilities.embedding_devices | index(\\\"cpu\\\")) != null\" /tmp/preflight.json >/dev/null
curl -fsS -X POST -H \"X-LedgerMind-Setup-Token: \$TOKEN\" -H \"Content-Type: application/json\" \
    -d \"{\\\"endpoint\\\":\\\"\$MOCK_ENDPOINT/rerank\\\",\\\"model\\\":\\\"mock-reranker\\\",\\\"token\\\":\\\"mock-rr-key\\\"}\" \
    \"\$BASE/api/reranker/check\" | jq -e \".status == \\\"passed\\\" and .top_n == 2\" >/dev/null

cat > /tmp/web-payload.json <<\"JSON\"
{
  \"schema_version\": 2,
  \"semantic_language\": \"en\",
  \"memory_mode\": \"shared\",
  \"integrations\": [
    {\"id\": \"codex\", \"enabled\": true},
    {\"id\": \"claude-code\", \"enabled\": true}
  ],
  \"generation\": {
    \"provider_profile\": \"openai_compatible\",
    \"endpoint\": \"http://127.0.0.1:18080/v1\",
    \"model\": \"mock-gen-120b\",
    \"token\": \"mock-gen-key\",
    \"max_concurrency\": 4
  },
  \"resolution_decision\": {
    \"backend\": \"decisions\",
    \"token\": \"mock-decision-key\"
  },
  \"embedding\": {
    \"mode\": \"api\",
    \"api\": {
      \"endpoint\": \"http://127.0.0.1:18080/v1\",
      \"model\": \"mock-embed\",
      \"dimensions\": 64,
      \"token\": \"mock-emb-key\",
      \"concurrency\": 3
    }
  },
  \"reranker\": {
    \"mode\": \"api\",
    \"api\": {
      \"endpoint\": \"http://127.0.0.1:18080/v1/rerank\",
      \"model\": \"mock-reranker\",
      \"token\": \"mock-rr-key\"
    }
  },
  \"runtime\": {\"residency_mode\": \"session\"}
}
JSON

# The same payload with the local GPU reranker is refused before install.
jq \".reranker = {\\\"mode\\\": \\\"local\\\", \\\"local\\\": {\\\"catalog_id\\\": \\\"qwen3-reranker-0.6b\\\", \\\"device\\\": \\\"auto\\\"}}\" \
    /tmp/web-payload.json > /tmp/web-payload-local.json
CODE=\$(curl -s -o /tmp/validate-local.json -w \"%{http_code}\" -X POST -H \"X-LedgerMind-Setup-Token: \$TOKEN\" \
    -H \"Content-Type: application/json\" -d @/tmp/web-payload-local.json \"\$BASE/api/validate\")
test \"\$CODE\" = \"400\"
jq -e \".code == \\\"NO_GPU\\\"\" /tmp/validate-local.json >/dev/null
curl -fsS -X POST -H \"X-LedgerMind-Setup-Token: \$TOKEN\" -H \"Content-Type: application/json\" \
    -d @/tmp/web-payload.json \"\$BASE/api/validate\" | jq -e \".status == \\\"valid\\\"\" >/dev/null

curl -fsS -X POST -H \"X-LedgerMind-Setup-Token: \$TOKEN\" -H \"Content-Type: application/json\" \
    -d @/tmp/web-payload.json \"\$BASE/api/install\" >/dev/null

STATUS=\"\"
for _ in \$(seq 1 120); do
    STATUS_JSON=\$(curl -fsS -H \"X-LedgerMind-Setup-Token: \$TOKEN\" \"\$BASE/api/status\")
    STATUS=\$(printf \"%s\" \"\$STATUS_JSON\" | jq -r .status)
    if [[ \"\$STATUS\" == \"success\" || \"\$STATUS\" == \"failed\" ]]; then
        break
    fi
    sleep 0.5
done
if [[ \"\$STATUS\" != \"success\" ]]; then
    echo \"Web install failed:\" >&2
    printf \"%s\n\" \"\$STATUS_JSON\" >&2
    exit 1
fi
curl -fsS -X POST -H \"X-LedgerMind-Setup-Token: \$TOKEN\" -H \"Content-Type: application/json\" \
    -d '\''{\"action\":\"finish\"}'\'' \"\$BASE/api/shutdown\" >/dev/null
wait \$INST_PID

echo \"=== 5. Verify Terminal CLI fallback (--cli) in separate --home ===\"
cat <<EOF | ~/.local/bin/ledgermind install --cli --home /tmp/cli-home \
    --manifest /tmp/test-release/install-manifest.json \
    --manifest-signature /tmp/test-release/install-manifest.sig \
    --bundle /tmp/test-release/ledgermind-linux-x86_64.tar.zst >/tmp/cli-install.log
1
none
1
3
\$MOCK_ENDPOINT
mock-gen-key
mock-gen-120b
1
\$MOCK_ENDPOINT
yes
mock-embed
1
1
mock-decision-key
1
EOF
test -f /tmp/cli-home/.config/ledgermind/local-config.json
test -f /tmp/cli-home/.local/share/ledgermind/local/config.json

if [[ \"${E2E_LOCAL_EMBEDDINGS:-0}\" == \"1\" ]]; then
    echo \"=== 5c. Local CPU embeddings on a clean machine (real Hugging Face download) ===\"
    jq \".embedding = {\\\"mode\\\": \\\"local\\\", \\\"local\\\": {\\\"catalog_id\\\": \\\"nemotron-3-embed-1b-bf16\\\", \\\"device\\\": \\\"cpu\\\"}} | .reranker = {\\\"mode\\\": \\\"disabled\\\"} | .integrations = []\" \
        /tmp/web-payload.json > /tmp/local-embedding-config.json
    chmod 600 /tmp/local-embedding-config.json
    ~/.local/bin/ledgermind install --non-interactive --home /tmp/local-emb-home \
        --config /tmp/local-embedding-config.json \
        --manifest /tmp/test-release/install-manifest.json \
        --manifest-signature /tmp/test-release/install-manifest.sig \
        --bundle /tmp/test-release/ledgermind-linux-x86_64.tar.zst --json > /tmp/local-emb-install.json || true
    jq -e \".status == \\\"success\\\" and .steps[0].data.local_embedding.inference_smoke.status == \\\"passed\\\" and .steps[0].data.local_embedding.device == \\\"cpu\\\"\" \
        /tmp/local-emb-install.json >/dev/null || { echo \"Local CPU embedding install failed\" >&2; cat /tmp/local-emb-install.json >&2; exit 1; }
    jq -r \"\\\"local embedding: status=\\\" + .status + \\\" device=\\\" + .steps[0].data.local_embedding.device + \\\" inference_smoke=\\\" + .steps[0].data.local_embedding.inference_smoke.status\" /tmp/local-emb-install.json
fi

echo \"=== 6. Audit all Core & Local configs + ledgermind doctor ===\"
for f in \
    ~/.config/ledgermind/config.json \
    ~/.config/ledgermind/profiles.json \
    ~/.config/ledgermind/local-config.json \
    ~/.config/ledgermind/secrets.json \
    ~/.config/ledgermind/runtime.token \
    ~/.local/share/ledgermind/local/config.json \
    ~/.local/share/ledgermind/local/server.token
do
    test -f \"\$f\" || { echo \"Missing file: \$f\" >&2; exit 1; }
    mode=\$(stat -c \"%a\" \"\$f\")
    test \"\$mode\" = \"600\" || { echo \"Bad mode \$mode on \$f\" >&2; exit 1; }
done
cmp -s ~/.config/ledgermind/local-config.json ~/.local/share/ledgermind/local/config.json || { echo \"local-config.json mismatch\" >&2; exit 1; }
jq -e \".generation_concurrency == 4 and .embedding.max_concurrency == 3 and .core_security.profile == \\\"secure\\\" and .profile_slots.resolution_decision == \\\"resolution-decision\\\"\" \
    ~/.config/ledgermind/local-config.json >/dev/null || { echo \"Invalid local-config fields\" >&2; cat ~/.config/ledgermind/local-config.json >&2; exit 1; }
jq -e \".reranker.mode == \\\"api\\\" and (.reranker.endpoint | startswith(\\\"http://127.0.0.1:18080/\\\") and endswith(\\\"/rerank\\\")) and .reranker.model == \\\"mock-reranker\\\" and .reranker.device == null\" \
    ~/.config/ledgermind/local-config.json >/dev/null || { echo \"Invalid reranker projection\" >&2; exit 1; }
jq -e \".reranker.mode == \\\"api\\\" and .reranker.api.secret_ref != null and (.reranker.api | has(\\\"token\\\") | not)\" \
    ~/.config/ledgermind/config.json >/dev/null || { echo \"Reranker token not moved to secrets\" >&2; exit 1; }
if grep -q \"mock-gen-key\\|mock-emb-key\\|mock-decision-key\\|mock-rr-key\" ~/.config/ledgermind/config.json ~/.config/ledgermind/local-config.json; then
    echo \"Plaintext secret leaked into config JSON!\" >&2
    exit 1
fi

DOCTOR_JSON=\$(~/.local/bin/ledgermind doctor --json || true)
if ! printf \"%s\n\" \"\$DOCTOR_JSON\" | jq -e \".status == \\\"success\\\" and .steps[0].data.status == \\\"passed\\\" and .steps[0].data.configuration.local_config == \\\"passed\\\" and .steps[0].data.configuration.profile_slots == \\\"passed\\\" and .steps[0].data.smoke_test.status == \\\"passed\\\"\" >/dev/null; then
    echo \"ledgermind doctor failed:\" >&2
    printf \"%s\n\" \"\$DOCTOR_JSON\" >&2
    exit 1
fi

CORE_DOCTOR_JSON=\$(~/.local/share/ledgermind/current/bin/ledgermind-local --home ~/.local/share/ledgermind/local core doctor --json || true)
if ! printf \"%s\n\" \"\$CORE_DOCTOR_JSON\" | jq -e \".ok == true and .signature.status == \\\"verified\\\" and .sandbox.level == \\\"full\\\" and .health.healthy == true\" >/dev/null; then
    echo \"core doctor failed:\" >&2
    printf \"%s\n\" \"\$CORE_DOCTOR_JSON\" >&2
    exit 1
fi

echo \"=== 7. Start runtime -> verify full-ready -> ingest round -> retrieve knowledge ===\"
LEASE_JSON=\$(~/.local/bin/ledgermind runtime acquire --client codex --session-id e2e-harness-keepalive --json)
LEASE_ID=\$(printf \"%s\" \"\$LEASE_JSON\" | jq -r .runtime.lease_id)
TOKEN_LOCAL=\$(<~/.local/share/ledgermind/local/server.token)

READY=0
for _ in \$(seq 1 60); do
    ~/.local/bin/ledgermind runtime heartbeat --lease-id \"\$LEASE_ID\" --json >/dev/null || true
    if FULL=\$(curl -fsS -H \"Authorization: Bearer \$TOKEN_LOCAL\" http://127.0.0.1:8765/health/full-ready 2>/dev/null); then
        if printf \"%s\" \"\$FULL\" | jq -e \".ready == true\" >/dev/null 2>&1; then
            READY=1
            break
        fi
    fi
    sleep 0.5
done
if [[ \"\$READY\" -ne 1 ]]; then
    echo \"Runtime failed to become full-ready!\" >&2
    curl -sS -H \"Authorization: Bearer \$TOKEN_LOCAL\" http://127.0.0.1:8765/health/full-ready || true
    exit 1
fi

CODEX_CFG=~/.local/share/ledgermind/integrations/codex/config.json
printf \"%s\" '\''{\"session_id\":\"e2e-session\",\"prompt\":\"Remember this durable fact: the authorization code for the Aster Relay is COBALT-7319.\"}'\'' \
    | ~/.local/bin/ledgermind integration-hook --config \"\$CODEX_CFG\" --event UserPromptSubmit >/dev/null
printf \"%s\" '\''{\"session_id\":\"e2e-session\",\"response\":\"Noted: the Aster Relay authorization code is COBALT-7319.\"}'\'' \
    | ~/.local/bin/ledgermind integration-hook --config \"\$CODEX_CFG\" --event assistant >/dev/null
printf \"%s\" '\''{\"session_id\":\"e2e-session\"}'\'' \
    | ~/.local/bin/ledgermind integration-hook --config \"\$CODEX_CFG\" --event SessionEnd >/dev/null

RECALLED=0
RETRIEVE=""
for _ in \$(seq 1 90); do
    ~/.local/bin/ledgermind runtime heartbeat --lease-id \"\$LEASE_ID\" --json >/dev/null || true
    RETRIEVE=\$(curl -sS -H \"Authorization: Bearer \$TOKEN_LOCAL\" -H \"Content-Type: application/json\" \
        -d '\''{\"memory_space_id\":\"shared-default\",\"query\":\"What is the authorization code for the Aster Relay?\",\"limit\":5,\"schema_version\":5}'\'' \
        http://127.0.0.1:8765/context/retrieve || true)
    if [[ -n \"\$RETRIEVE\" ]] && printf \"%s\" \"\$RETRIEVE\" | jq -e \".items | type == \\\"array\\\" and length > 0 and ([.[]?.content | strings | select(contains(\\\"COBALT-7319\\\"))] | length > 0)\" >/dev/null 2>&1; then
        RECALLED=1
        break
    fi
    sleep 1
done
if [[ \"\$RECALLED\" -ne 1 ]]; then
    echo \"Knowledge was not materialized/recalled within timeout!\" >&2
    echo \"Last retrieve: \$RETRIEVE\" >&2
    find ~/.local/share/ledgermind/integrations/codex/spool -maxdepth 3 -ls >&2 || true
    cat ~/.local/state/ledgermind/logs/* >&2 || true
    sqlite3 ~/.local/share/ledgermind/data/rounds.db \"SELECT raw_round_id, memory_space_id FROM raw_rounds;\" >&2 || true
    sqlite3 ~/.local/share/ledgermind/data/core/knowledge.db \"SELECT * FROM semantic_round_batches;\" >&2 || true
    sqlite3 ~/.local/share/ledgermind/data/core/knowledge.db \"SELECT * FROM semantic_stage_rejections;\" >&2 || true
    sqlite3 ~/.local/share/ledgermind/data/core/knowledge.db \"SELECT * FROM knowledge_values;\" >&2 || true
    tail -n 40 /tmp/mock-inference-requests.jsonl >&2 || true
    exit 1
fi

HOOK_RECALL=\$(printf \"%s\" '\''{\"session_id\":\"e2e-recall-2\",\"prompt\":\"What is the authorization code for the Aster Relay?\"}'\'' \
    | ~/.local/bin/ledgermind integration-hook --config \"\$CODEX_CFG\" --event UserPromptSubmit)
if ! printf \"%s\" \"\$HOOK_RECALL\" | jq -e \".hookSpecificOutput.additionalContext | strings | contains(\\\"COBALT-7319\\\")\" >/dev/null 2>&1; then
    echo \"HOOK_RECALL did not contain COBALT-7319! Output was:\" >&2
    printf \"%s\n\" \"\$HOOK_RECALL\" >&2
    sqlite3 ~/.local/share/ledgermind/data/core/knowledge.db \".tables\" >&2 || true
    sqlite3 ~/.local/share/ledgermind/data/core/knowledge.db \"SELECT * FROM semantic_round_batches;\" >&2 || true
    sqlite3 ~/.local/share/ledgermind/data/core/knowledge.db \"SELECT * FROM knowledge_values;\" >&2 || true
    cat /tmp/mock-inference-requests.jsonl >&2 || true
    curl -sS -H \"Authorization: Bearer \$TOKEN_LOCAL\" -H \"Content-Type: application/json\" \
        -d '\''{\"memory_space_id\":\"shared-default\",\"query\":\"What is the authorization code for the Aster Relay?\",\"limit\":5,\"schema_version\":5}'\'' \
        http://127.0.0.1:8765/context/retrieve >&2 || true
    exit 1
fi

~/.local/bin/ledgermind runtime release --lease-id \"\$LEASE_ID\" --json >/dev/null
~/.local/bin/ledgermind runtime stop --force --json >/dev/null

echo \"=== 8. Legacy 5.0.5 CPU reranker config (runtime starts without reranker) ===\"
INSTALLER_CFG=~/.config/ledgermind/config.json
RUNTIME_CFG=~/.config/ledgermind/local-config.json
RUNTIME_COPY=~/.local/share/ledgermind/local/config.json
rewrite_reranker() {
    local tmp
    tmp=\$(mktemp \"\$1.XXXXXX\")
    if jq \"\$2\" \"\$1\" > \"\$tmp\"; then
        mv \"\$tmp\" \"\$1\"
    else
        rm -f \"\$tmp\"
        return 1
    fi
}
legacy_digests() { sha256sum \"\$INSTALLER_CFG\" \"\$RUNTIME_CFG\" \"\$RUNTIME_COPY\"; }
# 8a: installer config gets the 5.0.5 reranker form; both runtime copies get the 5.0.5 projection.
rewrite_reranker \"\$INSTALLER_CFG\" \".reranker = {\\\"mode\\\": \\\"local\\\", \\\"local\\\": {\\\"device\\\": \\\"cpu\\\", \\\"model_path\\\": \\\"/nonexistent/legacy-5.0.5/models/qwen3-reranker-0.6b\\\", \\\"runtime_path\\\": \\\"/nonexistent/legacy-5.0.5/runtime/reranker-cpu\\\"}}\"
RUNTIME_PROJECTION=\".reranker = {\\\"mode\\\": \\\"api\\\", \\\"device\\\": \\\"cpu\\\", \\\"endpoint\\\": \\\"http://127.0.0.1:8767/rerank\\\", \\\"model\\\": \\\"Qwen/Qwen3-Reranker-0.6B\\\", \\\"secret_ref\\\": \\\"embedding-local\\\", \\\"timeout_seconds\\\": 30.0}\"
rewrite_reranker \"\$RUNTIME_CFG\" \"\$RUNTIME_PROJECTION\"
rewrite_reranker \"\$RUNTIME_COPY\" \"\$RUNTIME_PROJECTION\"
LEGACY_SHA_BEFORE=\$(legacy_digests)
# 8b: doctor reports the legacy reranker as JSON; a non-zero exit code is expected here.
DOCTOR_ERR=\$(mktemp)
DOCTOR_RC=0
DOCTOR_JSON=\$(~/.local/bin/ledgermind doctor --json 2>\"\$DOCTOR_ERR\") || DOCTOR_RC=\$?
if grep -q Traceback \"\$DOCTOR_ERR\"; then
    echo \"ledgermind doctor printed a traceback:\" >&2
    cat \"\$DOCTOR_ERR\" >&2
    exit 1
fi
if ! printf \"%s\n\" \"\$DOCTOR_JSON\" | jq -e \".steps[0].data.reranker.code == \\\"LEGACY_CPU_RERANKER\\\" and .steps[0].data.reranker.status == \\\"invalid\\\"\" >/dev/null; then
    echo \"ledgermind doctor JSON does not report LEGACY_CPU_RERANKER:\" >&2
    printf \"%s\n\" \"\$DOCTOR_JSON\" >&2
    exit 1
fi
# 8c: update refuses the legacy reranker before any change; JSON carries the remediation.
UPDATE_ERR=\$(mktemp)
UPDATE_RC=0
UPDATE_JSON=\$(~/.local/bin/ledgermind update --non-interactive --json 2>\"\$UPDATE_ERR\") || UPDATE_RC=\$?
if [[ \"\$UPDATE_RC\" -ne 7 ]]; then
    echo \"ledgermind update exited with \$UPDATE_RC instead of 7:\" >&2
    printf \"%s\n\" \"\$UPDATE_JSON\" >&2
    cat \"\$UPDATE_ERR\" >&2
    exit 1
fi
if ! printf \"%s\n\" \"\$UPDATE_JSON\" | jq -e \".remediation | type == \\\"string\\\" and length > 0\" >/dev/null; then
    echo \"ledgermind update JSON has no remediation:\" >&2
    printf \"%s\n\" \"\$UPDATE_JSON\" >&2
    exit 1
fi
if [[ \"\$(legacy_digests)\" != \"\$LEGACY_SHA_BEFORE\" ]]; then
    echo \"configuration changed during ledgermind update\" >&2
    exit 1
fi
# 8d: restart the runtime as in step 7; it must reach full-ready and answer one recall without a reranker.
ACQUIRE_ERR=\$(mktemp)
ACQUIRE_RC=0
LEASE_JSON=\$(~/.local/bin/ledgermind runtime acquire --client codex --session-id e2e-legacy-keepalive --json 2>\"\$ACQUIRE_ERR\") || ACQUIRE_RC=\$?
if [[ \"\$ACQUIRE_RC\" -ne 0 ]]; then
    echo \"ledgermind runtime acquire exited with \$ACQUIRE_RC:\" >&2
    printf \"%s\n\" \"\$LEASE_JSON\" >&2
    cat \"\$ACQUIRE_ERR\" >&2
    exit 1
fi
LEASE_ID=\$(printf \"%s\" \"\$LEASE_JSON\" | jq -r .runtime.lease_id)
LEGACY_ENDPOINT=\$(printf \"%s\" \"\$LEASE_JSON\" | jq -r .runtime.endpoint)
if [[ -z \"\$LEGACY_ENDPOINT\" || \"\$LEGACY_ENDPOINT\" == \"null\" ]]; then
    echo \"ledgermind runtime acquire returned no runtime.endpoint: \$LEASE_JSON\" >&2
    exit 1
fi
TOKEN_LOCAL=\$(<~/.local/share/ledgermind/local/server.token)
READY=0
for _ in \$(seq 1 60); do
    ~/.local/bin/ledgermind runtime heartbeat --lease-id \"\$LEASE_ID\" --json >/dev/null || true
    if FULL=\$(curl -fsS -H \"Authorization: Bearer \$TOKEN_LOCAL\" \"\$LEGACY_ENDPOINT/health/full-ready\" 2>/dev/null); then
        if printf \"%s\" \"\$FULL\" | jq -e \".ready == true\" >/dev/null 2>&1; then
            READY=1
            break
        fi
    fi
    sleep 0.5
done
if [[ \"\$READY\" -ne 1 ]]; then
    echo \"Legacy runtime failed to become full-ready at \$LEGACY_ENDPOINT!\" >&2
    echo \"LEASE_JSON: \$LEASE_JSON\" >&2
    curl -sS -H \"Authorization: Bearer \$TOKEN_LOCAL\" \"\$LEGACY_ENDPOINT/health/full-ready\" >&2 || true
    ~/.local/bin/ledgermind runtime status --json >&2 || true
    tail -n 40 ~/.local/state/ledgermind/logs/* >&2 2>/dev/null || true
    exit 1
fi
RETRIEVE=\$(curl -sS -H \"Authorization: Bearer \$TOKEN_LOCAL\" -H \"Content-Type: application/json\" -d '\''{\"memory_space_id\":\"shared-default\",\"query\":\"What is the authorization code for the Aster Relay?\",\"limit\":5,\"schema_version\":5}'\'' \"\$LEGACY_ENDPOINT/context/retrieve\" || true)
RECALL_OK=0
if printf \"%s\" \"\$RETRIEVE\" | jq -e \".selection_diagnostics.selection_mode == \\\"formula_topk_no_reranker\\\" and (.items | type == \\\"array\\\" and length > 0 and ([.[]?.content | strings | select(contains(\\\"COBALT-7319\\\"))] | length > 0))\" >/dev/null 2>&1; then
    RECALL_OK=1
fi
if [[ \"\$RECALL_OK\" -ne 1 ]]; then
    echo \"Legacy runtime recall failed or did not use formula ordering! Last retrieve: \$RETRIEVE\" >&2
    exit 1
fi
~/.local/bin/ledgermind runtime release --lease-id \"\$LEASE_ID\" --json >/dev/null
~/.local/bin/ledgermind runtime stop --force --json >/dev/null
if [[ \"\$(legacy_digests)\" != \"\$LEGACY_SHA_BEFORE\" ]]; then
    echo \"configuration changed while the legacy runtime ran\" >&2
    exit 1
fi
# 8e: one summary line.
LEGACY_PORT=\${LEGACY_ENDPOINT##*:}
echo \"legacy 5.0.5 reranker: doctor rc=\$DOCTOR_RC code=LEGACY_CPU_RERANKER; update rc=\$UPDATE_RC remediation=present; config sha256 unchanged; runtime full-ready at \$LEGACY_ENDPOINT; one recall without reranker (formula order)\"
if [[ \"\$LEGACY_PORT\" != \"8765\" ]]; then
    echo \"WARNING: legacy runtime uses fallback port \$LEGACY_PORT instead of 8765\" >&2
fi

echo \"=== AUTONOMOUS DOCKER E2E PASSED (WebUI + CLI + CoreConfig + Doctor + FullReady + Recall) ===\"
"
'