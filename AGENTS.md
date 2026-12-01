# Local AI Workbench project guidance

## Typography

- Use the ASCII hyphen (U+002D). Use one space on each side when it separates phrases, or rewrite the sentence with suitable punctuation.
- Avoid U+2013 and U+2014 in project-authored text. This covers source comments, interface copy, generated output, website metadata, editable artwork, and public and internal documentation. Check entity references and escape sequences as well as the rendered text.
- Preserve canonical third-party material, vendored files, intentional Unicode test fixtures and frozen evidence. Record exact source-tree exclusions and their reasons in `scripts/check_typography.py`. Review editable artwork before regenerating assets. Keep approved historical captures intact.
- Run `python -B scripts/check_typography.py` before submitting changes. The source verification workflow runs the same check.
