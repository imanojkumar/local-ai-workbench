# Security

Workbench is designed for same-user access on a personal Windows computer. Its backend listens on loopback and checks canonical Host, Origin, local sessions and request tokens. It uses reviewed local Ollama protocol versions and fails closed if it cannot establish model locality. The policy assumes a genuine local Ollama service under your control. Protect the Windows account, browser profile and external Ollama listener separately.

Treat executable hashes and publisher information as release-specific. No public signed downloads are available. Support for additional versions and platforms requires qualification.

Use a private repository vulnerability report once private intake is enabled. Share the relevant version, affected component and a short description. Redact prompts, files, credentials, paths, and account or device identifiers. Keep suspected vulnerabilities out of public issue threads. Maintainers will document the supported versions and response policy before launch. [GitHub security reporting](https://github.com/imanojkumar/local-ai-workbench/security).
