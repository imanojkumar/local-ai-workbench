# Local AI Workbench V1.0

**Your AI. Your Hardware. Your Data.**

Local AI Workbench is a Windows desktop interface for running locally installed models with Ollama. It serves a browser interface on loopback and provides a system tray controller. V1.0 is in private release preparation. Public downloads are not available.

- Chat with streaming Markdown, cancel a response, and keep partial text.
- Organise conversations with projects, pins and search. Chats and preferences belong to the same browser profile and exact origin.
- Review model size, available memory and disk space in Hardware Advisor. Choose context length and temperature for a compatible model.
- Browse the online Ollama catalogue deliberately and approve each model pull. Conversations never grant permission to download a model.

## Run on Windows

The initial target is Windows 11 x64. Windows 10 compatibility is conditional on later qualification and applicable OS support. Model requirements depend on the exact variant, context length and CPU/GPU configuration. Larger models and longer contexts may need more memory and disk space. Hardware Advisor estimates suitability and cannot guarantee performance.

Both an installer and a portable ZIP are planned. The installer will provide per-user shortcuts. For the portable edition, extract the whole folder and run `LocalAIWorkbench.exe` alongside its bundled files. Use the [installation and troubleshooting guide](product-docs/installation.md) when evaluating an expressly approved build.

Workbench connects only to a local Ollama endpoint. Source checks cover Ollama 0.40.18 and 0.40.19. Independent qualification is pending. Ollama and model weights are separate. The setup workflow can reuse a compatible running service or help you deliberately obtain the pinned upstream installer. When using your own service, retain responsibility for its bind address, firewall and update configuration.

## Privacy and build

Use `http://127.0.0.1:8000` consistently for browser-local workspace data. Workbench restricts API calls to the local UI and tray controller. Local inference, catalogue browsing, approved acquisition and external links have different network boundaries. [Privacy](PRIVACY.md) · [Security](SECURITY.md).

Start with [BUILD.md](BUILD.md) to set up and test from source. See [CONTRIBUTING.md](CONTRIBUTING.md) for the DCO 1.1 contribution policy. [Roadmap](ROADMAP.md) describes upcoming qualification work.

## Licence

Copyright © 2026 Manoj Kumar. Local AI Workbench is an independent individual project without Famotion Group affiliation.

The original first-party material in the 99 files identified by [LICENSE-SCOPE.json](LICENSE-SCOPE.json) is licensed under the [Apache License 2.0](LICENSE). The manifest records the SHA-256 of each covered path in the current source tree. The original licence activation record remains available at its published commit. The website and its media, standalone branding and artwork, and trademark rights are outside this grant. Third-party code and components retain their upstream terms. [Original licence scope](https://github.com/imanojkumar/local-ai-workbench/blob/a60462cc8b2104cbedc8bfd012bb39c43929bbb4/LICENSE-SCOPE.json) · [NOTICE](NOTICE) · [Third-party notices](THIRD_PARTY_NOTICES.txt)
