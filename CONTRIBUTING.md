# Contributing

Propose focused improvements with reproducible behavior and redacted synthetic evidence. Keep contributions in scope for the current roadmap. Tests should run without a real Ollama process or owner profile. Include tests for changes to permissions, paths, streaming and packaging.

To contribute, create a topic branch, follow [BUILD.md](BUILD.md), and open a review with the problem, relevant behavior and verification. Keep commit messages specific. Use the private route in [SECURITY.md](SECURITY.md) for security disclosures.

Use the ASCII hyphen (U+002D) in project-authored text. Rewrite phrases or use a spaced hyphen where needed. Check generated text and artwork as well as source. Run `python -B scripts/check_typography.py` and follow the exclusions in [AGENTS.md](AGENTS.md).

## Developer Certificate of Origin

Developer Certificate of Origin 1.1 applies to future project contributions. Sign off each contribution commit with `git commit -s` (`git commit --signoff`). The public `Signed-off-by` line records your name and email address and certifies that you may submit that contribution under its applicable terms.

Include only material you are authorised to contribute. Disclose relevant third-party material or AI assistance and include upstream sources, licences and required notices where applicable. Resolve employer, client and asset permissions before submitting. Keep private documents and contact details out of the contribution itself. [DCO 1.1](https://developercertificate.org/).

Read the [code of conduct](CODE_OF_CONDUCT.md).
