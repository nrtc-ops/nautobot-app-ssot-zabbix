"""Unit tests for the Zabbix -> Nautobot linkage pass (no DB; injected fakes)."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nautobot_ssot_zabbix.linkage import run_linkage_pass


class FakeQuerySet(list):
    """Tiny stand-in for the QuerySet surface linkage.py uses."""

    def filter(self, **kwargs):
        def match(obj):
            for key, val in kwargs.items():
                if key == "name__in":
                    if obj.name not in val:
                        return False
                elif getattr(obj, key, None) != val:
                    return False
            return True

        return FakeQuerySet(o for o in self if match(o))

    def first(self):
        return self[0] if self else None

    def exists(self):
        return bool(self)


def make_device(name, zabbix_id=None, primary=None, interfaces=()):
    dev = MagicMock()
    dev.name = name
    dev.custom_field_data = {} if zabbix_id is None else {"zabbix_id": zabbix_id}
    dev.primary_ip4 = primary
    dev.interfaces = SimpleNamespace(all=lambda: list(interfaces))
    return dev


def make_ip(host, assigned_device=None):
    ip = MagicMock()
    ip.host = host
    if assigned_device is None:
        ip.interfaces = SimpleNamespace(all=lambda: [])
    else:
        iface = MagicMock()
        iface.device = assigned_device
        ip.interfaces = SimpleNamespace(all=lambda: [iface])
    return ip


def make_models(devices=(), ips=(), cf_exists=True):
    cf_qs = MagicMock()
    cf_qs.filter.return_value.exists.return_value = cf_exists
    ip_model = MagicMock()
    ip_model.objects.filter.side_effect = lambda **kw: FakeQuerySet(
        i for i in ips if i.host == kw.get("host")
    )
    device_model = MagicMock()
    device_model.objects.filter.side_effect = lambda **kw: FakeQuerySet(devices).filter(**kw)
    return {
        "Device": device_model,
        "IPAddress": ip_model,
        "CustomField": SimpleNamespace(objects=cf_qs),
        "Namespace": MagicMock(),
        "Status": MagicMock(),
    }


def zbx_host(name, hostid="101", ip="10.0.0.5"):
    return SimpleNamespace(name=name, zabbix_id=hostid, ip_address=ip)


LOGGER = logging.getLogger("test")


def counts(outcomes):
    tally = {}
    for o in outcomes:
        tally[o.kind] = tally.get(o.kind, 0) + 1
    return tally


def test_stamps_unstamped_matched_device():
    dev = make_device("sw-01")
    models = make_models(devices=[dev])
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("stamped") == 1
    assert dev.custom_field_data["zabbix_id"] == "101"
    dev.validated_save.assert_called()


def test_restamps_changed_hostid():
    dev = make_device("sw-01", zabbix_id="999")
    models = make_models(devices=[dev])
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("restamped") == 1
    assert dev.custom_field_data["zabbix_id"] == "101"


def test_already_linked_writes_nothing():
    dev = make_device("sw-01", zabbix_id="101", primary=object())
    models = make_models(devices=[dev])
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("already_linked") == 1
    dev.validated_save.assert_not_called()


def test_unmatched_host_reported_not_created():
    models = make_models(devices=[])
    outcomes = run_linkage_pass([zbx_host("ghost-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("unmatched") == 1


def test_dryrun_stamps_nothing():
    dev = make_device("sw-01")
    models = make_models(devices=[dev])
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=True, logger=LOGGER, models=models)
    assert counts(outcomes).get("stamped") == 1  # reported as would-stamp
    assert "zabbix_id" not in dev.custom_field_data
    dev.validated_save.assert_not_called()


def test_missing_custom_field_aborts_pass():
    dev = make_device("sw-01")
    models = make_models(devices=[dev], cf_exists=False)
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert outcomes == []
    dev.validated_save.assert_not_called()


def test_primary_t1_existing_assigned_ip():
    dev = make_device("sw-01")
    ip = make_ip("10.0.0.5", assigned_device=dev)
    models = make_models(devices=[dev], ips=[ip])
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("primary_set") == 1
    assert dev.primary_ip4 is ip


def test_primary_never_overwritten():
    existing = object()
    dev = make_device("sw-01", primary=existing)
    ip = make_ip("10.0.0.5", assigned_device=dev)
    models = make_models(devices=[dev], ips=[ip])
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert "primary_set" not in counts(outcomes)
    assert dev.primary_ip4 is existing


def test_primary_conflict_ip_on_other_device():
    dev = make_device("sw-01")
    other = make_device("sw-99")
    ip = make_ip("10.0.0.5", assigned_device=other)
    models = make_models(devices=[dev], ips=[ip])
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("conflict") == 1
    assert dev.primary_ip4 is None


def test_primary_t2_unassigned_ip_assigned_to_mgmt_interface():
    mgmt = MagicMock()
    mgmt.name = "mgmt0"
    data_if = MagicMock()
    data_if.name = "xe-0/0/1"
    dev = make_device("sw-01", interfaces=(data_if, mgmt))
    ip = make_ip("10.0.0.5")
    models = make_models(devices=[dev], ips=[ip])
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("primary_set") == 1
    ip.interfaces.all()  # ip existed unassigned; assignment goes through m2m add
    assert dev.primary_ip4 is ip


def test_primary_skip_when_device_has_no_interfaces():
    dev = make_device("sw-01", interfaces=())
    ip = make_ip("10.0.0.5")
    models = make_models(devices=[dev], ips=[ip])
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("skipped") == 1
    assert dev.primary_ip4 is None


def test_primary_t3_creates_ip_when_absent():
    iface = MagicMock()
    iface.name = "eth0"
    dev = make_device("sw-01", interfaces=(iface,))
    models = make_models(devices=[dev], ips=[])
    created_ip = make_ip("10.0.0.5")
    models["IPAddress"].side_effect = None
    models["IPAddress"].return_value = created_ip
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("primary_set") == 1
    created_ip.validated_save.assert_called()
    assert dev.primary_ip4 is created_ip


def test_primary_t3_no_covering_prefix_skips():
    iface = MagicMock()
    iface.name = "eth0"
    dev = make_device("sw-01", interfaces=(iface,))
    models = make_models(devices=[dev], ips=[])
    bad_ip = make_ip("10.0.0.5")
    bad_ip.validated_save.side_effect = Exception("No suitable parent Prefix exists")
    models["IPAddress"].return_value = bad_ip
    outcomes = run_linkage_pass([zbx_host("sw-01")], dryrun=False, logger=LOGGER, models=models)
    assert counts(outcomes).get("skipped") == 1
    assert dev.primary_ip4 is None


def test_host_without_ip_still_stamps_but_skips_primary():
    dev = make_device("sw-01")
    models = make_models(devices=[dev])
    outcomes = run_linkage_pass(
        [zbx_host("sw-01", ip=None)], dryrun=False, logger=LOGGER, models=models
    )
    tally = counts(outcomes)
    assert tally.get("stamped") == 1
    assert "primary_set" not in tally
