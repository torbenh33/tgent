import pytest
from virtual_list_config import (ConfigReplica, VirtualListConfigError, config_digest, deliver_with_shared_config, load_config, replicate_config, write_config)
from virtual_list import VirtualListLedger

def cfg(revision=1, members=None):
    return {"schema_version": 1, "revision": revision, "delivery_policy": {"mode": "explicit_subscriptions"}, "lists": {"review": members or ["agent_a"]}}
def test_atomic_config_roundtrip_and_validation(tmp_path):
    path=tmp_path/"delivery.json"; digest=write_config(path,cfg()); assert load_config(path)==cfg(); assert digest==config_digest(cfg()); assert path.stat().st_mode & 0o077 == 0
    path.write_text("{")
    with pytest.raises(VirtualListConfigError): load_config(path)
    with pytest.raises(VirtualListConfigError): config_digest({**cfg(), "revision": True})
def test_replica_monotonic_idempotent_and_conflict_rejected():
    remote=ConfigReplica(); first=cfg(); digest=config_digest(first)
    assert remote.apply(first,digest)==remote.apply(first,digest)
    newer=cfg(2,["agent_b"]); remote.apply(newer,config_digest(newer))
    with pytest.raises(VirtualListConfigError): remote.apply(first,digest)
    conflict=cfg(2,["agent_c"])
    with pytest.raises(VirtualListConfigError): remote.apply(conflict,config_digest(conflict))
def test_shared_config_drives_local_delivery_and_blocks_stale_or_offline(tmp_path):
    path=tmp_path/"delivery.json"; write_config(path,cfg()); ledger=VirtualListLedger(tmp_path/"ledger.db")
    remote=ConfigReplica(); calls=[]
    raw=b"Message-ID: <x@local>\\n\\nbody\\n"
    assert deliver_with_shared_config(path,ledger,"review","<x@local>",raw,remote.apply,lambda *args:calls.append(args)) == [("agent_a","delivered")]
    assert len(calls)==1
    with pytest.raises(VirtualListConfigError): deliver_with_shared_config(path,ledger,"review","<y@local>",b"Message-ID: <y@local>\\n\\nbody\\n",lambda *a:None,lambda *a:calls.append(a))
    assert len(calls)==1

def test_replication_requires_confirmed_current_state():
    remote=ConfigReplica(); assert replicate_config(cfg(),remote.apply)["revision"]==1
    with pytest.raises(VirtualListConfigError): replicate_config(cfg(2),lambda c,d:{"revision":1,"digest":d})
    with pytest.raises(VirtualListConfigError): replicate_config(cfg(),lambda c,d:None)
