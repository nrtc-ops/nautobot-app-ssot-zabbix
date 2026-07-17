# Zabbix → Nautobot Linkage Pass — Design

**Date:** 2026-07-17
**Status:** Approved (interactive design review with mdean)

## Problem

The `ZabbixDataSource` job (Zabbix → Nautobot) is audit-only: all Nautobot-side
DiffSync writes are stubs. Meanwhile the org needs a durable **linkage** between
Zabbix hosts and Nautobot devices while cleanup proceeds toward Nautobot-driven
Zabbix: the `zabbix_id` custom field (today stamped ad-hoc by
`nautobot-tools/scripts/zabbix_to_nautobot_sync.py`, 24 devices).

A DiffSync `update()` implementation is the wrong vehicle: DiffSync only calls
`update()` when synced attributes differ, so already-in-sync matched pairs would
never get stamped. The linkage must apply to **every matched pair**.

## Behavior

After `super().run()` completes in `ZabbixDataSource.run()`, a **linkage pass**
iterates every Zabbix host loaded by the source adapter and finds the Nautobot
device with the same name (the DiffSync identifier). For each matched device:

1. **Stamp `zabbix_id`** (always):
   - CF missing/empty → write hostid (`stamped`)
   - CF differs (host re-created in Zabbix) → overwrite + log (`restamped`)
   - CF equal → no write (`already_linked`)
2. **Fill missing primary IPv4** (only when `primary_ip4` is None — NEVER
   overwrite an existing primary) using the Zabbix host's monitoring IP:
   - **T1**: an `IPAddress` with that host address exists and is assigned to an
     interface of this device → set `primary_ip4`.
   - **T2**: the IP exists but is assigned to no interface → assign it to the
     device's management-ish interface (first name-match of `mgmt*`, `eth0`,
     else first interface), then set primary. If it is assigned to a
     *different* device → `conflict`, skip, warn.
   - **T3**: no IP object → create it (`<ip>/32`, status Active, default
     namespace) and proceed as T2. If Nautobot rejects creation because no
     covering prefix exists, skip with a warning — the pass **never creates
     side-effect prefixes** (audit check PFX-2 exists precisely to flag those).
   - Device has no interfaces at all → skip with warning.

Unmatched Zabbix hosts remain report-only. The pass never creates or deletes
devices. All writes go through `validated_save()`.

## Safety

- **Dry-run honored**: with `dryrun=True` every would-be write is logged
  (`[DRY-RUN] would …`) and nothing is saved.
- **Precondition check**: the pass verifies the `zabbix_id` custom field exists
  for `dcim.device` before starting; if absent it logs an error and performs
  no writes (primary-IP fill still requires the stamp pass to run — the whole
  pass aborts, keeping behavior all-or-nothing and predictable).
- **Job log summary**: counts per outcome — stamped / restamped /
  already_linked / primary_set / conflict / skipped / unmatched.

## Implementation shape

- New module `nautobot_ssot_zabbix/linkage.py`:
  - `LinkageOutcome` dataclass (device, kind, detail).
  - Pure-logic helpers that receive device/IP objects and callables via
    dependency injection so the repo's mocked-Nautobot pytest setup can unit
    test all branches without a database.
  - `run_linkage_pass(zabbix_hosts, *, dryrun, logger, models)` orchestrator;
    `models` bundles the ORM entry points (Device, IPAddress, CustomField,
    Namespace, Status) and defaults to real imports at call time.
- `jobs.py`: `ZabbixDataSource.run()` invokes the pass after `super().run()`,
  passing `self.source_adapter.get_all("host")` and `self.dryrun`.
- Docs: user-facing note in `docs/user/` about the linkage semantics and the
  `zabbix_id` CF prerequisite.

## Out of scope

- Creating/deleting Nautobot devices from Zabbix.
- Overwriting an existing primary IP.
- Creating prefixes.
- Retiring `nautobot-tools/scripts/zabbix_to_nautobot_sync.py` (follow-up once
  the app is deployed and this pass has run in production).
