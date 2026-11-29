"""Verify monitored downtime for same-artifact restart."""

import logging
from datetime import datetime, timedelta, timezone

from control_plane.contracts.dokploy_target_id_record import DokployTargetIdRecord
from control_plane.contracts.dokploy_target_record import DokployTargetRecord
from control_plane.contracts.product_profile_record import LaunchplaneProductProfileRecord
from control_plane.contracts.public_ingress_monitoring import (
    PublicIngressObservationRecord,
    health_monitor_interval_seconds,
)
from control_plane.split_ingress import read_split_ingress_binding, split_ingress_monitoring_lane


def _timestamp(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.utcoffset() is None:
        raise ValueError("Usage qualification needs an aware observation time.")
    return moment


def _down_observations(
    store: object,
    profile: LaunchplaneProductProfileRecord,
    target: DokployTargetRecord,
    target_id: DokployTargetIdRecord,
    now: datetime,
    runtime_stopped: bool = False,
) -> tuple[PublicIngressObservationRecord, ...]:
    # Use the monitor's actual target resolution for every driver, including
    # inherited drivers and private endpoints. A diagnostic failure is not an
    # application outage, nor is one failed URL alongside a serving URL.
    from control_plane.health_monitor_scheduler import monitor_slot
    from control_plane.workflows.public_ingress_monitor import effective_health_check_monitor_target

    reader = getattr(store, "list_public_ingress_observation_records", None)
    if not callable(reader):
        return ()
    if (target.context, target.instance) != (target_id.context, target_id.instance):
        return ()
    lanes = [
        lane
        for lane in profile.lanes
        if (lane.context, lane.instance) == (target.context, target.instance)
    ]
    if len(lanes) != 1 or target.instance == "prod":
        return ()
    lane = split_ingress_monitoring_lane(
        profile, lanes[0], read_split_ingress_binding(store, profile, lanes[0])
    )
    checks = [
        check
        for check in lane.health_monitoring.checks
        if check.enabled and check.kind in {"public_http", "private_http"}
    ]
    if not checks:
        return ()
    interval = timedelta(seconds=health_monitor_interval_seconds(lane.instance))
    # Consecutive scheduler slots tolerate run-offset jitter. Requiring a whole
    # wall-clock cadence between runs would randomly reject continuously down
    # lanes whenever the later slot starts earlier within its period.
    earliest = max(_timestamp(item.updated_at) for item in (profile, target, target_id))
    accepted: list[PublicIngressObservationRecord] = []
    common_slots: set[int] | None = None
    for check in checks:
        monitor = effective_health_check_monitor_target(
            profile=profile, lane=lane, check=check, record_store=store
        )
        if monitor is None:
            continue
        if monitor.resolution_failure_code:
            return ()
        records = reader(
            product=profile.product,
            context_name=lane.context,
            instance_name=lane.instance,
            check_name=check.name,
            check_kind=check.kind,
            limit=16,
        )
        window: list[PublicIngressObservationRecord] = []
        for record in records:
            moment = _timestamp(record.observed_at)
            if moment > now:
                return ()
            if moment < max(earliest, now - 2 * interval):
                continue
            urls = {url for url in (monitor.base_url, monitor.health_url) if url}
            if (
                (
                    record.product,
                    record.context,
                    record.instance,
                    record.check_name,
                    record.check_kind,
                )
                != (profile.product, lane.context, lane.instance, check.name, check.kind)
                or record.purpose != "probe"
                or record.status != "fail"
                or (record.base_url, record.health_url, record.expected_runtime_identity)
                != (monitor.base_url, monitor.health_url, monitor.expected_runtime_identity)
            ):
                return ()
            if {probe.url for probe in record.targets} != urls or any(
                probe.status != "fail"
                or probe.failure_code
                not in {
                    "connection_timeout",
                    "dns_failure",
                    "tls_failure",
                    "http_error",
                    "health_status_error",
                    "redirect_loop",
                    "self_redirect",
                }
                or (
                    probe.http_status is not None
                    and probe.http_status < 500
                    and not (
                        runtime_stopped and profile.driver_id == "odoo" and probe.http_status == 404
                    )
                )
                or (
                    probe.failure_code in {"http_error", "health_status_error"}
                    and probe.http_status is None
                )
                for probe in record.targets
            ):
                return ()
            window.append(record)
        if not window:
            return ()
        moments = sorted({_timestamp(record.observed_at) for record in window})
        if now - moments[-1] >= interval:
            return ()
        accepted.extend(window)
        slots = {monitor_slot(moment.timestamp(), lane.instance) for moment in moments}
        common_slots = slots if common_slots is None else common_slots.intersection(slots)
    if not common_slots or not any(slot - 1 in common_slots for slot in common_slots):
        return ()
    return tuple(accepted)


def verified_down_for_restart(
    store: object,
    profile: LaunchplaneProductProfileRecord,
    target: DokployTargetRecord,
    target_id: DokployTargetIdRecord,
    *,
    runtime_stopped: bool,
    now: datetime | None = None,
) -> bool:
    try:
        return bool(
            _down_observations(
                store,
                profile,
                target,
                target_id,
                now or datetime.now(timezone.utc),
                runtime_stopped,
            )
        )
    except Exception:
        logging.getLogger(__name__).warning(
            "Non-production restart monitor evidence unavailable",
            extra={
                "product": profile.product,
                "context": target.context,
                "instance": target.instance,
            },
        )
        return False
