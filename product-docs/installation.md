# Installation and troubleshooting

Public V1.0 downloads are pending. The following workflow applies to an approved candidate in an isolated test environment.

1. Compare the archive or installer SHA-256 with the approved release manifest. For a signed release, also verify the expected publisher. An unsigned private candidate has no public publisher verification.
2. For portable use, extract the entire archive to a writable local folder. Run the tray executable and keep the bundled resources beside it. For the per-user installer, choose an eligible fixed local drive.
3. Use the existing loopback origin for workspace data. Keep any separately managed Ollama service and model storage intact. Setup can connect to a compatible local service. Use Hardware Advisor before approving a model download.
4. If Windows reports a port conflict, identify the process independently. Workbench must not stop a backend or Ollama instance it does not own.
5. If a model cannot load, check its exact variant, required space and memory, and the Ollama version. A lower context setting or smaller compatible model may fit. Keep removable model storage connected and leave adequate capacity.
6. If you have an internal installation, wait for an approved controlled migration plan. Keep verified offline recovery media and your original profile. The public installer rejects an automatic cross-series migration.

Verify regular chat, cancellation, and access to prior projects before considering migration successful. Keep reports free of private logs and profile data. [Support](../SUPPORT.md).
