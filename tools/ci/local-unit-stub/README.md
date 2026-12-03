# CI-only `ledgermind-inference` stub

**This is NOT the inference package.** It contains no models, providers, embeddings,
reranking, secrets handling or decision logic. It exists only so that the
`local-unit-windows` CI job can install `ledgermind-local` (which declares
`ledgermind-inference==0.1.0`) on Windows, where no binary inference wheel is
published, and import the platform-path unit tests:

- `local/tests/unit/local/test_cross_platform.py`
- `local/tests/unit/local/test_paths.py`
- `local/tests/unit/local/test_token_permissions.py`
- `local/tests/unit/core_gateway/test_platform_support.py`
- `local/tests/unit/local/test_platform_winapi.py`

Every exported symbol is a placeholder that only satisfies imports and type
annotations. Calling any of them must not be interpreted as a working inference
result. Do not install this package outside that CI job; production installations
must use the real wheel described in `local/release/dependency-wheels.json`.
