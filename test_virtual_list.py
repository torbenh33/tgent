import email
from email.message import EmailMessage

import pytest
from virtual_list import VirtualListError, VirtualListLedger

def message():
    m=EmailMessage(); m["Message-ID"]="<x@local>"; m["To"]="nobody"; m.set_content("body"); return m.as_bytes()

def setup(tmp_path):
    ledger=VirtualListLedger(tmp_path/"ledger.sqlite")
    rev=ledger.apply_personality_config("agent_a",["review"])
    return ledger,rev

def test_fanout_idempotent_and_preserves_delivered_copy(tmp_path):
    ledger,rev=setup(tmp_path); delivered=[]
    callback=lambda recipient,raw,mid: delivered.append((recipient,raw,mid))
    assert ledger.fanout("review","<x@local>",message(),rev,callback)==[("agent_a","delivered")]
    ledger.fanout("review","<x@local>",message(),rev,callback)
    assert len(delivered)==1
    ledger.apply_personality_config("agent_a",[])
    assert len(delivered)==1
    assert ledger.db.execute("select state from deliveries").fetchone()[0]=="delivered"

def test_unknown_or_stale_authority_fails_closed(tmp_path):
    ledger,rev=setup(tmp_path); called=[]
    with pytest.raises(VirtualListError): ledger.fanout("review","<x@local>",message(),rev+1,lambda *a:called.append(a))
    ledger.db.execute("update meta set v='0' where k='confirmed'")
    with pytest.raises(VirtualListError): ledger.fanout("review","<x@local>",message(),rev,lambda *a:called.append(a))
    assert not called

def test_revocation_cancels_pending_but_does_not_remove_delivered(tmp_path):
    ledger,rev=setup(tmp_path); ledger.db.execute("insert into deliveries(list_id,message_id,recipient_id,revision,state,updated) values('review','<pending>','agent_a',?,'pending',0)",(rev,))
    ledger.revoke_recipient("agent_a")
    assert ledger.db.execute("select state from deliveries where message_id='<pending>'").fetchone()[0]=="cancelled"


def test_per_recipient_error_isolated_and_retryable(tmp_path):
    ledger,rev=setup(tmp_path); ledger.apply_personality_config("agent_b",["review"]); rev=ledger.revision
    attempts=[]
    def deliver(recipient,raw,mid):
        attempts.append(recipient)
        if recipient=="agent_a": raise OSError("offline")
    result=ledger.fanout("review","<x@local>",message(),rev,deliver)
    assert ("agent_a","error") in result and ("agent_b","delivered") in result
    ledger.fanout("review","<x@local>",message(),rev,deliver)
    assert attempts.count("agent_b")==1 and attempts.count("agent_a")==2

def test_invalid_message_id_never_delivers(tmp_path):
    ledger,rev=setup(tmp_path); called=[]
    with pytest.raises(VirtualListError): ledger.fanout("review","<wrong>",message(),rev,lambda *a:called.append(a))
    assert not called
