# Zabbix → Nautobot Linkage Pass

The **Zabbix to Nautobot** job (`ZabbixDataSource`) does more than report drift:
after the DiffSync audit completes, it runs a **linkage pass** over every Zabbix
host whose name matches a Nautobot device.

## What it writes

1. **`zabbix_id` custom field** — every name-matched device is stamped with its
   Zabbix hostid. If the field already holds a different hostid (the host was
   re-created in Zabbix), it is overwritten and the change logged.
2. **Missing primary IPv4 only** — if the matched device has **no** primary
   IPv4, the pass fills it from the Zabbix monitoring IP:
    - **T1** — an IP object with that address exists and is already assigned to
      one of the device's interfaces: it becomes the primary.
    - **T2** — the IP object exists but is unassigned: it is assigned to the
      device's management-ish interface (first `mgmt*`/`eth0` match, else the
      first interface), then set as primary.
    - **T3** — no IP object exists: one is created (`<ip>/32`, status Active,
      namespace from the `default_namespace` app setting, default `Global`),
      assigned as in T2, and set as primary.

## What it never does

- Never overwrites an existing primary IP.
- Never creates or deletes devices.
- Never creates prefixes — if no covering prefix exists for a T3 create,
  Nautobot rejects the IP and the pass logs a warning and skips that device.
- If the monitoring IP is assigned to a *different* device, the pass records a
  conflict and touches nothing.
- If the `zabbix_id` custom field is not defined for `dcim.device`, the whole
  pass aborts with an error before any write.

## Dry run

With **Dryrun** enabled, every intended write is logged as `[DRY-RUN] would …`
and nothing is saved. The job log ends with a summary either way:

```text
Linkage pass: already_linked=20, conflict=1, primary_set=4, stamped=9, unmatched=2
```

## Prerequisites

- Custom field with key `zabbix_id` defined for the Device content type.
- (T3 only) Covering prefixes for monitoring IPs in the configured namespace.
