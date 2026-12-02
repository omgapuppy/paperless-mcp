"""Guard behavior for trash-only document deletion and restoration."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from paperless_mcp.client import PaperlessClient
from paperless_mcp.config import Settings
from paperless_mcp.models import (
    ExpectedCurrentState,
    MutationStatus,
    ProposedDocumentDeletion,
)
from paperless_mcp.services.document_deletions import DocumentDeletionService

BASE_URL = "https://paperless.example.test"
TOKEN = "never-show-this-token"
REVIEW_TAG = 12


def settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "PAPERLESS_URL": BASE_URL,
        "PAPERLESS_API_TOKEN": TOKEN,
        "PAPERLESS_MCP_RETRY_ATTEMPTS": 0,
        "PAPERLESS_MCP_PROTECTED_TAGS": "needs-review",
        "PAPERLESS_MCP_WRITE_ENABLED": True,
        "PAPERLESS_MCP_DELETE_ENABLED": True,
        "PAPERLESS_MCP_AUDIT_DIR": str(tmp_path),
    }
    values.update(overrides)
    return Settings.model_validate(values)


def document(
    doc_id: int, title: str, *, tags: list[int] | None = None, **extra: object
) -> dict[str, object]:
    return {
        "id": doc_id,
        "title": title,
        "created": "2026-11-07",
        "modified": "2026-11-07T19:17:22.482349Z",
        "correspondent": None,
        "document_type": None,
        "storage_path": None,
        "tags": tags or [],
        "custom_fields": [],
        "notes": [],
        **extra,
    }


def file_metadata(checksum: str) -> dict[str, object]:
    return {"original_checksum": checksum, "original_size": 1024}


def trash(
    doc_id: int,
    title: str,
    *,
    tags: tuple[int, ...] = (),
    duplicate_of: int | None = None,
    allow: tuple[str, ...] = (),
) -> ProposedDocumentDeletion:
    return ProposedDocumentDeletion(
        document_id=doc_id,
        expected_current_state=ExpectedCurrentState(title=title, tag_ids=tags),
        duplicate_of=duplicate_of,
        allow_protected_tag_removal=allow,
        reason="exact duplicate imported twice",
    )


def mock_review_tag() -> None:
    respx.get(url__regex=rf"{BASE_URL}/api/tags/\?.*").mock(
        return_value=httpx.Response(
            200,
            json={
                "count": 1,
                "next": None,
                "previous": None,
                "results": [{"id": REVIEW_TAG, "name": "needs-review"}],
            },
        )
    )


def mock_duplicate_pair(doomed: int, survivor: int, *, same: bool = True) -> respx.Route:
    """Mock a trashable document, its survivor, and their file checksums."""
    mock_review_tag()
    doc_route = respx.get(f"{BASE_URL}/api/documents/{doomed}/").mock(
        side_effect=[
            httpx.Response(200, json=document(doomed, "Titanic Experience", tags=[REVIEW_TAG])),
            httpx.Response(404, json={"detail": "Not found."}),
        ]
    )
    respx.get(f"{BASE_URL}/api/documents/{survivor}/").mock(
        return_value=httpx.Response(200, json=document(survivor, "Titanic Belfast – Tickets"))
    )
    respx.get(f"{BASE_URL}/api/documents/{doomed}/metadata/").mock(
        return_value=httpx.Response(200, json=file_metadata("abc123"))
    )
    respx.get(f"{BASE_URL}/api/documents/{survivor}/metadata/").mock(
        return_value=httpx.Response(200, json=file_metadata("abc123" if same else "fff999"))
    )
    return doc_route


@pytest.mark.integration
@respx.mock
async def test_preview_never_deletes(tmp_path: Path) -> None:
    mock_duplicate_pair(357, 354)
    destroy = respx.delete(f"{BASE_URL}/api/documents/357/").mock(return_value=httpx.Response(204))
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [
                trash(
                    357,
                    "Titanic Experience",
                    tags=(REVIEW_TAG,),
                    duplicate_of=354,
                    allow=("needs-review",),
                )
            ],
        )

    assert result.status is MutationStatus.DRY_RUN
    assert result.dry_run is True
    assert result.applied_count == 0
    assert not destroy.called
    assert not any(tmp_path.iterdir())


@pytest.mark.integration
@respx.mock
async def test_deletes_disabled_blocks_without_reading_or_writing(tmp_path: Path) -> None:
    read = respx.get(f"{BASE_URL}/api/documents/357/").mock(return_value=httpx.Response(200))
    destroy = respx.delete(f"{BASE_URL}/api/documents/357/").mock(return_value=httpx.Response(204))
    active = settings(tmp_path, PAPERLESS_MCP_DELETE_ENABLED=False)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [trash(357, "Titanic Experience")], apply=True
        )

    assert result.status is MutationStatus.REJECTED
    assert result.deletions[0].error_code == "deletes_disabled"
    assert not read.called
    assert not destroy.called


@pytest.mark.integration
@respx.mock
async def test_writes_disabled_blocks_restore(tmp_path: Path) -> None:
    restore = respx.post(f"{BASE_URL}/api/trash/").mock(return_value=httpx.Response(200))
    active = settings(tmp_path, PAPERLESS_MCP_WRITE_ENABLED=False)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).restore([357], apply=True)

    assert result.status is MutationStatus.REJECTED
    assert result.deletions[0].error_code == "writes_disabled"
    assert not restore.called


@pytest.mark.integration
@respx.mock
async def test_stale_document_is_refused(tmp_path: Path) -> None:
    respx.get(f"{BASE_URL}/api/documents/357/").mock(
        return_value=httpx.Response(200, json=document(357, "Renamed since proposal"))
    )
    destroy = respx.delete(f"{BASE_URL}/api/documents/357/").mock(return_value=httpx.Response(204))
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [trash(357, "Titanic Experience")], apply=True
        )

    assert result.status is MutationStatus.REJECTED
    assert result.deletions[0].error_code == "stale_proposal"
    assert result.deletions[0].conflicting_fields == ("title",)
    assert not destroy.called


@pytest.mark.integration
@respx.mock
async def test_protected_tag_must_be_released_explicitly(tmp_path: Path) -> None:
    mock_duplicate_pair(357, 354)
    destroy = respx.delete(f"{BASE_URL}/api/documents/357/").mock(return_value=httpx.Response(204))
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [trash(357, "Titanic Experience", tags=(REVIEW_TAG,), duplicate_of=354)], apply=True
        )

    assert result.status is MutationStatus.REJECTED
    assert "needs-review" in (result.deletions[0].error_message or "")
    assert not destroy.called


@pytest.mark.integration
@respx.mock
async def test_declared_duplicate_with_different_file_is_refused(tmp_path: Path) -> None:
    mock_duplicate_pair(357, 354, same=False)
    destroy = respx.delete(f"{BASE_URL}/api/documents/357/").mock(return_value=httpx.Response(204))
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [
                trash(
                    357,
                    "Titanic Experience",
                    tags=(REVIEW_TAG,),
                    duplicate_of=354,
                    allow=("needs-review",),
                )
            ],
            apply=True,
        )

    assert result.status is MutationStatus.REJECTED
    assert "not an exact duplicate" in (result.deletions[0].error_message or "")
    assert not destroy.called


@pytest.mark.integration
@respx.mock
async def test_document_with_other_versions_is_refused(tmp_path: Path) -> None:
    mock_review_tag()
    respx.get(f"{BASE_URL}/api/documents/40/").mock(
        return_value=httpx.Response(
            200,
            json=document(
                40,
                "Contract",
                versions=[{"id": 41, "is_root": False}, {"id": 40, "is_root": True}],
            ),
        )
    )
    destroy = respx.delete(f"{BASE_URL}/api/documents/40/").mock(return_value=httpx.Response(204))
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [trash(40, "Contract")], apply=True
        )

    assert result.status is MutationStatus.REJECTED
    assert "other version" in (result.deletions[0].error_message or "")
    assert not destroy.called


@pytest.mark.integration
@respx.mock
async def test_one_rejected_entry_blocks_the_whole_batch(tmp_path: Path) -> None:
    mock_duplicate_pair(357, 354)
    respx.get(f"{BASE_URL}/api/documents/358/").mock(
        return_value=httpx.Response(200, json=document(358, "Changed title"))
    )
    destroy = respx.delete(url__regex=rf"{BASE_URL}/api/documents/\d+/").mock(
        return_value=httpx.Response(204)
    )
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [
                trash(
                    357,
                    "Titanic Experience",
                    tags=(REVIEW_TAG,),
                    duplicate_of=354,
                    allow=("needs-review",),
                ),
                trash(358, "Original title"),
            ],
            apply=True,
        )

    assert result.status is MutationStatus.REJECTED
    assert result.applied_count == 0
    assert result.rejected_count == 1
    assert not destroy.called


@pytest.mark.integration
@respx.mock
async def test_survivor_cannot_be_deleted_in_the_same_batch(tmp_path: Path) -> None:
    mock_duplicate_pair(357, 354)
    destroy = respx.delete(url__regex=rf"{BASE_URL}/api/documents/\d+/").mock(
        return_value=httpx.Response(204)
    )
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [
                trash(357, "Titanic Experience", duplicate_of=354),
                trash(354, "Titanic Belfast – Tickets"),
            ],
            apply=True,
        )

    assert result.status is MutationStatus.REJECTED
    assert "also being deleted" in (result.deletions[0].error_message or "")
    assert not destroy.called


@pytest.mark.integration
@respx.mock
async def test_apply_trashes_verifies_and_writes_restore_plan(tmp_path: Path) -> None:
    doc_route = mock_duplicate_pair(357, 354)
    destroy = respx.delete(f"{BASE_URL}/api/documents/357/").mock(return_value=httpx.Response(204))
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [
                trash(
                    357,
                    "Titanic Experience",
                    tags=(REVIEW_TAG,),
                    duplicate_of=354,
                    allow=("needs-review",),
                )
            ],
            apply=True,
        )

    assert result.status is MutationStatus.APPLIED
    assert result.applied_count == 1
    assert destroy.call_count == 1
    # Read once for preflight and once to verify the document is gone.
    assert doc_route.call_count == 2
    assert result.run_id is not None and result.rollback_path is not None

    run_dir = tmp_path / result.run_id
    rollback = json.loads((run_dir / "rollback.json").read_text())
    assert rollback["action"] == "restore_from_trash"
    assert rollback["document_ids"] == [357]
    before = json.loads((run_dir / "before.json").read_text())
    assert before["357"]["title"] == "Titanic Experience"
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["finalized"] is True
    assert TOKEN not in "".join(p.read_text() for p in run_dir.iterdir())


@pytest.mark.integration
@respx.mock
async def test_delete_that_is_still_served_is_reported_as_failure(tmp_path: Path) -> None:
    mock_review_tag()
    respx.get(f"{BASE_URL}/api/documents/357/").mock(
        return_value=httpx.Response(200, json=document(357, "Titanic Experience"))
    )
    respx.delete(f"{BASE_URL}/api/documents/357/").mock(return_value=httpx.Response(204))
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).trash(
            [trash(357, "Titanic Experience")], apply=True
        )

    assert result.status is MutationStatus.INDETERMINATE
    assert result.failure_count == 1
    assert "still serves" in (result.deletions[0].error_message or "")


@pytest.mark.integration
@respx.mock
async def test_restore_refuses_ids_not_in_the_trash(tmp_path: Path) -> None:
    respx.get(url__regex=rf"{BASE_URL}/api/trash/.*").mock(
        return_value=httpx.Response(
            200, json={"count": 1, "next": None, "previous": None, "results": [{"id": 357}]}
        )
    )
    restore = respx.post(f"{BASE_URL}/api/trash/").mock(return_value=httpx.Response(200))
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).restore([357, 999], apply=True)

    assert result.status is MutationStatus.REJECTED
    assert [d.error_code for d in result.deletions] == [None, "not_found"]
    assert not restore.called


@pytest.mark.integration
@respx.mock
async def test_restore_sends_only_named_ids_and_verifies(tmp_path: Path) -> None:
    respx.get(url__regex=rf"{BASE_URL}/api/trash/.*").mock(
        return_value=httpx.Response(
            200, json={"count": 1, "next": None, "previous": None, "results": [{"id": 357}]}
        )
    )
    restore = respx.post(f"{BASE_URL}/api/trash/").mock(
        return_value=httpx.Response(200, json={"result": "OK"})
    )
    respx.get(f"{BASE_URL}/api/documents/357/").mock(
        return_value=httpx.Response(200, json=document(357, "Titanic Experience"))
    )
    active = settings(tmp_path)

    async with PaperlessClient(active) as client:
        result = await DocumentDeletionService(client, active).restore([357], apply=True)

    assert result.status is MutationStatus.APPLIED
    assert json.loads(restore.calls[0].request.content) == {
        "documents": [357],
        "action": "restore",
    }
    assert result.run_id is not None
