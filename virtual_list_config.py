"""Versioned shared virtual-list JSON authority and replica primitives."""
from __future__ import annotations
import hashlib, json, os, tempfile
from pathlib import Path
SCHEMA_VERSION = 1
class VirtualListConfigError(RuntimeError): pass
def canonical_config(config):
    if not isinstance(config, dict) or set(config) != {"schema_version", "revision", "delivery_policy", "lists"}: raise VirtualListConfigError("Invalid config fields")
    if type(config["schema_version"]) is not int or config["schema_version"] != SCHEMA_VERSION: raise VirtualListConfigError("Unsupported schema version")
    if type(config["revision"]) is not int or config["revision"] < 1: raise VirtualListConfigError("Revision must be a positive integer")
    if config["delivery_policy"] != {"mode": "explicit_subscriptions"}: raise VirtualListConfigError("Unsupported delivery policy")
    lists = config["lists"]
    if not isinstance(lists, dict) or not lists: raise VirtualListConfigError("lists must be a nonempty object")
    normalized = {}
    for key, members in lists.items():
        if not isinstance(key, str) or not key or not isinstance(members, list) or any(not isinstance(m, str) or not m for m in members) or len(set(members)) != len(members): raise VirtualListConfigError("Invalid list membership")
        normalized[key] = sorted(members)
    return {"schema_version": 1, "revision": config["revision"], "delivery_policy": config["delivery_policy"], "lists": dict(sorted(normalized.items()))}
def config_digest(config): return hashlib.sha256(json.dumps(canonical_config(config), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
def load_config(path):
    try:
        if Path(path).stat().st_size > 1_048_576: raise VirtualListConfigError("Shared delivery configuration is oversized")
        with open(path, encoding="utf-8") as f: return canonical_config(json.load(f))
    except (OSError, ValueError, TypeError) as e: raise VirtualListConfigError("Shared delivery configuration unavailable or malformed") from e
def write_config(path, config):
    config = canonical_config(config); path = Path(path).expanduser().absolute(); path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink(): raise VirtualListConfigError("Config parent must not be symlink")
    fd, temp = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f: json.dump(config, f, sort_keys=True, separators=(",", ":")); f.flush(); os.fsync(f.fileno())
        os.replace(temp, path); dfd = os.open(path.parent, os.O_RDONLY); os.fsync(dfd); os.close(dfd)
    finally:
        try: os.unlink(temp)
        except FileNotFoundError: pass
    return config_digest(config)
def apply_config_memberships(ledger, config):
    config = canonical_config(config); desired = {r: [lid for lid, members in config["lists"].items() if r in members] for r in {r for values in config["lists"].values() for r in values}}
    current = {row[0] for row in ledger.db.execute("SELECT DISTINCT recipient_id FROM subscriptions")}
    for recipient in sorted(current | desired.keys()): ledger.apply_personality_config(recipient, desired.get(recipient, []))
    return config["revision"]
class ConfigReplica:
    def __init__(self): self.config = None; self.digest = None
    def apply(self, config, digest):
        config = canonical_config(config); actual = config_digest(config)
        if digest != actual: raise VirtualListConfigError("Config digest mismatch")
        if self.config is not None:
            if config["revision"] < self.config["revision"]: raise VirtualListConfigError("Stale config revision")
            if config["revision"] == self.config["revision"] and digest != self.digest: raise VirtualListConfigError("Conflicting config at existing revision")
        self.config, self.digest = config, digest; return {"revision": config["revision"], "digest": digest}
def deliver_with_shared_config(path, ledger, list_id, message_id, raw, authenticated_publish, deliver):
    """Fail closed unless loaded authority is confirmed current remotely."""
    config = load_config(path)
    if list_id not in config["lists"]:
        raise VirtualListConfigError("List is not configured")
    replicate_config(config, authenticated_publish)
    from virtual_list import fanout_maildir
    revision = apply_config_memberships(ledger, config)
    # Local membership changes may advance the ledger's own internal sequence;
    # use that sequence only after the shared snapshot has been applied.
    return ledger.fanout(list_id, message_id, raw, ledger.revision, deliver)

def replicate_config(config, authenticated_publish):
    config = canonical_config(config); digest = config_digest(config); ack = authenticated_publish(config, digest)
    if not isinstance(ack, dict) or ack.get("revision") != config["revision"] or ack.get("digest") != digest: raise VirtualListConfigError("Remote configuration is not confirmed current")
    return ack
