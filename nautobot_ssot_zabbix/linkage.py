"""Post-sync Zabbix -> Nautobot linkage pass.

Stamps the ``zabbix_id`` custom field on every name-matched Nautobot device and
fills a MISSING primary IPv4 from the Zabbix monitoring IP (never overwrites an
existing primary, never creates devices or prefixes). See
docs/specs/2026-07-17-zbx-to-nb-linkage-design.md.

DiffSync's ``update()`` is deliberately not used for this: DiffSync only calls
it when synced attributes differ, and the linkage must apply to every matched
pair, including ones already in sync.
"""

import logging
from collections import Counter
from dataclasses import dataclass
from typing import Optional

logger_default = logging.getLogger("nautobot.jobs")

CF_KEY = "zabbix_id"
MGMT_INTERFACE_HINTS = ("mgmt", "eth0")


@dataclass(frozen=True)
class LinkageOutcome:
    """One linkage decision for one Zabbix host."""

    device: str
    kind: str  # stamped | restamped | already_linked | primary_set | conflict | skipped | unmatched
    detail: str


def _default_models() -> dict:
    """Late imports so unit tests can inject fakes without Django."""
    from nautobot.dcim.models import Device  # pylint: disable=import-outside-toplevel
    from nautobot.extras.models import CustomField, Status  # pylint: disable=import-outside-toplevel
    from nautobot.ipam.models import IPAddress, Namespace  # pylint: disable=import-outside-toplevel

    return {
        "Device": Device,
        "IPAddress": IPAddress,
        "CustomField": CustomField,
        "Namespace": Namespace,
        "Status": Status,
    }


def _stamp(device, hostid: str, dryrun: bool, logger) -> LinkageOutcome:
    current = device.custom_field_data.get(CF_KEY)
    target = str(hostid)
    if current not in (None, "") and str(current) == target:
        return LinkageOutcome(device.name, "already_linked", f"{CF_KEY}={target}")

    kind = "stamped" if current in (None, "") else "restamped"
    if dryrun:
        logger.info("[DRY-RUN] would set %s=%s on '%s' (%s)", CF_KEY, target, device.name, kind)
        return LinkageOutcome(device.name, kind, f"[DRY-RUN] {CF_KEY} {current!r} -> {target}")

    device.custom_field_data[CF_KEY] = target
    device.validated_save()
    logger.info("Linked '%s': %s %r -> %s", device.name, CF_KEY, current, target)
    return LinkageOutcome(device.name, kind, f"{CF_KEY} {current!r} -> {target}")


def _mgmt_interface(device):
    interfaces = list(device.interfaces.all())
    if not interfaces:
        return None
    for hint in MGMT_INTERFACE_HINTS:
        for iface in interfaces:
            if iface.name.lower().startswith(hint):
                return iface
    return interfaces[0]


def _set_primary(device, ip_obj, dryrun: bool, logger, via: str) -> LinkageOutcome:
    if dryrun:
        logger.info("[DRY-RUN] would set primary_ip4=%s on '%s' (%s)", ip_obj.host, device.name, via)
        return LinkageOutcome(device.name, "primary_set", f"[DRY-RUN] primary_ip4={ip_obj.host} ({via})")
    device.primary_ip4 = ip_obj
    device.validated_save()
    logger.info("Set primary_ip4=%s on '%s' (%s)", ip_obj.host, device.name, via)
    return LinkageOutcome(device.name, "primary_set", f"primary_ip4={ip_obj.host} ({via})")


