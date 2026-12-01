# Privacy

Workbench opens a loopback website on your computer. Your browser stores conversations, projects and preferences under the exact site origin and browser profile. Setup configuration and diagnostic logs remain under the Windows user profile. Treat profile exports, logs, configuration and backups as sensitive.

- Chat sends prompts and inference settings to the reviewed local Ollama process. Workbench does not require a cloud account or implement first-party telemetry uploads.
- Online catalogue access sends the relevant catalogue query to Ollama's public website. The prerequisite and model download paths are user-initiated and contact their upstream sources. Ollama handles its own downloads and can use its own network configuration.
- A link you choose to open is handled by your browser. Workbench suppresses passive external media in model output.

Browser software, Windows signature validation and independently managed Ollama can communicate independently. Workbench cannot establish a machine-wide network guarantee. Network verification of public packages remains a release gate.
