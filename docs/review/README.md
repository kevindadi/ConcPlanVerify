# R1–R4 Tool Hardening & Audit Reports

This directory retains the concise summary reports for the four offline tool-hardening rounds (`R1_TOOL_REPORT.md` through `R4_TOOL_REPORT.md`).

The raw machine-readable evidence bundles (`r1_evidence/` through `r4_evidence/`, including historical diffs, generated crate snapshots, and trace dumps) were archived out of the active working tree to keep the repository lightweight. To inspect or restore them at any time, check out the Git tag:

```bash
git checkout archive/r1-r4-review-evidence -- docs/review/
```
