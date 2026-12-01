# Local AI Workbench V1.0 portable edition

This private release candidate is for controlled qualification. Verify its SHA-256 and publisher status against the supplied release manifest before use. Extract all files together, then run LocalAIWorkbench.exe outside an existing installation. The launcher opens the established loopback origin. Browser workspace data belongs to the existing origin and profile. For test use, supply an isolated profile and a synthetic service to avoid affecting an existing Workbench or Ollama.

The tray library is supplied as replaceable Python source in `_internal/replaceable/pystray`. Retain its licence and upstream notices from the package. Review `../THIRD_PARTY_NOTICES.txt` in the private candidate evidence for component obligations. The library directory must remain within the bundle, without junctions, symlinks or global-path fallback. Close Workbench before exchanging an explicitly authorised compatible replacement. Preserve the original source directory in a separate recovery location and restore it if the tray fails. The publisher signature on an owned executable must not be used to prevent modifications required by the library licence.

Local Ollama is a separate prerequisite. Workbench does not include Ollama or models. Consult the offline Quick Start in `_internal/docs/quick-start`.
