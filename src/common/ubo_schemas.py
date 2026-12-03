"""Validated request contracts for declared beneficial-ownership graphs."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.common.verification_schemas import ID_PATTERN


class OwnershipNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str = Field(..., min_length=1, max_length=64)
    node_type: Literal["ENTITY", "INDIVIDUAL"]
    full_name: str = Field(..., min_length=1, max_length=256)
    pan: str | None = Field(default=None, max_length=16)
    date_of_birth: date | None = None
    nationality: str | None = Field(default=None, max_length=3)
    is_smo: bool = False
    has_effective_control: bool = False
    trust_roles: list[Literal["SETTLOR", "TRUSTEE", "BENEFICIARY"]] = Field(
        default_factory=list, max_length=8
    )

    @model_validator(mode="after")
    def validate_person_attributes(self) -> "OwnershipNode":
        if self.node_type == "ENTITY" and (
            self.date_of_birth is not None or self.is_smo or self.has_effective_control
            or self.trust_roles
        ):
            raise ValueError("Individual-only ownership attributes require an INDIVIDUAL node.")
        if self.node_type == "ENTITY" and not self.pan:
            raise ValueError("Entity PAN or registration identifier is required.")
        return self


class OwnershipEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_node_id: str = Field(..., min_length=1, max_length=64)
    owned_entity_node_id: str = Field(..., min_length=1, max_length=64)
    ownership_pct: float = Field(..., ge=0, le=100, allow_inf_nan=False)
    evidence_document_id: str = Field(..., pattern=ID_PATTERN)
    has_effective_control: bool = False


class OwnershipGraph(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root_entity_id: str = Field(..., min_length=1, max_length=64)
    nodes: list[OwnershipNode] = Field(..., min_length=1, max_length=100)
    edges: list[OwnershipEdge] = Field(default_factory=list, max_length=300)

    @model_validator(mode="after")
    def validate_references(self) -> "OwnershipGraph":
        node_ids = [node.node_id for node in self.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("Ownership graph node IDs must be unique.")
        node_map = {node.node_id: node for node in self.nodes}
        if self.root_entity_id not in node_map or node_map[self.root_entity_id].node_type != "ENTITY":
            raise ValueError("Ownership graph root must reference an entity node.")
        for edge in self.edges:
            if edge.owner_node_id not in node_map or edge.owned_entity_node_id not in node_map:
                raise ValueError("Ownership edge references an unknown node.")
            if node_map[edge.owned_entity_node_id].node_type != "ENTITY":
                raise ValueError("Ownership edges must refer to an owned entity.")
            if edge.owner_node_id == edge.owned_entity_node_id:
                raise ValueError("An entity cannot own itself.")
            if edge.ownership_pct == 0:
                raise ValueError("Ownership percentage must be greater than zero.")
        return self


class UBOVerificationTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(..., min_length=1, max_length=128)
    ownership_graph: OwnershipGraph | None = None
