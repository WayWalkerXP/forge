"""Running the cleaning queue, and committing what the user accepted.

Two halves, deliberately in one module because they share the invariant that
joins them: a proposal is written to a file only by :func:`apply_proposals`,
and only after the metadata on disk has been checked to still be what the model
was shown.

**The queue** processes one audiobook per request, sequentially, and writes each
evaluation to the database as it finishes.  That ordering is the point of the
whole design:

*   One book per request keeps the context small, stops one book's title
    leaking into another's answer, makes a malformed response cost one book
    instead of twenty, and makes validation a comparison rather than a parse of
    a list.
*   Finishing the queue *before* the review interface opens is what lets a
    local inference server keep a model resident.  Reviewing between requests
    means the server unloads and reloads the model for every book, which on a
    CPU box is most of the wall clock.
*   Persisting as it goes is what makes cancellation cheap: everything already
    answered is already saved, so stopping costs the request in flight and
    nothing else.

**Committing** re-reads the file first.  An evaluation is a photograph of the
metadata at a moment; by the time the user presses accept the book may have
been edited by hand, had an Audible match applied, or been re-evaluated.
Writing the proposal anyway would silently undo whichever of those happened
last, so a proposal whose "original" no longer matches the file is marked stale
and refused.  That check is the same for one field and for a bulk acceptance of
two hundred - the bulk path exists to save keystrokes, not to skip the checks.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import aiclean
from . import tags as tags_mod
from .aiclient import AiClient, AiConfigurationError, AiError, endpoint_label
from .aistore import (
    AiStore,
    CREDENTIAL_REF,
    Evaluation,
    EvaluationStatus,
    Proposal,
    ReviewStatus,
)
from .history import History
from .secrets import CredentialError, CredentialStore

LOGGER = logging.getLogger(__name__)

#: The source recorded in the change log for a tag written from a proposal, so
#: ``forge history`` says where the value came from and ``forge undo`` can put
#: it back.
HISTORY_SOURCE = "ai-clean"


@dataclass(frozen=True)
class RunContext:
    """The configuration one processing run is pinned to.

    Captured once, before the first request.  Changing the model or the prompt
    half way through a run would mean the run's own audit rows disagreed with
    each other about what produced them, so the settings are read once and the
    run carries them.
    """

    base_url: str
    endpoint: str
    model: str
    prompt_id: int
    prompt_text: str
    prompt_label: str
    api_key: str | None = None

    def client(self, **kwargs: Any) -> AiClient:
        return AiClient(self.base_url, self.api_key, **kwargs)


def context_for(store: AiStore, credentials: CredentialStore | None = None) -> RunContext:
    """Read the settings into a :class:`RunContext`, or say why not.

    Raises :class:`~forge.aiclient.AiConfigurationError` with a sentence that
    names the thing to fix, because "AI cleaning is not available" on its own
    sends the user to the settings screen to guess which part is missing.
    """

    config = store.config()
    if not config.enabled:
        raise AiConfigurationError(
            "AI cleaning is switched off - turn it on in Settings (press ,)"
        )
    if not config.base_url.strip():
        raise AiConfigurationError(
            "no inference endpoint is configured - add the API base URL in Settings"
        )
    if not config.model.strip():
        raise AiConfigurationError(
            "no model is selected - fetch the model list in Settings and pick one"
        )

    api_key: str | None = None
    if config.credential_ref and credentials is not None:
        try:
            api_key = credentials.get(config.credential_ref)
        except CredentialError as exc:
            raise AiConfigurationError(f"the stored API key could not be read: {exc}") from exc

    prompt = store.active_prompt(aiclean.PROMPT_PURPOSE, aiclean.DEFAULT_PROMPT)
    return RunContext(
        base_url=config.base_url,
        endpoint=endpoint_label(config.base_url),
        model=config.model,
        prompt_id=prompt.id,
        prompt_text=prompt.text,
        prompt_label=prompt.label(),
        api_key=api_key,
    )


@dataclass
class Progress:
    """What the progress screen shows, and what the status line reports."""

    total: int = 0
    completed: int = 0
    #: Evaluations that validated, split by whether they asked for anything.
    proposed: int = 0
    unchanged: int = 0
    failed: int = 0
    #: The book being worked on right now.
    current: str = ""
    cancelled: bool = False
    #: Set when a systemic failure ended the queue early.
    stopped_because: str | None = None

    @property
    def succeeded(self) -> int:
        """Evaluations that produced a usable answer, changes or not."""

        return self.proposed + self.unchanged

    @property
    def remaining(self) -> int:
        return max(0, self.total - self.completed)

    def summary(self) -> str:
        parts = [f"{self.completed}/{self.total} processed"]
        parts.append(f"{self.proposed} with changes")
        parts.append(f"{self.unchanged} already clean")
        if self.failed:
            parts.append(f"{self.failed} failed")
        if self.cancelled:
            parts.append("cancelled")
        return " · ".join(parts)


@dataclass
class RunResult:
    """What a finished (or cancelled, or abandoned) run came to."""

    run_id: int
    progress: Progress
    evaluation_ids: list[int] = field(default_factory=list)

    @property
    def cancelled(self) -> bool:
        return self.progress.cancelled

    @property
    def stopped_because(self) -> str | None:
        return self.progress.stopped_because


def clean_books(
    books: Sequence[Any],
    *,
    store: AiStore,
    context: RunContext,
    client: AiClient,
    cancel: threading.Event | None = None,
    on_progress: Callable[[Progress], None] | None = None,
) -> RunResult:
    """Evaluate each book in turn, recording every outcome.

    *books* are :class:`forge.scan.Book`-shaped: ``key``, ``path``,
    ``display_name``, ``is_folder``, ``files`` and ``metadata``.

    One failure never ends the queue, with one exception: an error that says
    every later request would fail the same way - a rejected API key, a model
    the endpoint does not serve, a URL with no API behind it - ends it, because
    two hundred requests that cannot succeed is not resilience.  The books that
    were not sent are recorded as cancelled with the reason, so the audit trail
    says what happened to all of them rather than going quiet.
    """

    progress = Progress(total=len(books))
    run_id = store.start_run(
        model=context.model,
        endpoint=context.endpoint,
        prompt_revision_id=context.prompt_id,
        book_count=len(books),
    )
    result = RunResult(run_id=run_id, progress=progress)

    def report() -> None:
        if on_progress is not None:
            try:
                on_progress(progress)
            except Exception:
                # Progress is cosmetic; an interface that has gone away must
                # not take the queue with it.
                LOGGER.debug("could not report progress", exc_info=True)

    def skip(remaining: Sequence[Any], reason: str | None) -> None:
        """Record the books the queue never got to, so the run adds up."""

        for book in remaining:
            result.evaluation_ids.append(
                store.record_evaluation(
                    run_id=run_id,
                    book_key=book.key,
                    book_path=str(book.path),
                    display_name=book.display_name,
                    prompt_revision_id=context.prompt_id,
                    model=context.model,
                    endpoint=context.endpoint,
                    status=EvaluationStatus.CANCELLED,
                    error=reason,
                )
            )

    report()
    for index, book in enumerate(books):
        if cancel is not None and cancel.is_set():
            progress.cancelled = True
            progress.current = ""
            skip(books[index:], "cancelled before the request was sent")
            break

        progress.current = book.display_name
        report()

        try:
            evaluation_id, status = _evaluate(
                book, store=store, context=context, client=client, run_id=run_id
            )
        except AiError as exc:
            evaluation_id = store.record_evaluation(
                run_id=run_id,
                book_key=book.key,
                book_path=str(book.path),
                display_name=book.display_name,
                prompt_revision_id=context.prompt_id,
                model=context.model,
                endpoint=context.endpoint,
                status=EvaluationStatus.FAILED,
                error=str(exc),
            )
            result.evaluation_ids.append(evaluation_id)
            progress.failed += 1
            progress.completed += 1
            if exc.systemic:
                progress.stopped_because = str(exc)
                progress.current = ""
                LOGGER.warning("ending the cleaning queue early: %s", exc)
                skip(books[index + 1 :], f"not sent: {exc}")
                report()
                break
            report()
            continue

        result.evaluation_ids.append(evaluation_id)
        progress.completed += 1
        if status is EvaluationStatus.PROPOSED:
            progress.proposed += 1
        elif status is EvaluationStatus.NO_CHANGES:
            progress.unchanged += 1
        else:
            progress.failed += 1
        report()

    progress.current = ""
    store.finish_run(
        run_id,
        "cancelled" if progress.cancelled else ("stopped" if progress.stopped_because else "done"),
    )
    report()
    return result


def _evaluate(
    book: Any,
    *,
    store: AiStore,
    context: RunContext,
    client: AiClient,
    run_id: int,
) -> tuple[int, EvaluationStatus]:
    """One book, one request.  Returns (evaluation id, status)."""

    def record(
        status: EvaluationStatus,
        *,
        inputs: Mapping[str, Any] | None = None,
        error: str | None = None,
        proposals: Sequence[tuple[str, str | None, str | None, str | None]] = (),
    ) -> int:
        return store.record_evaluation(
            run_id=run_id,
            book_key=book.key,
            book_path=str(book.path),
            display_name=book.display_name,
            prompt_revision_id=context.prompt_id,
            model=context.model,
            endpoint=context.endpoint,
            status=status,
            inputs=inputs,
            error=error,
            proposals=proposals,
        )

    metadata = getattr(book, "metadata", None)
    if metadata is None:
        # Not an AiError: nothing was sent, and the next book may well be fine.
        return (
            record(
                EvaluationStatus.FAILED,
                error="tags could not be read, so there was nothing to clean",
            ),
            EvaluationStatus.FAILED,
        )

    request = aiclean.build_request(
        book.key, metadata, is_folder=bool(getattr(book, "is_folder", False))
    )
    reply = client.chat(
        aiclean.build_messages(context.prompt_text, request),
        model=context.model,
        schema=aiclean.response_schema(request.names),
        schema_name=aiclean.SCHEMA_NAME,
    )
    answers = aiclean.parse_response(
        reply.text, expected_id=request.book_id, fields=request.fields
    )
    proposals = aiclean.proposals_from(answers, metadata, fields=request.fields)

    inputs = request.payload()
    inputs["model_reported"] = reply.model
    inputs["response_mode"] = reply.mode

    if not proposals:
        return record(EvaluationStatus.NO_CHANGES, inputs=inputs), EvaluationStatus.NO_CHANGES

    return (
        record(
            EvaluationStatus.PROPOSED,
            inputs=inputs,
            proposals=[
                (item.field, item.original, item.proposed, item.invalid_reason)
                for item in proposals
            ],
        ),
        EvaluationStatus.PROPOSED,
    )


# --------------------------------------------------------------------------- #
# Committing what was accepted
# --------------------------------------------------------------------------- #


@dataclass
class ApplyOutcome:
    """What became of one attempt to commit a set of proposals."""

    #: ``field`` for each proposal written to the file.
    applied: list[str] = field(default_factory=list)
    #: ``(field, reason)`` for each proposal that was refused.
    refused: list[tuple[str, str]] = field(default_factory=list)
    #: True when the tag write itself failed, so nothing was applied.
    failed: str | None = None

    @property
    def ok(self) -> bool:
        return self.failed is None and not self.refused

    def summary(self, name: str) -> str:
        if self.failed:
            return f"{name}: {self.failed}"
        parts = []
        if self.applied:
            parts.append(f"wrote {len(self.applied)} field(s)")
        if self.refused:
            parts.append(f"{len(self.refused)} refused ({self.refused[0][1]})")
        return f"{name}: " + (" · ".join(parts) or "nothing to do")


def current_value(metadata: tags_mod.BookMetadata | None, field_name: str) -> str | None:
    """A field as it is now, rendered the way a proposal stores it."""

    if metadata is None:
        return None
    value = getattr(metadata, field_name, None)
    text = aiclean.text_value(value)
    return text or None


def staleness(proposal: Proposal, metadata: tags_mod.BookMetadata | None) -> str | None:
    """Why *proposal* no longer applies to *metadata*, or None.

    The comparison is against the value the proposal recorded as original, not
    against the proposed one: the question is "is this still the book the model
    was shown?", and a field that has moved on since means the answer is no.
    """

    if metadata is None:
        return "the book's tags could not be read"
    now = current_value(metadata, proposal.field)
    was = (proposal.original_value or "") or None
    if (now or "") == (was or ""):
        return None
    return (
        f"{proposal.field} has changed since the evaluation: it now holds "
        f"{_shown(now)}, not {_shown(was)}"
    )


def _shown(value: str | None) -> str:
    """A value as it appears in a message about it."""

    return repr(value) if value else "nothing"


def apply_proposals(
    proposals: Iterable[Proposal],
    *,
    book: Any,
    store: AiStore,
    history_path: Path | str | None = None,
    values: Mapping[int, str | None] | None = None,
) -> ApplyOutcome:
    """Commit a set of proposals for one book, or explain why not.

    *values* overrides a proposal's value with one the user edited by hand; the
    proposal is then recorded as ``modified`` rather than ``accepted``, because
    "the model suggested this and the user fixed it" and "the model got it
    right" are different facts and the next round of prompt tuning needs to
    tell them apart.

    Every proposal is checked three ways before anything is written: it must
    still be open, the file must still hold the value it was made against, and
    the result must survive forge's required-field rules.  A refusal is
    recorded on the proposal, so a stale or invalid one stops being pending and
    starts being something the user can see and act on.

    The order of the writes is deliberate.  The file goes first, then the
    database rows in one transaction: a tag written with no record of why is
    recoverable from the change log, while a proposal marked accepted with no
    tag behind it is a lie that nothing can detect later.
    """

    outcome = ApplyOutcome()
    overrides = dict(values or {})
    files = list(getattr(book, "files", []) or [])
    if not files:
        outcome.failed = "the book has no audio files"
        return outcome

    # Read the file rather than trusting the Book: the scan that produced it
    # may be minutes old, and that gap is exactly what stale detection is for.
    try:
        metadata = tags_mod.read_metadata(files[0])
    except Exception as exc:
        LOGGER.warning("could not re-read %s: %s", files[0], exc)
        metadata = None

    updates: dict[str, Any] = {}
    chosen: list[tuple[Proposal, str | None, bool]] = []

    for given in proposals:
        # Read the row back rather than trusting the object: the review screen
        # holds proposals from the moment it was painted, and one of them may
        # have been accepted by a double keypress or superseded by a second
        # evaluation since.  Applying the stale object would write a value the
        # database has already moved past.
        proposal = store.proposal(given.id) or given
        if not proposal.open:
            outcome.refused.append((proposal.field, f"already {proposal.disposition}"))
            continue

        edited = proposal.id in overrides
        if proposal.disposition is ReviewStatus.INVALID and not edited:
            # An invalid proposal stays in the queue so it can be seen, but the
            # only way out of it is the user's own value: accepting what the
            # model said is the one thing that must not be possible.
            outcome.refused.append(
                (proposal.field, proposal.note or "the proposal is not valid")
            )
            continue

        value = overrides[proposal.id] if edited else proposal.proposed_value
        value = (value or "").strip() or None

        stale = staleness(proposal, metadata)
        if stale is not None:
            store.resolve(proposal.id, ReviewStatus.STALE, note=stale)
            outcome.refused.append((proposal.field, stale))
            continue

        problem = tags_mod.required_field_problem(proposal.field, value)
        if problem is not None:
            store.resolve(proposal.id, ReviewStatus.INVALID, note=problem)
            outcome.refused.append((proposal.field, problem))
            continue

        if (current_value(metadata, proposal.field) or "") == (value or ""):
            # Nothing to write - the user edited the proposal back to what the
            # file already says, or accepted a no-op.  Still a decision, so it
            # is recorded as one.
            store.resolve(
                proposal.id,
                ReviewStatus.MODIFIED if edited else ReviewStatus.ACCEPTED,
                accepted_value=value,
                note="the file already held this value",
            )
            outcome.applied.append(proposal.field)
            continue

        updates[proposal.field] = value
        chosen.append((proposal, value, edited))

    if not updates:
        return outcome

    writes = tags_mod.plan_writes(
        files, is_folder=bool(getattr(book, "is_folder", False)), updates=updates
    )

    written: list[tuple[Path, dict[str, tuple[Any, Any]]]] = []
    try:
        for path, payload in writes:
            current = tags_mod.read_metadata(path)
            changes = tags_mod.diff_metadata(current, payload)
            if not changes:
                continue
            tags_mod.write_metadata(path, payload)
            written.append((path, changes))
    except Exception as exc:
        LOGGER.exception("could not write accepted proposals to %s", book.path)
        outcome.failed = f"could not write tags: {exc}"
        # Nothing is resolved: the proposals stay pending so the write can be
        # retried once whatever blocked it is fixed.
        return outcome

    try:
        with store.transaction() as connection:
            for proposal, value, edited in chosen:
                store.resolve(
                    proposal.id,
                    ReviewStatus.MODIFIED if edited else ReviewStatus.ACCEPTED,
                    accepted_value=value,
                    note="edited before accepting" if edited else None,
                    connection=connection,
                )
    except Exception as exc:
        # The tags are written and the audit row is not.  Said out loud rather
        # than swallowed: the change log below still records the write, so the
        # change is recoverable, but the proposal will look pending next time.
        LOGGER.exception("could not record accepted proposals for %s", book.path)
        outcome.failed = f"tags written, but the audit record failed: {exc}"

    for proposal, _value, _edited in chosen:
        outcome.applied.append(proposal.field)

    if history_path is not None and written:
        _record_history(history_path, book, written)

    return outcome


def _record_history(history_path: Path | str, book: Any, written: Sequence[tuple[Path, dict]]) -> None:
    """Put the write in the change log, so ``forge undo`` can reach it.

    Best effort: a change log failure must not be reported as a failed tag
    write, because the tags are written either way and saying otherwise sends
    the user looking for a problem that is not there.
    """

    try:
        with History(history_path) as store:
            group_id: int | None = None
            for path, changes in written:
                group_id = store.record(
                    book.key,
                    changes,
                    file_path=path,
                    source=HISTORY_SOURCE,
                    description="accepted AI metadata proposal",
                    group_id=group_id,
                )
    except Exception:
        LOGGER.warning("could not record the AI tag write in the change log", exc_info=True)


def reject(store: AiStore, proposals: Iterable[Proposal], *, note: str | None = None) -> int:
    """Mark proposals rejected.  Returns how many were still open.

    Rejected rows are kept, not deleted: what the model got wrong is the most
    useful thing in this database the next time the prompt changes.
    """

    count = 0
    with store.transaction() as connection:
        for proposal in proposals:
            if not proposal.open:
                continue
            store.resolve(
                proposal.id, ReviewStatus.REJECTED, note=note, connection=connection
            )
            count += 1
    return count


def credential_store(config: Any) -> CredentialStore:
    """The credential store for an install, from its :class:`~forge.config.Config`."""

    return CredentialStore(config.secrets_dir, config.secret_key_path)


def api_key_for(config: Any) -> str | None:
    """The stored API key, or None.  Never logged, never returned to the UI."""

    try:
        return credential_store(config).get(CREDENTIAL_REF)
    except CredentialError:
        LOGGER.warning("the stored API key could not be read", exc_info=True)
        return None


def pending_reviews(store: AiStore) -> list[Evaluation]:
    """Every evaluation with a decision still outstanding, oldest first."""

    return store.pending()
