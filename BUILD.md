# Building and testing on Windows

Use an isolated Windows x64 work area. Read `packaging/dependency-provenance.json` for the exact CPython and wheel inputs and verify their published hashes. Use the matching hash-locked dependency file. Build in a clean source checkout, outside an installed application directory. Keep the build environment and wheel cache out of Git.

From the repository root, with the reviewed Python environment:

```powershell
python -B -m pip check
python -B scripts/run_safe_tests.py
node --test --test-timeout=5000 tests/frontend_regression.test.js
```

For a private portable build, use `scripts/build_windows.ps1` with the qualified Python path and a local hash-verified wheelhouse. The build produces the portable folder and ZIP under a fresh `dist` candidate directory. Check the build manifest and executable metadata before testing. Use an isolated synthetic backend and browser profile. The owner-managed Ollama environment is outside this test procedure.

Native installer compilation is conditional on a reviewed Inno compiler, source, hash, publisher and operator approval. See [installer build requirements](packaging/installer/README.md). Signing is a distinct release step. Read the [release notes template](product-docs/release-notes-template.md) for the evidence required when preparing release assets.
