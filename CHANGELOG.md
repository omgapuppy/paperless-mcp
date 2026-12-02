# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Trash-only document deletion: `paperless_preview_document_deletion`,
  `paperless_apply_document_deletion` and `paperless_restore_trashed_documents`. A delete moves the
  document to the Paperless trash (never a permanent delete, never an empty-trash) and requires
  write and delete enablement plus `apply=true`. Preflight covers the whole batch before any write
  and refuses stale state, undeclared protected tags, document versions that Paperless would trash
  together, and a declared `duplicate_of` whose original-file checksum differs or which is itself in
  the batch. Applied runs are audited with a `restore_from_trash` rollback plan, and every trash or
  restore is verified from fresh state.
- `set_matching` taxonomy action on `paperless_preview_taxonomy_changes` /
  `paperless_apply_taxonomy_changes`: replaces an item's auto-assignment rule with a stale-state
  check against the exact current rule, refuses rules that can never fire, and records the
  previous rule in the audit rollback plan.

### API

- New models `ProposedDocumentDeletion`, `DocumentDeletion` and `DocumentDeletionResult`. The
  existing MCP tool names and schemas are unchanged. The server instructions no longer state that
  no tool deletes documents.
- `ProposedTaxonomyChange` gains optional `matching` and `expected_current_matching`;
  `TaxonomyMutation` gains `before_matching` and `after_matching`. Taxonomy list items gain
  `match`. All additions are optional; existing calls are unchanged.

## [0.1.0] - 2026-07-25

### Added

- Initial packaging, configuration, domain model, CI, and container foundations.
- Read-only-by-default safety controls and Docker secret support.
- Release-labeled PR publishing for multi-platform GHCR images with immutable version tags,
  mutable `latest`, OCI metadata, provenance, and an SBOM.
- Local Docker stdio operator examples for environment-forwarded or read-only-mounted tokens,
  hardened containers, persistent audit storage, updates, pinning, and application rollback.
- Proposal validation, guarded dry-run/apply MCP and CLI interfaces, exact stale-state reporting,
  protected-tag enforcement, immutable audit runs, and first-class rollback.
- Dedicated audited note creation without an unsafe claim of note-deletion rollback.
- Two-phase batch preflight, nested-tag cascade protection, sealed audit integrity manifests, and
  explicit indeterminate recovery outcomes.

### API

- Added the public MCP tools `paperless_get_active_policy`, `paperless_validate_proposals`,
  `paperless_preview_document_changes`, `paperless_apply_document_changes`,
  `paperless_preview_batch_changes`, `paperless_apply_batch_changes`,
  `paperless_add_document_note`, `paperless_preview_rollback`, and
  `paperless_apply_rollback`. Every write-capable schema defaults `apply` to `false`.
- Mutation results add `noop_count` plus `no_op` and `indeterminate` statuses so actual writes,
  unchanged requests, and ambiguous outcomes are not conflated.

[Unreleased]: https://github.com/omgapuppy/paperless-mcp/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/omgapuppy/paperless-mcp/releases/tag/v0.1.0
