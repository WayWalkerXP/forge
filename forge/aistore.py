"""What the model was asked, what it proposed, and what you did about it.

Four things live in this database and they have four different lifetimes:

*   **the configuration** - one row, because forge talks to one endpoint;
*   **prompt revisions** - append-only, because an evaluation is only
    interpretable next to the prompt that produced it;
*   **evaluations** - one per audiobook per processing run, including the ones
    that failed and the ones that proposed nothing;
*   **proposals** - one per field the model wanted to change, kept after they
    are rejected.

Nothing here writes a tag.  A proposal is a row with a review disposition on
it, and the only thing that turns one into a tag is the user accepting it, at
which point the ordinary tag-writing path does the work.  That separation is
the whole design: "AI proposes, forge validates, the user authorises" is only
true if the model's output cannot reach a file on its own.

Rejected proposals are kept deliberately.  The next time the prompt changes,
the interesting question is "what did it get wrong before?", and the answer is
only in this table if nothing deleted it.

Its own database file, like the author registry and the phrase list.  These are
the newest tables forge has and the ones most likely to need another migration;
the change log must never be at risk from one.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION = 1

#: The name the API key is stored under in :mod:`forge.secrets`.  A *reference*
#: is what goes in the database; the key itself never does.
CREDENTIAL_REF = "ai_api_key"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_info (
    version INTEGER NOT NULL
);

-- One endpoint, one row.  The id is pinned to 1 so that a second row cannot
-- appear and leave two configurations to choose between.
CREATE TABLE IF NOT EXISTS ai_config (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    enabled          INTEGER NOT NULL DEFAULT 0,
    base_url         TEXT    NOT NULL DEFAULT '',
    model            TEXT    NOT NULL DEFAULT '',
    credential_ref   TEXT,
    active_prompt_id INTEGER REFERENCES prompt_revision (id),
    updated_at       TEXT    NOT NULL
);

-- Append-only.  An evaluation points at the revision it used, and that text
-- has to still say what it said then.
CREATE TABLE IF NOT EXISTS prompt_revision (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    purpose    TEXT    NOT NULL,
    revision   INTEGER NOT NULL,
    text       TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    UNIQUE (purpose, revision)
);

-- One row per invocation of the cleaner, however many books it covered.  The
-- model, endpoint and prompt are captured here at the start so that changing
-- the settings half way through cannot make one run mean two things.
CREATE TABLE IF NOT EXISTS ai_run (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at         TEXT    NOT NULL,
    finished_at        TEXT,
    status             TEXT    NOT NULL DEFAULT 'running',
    model              TEXT    NOT NULL,
    endpoint           TEXT    NOT NULL,
    prompt_revision_id INTEGER NOT NULL REFERENCES prompt_revision (id),
    book_count         INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ai_evaluation (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id             INTEGER NOT NULL REFERENCES ai_run (id),
    book_key           TEXT    NOT NULL,
    book_path          TEXT    NOT NULL,
    display_name       TEXT    NOT NULL DEFAULT '',
    prompt_revision_id INTEGER NOT NULL REFERENCES prompt_revision (id),
    model              TEXT    NOT NULL,
    endpoint           TEXT    NOT NULL,
    created_at         TEXT    NOT NULL,
    status             TEXT    NOT NULL,
    input_json         TEXT    NOT NULL DEFAULT '{}',
    error              TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_eval_book ON ai_evaluation (book_key);
CREATE INDEX IF NOT EXISTS idx_ai_eval_run  ON ai_evaluation (run_id);

CREATE TABLE IF NOT EXISTS ai_proposal (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    evaluation_id  INTEGER NOT NULL REFERENCES ai_evaluation (id) ON DELETE CASCADE,
    field          TEXT    NOT NULL,
    original_value TEXT,
    proposed_value TEXT,
    accepted_value TEXT,
    disposition    TEXT    NOT NULL DEFAULT 'pending',
    note           TEXT,
    reviewed_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_proposal_eval ON ai_proposal (evaluation_id);
CREATE INDEX IF NOT EXISTS idx_ai_proposal_disp ON ai_proposal (disposition);
"""


class EvaluationStatus(StrEnum):
    """How one audiobook's evaluation turned out."""

    #: The model answered, the answer validated, and something was proposed.
    PROPOSED = "proposed"
    #: The model answered and proposed nothing: the metadata is already clean.
    NO_CHANGES = "no-changes"
    #: The request failed, or the answer did not validate.
    FAILED = "failed"
    #: The queue was cancelled before this book was sent.
    CANCELLED = "cancelled"


