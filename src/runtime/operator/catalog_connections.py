"""Local catalog admission: adapt provider records to the shared resolver."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from avalanche.integrations.connections import (
    Connection,
    ConnectionInstance,
    ConnectionNotResolvedError,
    OrgAssignment,
    ProjectAssignment,
    resolve,
)
from avalanche.integrations.providers import (
    CatalogBindings,
    ProjectIntegrationProvider,
    ProviderSelectionError,
    named_integration_provider,
)

from .models import WorkflowDescriptor


def declares_built_in(descriptor: WorkflowDescriptor) -> bool:
    return any(
        entry.kind == "catalog"
        for _, step in descriptor.integration_declarations
        for entry in step.integrations
    )


def resolve_catalog_connections(
    descriptor: WorkflowDescriptor,
    project: Path | None,
    *,
    triggered: Literal["schedule", "webhook"] | None = None,
) -> CatalogBindings | None:
    """The accounts a flow's steps use: those of the project in the folder ``project``."""
    declared = dict(descriptor.integration_declarations)
    if not declares_built_in(descriptor):
        return None
    provider = named_integration_provider(project=project)
    if provider is None:
        if any(
            entry.connection is not None
            for step in declared.values()
            for entry in step.integrations
            if entry.kind == "catalog"
        ):
            raise ProviderSelectionError("This provider does not support named connections.")
        return None
    records = provider.named_connections()
    if not records and isinstance(provider, ProjectIntegrationProvider):
        if (problem := provider.project_problem()) is not None:
            built_in = next(
                entry.name
                for step in declared.values()
                for entry in step.integrations
                if entry.kind == "catalog"
            )
            raise ConnectionNotResolvedError(descriptor.display_name, built_in, problem)
    connections = {
        item.slug: Connection(item.slug, item.slug, item.name, item.kind) for item in records
    }
    resolved = resolve(
        declared,
        tuple(connections.values()),
        [
            ProjectAssignment(item.slug, "local")
            if item.assigned_to == "project"
            else OrgAssignment(item.slug)
            for item in records
        ],
        [
            ConnectionInstance(item.instance_id, item.slug, item.user, item.state)
            for item in records
        ],
        flow=descriptor.display_name,
        project="local",
        starter=provider.starting_user() if triggered is None else None,
        triggered=triggered,
    )
    # Preserve the integration as well as its optional slug: a slug on one
    # step can match an unrelated integration's bare name on another step.
    return {
        (entry.name, entry.connection): resolved[step][entry.connection or entry.name]
        for step, declarations in declared.items()
        for entry in declarations.integrations
        if entry.kind == "catalog"
    }
