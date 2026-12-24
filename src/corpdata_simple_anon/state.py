from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import AbstractContextManager
from pathlib import Path

from .entities import EMAIL_RE, PLACEHOLDERS, AnonError, Mention, canonical_value, normalize, person_seed
from .name_forms import full_name_forms
from .redactions import SecretIndex

_SHARED_MAILBOXES = {
    "admin", "administrator", "billing", "contact", "contacts", "hello", "help", "hr", "info",
    "mail", "marketing", "noreply", "no-reply", "office", "reception", "sales", "support", "team",
}


def read_tenant(path: Path) -> tuple[str, int]:
    text = path.read_text(encoding="utf-8")
    salt = re.findall(r"^salt:\s*['\"]?([0-9a-fA-F]{64})['\"]?\s*(?:#.*)?$", text, re.M)
    versions = re.findall(r"^mint_version:\s*['\"]?([12])['\"]?\s*(?:#.*)?$", text, re.M)
    if len(salt) != 1 or len(versions) > 1 or ("mint_version:" in text and not versions):
        raise AnonError("tenant.yaml must contain salt (64 hex characters) and mint_version (1 or 2)")
    return salt[0].lower(), int(versions[0]) if versions else 1


class State(AbstractContextManager):
    def __init__(self, directory: Path, tenant: Path | None = None):
        if directory.is_symlink():
            raise AnonError("State directory must not be a symbolic link")
        self.directory = directory.resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        self.lock_path = self.directory / "run.lock"
        self.db = None
        self.lock_fd = None
        self.identity_issues = []
        self.ambiguous_seen = set()
        self.skipped_uncertain = {}
        self._alias_index = None
        self.project_keys = set()
        self.secrets = SecretIndex()
        try:
            self.lock_fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(self.lock_fd, str(os.getpid()).encode("ascii"))
        except FileExistsError:
            raise AnonError(
                "State is in use by another run. After a crash, remove run.lock from the --state directory"
            ) from None
        try:
            dbpath = self.directory / "mapping.sqlite3"
            if dbpath.is_symlink():
                raise AnonError("State database must not be a symbolic link")
            fd = os.open(dbpath, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            os.chmod(dbpath, 0o600)
            self.db = sqlite3.connect(dbpath)
            self.db.execute("PRAGMA cache_size=-4096")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS entities (
                    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, canonical TEXT NOT NULL,
                    seed TEXT NOT NULL, token TEXT NOT NULL UNIQUE, public_id TEXT NOT NULL UNIQUE,
                    merged_into INTEGER, published INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(kind, canonical));
                CREATE TABLE IF NOT EXISTS aliases (
                    kind TEXT NOT NULL, norm TEXT NOT NULL, raw TEXT NOT NULL,
                    entity_id INTEGER NOT NULL DEFAULT 0, token TEXT NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(kind, norm, entity_id));
                CREATE INDEX IF NOT EXISTS alias_by_norm ON aliases(norm,kind);
                CREATE INDEX IF NOT EXISTS alias_lookup ON aliases(kind, norm);
                CREATE TABLE IF NOT EXISTS accounts (
                    scope TEXT NOT NULL, source_id TEXT NOT NULL, source TEXT NOT NULL,
                    entity_id INTEGER NOT NULL, profile_id TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(scope, source_id));
                CREATE TABLE IF NOT EXISTS account_emails (
                    scope TEXT NOT NULL, profile_id TEXT NOT NULL, email TEXT NOT NULL,
                    PRIMARY KEY(scope, profile_id, email));
                CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS output_paths (original TEXT PRIMARY KEY, replacement TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS accounts_by_entity ON accounts(entity_id);
                CREATE INDEX IF NOT EXISTS aliases_by_entity ON aliases(entity_id);
                CREATE INDEX IF NOT EXISTS account_email_lookup ON account_emails(email,scope,profile_id);
            """)
            if "verified" not in {row[1] for row in self.db.execute("PRAGMA table_info(aliases)")}:


                self.db.execute("ALTER TABLE aliases ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
            if "profile_id" not in {row[1] for row in self.db.execute("PRAGMA table_info(accounts)")}:
                self.db.execute("ALTER TABLE accounts ADD COLUMN profile_id TEXT NOT NULL DEFAULT ''")
                self.db.execute("UPDATE accounts SET profile_id=source_id")
                self.db.execute(
                    "INSERT OR IGNORE INTO account_emails "
                    "SELECT a.scope,a.profile_id,l.norm FROM accounts a JOIN aliases l "
                    "ON a.entity_id=l.entity_id WHERE l.kind='EMAIL' AND l.entity_id>0"
                )
            row = self.db.execute("SELECT value FROM meta WHERE key='salt'").fetchone()
            self.reused = row is not None
            requested = read_tenant(tenant) if tenant else None
            if row:
                self.salt = bytes.fromhex(row[0])
                self.version = int(
                    self.db.execute("SELECT value FROM meta WHERE key='mint_version'").fetchone()[0]
                )
                if requested and requested != (self.salt.hex(), self.version):
                    raise AnonError(
                        "State and tenant.yaml have different salt or mint_version; choose another --state"
                    )
            else:
                salt, self.version = requested or (os.urandom(32).hex(), 2)
                self.salt = bytes.fromhex(salt)
                self.db.executemany(
                    "INSERT INTO meta VALUES (?,?)",
                    (
                        ("salt", salt),
                        ("mint_version", str(self.version)),
                        ("schema_version", "3"),
                    ),
                )
                self.db.commit()
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version','3')")
        except BaseException:
            self.close()
            raise

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(self.salt).hexdigest()[:16]

    def digest(self, value: str) -> str:
        return hmac.new(self.salt, value.encode("utf-8"), hashlib.sha256).hexdigest()

    def mint(self, prefix: str, seed: str) -> str:
        value = int(hashlib.sha1(self.salt + seed.strip().lower().encode("utf-8")).hexdigest(), 16)
        if prefix == "USER_ID":
            return f"USER_ID_{value % 10**11 + 9 * 10**11}"
        if prefix == "PERSON_NAME" and self.version == 1:
            return f"PERSON_NAME_{value % 900 + 1000}00"
        if self.version == 2:
            return f"{prefix}_{value % 9_000_000 + 1_000_000}"
        modulus = 40_000 if prefix in {"DOC_ID", "RESOURCE", "RECORD_ID"} else 9000
        return f"{prefix}_{value % modulus + 1000}"

    def root(self, entity_id: int) -> int:
        while True:
            row = self.db.execute("SELECT merged_into FROM entities WHERE id=?", (entity_id,)).fetchone()
            if row is None:
                raise AnonError("Broken reference in the entity registry")
            if row[0] is None:
                return entity_id
            entity_id = row[0]

    def entity(self, entity_id: int) -> dict:
        row = self.db.execute(
            "SELECT id,kind,canonical,seed,token,public_id FROM entities WHERE id=?", (self.root(entity_id),)
        ).fetchone()
        return dict(zip(("id", "kind", "canonical", "seed", "token", "public_id"), row))

    def _unique(self, prefix: str, seed: str, canonical: str, column: str) -> str:
        for attempt in range(10_000):
            token = self.mint(prefix, seed if not attempt else f"{seed}\x1f{canonical}\x1f{attempt}")
            if not self.db.execute(f"SELECT 1 FROM entities WHERE {column}=?", (token,)).fetchone():
                return token
        raise AnonError("Token range exhausted; use mint_version: 2")

    def ensure(self, kind: str, canonical: str, seed: str | None = None) -> int:
        canonical = canonical_value(kind, canonical)
        row = self.db.execute(
            "SELECT id FROM entities WHERE kind=? AND canonical=?", (kind, canonical)
        ).fetchone()
        if row:
            return self.root(row[0])
        seed = seed or (person_seed(canonical) if kind == "PERSON" else canonical)
        prefix = {"PERSON": "PERSON_NAME", "NUMBER": "DOC_ID"}.get(kind, kind)
        token = self._unique(prefix, seed, canonical, "token")
        public_id = self._unique("USER_ID", kind + ":" + canonical, canonical, "public_id")
        cursor = self.db.execute(
            "INSERT INTO entities(kind,canonical,seed,token,public_id) VALUES (?,?,?,?,?)",
            (kind, canonical, seed, token, public_id),
        )
        return cursor.lastrowid

    def add_alias(self, kind: str, raw: str, token: str, entity_id: int = 0, *, verified=True):
        if raw.strip():
            if self._alias_index is not None:
                self._index_alias(normalize(raw))
            if not verified and self.db.execute(
                "SELECT 1 FROM aliases WHERE kind=? AND norm=? AND entity_id=? AND verified=1",
                (kind, normalize(raw), entity_id),
            ).fetchone():
                return
            if verified:
                self.skipped_uncertain.pop((kind, normalize(raw), "unverified_legacy_alias"), None)
            self.db.execute(
                "INSERT OR REPLACE INTO aliases(kind,norm,raw,entity_id,token,verified) VALUES (?,?,?,?,?,?)",
                (kind, normalize(raw), raw, entity_id, token, int(verified)),
            )

    def person_candidates(self, value: str) -> set[int]:
        return {
            self.root(r[0])
            for r in self.db.execute(
                "SELECT DISTINCT entity_id FROM aliases "
                "WHERE kind='PERSON' AND norm=? AND entity_id>0 AND verified=1",
                (normalize(value),),
            )
        }

    def find_person(self, value: str) -> int | None:
        ids = self.person_candidates(value)
        return next(iter(ids)) if len(ids) == 1 else None

    def record_uncertain(self, kind: str, raw: str, reason: str):
        self.skipped_uncertain[(kind, normalize(raw), reason)] = {
            "kind": kind, "text": raw, "reason": reason,
        }
        if reason == "ambiguous_person_alias":
            self.ambiguous_seen.add(normalize(raw))

    def uncertainty_counts(self) -> dict:
        return dict(Counter(row["reason"] for row in self.skipped_uncertain.values()))

    def learn(self, mention: Mention, seed: str | None = None) -> str:
        kind, raw, canonical = mention.kind, mention.text, mention.canonical
        if mention.uncertain:
            self.record_uncertain(kind, raw, mention.uncertainty_reason or "model_uncertainty")
            return raw
        entity_id = None
        if kind == "PERSON":
            candidates = self.person_candidates(raw) | self.person_candidates(canonical)
            if len(candidates) > 1:
                self.record_uncertain(kind, raw, "ambiguous_person_alias")
                return raw
            entity_id = next(iter(candidates), None)
        if kind in PLACEHOLDERS:
            token = PLACEHOLDERS[kind]
            self.add_alias(kind, raw, token)

            self.add_alias(kind, canonical_value(kind, canonical), token)
            return token
        entity_id = entity_id or self.ensure(kind, canonical, seed)
        if seed and kind == "PERSON":
            current = self.entity(entity_id)
            if current["seed"] != seed:
                published = self.db.execute(
                    "SELECT published FROM entities WHERE id=?", (entity_id,)
                ).fetchone()[0]
                if published:
                    raise AnonError("Cannot change the seed of a published entity; check --aliases")
                proposed = self.mint("PERSON_NAME", seed)
                collision = self.db.execute(
                    "SELECT id FROM entities WHERE token=? AND id<>?", (proposed, entity_id)
                ).fetchone()
                if collision:
                    raise AnonError("Explicit --aliases seed causes a token collision")
                self.db.execute("UPDATE entities SET seed=?,token=? WHERE id=?", (seed, proposed, entity_id))
                self.db.execute(
                    "UPDATE aliases SET token=? WHERE kind='PERSON' AND entity_id=?", (proposed, entity_id)
                )
        token = self.entity(entity_id)["token"]
        self.add_alias(kind, raw, token, entity_id)
        self.add_alias(kind, canonical, token, entity_id)
        return token

    def merge(self, first: int, second: int) -> int:
        first, second = self.root(first), self.root(second)
        if first == second:
            return first
        first, second = sorted((first, second))
        winner = self.entity(first)
        for kind, norm, raw, token, verified in self.db.execute(
            "SELECT kind,norm,raw,token,verified FROM aliases WHERE entity_id=?", (second,)
        ).fetchall():
            self.add_alias(
                kind, raw, winner["token"] if kind == "PERSON" else token, first, verified=bool(verified)
            )
        self.db.execute("DELETE FROM aliases WHERE entity_id=?", (second,))
        self.db.execute("UPDATE accounts SET entity_id=? WHERE entity_id=?", (first, second))
        self.db.execute("UPDATE entities SET merged_into=? WHERE id=?", (first, second))
        return first

    def observe_user(
        self, source: str, scope: str, source_id: str, name="", email="", handle="", *, profile_id=""
    ) -> int:
        profile_id = profile_id or source_id
        account = self.db.execute(
            "SELECT entity_id FROM accounts WHERE scope=? AND source_id=?", (scope, source_id)
        ).fetchone()
        profile = self.db.execute(
            "SELECT entity_id FROM accounts WHERE scope=? AND source_id=?", (scope, profile_id)
        ).fetchone()
        entity_id = self.root(account[0]) if account else None
        if profile:
            entity_id = self.merge(entity_id, profile[0]) if entity_id else self.root(profile[0])
        if not entity_id:
            identity = "account:" + scope + ":" + profile_id
            entity_id = self.ensure("PERSON", identity, person_seed(name) if name else identity)
        entity = self.entity(entity_id)
        self.db.execute(
            "INSERT OR REPLACE INTO accounts(scope,source_id,source,entity_id,profile_id) VALUES (?,?,?,?,?)",
            (scope, source_id, source, entity_id, profile_id),
        )
        if name:
            self.add_alias("PERSON", name, entity["token"], entity_id)
            for variant in sorted(full_name_forms(name)):
                self.add_alias("PERSON", variant, entity["token"], entity_id)
        if email:
            self.add_alias("EMAIL", email, PLACEHOLDERS["EMAIL"], entity_id)
            self.db.execute(
                "INSERT OR IGNORE INTO account_emails VALUES (?,?,?)", (scope, profile_id, normalize(email))
            )
        if handle:
            self.observe_handle(handle, entity_id)
        return entity_id

    def observe_handle(self, handle: str, entity_id: int) -> str:
        token = self.mint("HANDLE", normalize(handle).lstrip("@"))
        self.add_alias("HANDLE", handle, token, entity_id)
        self.add_alias("HANDLE", "@" + handle.lstrip("@"), token, entity_id)
        return token

    def resolve_users(self) -> dict:
        self.identity_issues = []
        linked = 0
        related = {}
        for (email,) in self.db.execute("SELECT DISTINCT email FROM account_emails ORDER BY email"):
            claims = self.db.execute(
                "SELECT DISTINCT c.scope,c.profile_id,a.source,a.entity_id FROM account_emails c "
                "JOIN accounts a ON a.scope=c.scope AND a.source_id=c.profile_id "
                "WHERE c.email=? ORDER BY c.scope,c.profile_id", (email,)
            ).fetchall()
            scopes = {}
            for scope, profile_id, _, _ in claims:
                scopes.setdefault(scope, set()).add(profile_id)
            local = email.partition("@")[0].partition("+")[0]
            reason = (
                "invalid_email" if not EMAIL_RE.fullmatch(email) or "*" in email else
                "shared_mailbox" if local in _SHARED_MAILBOXES else
                "email_claimed_by_multiple_accounts" if any(len(ids) > 1 for ids in scopes.values()) else ""
            )
            if reason:
                self.identity_issues.append({
                    "reason": reason, "email": email,
                    "accounts": [{"scope": s, "profile_id": p, "source": src} for s, p, src, _ in claims],
                })
                continue
            roots = sorted({self.root(row[3]) for row in claims})
            if len(roots) > 1:
                for root in roots:
                    related.setdefault(root, set()).update(roots)
        remaining = set(related)
        while remaining:
            members, pending = set(), [min(remaining)]
            while pending:
                current = pending.pop()
                if current not in members:
                    members.add(current)
                    pending.extend(related[current] - members)
            remaining.difference_update(members)
            accounts, scopes = [], {}
            for root in sorted(members):
                for scope, profile_id, source in self.db.execute(
                    "SELECT DISTINCT scope,profile_id,source FROM accounts WHERE entity_id=?", (root,)
                ):
                    accounts.append({"scope": scope, "profile_id": profile_id, "source": source})
                    scopes.setdefault(scope, set()).add(root)
            if any(len(roots) > 1 for roots in scopes.values()):
                self.identity_issues.append({"reason": "conflicting_source_accounts", "accounts": accounts})
                continue
            winner, *others = sorted(members)
            for other in others:
                winner = self.merge(winner, other)
                linked += 1
        self.db.commit()
        return {"linked_by_email": linked, "issues": len(self.identity_issues)}

    def mapping_summary(self) -> dict:
        people = self.db.execute(
            "SELECT count(*) FROM entities e WHERE kind='PERSON' AND merged_into IS NULL "
            "AND (EXISTS (SELECT 1 FROM accounts a WHERE a.entity_id=e.id) "
            "OR EXISTS (SELECT 1 FROM aliases l WHERE l.entity_id=e.id AND l.verified=1))"
        ).fetchone()[0]
        sources = [row[0] for row in self.db.execute("SELECT DISTINCT source FROM accounts ORDER BY source")]
        return {"people": people, "sources": sources}

    def account(self, scope: str, source_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT entity_id FROM accounts WHERE scope=? AND source_id=?", (scope, source_id)
        ).fetchone()
        return self.entity(row[0]) if row else None

    def _index_alias(self, norm):
        word = max(re.findall(r"\w+", norm), key=len, default="")
        self._alias_index.setdefault(word, set()).add(norm)

    def matching_aliases(self, text: str):
        # Whole-word matches must include the longest word. Resolve the token in
        # SQLite, not in this index: merges and ambiguities can change mid-run.
        if self._alias_index is None:
            self._alias_index = {}
            for (norm,) in self.db.execute("SELECT DISTINCT norm FROM aliases"):
                self._index_alias(norm)
        value = normalize(text)
        candidates = set(self._alias_index.get("", ()))
        for match in re.finditer(r"\w+", value):
            candidates.update(self._alias_index.get(match[0], ()))
        for norm in sorted((n for n in candidates if n in value), key=lambda n: (-len(n), n)):
            for kind, token, count in self.db.execute(
                "SELECT kind,MIN(CASE WHEN verified=1 THEN token END),"
                "count(DISTINCT CASE WHEN verified=1 THEN token END) "
                "FROM aliases WHERE norm=? GROUP BY kind", (norm,),
            ):
                reason = ""
                if not count:
                    reason = "unverified_legacy_alias"
                if count > 1:
                    reason = "ambiguous_person_alias" if kind == "PERSON" else "conflicting_alias"
                yield kind, norm, token, reason

    def ambiguous_count(self):
        return len(self.ambiguous_seen)

    def reset_paths(self):
        self.db.execute("DELETE FROM output_paths")

    def add_path(self, original: str, replacement: str):
        self.db.execute("INSERT OR REPLACE INTO output_paths VALUES (?,?)", (original, replacement))

    def mapped_path(self, value: str) -> str | None:
        row = self.db.execute("SELECT replacement FROM output_paths WHERE original=?", (value,)).fetchone()
        return row[0] if row else None

    def cached(self, key: str):
        row = self.db.execute("SELECT payload FROM cache WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def cache(self, key: str, payload: dict):
        self.db.execute(
            "INSERT OR REPLACE INTO cache VALUES (?,?)", (key, json.dumps(payload, ensure_ascii=False))
        )
        self.db.commit()

    def export_public(self, path: Path):
        with path.open("w", encoding="utf-8") as out:
            for entity_id, token, public_id in self.db.execute(
                "SELECT id,token,public_id FROM entities e WHERE kind='PERSON' AND merged_into IS NULL "
                "AND (EXISTS (SELECT 1 FROM accounts a WHERE a.entity_id=e.id) "
                "OR EXISTS (SELECT 1 FROM aliases l WHERE l.entity_id=e.id AND l.verified=1)) "
                "ORDER BY public_id"
            ):
                accounts = sorted(
                    {
                        r[0]
                        for r in self.db.execute(
                            "SELECT source FROM accounts WHERE entity_id=?", (entity_id,)
                        )
                    }
                )
                handles = sorted(
                    {
                        r[0]
                        for r in self.db.execute(
                            "SELECT token FROM aliases WHERE kind='HANDLE' AND entity_id=? AND verified=1", (entity_id,)
                        )
                    }
                )
                contact_kinds = sorted(
                    {
                        r[0]
                        for r in self.db.execute(
                            "SELECT kind FROM aliases WHERE entity_id=? AND kind IN ('EMAIL','PHONE') AND verified=1",
                            (entity_id,),
                        )
                    }
                )
                previous = list(
                    self.db.execute(
                        "WITH RECURSIVE previous(id) AS (SELECT id FROM entities WHERE merged_into=? "
                        "UNION ALL SELECT e.id FROM entities e JOIN previous p ON e.merged_into=p.id) "
                        "SELECT public_id,token FROM entities WHERE id IN (SELECT id FROM previous) ORDER BY public_id",
                        (entity_id,),
                    )
                )
                json.dump(
                    {
                        "entity_id": public_id,
                        "person_name": token,
                        "sources": accounts,
                        "handles": handles,
                        "contacts": {k.lower(): PLACEHOLDERS[k] for k in contact_kinds},
                        "previous_entity_ids": [row[0] for row in previous],
                        "previous_person_names": [row[1] for row in previous],
                    },
                    out,
                    ensure_ascii=False,
                )
                out.write("\n")

    def mark_published(self):
        self.db.execute("UPDATE entities SET published=1 WHERE merged_into IS NULL")
        self.db.commit()

    def snapshot(self, path: Path):
        self.db.commit()
        with sqlite3.connect(path) as destination:
            self.db.backup(destination)
        os.chmod(path, 0o600)

    def close(self):
        if self.db is not None:
            self.db.commit()
            self.db.close()
            self.db = None
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None
            self.lock_path.unlink(missing_ok=True)

    def __exit__(self, *exc):
        self.close()