class ReviewStatus(StrEnum):
    """What became of one proposed field change."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    #: Accepted after the user edited the proposed value by hand.
    MODIFIED = "modified"
    REJECTED = "rejected"
    #: The metadata changed after the evaluation, so the proposal no longer
    #: describes the file it was made against.
    STALE = "stale"
    #: A later evaluation of the same book proposed something for this field.
    SUPERSEDED = "superseded"
    #: Would not survive forge's own validation - a blank author, say.
    INVALID = "invalid"


#: The statuses that still want a decision from the user.
OPEN_STATUSES = (ReviewStatus.PENDING, ReviewStatus.STALE, ReviewStatus.INVALID)


@dataclass(frozen=True)
class AiConfig:
    """The AI settings, as stored.  Never holds the API key."""

    enabled: bool = False
    base_url: str = ""
    model: str = ""
    credential_ref: str | None = None
    active_prompt_id: int | None = None

    @property
    def configured(self) -> bool:
        """True when there is somewhere to send a request and a model to name."""

        return bool(self.base_url.strip() and self.model.strip())

    @property
    def usable(self) -> bool:
        return self.enabled and self.configured


@dataclass(frozen=True)
class PromptRevision:
    """One immutable version of a user-editable prompt."""

    id: int
    purpose: str
    revision: int
    text: str
    created_at: str

    def label(self) -> str:
        """How a revision is named on screen and in the audit trail."""

        return f"{self.purpose} r{self.revision}"


@dataclass(frozen=True)
class Proposal:
    """One field the model proposed changing."""

    id: int
    evaluation_id: int
    field: str
    original_value: str | None
    proposed_value: str | None
    accepted_value: str | None = None
    disposition: ReviewStatus = ReviewStatus.PENDING
    note: str | None = None
    reviewed_at: str | None = None

    @property
    def open(self) -> bool:
        return self.disposition in OPEN_STATUSES

    @property
    def clears_the_field(self) -> bool:
        """True when the proposal is "this field should be empty"."""

        return not (self.proposed_value or "").strip()


@dataclass(frozen=True)
class Evaluation:
    """One audiobook, as sent to one model under one prompt revision."""

    id: int
    run_id: int
    book_key: str
    book_path: str
    display_name: str
    prompt_revision_id: int
    model: str
    endpoint: str
    created_at: str
    status: EvaluationStatus
    error: str | None = None
    proposals: tuple[Proposal, ...] = ()

    @property
    def open_proposals(self) -> tuple[Proposal, ...]:
        return tuple(p for p in self.proposals if p.open)


@dataclass
class PendingReview:
    """An evaluation with work still to do, and the book it belongs to."""

    evaluation: Evaluation
    prompt_label: str = ""
    #: Filled in by the interface from the current scan, when the book is
    #: still there.  A pending review for a book that has since been converted
    #: and shelved is kept, and reported, rather than quietly applied.
    book: Any = None
    fields: list[Proposal] = field(default_factory=list)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AiStore:
    """The AI configuration, prompts and audit trail for one install."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(str(self.db_path), isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    # ------------------------------------------------------------ lifecycle #

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "AiStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _migrate(self) -> None:
        self._connection.executescript(_SCHEMA)
        row = self._connection.execute("SELECT version FROM schema_info").fetchone()
        if row is None:
            self._connection.execute(
                "INSERT INTO schema_info (version) VALUES (?)", (SCHEMA_VERSION,)
            )
        elif row["version"] != SCHEMA_VERSION:
            # Said rather than acted on: an older build reading a newer
            # database should complain, not migrate backwards.
            LOGGER.warning(
                "the AI database is schema version %s, this build expects %s",
                row["version"],
                SCHEMA_VERSION,
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run several writes atomically.

        Used for the two writes that must not come apart: an evaluation and its
        proposals, and a proposal's disposition beside the tag write it
        authorised.
        """

        self._connection.execute("BEGIN")
        try:
            yield self._connection
        except Exception:
            self._connection.execute("ROLLBACK")
            raise
        else:
            self._connection.execute("COMMIT")

    # --------------------------------------------------------- the settings #

    def config(self) -> AiConfig:
        row = self._connection.execute(
            "SELECT enabled, base_url, model, credential_ref, active_prompt_id "
            "FROM ai_config WHERE id = 1"
        ).fetchone()
        if row is None:
            return AiConfig()
        return AiConfig(
            enabled=bool(row["enabled"]),
            base_url=row["base_url"] or "",
            model=row["model"] or "",
            credential_ref=row["credential_ref"],
            active_prompt_id=row["active_prompt_id"],
        )

    def save_config(
        self,
        *,
        enabled: bool | None = None,
        base_url: str | None = None,
        model: str | None = None,
        credential_ref: str | None = None,
        clear_credential_ref: bool = False,
        active_prompt_id: int | None = None,
    ) -> AiConfig:
        """Update the settings, leaving anything not named alone.

        Disabling AI changes one column.  Everything else - the endpoint, the
        model, the credential reference, the active prompt - survives, so
        switching the feature off and on again does not mean configuring it
        twice.
        """

        current = self.config()
        new = AiConfig(
            enabled=current.enabled if enabled is None else bool(enabled),
            base_url=current.base_url if base_url is None else base_url.strip(),
            model=current.model if model is None else model.strip(),
            credential_ref=(
                None
                if clear_credential_ref
                else (current.credential_ref if credential_ref is None else credential_ref)
            ),
            active_prompt_id=(
                current.active_prompt_id if active_prompt_id is None else active_prompt_id
            ),
        )
        self._connection.execute(
            "INSERT INTO ai_config "
            "(id, enabled, base_url, model, credential_ref, active_prompt_id, updated_at) "
            "VALUES (1, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET "
            "enabled = excluded.enabled, base_url = excluded.base_url, "
            "model = excluded.model, credential_ref = excluded.credential_ref, "
            "active_prompt_id = excluded.active_prompt_id, updated_at = excluded.updated_at",
            (
                int(new.enabled),
                new.base_url,
                new.model,
                new.credential_ref,
                new.active_prompt_id,
                _now(),
            ),
        )
        return new

    # ---------------------------------------------------------- the prompts #

    def _as_revision(self, row: sqlite3.Row | None) -> PromptRevision | None:
        if row is None:
            return None
        return PromptRevision(
            id=row["id"],
            purpose=row["purpose"],
            revision=row["revision"],
            text=row["text"],
            created_at=row["created_at"],
        )

    def prompt(self, revision_id: int) -> PromptRevision | None:
        return self._as_revision(
            self._connection.execute(
                "SELECT * FROM prompt_revision WHERE id = ?", (revision_id,)
            ).fetchone()
        )

    def latest_prompt(self, purpose: str) -> PromptRevision | None:
        return self._as_revision(
            self._connection.execute(
                "SELECT * FROM prompt_revision WHERE purpose = ? "
                "ORDER BY revision DESC LIMIT 1",
                (purpose,),
            ).fetchone()
        )

    def prompt_history(self, purpose: str) -> list[PromptRevision]:
        """Every revision, newest first.  For the audit trail, not for a UI."""

        rows = self._connection.execute(
            "SELECT * FROM prompt_revision WHERE purpose = ? ORDER BY revision DESC",
            (purpose,),
        ).fetchall()
        return [rev for rev in (self._as_revision(row) for row in rows) if rev is not None]

    def active_prompt(self, purpose: str, default_text: str) -> PromptRevision:
        """The revision in use, creating revision 1 from *default_text* if none.

        The default prompt ships with forge rather than living in the database,
        so an install that has never opened the settings screen still has a
        prompt - and the first revision is recorded the moment it is used, so
        an evaluation can point at it.
        """

        config = self.config()
        if config.active_prompt_id is not None:
            revision = self.prompt(config.active_prompt_id)
            if revision is not None and revision.purpose == purpose:
                return revision
            LOGGER.warning(
                "the active prompt revision %s is missing; falling back to the latest",
                config.active_prompt_id,
            )

        latest = self.latest_prompt(purpose)
        if latest is None:
            latest = self.add_prompt(purpose, default_text)
        if config.active_prompt_id != latest.id:
            self.save_config(active_prompt_id=latest.id)
        return latest

    def add_prompt(self, purpose: str, text: str) -> PromptRevision:
        """Append a revision unconditionally.  See :meth:`save_prompt`.

        Trailing whitespace is stripped on the way in, here and in
        :meth:`save_prompt`, so that the shipped default and the same default
        typed back into the editor are one text rather than two revisions that
        differ by a newline.
        """

        text = (text or "").rstrip()
        row = self._connection.execute(
            "SELECT COALESCE(MAX(revision), 0) AS n FROM prompt_revision WHERE purpose = ?",
            (purpose,),
        ).fetchone()
        revision = int(row["n"]) + 1
        cursor = self._connection.execute(
            "INSERT INTO prompt_revision (purpose, revision, text, created_at) "
            "VALUES (?, ?, ?, ?)",
            (purpose, revision, text, _now()),
        )
        created = self.prompt(int(cursor.lastrowid or 0))
        assert created is not None
        LOGGER.info("recorded prompt revision %s", created.label())
        return created

    def save_prompt(self, purpose: str, text: str, default_text: str) -> tuple[PromptRevision, bool]:
        """Make *text* the active prompt.  Returns (revision, created).

        Saving the prompt unchanged must not create a revision: the settings
        screen saves everything together, so pressing save after editing the
        endpoint would otherwise mint a new prompt revision that is identical
        to the last one and make the audit trail unreadable.

        Compared after stripping trailing whitespace only.  Leading indentation
        inside a prompt is part of the prompt.
        """

        text = (text or "").rstrip()
        if not text.strip():
            raise ValueError("a prompt needs some text in it")

        active = self.active_prompt(purpose, default_text)
        if active.text.rstrip() == text:
            return active, False
        created = self.add_prompt(purpose, text)
        self.save_config(active_prompt_id=created.id)
        return created, True

    # ------------------------------------------------------------- the runs #

    def start_run(
        self, *, model: str, endpoint: str, prompt_revision_id: int, book_count: int
    ) -> int:
        cursor = self._connection.execute(
            "INSERT INTO ai_run (started_at, status, model, endpoint, "
            "prompt_revision_id, book_count) VALUES (?, 'running', ?, ?, ?, ?)",
            (_now(), model, endpoint, prompt_revision_id, book_count),
        )
        return int(cursor.lastrowid or 0)

    def finish_run(self, run_id: int, status: str) -> None:
        self._connection.execute(
            "UPDATE ai_run SET finished_at = ?, status = ? WHERE id = ?",
            (_now(), status, run_id),
        )

    # ------------------------------------------------------ the evaluations #

    def record_evaluation(
        self,
        *,
        run_id: int,
        book_key: str,
        book_path: str,
        display_name: str,
        prompt_revision_id: int,
        model: str,
        endpoint: str,
        status: EvaluationStatus,
        inputs: Mapping[str, Any] | None = None,
        error: str | None = None,
        proposals: Sequence[tuple[str, str | None, str | None, str | None]] = (),
    ) -> int:
        """Write one evaluation and its proposals in a single transaction.

        *proposals* is ``(field, original, proposed, invalid_reason)``.  A
        proposal with a reason lands as ``invalid`` rather than ``pending``, so
        the review interface can show it, refuse to commit it, and still keep
        it in the audit trail.

        Earlier pending proposals for the same book and field are marked
        ``superseded`` here, in the same transaction: two pending proposals for
        one field are two different answers, and applying both in sequence
        would mean the second quietly undoing the first.
        """

        payload = json.dumps(dict(inputs or {}), ensure_ascii=False, sort_keys=True)
        with self.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO ai_evaluation (run_id, book_key, book_path, display_name, "
                "prompt_revision_id, model, endpoint, created_at, status, input_json, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    book_key,
                    book_path,
                    display_name,
                    prompt_revision_id,
                    model,
                    endpoint,
                    _now(),
                    str(status),
                    payload,
                    error,
                ),
            )
            evaluation_id = int(cursor.lastrowid or 0)

            for name, original, proposed, reason in proposals:
                connection.execute(
                    "UPDATE ai_proposal SET disposition = ?, reviewed_at = ?, "
                    "note = COALESCE(note, ?) "
                    "WHERE field = ? AND disposition IN (?, ?, ?) AND evaluation_id IN "
                    "(SELECT id FROM ai_evaluation WHERE book_key = ? AND id != ?)",
                    (
                        str(ReviewStatus.SUPERSEDED),
                        _now(),
                        f"superseded by evaluation {evaluation_id}",
                        name,
                        str(ReviewStatus.PENDING),
                        str(ReviewStatus.STALE),
                        str(ReviewStatus.INVALID),
                        book_key,
                        evaluation_id,
                    ),
                )
                connection.execute(
                    "INSERT INTO ai_proposal (evaluation_id, field, original_value, "
                    "proposed_value, disposition, note) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        evaluation_id,
                        name,
                        original,
                        proposed,
                        str(ReviewStatus.INVALID if reason else ReviewStatus.PENDING),
                        reason,
                    ),
                )
        return evaluation_id

    def _as_proposal(self, row: sqlite3.Row) -> Proposal:
        return Proposal(
            id=row["id"],
            evaluation_id=row["evaluation_id"],
            field=row["field"],
            original_value=row["original_value"],
            proposed_value=row["proposed_value"],
            accepted_value=row["accepted_value"],
            disposition=ReviewStatus(row["disposition"]),
            note=row["note"],
            reviewed_at=row["reviewed_at"],
        )

    def _as_evaluation(self, row: sqlite3.Row, proposals: Sequence[Proposal]) -> Evaluation:
        return Evaluation(
            id=row["id"],
            run_id=row["run_id"],
            book_key=row["book_key"],
            book_path=row["book_path"],
            display_name=row["display_name"],
            prompt_revision_id=row["prompt_revision_id"],
            model=row["model"],
            endpoint=row["endpoint"],
            created_at=row["created_at"],
            status=EvaluationStatus(row["status"]),
            error=row["error"],
            proposals=tuple(proposals),
        )

    def evaluation(self, evaluation_id: int) -> Evaluation | None:
        row = self._connection.execute(
            "SELECT * FROM ai_evaluation WHERE id = ?", (evaluation_id,)
        ).fetchone()
        if row is None:
            return None
        proposals = [
            self._as_proposal(p)
            for p in self._connection.execute(
                "SELECT * FROM ai_proposal WHERE evaluation_id = ? ORDER BY id",
                (evaluation_id,),
            ).fetchall()
        ]
        return self._as_evaluation(row, proposals)

    def evaluations_for_book(self, book_key: str) -> list[Evaluation]:
        """Every evaluation of one book, newest first.  History, not a queue."""

        rows = self._connection.execute(
            "SELECT id FROM ai_evaluation WHERE book_key = ? ORDER BY id DESC",
            (book_key,),
        ).fetchall()
        found = [self.evaluation(int(row["id"])) for row in rows]
        return [item for item in found if item is not None]

    def pending(self, *, run_id: int | None = None) -> list[Evaluation]:
        """Evaluations with at least one proposal still awaiting a decision.

        Ordered oldest first, so working through the queue goes in the order
        the books were processed rather than in reverse.
        """

        clause = "AND e.run_id = ?" if run_id is not None else ""
        params: tuple[Any, ...] = (
            tuple(str(s) for s in OPEN_STATUSES) + ((run_id,) if run_id is not None else ())
        )
        rows = self._connection.execute(
            "SELECT DISTINCT e.id FROM ai_evaluation e "
            "JOIN ai_proposal p ON p.evaluation_id = e.id "
            f"WHERE p.disposition IN (?, ?, ?) {clause} ORDER BY e.id",
            params,
        ).fetchall()
        found = [self.evaluation(int(row["id"])) for row in rows]
        return [item for item in found if item is not None]

    def pending_count(self) -> tuple[int, int]:
        """(books, proposals) still awaiting a decision.

        Used for the line triage shows at startup: a queue nobody knows about
        is a queue nobody comes back to.
        """

        row = self._connection.execute(
            "SELECT COUNT(DISTINCT e.book_key) AS books, COUNT(*) AS fields "
            "FROM ai_proposal p JOIN ai_evaluation e ON e.id = p.evaluation_id "
            "WHERE p.disposition IN (?, ?, ?)",
            tuple(str(s) for s in OPEN_STATUSES),
        ).fetchone()
        return int(row["books"] or 0), int(row["fields"] or 0)

    # ---------------------------------------------------------- the reviews #

    def resolve(
        self,
        proposal_id: int,
        disposition: ReviewStatus,
        *,
        accepted_value: str | None = None,
        note: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        """Record what the user decided about one proposal.

        *connection* takes the connection of an open transaction, which is how
        an acceptance and the tag write it authorised land together: the caller
        opens the transaction, writes the tag, resolves the proposal, and
        commits.  A tag written with no record of why is exactly the state this
        table exists to prevent.
        """

        target = connection or self._connection
        target.execute(
            "UPDATE ai_proposal SET disposition = ?, accepted_value = ?, "
            "note = COALESCE(?, note), reviewed_at = ? WHERE id = ?",
            (str(disposition), accepted_value, note, _now(), proposal_id),
        )

    def proposal(self, proposal_id: int) -> Proposal | None:
        row = self._connection.execute(
            "SELECT * FROM ai_proposal WHERE id = ?", (proposal_id,)
        ).fetchone()
        return self._as_proposal(row) if row is not None else None

    def proposals_for(self, evaluation_id: int) -> list[Proposal]:
        return [
            self._as_proposal(row)
            for row in self._connection.execute(
                "SELECT * FROM ai_proposal WHERE evaluation_id = ? ORDER BY id",
                (evaluation_id,),
            ).fetchall()
        ]
