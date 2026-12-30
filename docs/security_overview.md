# LabWeeklyLiteratureDigest Backend Security Architecture Overview (Public / Peer-Review Summary)

This document summarizes the high-level security design principles of the LabWeeklyLiteratureDigest automated literature and reagent triage backend. Concrete operational parameters, filter thresholds, system prompts, and monitoring rules are intentionally kept in private deployment configuration rather than in the repository.

## 1. Core Security Principles

1. **Assume Breach & Capability Containment**: Automated agents operating on external text are treated as untrusted compute. Security guarantees rely on deterministic system boundaries, least-privilege credentials, and strict separation of duties rather than prompt compliance alone.
2. **Separation of Untrusted Ingestion and Privileged Actions**: External literature and vendor feeds are processed in isolated, non-privileged stages. No agent that ingests external text holds merge privileges, production repository write access to core viewer code, or arbitrary shell execution.
3. **Human-in-the-Loop Governance**: Automated triage outputs are rendered deterministically as read-only review digests. All promotion decisions, specification sign-offs, and code merges into `main` require explicit maintainer approval.

## 2. Trust Zones (High-Level)

- **Zone 1 — Deterministic Ingestion & Pre-Filtering**: External feeds are fetched via allow-listed endpoints and passed through deterministic, zero-LLM sanitization, deduplication, and resource-quota checks in memory before any model invocation.
- **Zone 2 — Isolated Triage & Structured Validation**: Multi-stage evaluation agents operate with strict output budgets, schema validation (`additionalProperties: false`), provenance verification on cited references, and optional private content-canonicalization middleware.
- **Zone 3 — Maintainer Review Boundary**: Triage results are published as structured summaries for human review. Maintainer slash commands and workflow triggers enforce repository collaborator/owner permission checks.
- **Zone 4 — Constrained Downstream Execution**: Downstream plugin development and verification rely on deterministic CI boundary checks, headless kernel invariant tests, and static CSP isolation (`default-src 'none'`) in the viewer bundle.
