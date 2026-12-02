"""Guarded, trash-only document deletion and restoration.

Paperless-ngx (2.10+) treats a document DELETE as a soft delete: the document moves
to the trash and stays restorable until PAPERLESS_EMPTY_TRASH_DELAY (default 30 days)
expires. This service never empties the trash and never issues a permanent delete,
so every deletion it applies has a recorded, executable inverse: restore.

A deletion is refused unless every check passes for every document in the batch:
writes and deletes are enabled server-side, the document still matches the expected
state, it carries no protected tag that was not explicitly released, it is neither a
version of another document nor the root of other versions (which Paperless would
trash with it), and, when it is declared a duplicate, the named survivor exists and
has the same original-file checksum.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence

from paperless_mcp.client import DocumentPayload, PaperlessClient
from paperless_mcp.config import Settings
from paperless_mcp.errors import (
    DeletesDisabledError,
    InvalidTaxonomyError,
    NotFoundError,
    PaperlessMCPError,
    StaleProposalError,
    WritesDisabledError,
)
from paperless_mcp.models import (
    CurrentDocumentMetadata,
    DocumentDeletion,
    DocumentDeletionAction,
    DocumentDeletionResult,
    InitiatingInterface,
    MutationStatus,
    ProposedDocumentDeletion,
)
from paperless_mcp.services.audit import AuditRun
from paperless_mcp.services.mutations import compare_states, current_metadata

logger = logging.getLogger(__name__)

# Upper bound on trash entries read when checking that a restore target is trashed.
MAX_TRASH_SCAN = 5_000

_RESTORE_INVERSE = (
    "restore from the Paperless trash before it is emptied "
    "(PAPERLESS_EMPTY_TRASH_DELAY, default 30 days)"
)


class DocumentDeletionService:
    """Preview and guarded application of document trash and restore."""

    def __init__(self, client: PaperlessClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings

    async def trash(
        self,
        deletions: Sequence[ProposedDocumentDeletion],
        *,
        apply: bool = False,
        interface: InitiatingInterface = InitiatingInterface.MCP,
    ) -> DocumentDeletionResult:
        if not deletions:
            return _empty(apply, "No document deletions were requested.")
        self._check_batch_size(len(deletions))

        prepared: list[tuple[ProposedDocumentDeletion, DocumentDeletion]] = []
        batch_ids = [d.document_id for d in deletions]
        for deletion in deletions:
            prepared.append((deletion, await self._preflight_trash(deletion, batch_ids)))

        planned = [p for _, p in prepared]
        blocked = any(p.error_code is not None for p in planned)
        if not apply:
            return _result(
                planned,
                dry_run=True,
                wrote=False,
                status=MutationStatus.REJECTED if blocked else MutationStatus.DRY_RUN,
            )
        if blocked:
            # Preflight covers the whole batch before the first write, so one
            # rejected entry stops every deletion rather than half-applying it.
            return _result(
                planned,
                dry_run=False,
                wrote=False,
                status=MutationStatus.REJECTED,
                note="No documents were deleted because at least one was rejected.",
            )

        run = AuditRun(
            settings=self._settings,
            client=self._client,
            operation="document-trash",
            interface=interface,
            force=False,
            proposal={"deletions": [d.model_dump(mode="json") for d in deletions]},
        )
        applied: list[DocumentDeletion] = []
        for _, plan in prepared:
            outcome = await self._apply_trash(plan)
            applied.append(outcome)
            if outcome.error_code is not None:
                run.record_failure(outcome)
                # Stop at the first failure rather than continuing over a library
                # whose state is no longer what preflight observed.
                break
            run.record_applied(outcome)

        trashed_ids = [d.document_id for d in applied if d.error_code is None]
        result = _result(
            applied,
            dry_run=False,
            wrote=True,
            status=_write_status(applied),
            run_id=run.run_id,
            rollback_path=str(run.path / "rollback.json"),
        )
        run.finalize(
            before={d.document_id: d.before for d in applied if d.before is not None},
            rollback={
                "source_run_id": run.run_id,
                "action": "restore_from_trash",
                "document_ids": trashed_ids,
                "note": (
                    "Restore with paperless_restore_trashed_documents using these ids. "
                    "Restoration is only possible until the Paperless trash is emptied."
                ),
            },
            result=result,
        )
        logger.info("document_trash_result", extra={"operation": "document-trash"})
        return result

    async def restore(
        self,
        document_ids: Sequence[int],
        *,
        apply: bool = False,
        interface: InitiatingInterface = InitiatingInterface.MCP,
    ) -> DocumentDeletionResult:
        ids = tuple(dict.fromkeys(document_ids))
        if not ids:
            return _empty(apply, "No document restorations were requested.")
        self._check_batch_size(len(ids))

        planned: list[DocumentDeletion] = []
        if not self._settings.write_enabled:
            planned = [
                _reject(
                    DocumentDeletion(action=DocumentDeletionAction.RESTORE, document_id=i),
                    WritesDisabledError,
                    "Writes are disabled.",
                )
                for i in ids
            ]
        else:
            trashed = set(await self._client.list_trashed_document_ids(max_items=MAX_TRASH_SCAN))
            for document_id in ids:
                plan = DocumentDeletion(
                    action=DocumentDeletionAction.RESTORE,
                    document_id=document_id,
                    inverse="move the document back to the trash",
                )
                if document_id not in trashed:
                    plan = _reject(
                        plan,
                        NotFoundError,
                        f"Document {document_id} is not in the Paperless trash.",
                    )
                planned.append(plan)

        blocked = any(p.error_code is not None for p in planned)
        if not apply or blocked:
            return _result(
                planned,
                dry_run=not apply,
                wrote=False,
                status=MutationStatus.REJECTED if blocked else MutationStatus.DRY_RUN,
                note=(
                    "No documents were restored because at least one was rejected."
                    if apply and blocked
                    else None
                ),
            )

        run = AuditRun(
            settings=self._settings,
            client=self._client,
            operation="document-restore",
            interface=interface,
            force=False,
            proposal={"document_ids": list(ids)},
        )
        applied: list[DocumentDeletion] = []
        try:
            await self._client.restore_documents_from_trash(ids)
        except PaperlessMCPError as exc:
            applied = [_reject(p, type(exc), str(exc)) for p in planned]
        else:
            for plan in planned:
                applied.append(await self._verify_restored(plan))
        for outcome in applied:
            if outcome.error_code is None:
                run.record_applied(outcome)
            else:
                run.record_failure(outcome)

        result = _result(
            applied,
            dry_run=False,
            wrote=True,
            status=_write_status(applied),
            run_id=run.run_id,
        )
        run.finalize(
            before={d.document_id: d.before for d in applied if d.before is not None},
            rollback={
                "source_run_id": run.run_id,
                "action": "trash",
                "document_ids": [d.document_id for d in applied if d.error_code is None],
                "note": "Re-trash with a fresh paperless_apply_document_deletion proposal.",
            },
            result=result,
        )
        logger.info("document_restore_result", extra={"operation": "document-restore"})
        return result

    async def _preflight_trash(
        self,
        deletion: ProposedDocumentDeletion,
        batch_ids: Sequence[int],
    ) -> DocumentDeletion:
        plan = DocumentDeletion(
            action=DocumentDeletionAction.TRASH,
            document_id=deletion.document_id,
            duplicate_of=deletion.duplicate_of,
        )
        if not self._settings.write_enabled:
            return _reject(plan, WritesDisabledError, "Writes are disabled.")
        if not self._settings.delete_enabled:
            return _reject(plan, DeletesDisabledError, "Deletes are disabled.")
        if batch_ids.count(deletion.document_id) > 1:
            return _reject(
                plan,
                PaperlessMCPError,
                f"Document {deletion.document_id} appears more than once in the batch.",
            )
        if deletion.duplicate_of is not None and deletion.duplicate_of in batch_ids:
            return _reject(
                plan,
                PaperlessMCPError,
                f"The surviving document {deletion.duplicate_of} is also being deleted.",
            )

        try:
            payload = await self._client.get_document(deletion.document_id)
        except NotFoundError:
            return _reject(plan, NotFoundError, f"Document {deletion.document_id} not found.")
        before = current_metadata(payload)
        plan = plan.model_copy(update={"before": before, "inverse": _RESTORE_INVERSE})

        expected = deletion.expected_current_state
        conflicts = compare_states(expected, before, tuple(sorted(expected.model_fields_set)))
        if conflicts:
            return _reject(
                plan.model_copy(update={"conflicting_fields": conflicts}),
                StaleProposalError,
                "Stale proposal: the document changed since it was proposed "
                f"({', '.join(conflicts)}).",
            )

        protected = await self._protected_tags_on(before, deletion.allow_protected_tag_removal)
        if protected:
            return _reject(
                plan,
                PaperlessMCPError,
                f"Document carries protected tag(s) {', '.join(protected)}; name them in "
                "allow_protected_tag_removal to delete it.",
            )

        version_problem = _version_problem(payload)
        if version_problem is not None:
            return _reject(plan, PaperlessMCPError, version_problem)

        if deletion.duplicate_of is not None:
            duplicate_problem = await self._duplicate_problem(
                deletion.document_id, deletion.duplicate_of
            )
            if duplicate_problem is not None:
                return _reject(plan, PaperlessMCPError, duplicate_problem)
        return plan

    async def _apply_trash(self, plan: DocumentDeletion) -> DocumentDeletion:
        try:
            await self._client.delete_document(plan.document_id)
        except PaperlessMCPError as exc:
            return _reject(plan, type(exc), str(exc))
        # Verify from fresh state: a trashed document is no longer served.
        try:
            await self._client.get_document(plan.document_id)
        except NotFoundError:
            return plan
        except PaperlessMCPError as exc:
            return _reject(plan, type(exc), f"Deletion could not be verified: {exc}")
        return _reject(
            plan,
            PaperlessMCPError,
            "Paperless accepted the delete but still serves the document.",
        )

    async def _verify_restored(self, plan: DocumentDeletion) -> DocumentDeletion:
        try:
            payload = await self._client.get_document(plan.document_id)
        except PaperlessMCPError as exc:
            return _reject(plan, type(exc), f"Restoration could not be verified: {exc}")
        return plan.model_copy(update={"before": current_metadata(payload)})

    async def _protected_tags_on(
        self,
        before: CurrentDocumentMetadata,
        released: Iterable[str],
    ) -> list[str]:
        released_names = {_casefold(name) for name in released}
        found: list[str] = []
        for name in self._settings.protected_tags:
            if _casefold(name) in released_names:
                continue
            try:
                tag_id = await self._client.resolve_tag_id(name)
            except InvalidTaxonomyError:
                # A protected name that resolves to no tag cannot be on the document.
                continue
            if tag_id in before.tag_ids:
                found.append(name)
        return found

    async def _duplicate_problem(self, document_id: int, survivor_id: int) -> str | None:
        try:
            await self._client.get_document(survivor_id)
        except NotFoundError:
            return f"The surviving document {survivor_id} was not found."
        doomed = await self._client.get_document_file_metadata(document_id)
        kept = await self._client.get_document_file_metadata(survivor_id)
        if not doomed.original_checksum or not kept.original_checksum:
            return "Paperless did not report original-file checksums for both documents."
        if doomed.original_checksum != kept.original_checksum:
            return (
                f"Document {document_id} is not an exact duplicate of {survivor_id}: "
                "their original files differ."
            )
        return None

    def _check_batch_size(self, count: int) -> None:
        if count > self._settings.max_batch_size:
            raise PaperlessMCPError(
                f"{count} documents exceeds the server cap of {self._settings.max_batch_size}."
            )


def _version_problem(payload: DocumentPayload) -> str | None:
    if payload.root_document is not None and payload.root_document != payload.id:
        return (
            f"Document {payload.id} is a version of document {payload.root_document}; "
            "delete versions in Paperless instead."
        )
    others = [v.id for v in payload.versions if v.id != payload.id]
    if others:
        return (
            f"Document {payload.id} has {len(others)} other version(s) that Paperless "
            "would move to the trash with it."
        )
    return None


def _write_status(outcomes: Sequence[DocumentDeletion]) -> MutationStatus:
    failures = sum(1 for d in outcomes if d.error_code is not None)
    if failures == 0:
        return MutationStatus.APPLIED
    if any(d.error_code is None for d in outcomes):
        return MutationStatus.PARTIAL
    return MutationStatus.INDETERMINATE


def _reject(plan: DocumentDeletion, error: type[Exception], message: str) -> DocumentDeletion:
    code = getattr(error, "code", None) or error.__name__
    return plan.model_copy(update={"error_code": str(code), "error_message": message})


def _empty(apply: bool, summary: str) -> DocumentDeletionResult:
    return DocumentDeletionResult(
        status=MutationStatus.NO_OP,
        dry_run=not apply,
        requested_count=0,
        summary=summary,
    )


def _result(
    outcomes: Iterable[DocumentDeletion],
    *,
    dry_run: bool,
    status: MutationStatus,
    wrote: bool,
    run_id: str | None = None,
    rollback_path: str | None = None,
    note: str | None = None,
) -> DocumentDeletionResult:
    """Build a result. `wrote` records whether the write phase actually ran."""
    items = tuple(outcomes)
    errored = sum(1 for d in items if d.error_code is not None)
    applied = sum(1 for d in items if d.error_code is None) if wrote else 0
    verb = "Previewed" if dry_run else "Applied"
    counted = len(items) if dry_run else applied
    action = items[0].action.value if items else "trash"
    summary = f"{verb} {counted} of {len(items)} document {action}(s)."
    if errored:
        summary += f" {errored} failed." if wrote else f" {errored} rejected."
    if note:
        summary += f" {note}"
    return DocumentDeletionResult(
        status=status,
        dry_run=dry_run,
        requested_count=len(items),
        applied_count=applied,
        rejected_count=0 if wrote else errored,
        failure_count=errored if wrote else 0,
        deletions=items,
        summary=summary,
        run_id=run_id,
        rollback_path=rollback_path,
    )


def _casefold(value: str) -> str:
    return value.strip().casefold()
