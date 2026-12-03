"""Fail-closed virtual-list subscription and delivery ledger."""
from __future__ import annotations
import os, sqlite3, time, mailbox
from virtual_list_config import apply_config_memberships
from pathlib import Path
from email import message_from_bytes, policy

class VirtualListError(RuntimeError): pass

class VirtualListLedger:
    def __init__(self, db_path):
        self.path=Path(db_path).expanduser().absolute()
        self.path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        if self.path.parent.is_symlink(): raise VirtualListError("Ledger parent must not be a symlink")
        self.db=sqlite3.connect(self.path, timeout=30, isolation_level=None)
        os.chmod(self.path,0o600)
        self.db.execute("PRAGMA journal_mode=WAL"); self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT NOT NULL); CREATE TABLE IF NOT EXISTS subscriptions(list_id TEXT NOT NULL,recipient_id TEXT NOT NULL,active INTEGER NOT NULL,revision INTEGER NOT NULL,PRIMARY KEY(list_id,recipient_id)); CREATE TABLE IF NOT EXISTS deliveries(list_id TEXT NOT NULL,message_id TEXT NOT NULL,recipient_id TEXT NOT NULL,revision INTEGER NOT NULL,state TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,error TEXT,updated REAL NOT NULL,PRIMARY KEY(list_id,message_id,recipient_id));")
        self.db.execute("INSERT OR IGNORE INTO meta VALUES('revision','0')"); self.db.execute("INSERT OR IGNORE INTO meta VALUES('confirmed','0')")
    @property
    def revision(self): return int(self.db.execute("SELECT v FROM meta WHERE k='revision'").fetchone()[0])
    def apply_shared_config(self, config):
        """Apply membership snapshot from the validated shared JSON authority."""
        return apply_config_memberships(self, config)

    def apply_personality_config(self, recipient_id, lists):
        """Apply config-derived membership for one agent, with tombstones for removed lists."""
        if not isinstance(recipient_id,str) or not recipient_id or not isinstance(lists,(list,tuple)) or any(not isinstance(x,str) or not x for x in lists): raise VirtualListError("Invalid configured subscriptions")
        desired={(list_id,recipient_id) for list_id in lists}
        self.db.execute("BEGIN IMMEDIATE")
        try:
            rev=self.revision+1
            for list_id,recipient in self.db.execute("SELECT list_id,recipient_id FROM subscriptions WHERE recipient_id=? AND active=1",(recipient_id,)).fetchall():
                if (list_id,recipient) not in desired:
                    self.db.execute("UPDATE subscriptions SET active=0,revision=? WHERE list_id=? AND recipient_id=?",(rev,list_id,recipient))
                    self.db.execute("UPDATE deliveries SET state='cancelled',updated=? WHERE list_id=? AND recipient_id=? AND state IN ('pending','error')",(time.time(),list_id,recipient))
            for list_id,recipient in desired: self.db.execute("INSERT INTO subscriptions VALUES(?,?,1,?) ON CONFLICT(list_id,recipient_id) DO UPDATE SET active=1,revision=excluded.revision",(list_id,recipient,rev))
            self.db.execute("UPDATE meta SET v=? WHERE k='revision'",(str(rev),)); self.db.execute("UPDATE meta SET v=? WHERE k='confirmed'",(str(rev),)); self.db.execute("COMMIT"); return rev
        except Exception: self.db.execute("ROLLBACK"); raise
    def confirm_current(self, revision):
        confirmed=int(self.db.execute("SELECT v FROM meta WHERE k='confirmed'").fetchone()[0])
        if type(revision) is not int or revision != self.revision or confirmed != revision: raise VirtualListError("Subscription authority is stale or unconfirmed; fanout blocked")
    def revoke_recipient(self, recipient_id):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            rev=self.revision+1
            self.db.execute("UPDATE subscriptions SET active=0,revision=? WHERE recipient_id=?",(rev,recipient_id))
            self.db.execute("UPDATE deliveries SET state='cancelled',updated=? WHERE recipient_id=? AND state IN ('pending','error')",(time.time(),recipient_id))
            self.db.execute("UPDATE meta SET v=? WHERE k='revision'",(str(rev),)); self.db.execute("UPDATE meta SET v=? WHERE k='confirmed'",(str(rev),)); self.db.execute("COMMIT"); return rev
        except Exception: self.db.execute("ROLLBACK"); raise
    def fanout(self,list_id,message_id,raw,revision,deliver):
        self.confirm_current(revision)
        if not isinstance(raw,bytes) or len(raw)>16*1024*1024: raise VirtualListError("Invalid or oversized canonical message")
        parsed=message_from_bytes(raw,policy=policy.default)
        if not parsed.get("Message-ID") or parsed.get("Message-ID").strip()!=message_id: raise VirtualListError("Canonical Message-ID mismatch")
        recipients=[r[0] for r in self.db.execute("SELECT recipient_id FROM subscriptions WHERE list_id=? AND active=1",(list_id,)).fetchall()]
        for recipient in recipients: self.db.execute("INSERT OR IGNORE INTO deliveries(list_id,message_id,recipient_id,revision,state,updated) VALUES(?,?,?,?,?,?)",(list_id,message_id,recipient,revision,'pending',time.time()))
        outcomes=[]
        for recipient in recipients:
            row=self.db.execute("SELECT state FROM deliveries WHERE list_id=? AND message_id=? AND recipient_id=?",(list_id,message_id,recipient)).fetchone()
            if row[0] in ('delivered','cancelled'): continue
            try:
                self.confirm_current(revision)
                active=self.db.execute("SELECT active FROM subscriptions WHERE list_id=? AND recipient_id=?",(list_id,recipient)).fetchone()
                if not active or not active[0]:
                    self.db.execute("UPDATE deliveries SET state='cancelled',updated=? WHERE list_id=? AND message_id=? AND recipient_id=?",(time.time(),list_id,message_id,recipient)); continue
                self.db.execute("UPDATE deliveries SET attempts=attempts+1 WHERE list_id=? AND message_id=? AND recipient_id=?",(list_id,message_id,recipient))
                deliver(recipient,raw,message_id)
                self.db.execute("UPDATE deliveries SET state='delivered',error=NULL,updated=? WHERE list_id=? AND message_id=? AND recipient_id=?",(time.time(),list_id,message_id,recipient)); outcomes.append((recipient,'delivered'))
            except Exception as e:
                self.db.execute("UPDATE deliveries SET state='error',error=?,updated=? WHERE list_id=? AND message_id=? AND recipient_id=?",(str(e)[:1000],time.time(),list_id,message_id,recipient)); outcomes.append((recipient,'error'))
                if isinstance(e,VirtualListError): break
        return outcomes


def fanout_maildir(inbox, list_id, ledger, revision, deliver):
    """Consume stable canonical messages from one explicitly configured list Maildir.

    The inbox path is supplied by trusted host configuration; no message/header
    value is ever interpreted as a path or recipient.
    """
    path=Path(inbox).expanduser().absolute()
    if path.is_symlink() or not all((path/name).is_dir() and not (path/name).is_symlink() for name in ("new","cur","tmp")):
        raise VirtualListError("Configured list inbox is missing or unsafe")
    results=[]
    # Read file payloads directly: mailbox.Maildir iteration normalizes headers
    # and can alter bytes. Reading new/ and cur/ leaves the source flags intact.
    for subdir in ("new", "cur"):
        for source in sorted((path / subdir).iterdir()):
            if not source.is_file() or source.is_symlink():
                continue
            raw = source.read_bytes()
            parsed = message_from_bytes(raw, policy=policy.default)
            message_id = parsed.get("Message-ID")
            if not message_id:
                continue
            results.extend(ledger.fanout(list_id, message_id.strip(), raw, revision, deliver))
    return results
