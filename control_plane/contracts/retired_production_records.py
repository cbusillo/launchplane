from pydantic import BaseModel, ConfigDict, Field

from control_plane.contracts.backup_gate_record import BackupGateRecord
from control_plane.contracts.deployment_record import DeploymentRecord
from control_plane.contracts.environment_inventory import EnvironmentInventory
from control_plane.contracts.promotion_record import PromotionRecord
from control_plane.contracts.release_tuple_record import ReleaseTupleRecord


class ProductionLaneRecords(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deployments: tuple[DeploymentRecord, ...] = ()
    promotions: tuple[PromotionRecord, ...] = ()
    backup_gates: tuple[BackupGateRecord, ...] = ()
    release_tuples: tuple[ReleaseTupleRecord, ...] = ()
    inventory: EnvironmentInventory | None = None

    def is_empty(self) -> bool:
        return not (
            self.deployments
            or self.promotions
            or self.backup_gates
            or self.release_tuples
            or self.inventory is not None
        )


class RetiredProductionRecords(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retired_at: str = Field(min_length=1)
    retired_by: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    provider_deployment_ids: tuple[str, ...] = ()
    records: ProductionLaneRecords
