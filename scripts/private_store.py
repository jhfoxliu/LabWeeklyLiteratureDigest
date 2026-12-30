"""age envelopes for the feedback vault. Never import this module in model code."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

from pyrage import decrypt, encrypt, x25519


class VaultError(RuntimeError):
    pass


def identity(name):
    try:
        return x25519.Identity.from_str(os.environ[name].strip())
    except Exception:
        raise VaultError("Missing or invalid vault identity") from None


def seal(data, recipient):
    try:
        return encrypt(data, [x25519.Recipient.from_str(str(recipient).strip())])
    except Exception:
        raise VaultError("Cannot encrypt vault data") from None


def open_bytes(data, key):
    try:
        return decrypt(data, [key])
    except Exception:
        raise VaultError("Vault authentication failed") from None


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf8")


def jsonl(rows):
    return b"".join(json_bytes(row) + b"\n" for row in rows)


def current(events):
    latest = {}
    for entry in sorted(events, key=lambda e: (e["created_at"], e["comment_id"])):
        latest[entry["reviewer_id"], entry["paper_key"]] = entry
    return latest


def active(events):
    return [e for _, e in sorted(current(events).items()) if e["action"] in {"approve", "reject"}]


class FeedbackStore:
    def __init__(self, root, *, migrating=False):
        self.key = identity("FEEDBACK_PRIVATE_KEY")
        self.folder = Path(root) / "feedback"
        self.archive = self.folder / "encrypted"
        self.export = self.folder / "current.jsonl.age"
        self.legacy = [self.folder / name for name in ("events.jsonl", "current.jsonl")]
        if any(p.is_symlink() for p in (self.folder, self.archive, self.export, *self.legacy)):
            raise VaultError("Unsafe feedback path")
        if not migrating and any(p.exists() for p in self.legacy):
            raise VaultError("Migrate the legacy feedback store before use")

    def read(self):
        events = []
        if self.archive.is_dir():
            for path in sorted(self.archive.iterdir()):
                if path.is_symlink() or not re.fullmatch(r"[0-9]+\.json\.age", path.name):
                    raise VaultError("Unexpected feedback file")
                batch = json.loads(open_bytes(path.read_bytes(), self.key))
                if not batch or any(f"{e['comment_id']}.json.age" != path.name for e in batch):
                    raise VaultError("Invalid feedback batch")
                events.extend(batch)
        if self.export.exists():
            if open_bytes(self.export.read_bytes(), self.key) != jsonl(active(events)):
                raise VaultError("Feedback archive and current export differ")
        elif events:
            raise VaultError("Missing encrypted current export")
        return events

    def append(self, events, additions):
        # The caller stages the entire change in one Git commit. Only ciphertext touches disk.
        groups = {}
        for e in additions:
            cid = str(e["comment_id"])
            if not re.fullmatch("[0-9]+", cid):
                raise VaultError("Invalid event ID")
            groups.setdefault(cid, []).append(e)
        recipient = self.key.to_public()
        export = seal(jsonl(active(events + additions)), recipient)
        encrypted = {cid: seal(json_bytes(batch), recipient) for cid, batch in groups.items()}
        self.archive.mkdir(parents=True, exist_ok=True)
        for cid, blob in encrypted.items():
            with (self.archive / f"{cid}.json.age").open("xb") as stream:
                stream.write(blob)
        self.export.write_bytes(export)

    def migrate(self):
        history, previous = self.legacy
        if not history.exists() and not previous.exists():
            self.read()
            return
        if not history.is_file() or self.archive.exists() or self.export.exists():
            raise VaultError("Refusing an incomplete or mixed migration")
        events = [json.loads(row) for row in history.read_bytes().splitlines() if row.strip()]
        if previous.exists():
            prior = [json.loads(row) for row in previous.read_bytes().splitlines() if row.strip()]
            if prior != active(events):
                raise VaultError("Legacy export does not match history")
        self.append([], events)
        if sorted(self.read(), key=json_bytes) != sorted(events, key=json_bytes):
            raise VaultError("Migration verification failed")
        for path in self.legacy:
            path.unlink(missing_ok=True)