def _fill_primary(  # pylint: disable=too-many-return-statements
    device, ip_str: str, dryrun: bool, logger, models: dict, namespace_name: str
) -> Optional[LinkageOutcome]:
    candidates = list(models["IPAddress"].objects.filter(host=ip_str))
    if len(candidates) > 1:
        logger.warning("'%s': %d IP objects for %s — ambiguous, skipping primary fill.", device.name, len(candidates), ip_str)
        return LinkageOutcome(device.name, "conflict", f"multiple IP objects for {ip_str}")

    ip_obj = candidates[0] if candidates else None

    if ip_obj is not None:
        assignments = list(ip_obj.interfaces.all())
        if assignments:
            if any(a.device is device or getattr(a.device, "pk", None) == getattr(device, "pk", object()) for a in assignments):
                return _set_primary(device, ip_obj, dryrun, logger, via="T1 existing assignment")
            other = assignments[0].device
            logger.warning(
                "'%s': monitoring IP %s is assigned to '%s' — conflict, skipping.",
                device.name, ip_str, getattr(other, "name", other),
            )
            return LinkageOutcome(device.name, "conflict", f"{ip_str} assigned to another device")
        # T2: exists but unassigned
        iface = _mgmt_interface(device)
        if iface is None:
            logger.warning("'%s': no interfaces — cannot assign %s, skipping.", device.name, ip_str)
            return LinkageOutcome(device.name, "skipped", "device has no interfaces")
        if dryrun:
            logger.info("[DRY-RUN] would assign %s to '%s/%s' and set primary.", ip_str, device.name, iface.name)
            return LinkageOutcome(device.name, "primary_set", f"[DRY-RUN] assign {ip_str} -> {iface.name}")
        iface.ip_addresses.add(ip_obj)
        return _set_primary(device, ip_obj, dryrun, logger, via=f"T2 assigned to {iface.name}")

    # T3: no IP object — create it (never creates a prefix; Nautobot rejects
    # an IP with no covering prefix and we skip on that rejection).
    iface = _mgmt_interface(device)
    if iface is None:
        logger.warning("'%s': no interfaces — cannot host %s, skipping.", device.name, ip_str)
        return LinkageOutcome(device.name, "skipped", "device has no interfaces")
    if dryrun:
        logger.info("[DRY-RUN] would create IP %s/32, assign to '%s/%s', set primary.", ip_str, device.name, iface.name)
        return LinkageOutcome(device.name, "primary_set", f"[DRY-RUN] create {ip_str}/32 -> {iface.name}")

    try:
        namespace = models["Namespace"].objects.get(name=namespace_name)
        status = models["Status"].objects.get(name="Active")
        ip_obj = models["IPAddress"](address=f"{ip_str}/32", namespace=namespace, status=status)
        ip_obj.validated_save()
    except Exception as exc:  # noqa: BLE001 - no covering prefix / validation boundary
        logger.warning("'%s': cannot create IP %s (%s) — skipping primary fill.", device.name, ip_str, exc)
        return LinkageOutcome(device.name, "skipped", f"IP create failed: {exc}")

    iface.ip_addresses.add(ip_obj)
    return _set_primary(device, ip_obj, dryrun, logger, via=f"T3 created, assigned to {iface.name}")


def run_linkage_pass(
    zabbix_hosts,
    *,
    dryrun: bool,
    logger=logger_default,
    models: Optional[dict] = None,
    namespace_name: str = "Global",
) -> list:
    """Link every name-matched Nautobot device to its Zabbix host.

    Args:
        zabbix_hosts: iterable of objects with .name, .zabbix_id, .ip_address
            (the DiffSync host models loaded by ZabbixRemoteAdapter).
        dryrun: log intended writes without saving anything.
        logger: job logger.
        models: ORM entry points (injected in tests); real imports when None.
        namespace_name: namespace used when creating a missing IP (T3).

    Returns:
        list[LinkageOutcome] — empty when the zabbix_id custom field is absent
        (the pass aborts all-or-nothing).
    """
    models = models or _default_models()

    if not models["CustomField"].objects.filter(key=CF_KEY).exists():
        logger.error(
            "Custom field '%s' is not defined for dcim.device — linkage pass aborted. "
            "Create the custom field and re-run.", CF_KEY,
        )
        return []

    hosts = list(zabbix_hosts)
    devices = {
        d.name: d
        for d in models["Device"].objects.filter(name__in=[h.name for h in hosts])
    }

    outcomes: list = []
    for host in hosts:
        device = devices.get(host.name)
        if device is None:
            outcomes.append(LinkageOutcome(host.name, "unmatched", "no Nautobot device with this name"))
            continue
        outcomes.append(_stamp(device, host.zabbix_id, dryrun, logger))
        if host.ip_address and device.primary_ip4 is None:
            outcome = _fill_primary(device, host.ip_address, dryrun, logger, models, namespace_name)
            if outcome is not None:
                outcomes.append(outcome)

    tally = Counter(o.kind for o in outcomes)
    logger.info(
        "Linkage pass%s: %s",
        " (dry-run)" if dryrun else "",
        ", ".join(f"{kind}={count}" for kind, count in sorted(tally.items())) or "nothing to do",
    )
    return outcomes
