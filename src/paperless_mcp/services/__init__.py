"""Transport-neutral Paperless application services."""

from paperless_mcp.services.document_deletions import DocumentDeletionService
from paperless_mcp.services.documents import DocumentService
from paperless_mcp.services.mutations import MutationService
from paperless_mcp.services.proposals import ProposalService, TaxonomyPolicy
from paperless_mcp.services.rollback import RollbackService
from paperless_mcp.services.taxonomy import TaxonomyService
from paperless_mcp.services.taxonomy_mutations import TaxonomyMutationService

__all__ = [
    "DocumentDeletionService",
    "DocumentService",
    "MutationService",
    "ProposalService",
    "RollbackService",
    "TaxonomyMutationService",
    "TaxonomyPolicy",
    "TaxonomyService",
]
