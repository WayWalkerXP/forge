"""Settings, the cleaning progress screen, and the AI review interface.

Three screens and a small editor, all modal, all keyboard-driven, and none of
them writing to a file: the settings screen hands a snapshot back to the app to
persist, and the review screen asks the app to commit a decision through the
same worker that writes a manual edit.  Keeping every write in the app is what
makes "nothing happens that the user did not ask for" something that can be
checked in one place.

The review screen is where the colour requirement lives, and it is deliberately
not *only* colour: a proposed value is green and a cleared field is red, but
every row also carries a ``+``/``-`` marker and a state word, because a review
queue read over SSH in a terminal with a broken palette still has to be
reviewable.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Sequence

from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Input,
    Label,
    Select,
    Static,
    Switch,
    TextArea,
)

from .. import aiclean
from .. import tags as tags_mod
from ..aiclient import AiClient, AiError
from ..aistore import Evaluation, Proposal, ReviewStatus
from .markup import literal as escape

LOGGER = logging.getLogger(__name__)

#: What a model list looks like before anything has been fetched.
_NO_MODELS = "— press Fetch models —"

#: Colours for the review screen.  The same four the book list already uses,
#: and deliberately *rich* colour names rather than textual theme variables:
#: a DataTable cell is rendered with ``rich.text.Text.from_markup``, where
#: ``[$success]`` is not a style but a syntax error - the closing tag raises
#: ``MarkupError`` while the table is painting, which takes the interface down
#: somewhere far from the row that caused it.  Theme variables belong in the
#: CSS above, where they work.
PROPOSED_COLOUR = "green"
CLEARED_COLOUR = "red"
ORIGINAL_COLOUR = "dim"
TROUBLE_COLOUR = "yellow"


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


@dataclass
class SettingsSnapshot:
    """What the settings screen is opened with, and what it hands back.

    The API key is carried as "there is one stored" plus, separately, whatever
    the user typed.  The stored key itself never comes into the screen, so it
    cannot be rendered, logged, or returned by accident.
    """

    enabled: bool = False
    base_url: str = ""
    model: str = ""
    #: Models last fetched from the endpoint, for the dropdown.
    models: tuple[str, ...] = ()
    has_key: bool = False
    #: One line describing where a key would be kept.
    key_location: str = ""
    prompt_text: str = ""
    prompt_label: str = ""
    #: Set when the user typed a new key; None means "leave the stored one".
    new_key: str | None = None
    #: Set when the user asked for the stored key to be removed.
    remove_key: bool = False

    def with_fields(self, **changes: Any) -> "SettingsSnapshot":
        from dataclasses import replace

        return replace(self, **changes)


class SettingsScreen(ModalScreen[SettingsSnapshot | None]):
    """forge's settings, with one section in it so far.

    Laid out as sections from the start even though AI is the only one: the
    alternative is a screen that has to be rebuilt the first time anything else
    becomes configurable from the interface, and section headers cost nothing.
    """

    CSS = """
    SettingsScreen { align: center middle; }
    #box {
        width: 100; max-width: 100%; height: 90%;
        border: round $accent; background: $surface; padding: 1 2;
    }
    #heading { text-style: bold; }
    #sections { height: 1fr; margin-top: 1; }
    .section { text-style: bold; color: $accent; margin-top: 1; }
    .help { color: $text-muted; }
    /* An explicit height: a Horizontal defaults to 1fr and would claim an
       equal share of the dialog, which pushes the buttons off the bottom. */
    .row { height: 3; }
    .switchrow { height: 3; }
    .rowlabel { width: 20; padding-top: 1; color: $text-muted; }
    /* textual's Input is width: 100%, which beside a 20-column label overflows
       the row by exactly those 20 columns and scrolls the dialog sideways. */
    .row Input { width: 1fr; }
    .row Select { width: 1fr; }
    #prompt { height: 14; border: round $primary-darken-2; }
    #keystate { color: $text-muted; }
    #feedback { height: auto; min-height: 1; }
    #buttons { height: auto; margin-top: 1; }
    #promptbuttons { height: auto; }
    """

    BINDINGS = [
        Binding("escape", "cancel", "cancel"),
        Binding("ctrl+s", "save", "save"),
        Binding("ctrl+f", "fetch", "fetch models"),
        Binding("ctrl+d", "restore_prompt", "restore default prompt"),
    ]

    def __init__(self, snapshot: SettingsSnapshot) -> None:
        super().__init__()
        self.opened_with = snapshot
        #: Models offered in the dropdown.  Starts as whatever was stored so
        #: that the saved model is selectable without a round trip, and is
        #: replaced wholesale by a fetch.
        self.offered = tuple(snapshot.models) or (
            (snapshot.model,) if snapshot.model else ()
        )
        self.chosen_model = snapshot.model
        self.fetched: tuple[str, ...] | None = None
        self.key_cleared = False

    # ------------------------------------------------------------- layout #

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Static("Settings", id="heading")
            with VerticalScroll(id="sections"):
                yield Static("AI metadata cleaning", classes="section")
                yield Static(
                    "Optional. With this off, forge behaves exactly as it did "
                    "before: nothing is sent anywhere.",
                    classes="help",
                )
                with Horizontal(classes="switchrow"):
                    yield Label("Enabled", classes="rowlabel")
                    yield Switch(value=self.opened_with.enabled, id="enabled")
                with Horizontal(classes="row"):
                    yield Label("API base URL", classes="rowlabel")
                    yield Input(
                        value=self.opened_with.base_url,
                        placeholder="http://localhost:8080",
                        id="base-url",
                    )
                yield Static(
                    "Any OpenAI-compatible endpoint. Paste what your server "
                    "printed; forge works out where /v1 goes.",
                    classes="help",
                )
                with Horizontal(classes="row"):
                    yield Label("API key", classes="rowlabel")
                    yield Input(
                        password=True,
                        placeholder=(
                            "leave blank to keep the stored key"
                            if self.opened_with.has_key
                            else "optional; blank for an unauthenticated endpoint"
                        ),
                        id="api-key",
                    )
                yield Static(self._key_state(), id="keystate")
                with Horizontal(id="keybuttons", classes="row"):
                    yield Button("Fetch models", id="fetch")
                    yield Button("Remove stored key", id="remove-key")
                with Horizontal(classes="row"):
                    yield Label("Model", classes="rowlabel")
                    yield Select(
                        self._options(),
                        value=self.chosen_model or Select.BLANK,
                        allow_blank=True,
                        prompt=_NO_MODELS,
                        id="model",
                    )
                yield Static("", id="feedback")

                yield Static("Cleaning prompt", classes="section")
                yield Static(
                    f"Active revision: {escape(self.opened_with.prompt_label or '—')}. "
                    "Saving a changed prompt records a new revision; the old ones "
                    "are kept so past proposals still say what produced them.",
                    classes="help",
                )
                yield TextArea(
                    self.opened_with.prompt_text, id="prompt", soft_wrap=True
                )
                with Horizontal(id="promptbuttons", classes="row"):
                    yield Button("Restore default prompt", id="restore")

            with Horizontal(id="buttons"):
                yield Button("Save", variant="primary", id="save")
                yield Button("Cancel", id="cancel")
            yield Static(
                "[dim]tab moves · ctrl+s saves · ctrl+f fetches models · escape cancels[/dim]"
            )

    def on_mount(self) -> None:
        self.query_one("#enabled", Switch).focus()

    def _options(self) -> list[tuple[str, str]]:
        return [(name, name) for name in self.offered]

    def _key_state(self) -> str:
        if self.key_cleared:
            return "[yellow]the stored API key will be removed when you save[/yellow]"
        if self.opened_with.has_key:
            return f"[dim]a key is stored in {escape(self.opened_with.key_location)}[/dim]"
        return f"[dim]no key stored; one would go in {escape(self.opened_with.key_location)}[/dim]"

    def _feedback(self, message: str) -> None:
        self.query_one("#feedback", Static).update(message)

    # ------------------------------------------------------------ fetching #

    def action_fetch(self) -> None:
        url = self.query_one("#base-url", Input).value.strip()
        if not url:
            self._feedback("[yellow]enter the API base URL first[/yellow]")
            return
        typed = self.query_one("#api-key", Input).value.strip()
        self._feedback("[dim]asking the endpoint which models it has…[/dim]")
        self.query_one("#fetch", Button).disabled = True
        self._fetch_models(url, typed)

    # Its own group, and not exclusive: this is the only worker on this screen,
    # and sharing a group with the app's workers is how an unrelated action
    # came to cancel a tag write once.
    @work(thread=True, group="ai-models", exit_on_error=False)
    def _fetch_models(self, url: str, typed_key: str) -> None:
        """Ask the endpoint for its model list, off the interface thread.

        A thread, because this is a network round trip to a machine that may be
        asleep: on the interface thread it would freeze the whole app for the
        timeout.
        """

        # The typed key wins; failing that, whatever is stored - so that
        # fetching works on an endpoint whose key was entered last week
        # without making the user type it again.
        key = typed_key or (self._stored_key() if self.opened_with.has_key else None)
        try:
            with AiClient(url, key) as client:
                models = client.models()
        except AiError as exc:
            self.app.call_from_thread(self._fetch_failed, str(exc))
            return
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("fetching the model list failed")
            self.app.call_from_thread(self._fetch_failed, str(exc))
            return
        self.app.call_from_thread(self._fetch_finished, models)

    def _stored_key(self) -> str | None:
        """The stored key, fetched from the app rather than held on screen."""

        getter = getattr(self.app, "ai_stored_key", None)
        if getter is None:  # pragma: no cover - the app always provides it
            return None
        try:
            return getter()
        except Exception:
            LOGGER.debug("could not read the stored API key", exc_info=True)
            return None

    def _fetch_failed(self, message: str) -> None:
        self.fetched = ()
        try:
            self.query_one("#fetch", Button).disabled = False
            self._feedback(f"[red]{escape(message)}[/red]")
        except Exception:  # pragma: no cover - the screen closed mid-fetch
            LOGGER.debug("the settings screen went away mid-fetch", exc_info=True)

    def _fetch_finished(self, models: Sequence[str]) -> None:
        previous = self.chosen_model
        self.fetched = tuple(models)
        # A model that was selected and is no longer offered stays in the list
        # so that it stays selected and visible.  Dropping it would be a silent
        # change of which model every later proposal came from.
        missing = bool(previous) and previous not in models
        self.offered = (previous, *models) if missing else tuple(models)

        try:
            self.query_one("#fetch", Button).disabled = False
            select = self.query_one("#model", Select)
            select.set_options(self._options())
            # set_options emits Select.Changed with BLANK, which the handler
            # below records as "no model".  Put the choice back afterwards, or
            # a refetch would quietly forget what was configured.
            self.chosen_model = previous
            if previous and previous in self.offered:
                select.value = previous
        except Exception:  # pragma: no cover - the screen closed mid-fetch
            LOGGER.debug("the settings screen went away mid-fetch", exc_info=True)
            return

        if not models:
            self._feedback(
                "[yellow]the endpoint answered, but it lists no models - is one "
                "loaded?[/yellow]"
            )
            return
        if missing:
            self._feedback(
                f"[yellow]{len(models)} model(s), but {escape(previous)} is not one of "
                f"them any more - pick another, or load it on the server[/yellow]"
            )
            return
        if previous:
            self._feedback(
                f"[green]{len(models)} model(s); {escape(previous)} is still there[/green]"
            )
            return
        self._feedback(f"[green]{len(models)} model(s) available[/green]")

    @on(Select.Changed, "#model")
    def _model_changed(self, event: Select.Changed) -> None:
        self.chosen_model = "" if event.value is Select.BLANK else str(event.value)

    # ------------------------------------------------------------- actions #

    def action_restore_prompt(self) -> None:
        self.query_one("#prompt", TextArea).text = aiclean.DEFAULT_PROMPT
        self._feedback(
            "[dim]the shipped prompt is in the editor; saving it records a "
            "revision like any other edit[/dim]"
        )

    @on(Button.Pressed, "#restore")
    def _restore(self) -> None:
        self.action_restore_prompt()

    @on(Button.Pressed, "#fetch")
    def _fetch_button(self) -> None:
        self.action_fetch()

    @on(Button.Pressed, "#remove-key")
    def _remove_key(self) -> None:
        self.key_cleared = not self.key_cleared
        self.query_one("#api-key", Input).value = ""
        self.query_one("#keystate", Static).update(self._key_state())

    def action_save(self) -> None:
        enabled = self.query_one("#enabled", Switch).value
        url = self.query_one("#base-url", Input).value.strip()
        prompt = self.query_one("#prompt", TextArea).text
        typed_key = self.query_one("#api-key", Input).value.strip()

        if enabled and not url:
            self._feedback("[red]AI cannot be enabled without an API base URL[/red]")
            return
        if enabled and not self.chosen_model:
            self._feedback(
                "[red]AI cannot be enabled without a model - fetch the list and "
                "pick one[/red]"
            )
            return
        if not prompt.strip():
            self._feedback("[red]the cleaning prompt cannot be empty[/red]")
            return

        self.dismiss(
            self.opened_with.with_fields(
                enabled=enabled,
                base_url=url,
                model=self.chosen_model,
                models=self.offered,
                prompt_text=prompt,
                new_key=typed_key or None,
                remove_key=self.key_cleared,
            )
        )

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#save")
    def _save(self) -> None:
        self.action_save()

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.action_cancel()


# --------------------------------------------------------------------------- #
# Progress
# --------------------------------------------------------------------------- #


class AiProgressScreen(ModalScreen[bool]):
    """What the cleaning queue is doing, and the way to stop it.

    Deliberately modal and deliberately not dismissible with escape alone:
    cancelling a run is a decision, and a run left going while the user went
    back to browsing would write rows under a list that is being re-sorted.

    Dismisses with True when the user asked to cancel.
    """

    CSS = """
    AiProgressScreen { align: center middle; }
    #box {
        width: 80; max-width: 100%; height: auto;
        border: round $accent; background: $surface; padding: 1 2;
    }
    #heading { text-style: bold; margin-bottom: 1; }
    #current { height: auto; min-height: 1; }
    #tally { height: auto; min-height: 2; margin-top: 1; }
    #buttons { height: auto; margin-top: 1; }
    """

    BINDINGS = [
        Binding("c", "cancel_run", "cancel"),
        Binding("escape", "cancel_run", "cancel", show=False),
    ]

    def __init__(self, total: int) -> None:
        super().__init__()
        self.total = total
        self.cancelling = False

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Static(
                f"Cleaning metadata — {self.total} book(s)", id="heading"
            )
            yield Static("[dim]starting…[/dim]", id="current")
            yield Static("", id="tally")
            with Horizontal(id="buttons"):
                yield Button("Cancel", id="cancel")
            yield Static(
                "[dim]one book per request, in order · cancelling keeps "
                "everything already done[/dim]"
            )

    def update_progress(self, progress: Any) -> None:
        """Repaint from a :class:`forge.airun.Progress`."""

        try:
            current = self.query_one("#current", Static)
            tally = self.query_one("#tally", Static)
        except Exception:  # pragma: no cover - mid-teardown
            return

        if self.cancelling and progress.current:
            current.update(
                f"[yellow]cancelling after {escape(progress.current)}…[/yellow]"
            )
        elif progress.current:
            current.update(
                f"{progress.completed + 1}/{progress.total}  "
                f"[bold]{escape(progress.current)}[/bold]"
            )
        else:
            current.update(f"[dim]{progress.completed}/{progress.total} done[/dim]")

        lines = [
            f"  [green]{progress.proposed}[/green] with proposed changes · "
            f"[dim]{progress.unchanged}[/dim] already clean · "
            f"[red]{progress.failed}[/red] failed"
        ]
        if progress.stopped_because:
            lines.append(f"  [red]stopped: {escape(progress.stopped_because)}[/red]")
        tally.update("\n".join(lines))

    def action_cancel_run(self) -> None:
        if self.cancelling:
            return
        self.cancelling = True
        try:
            self.query_one("#cancel", Button).disabled = True
            self.query_one("#current", Static).update(
                "[yellow]cancelling - finishing the request in flight…[/yellow]"
            )
        except Exception:  # pragma: no cover
            pass
        self.dismiss(True)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.action_cancel_run()


# --------------------------------------------------------------------------- #
# Review
# --------------------------------------------------------------------------- #


class ProposalEditScreen(ModalScreen[str | None]):
    """Correct a proposed value before accepting it."""

    CSS = """
    ProposalEditScreen { align: center middle; }
    #box {
        width: 90; max-width: 100%; height: auto;
        border: round $accent; background: $surface; padding: 1 2;
    }
    #heading { text-style: bold; }
    #was { color: $text-muted; }
    #problem { height: auto; min-height: 1; }
    #buttons { height: auto; margin-top: 1; }
    """

    BINDINGS = [
        Binding("escape", "cancel", "cancel"),
        Binding("ctrl+s", "save", "use this value"),
    ]

    def __init__(self, field_name: str, label: str, original: str | None, proposed: str | None) -> None:
        super().__init__()
        self.field_name = field_name
        self.field_label = label
        self.original = original
        self.proposed = proposed

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Static(f"Edit the proposed {escape(self.field_label)}", id="heading")
            yield Static(f"currently: {escape(self.original or '—')}", id="was")
            yield Input(value=self.proposed or "", id="value", placeholder="—")
            yield Static("", id="problem")
            with Horizontal(id="buttons"):
                yield Button("Use this", variant="primary", id="use")
                yield Button("Cancel", id="cancel")
            yield Static("[dim]ctrl+s uses it · escape cancels · empty clears the field[/dim]")

    def on_mount(self) -> None:
        self.query_one("#value", Input).focus()

    def action_save(self) -> None:
        value = self.query_one("#value", Input).value.strip()
        problem = tags_mod.required_field_problem(self.field_name, value or None)
        if problem is not None:
            # Refused here rather than at the write, so the user is told while
            # the cursor is still in the field they have to fix.
            self.query_one("#problem", Static).update(f"[red]{escape(problem)}[/red]")
            return
        self.dismiss(value)

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#use")
    def _use(self) -> None:
        self.action_save()

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.action_cancel()

    @on(Input.Submitted, "#value")
    def _submitted(self) -> None:
        self.action_save()


@dataclass
class ReviewItem:
    """One book awaiting review, with the book object when it is still there."""

    evaluation: Evaluation
    prompt_label: str = ""
    book: Any = None
    #: Why this book cannot be committed to at all, if that is the case.
    unavailable: str | None = None

    @property
    def open_proposals(self) -> list[Proposal]:
        return [p for p in self.evaluation.proposals if p.open]

    @property
    def name(self) -> str:
        return self.evaluation.display_name or self.evaluation.book_path


_STATE_LABEL = {
    ReviewStatus.PENDING: "proposed",
    ReviewStatus.STALE: "stale",
    ReviewStatus.INVALID: "invalid",
    ReviewStatus.ACCEPTED: "accepted",
    ReviewStatus.MODIFIED: "edited",
    ReviewStatus.REJECTED: "rejected",
    ReviewStatus.SUPERSEDED: "superseded",
}


class AiReviewScreen(ModalScreen[None]):
    """Work through the proposals the model made, one book at a time.

    Every decision goes back to the app, which owns the writes, and the screen
    refreshes from what the app hands back.  That is why there is no "apply"
    button: each decision is committed as it is made, so closing the screen
    halfway through never loses the half that was done - and never commits the
    half that was not.
    """

    CSS = """
    AiReviewScreen { align: center middle; }
    #box {
        width: 120; max-width: 100%; height: 90%;
        border: round $accent; background: $surface; padding: 1 2;
    }
    #heading { text-style: bold; }
    #provenance { color: $text-muted; }
    #trouble { height: auto; min-height: 1; }
    /* A DataTable in a Vertical will take 1fr; the explicit 1fr here is the
       same thing said out loud, so a later row added above it cannot quietly
       squeeze the table to nothing. */
    #fields { height: 1fr; margin-top: 1; }
    #status { height: auto; min-height: 1; }
    #buttons { height: auto; margin-top: 1; }
    """

    BINDINGS = [
        Binding("a", "accept_field", "accept field"),
        Binding("r", "reject_field", "reject field"),
        Binding("e", "edit_field", "edit"),
        Binding("A", "accept_book", "accept book"),
        Binding("R", "reject_book", "reject book"),
        Binding("s", "skip", "skip"),
        Binding("n", "next_book", "next", show=False),
        Binding("p", "previous_book", "previous", show=False),
        Binding("Y", "accept_all_remaining", "accept all remaining"),
        Binding("escape", "close", "close"),
        Binding("q", "close", "close", show=False),
    ]

    def __init__(self, items: Sequence[ReviewItem]) -> None:
        super().__init__()
        self.items = list(items)
        #: Which book is on screen.  Not `index`, which is a DOMNode property.
        self.position = 0
        self.busy = False

    # -------------------------------------------------------------- layout #

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Static("", id="heading")
            yield Static("", id="provenance")
            yield Static("", id="trouble")
            table = DataTable(id="fields", cursor_type="row", zebra_stripes=True)
            table.add_columns("", "field", "now", "proposed", "state")
            yield table
            yield Static("", id="status")
            with Horizontal(id="buttons"):
                yield Button("Accept book (A)", variant="primary", id="accept-book")
                yield Button("Reject book (R)", id="reject-book")
                yield Button("Skip (s)", id="skip")
                yield Button("Accept all remaining (Y)", variant="warning", id="accept-all")
                yield Button("Close", id="close")
            yield Static(
                "[dim]a accepts the highlighted field · r rejects it · e edits it "
                "· n/p move between books[/dim]"
            )

    def on_mount(self) -> None:
        self.query_one("#fields", DataTable).focus()
        self.repaint()

    # --------------------------------------------------------------- state #

    @property
    def current(self) -> ReviewItem | None:
        if not 0 <= self.position < len(self.items):
            return None
        return self.items[self.position]

    def outstanding(self) -> list[ReviewItem]:
        """The books that still have something to decide."""

        return [item for item in self.items if item.open_proposals]

    def repaint(self) -> None:
        item = self.current
        heading = self.query_one("#heading", Static)
        provenance = self.query_one("#provenance", Static)
        trouble = self.query_one("#trouble", Static)
        table = self.query_one("#fields", DataTable)

        table.clear()

        if item is None:
            heading.update("[bold]Nothing left to review[/bold]")
            provenance.update("")
            trouble.update("[dim]every proposal has been decided[/dim]")
            return

        remaining = len(self.outstanding())
        heading.update(
            f"AI review — [bold]{escape(item.name)}[/bold]  "
            f"({self.position + 1} of {len(self.items)}; {remaining} still open)"
        )
        evaluation = item.evaluation
        provenance.update(
            f"model [bold]{escape(evaluation.model)}[/bold] · prompt "
            f"{escape(item.prompt_label or str(evaluation.prompt_revision_id))} · "
            f"endpoint {escape(evaluation.endpoint)} · evaluated "
            f"{escape(evaluation.created_at)}"
        )

        if item.unavailable:
            trouble.update(f"[{TROUBLE_COLOUR}]! {escape(item.unavailable)}[/{TROUBLE_COLOUR}]")
        elif evaluation.error:
            trouble.update(f"[{TROUBLE_COLOUR}]! {escape(evaluation.error)}[/{TROUBLE_COLOUR}]")
        else:
            trouble.update("")

        for proposal in evaluation.proposals:
            table.add_row(*self._row(proposal), key=str(proposal.id))

        if table.row_count:
            table.move_cursor(row=self._first_open_row())
        self._status("")

    def _first_open_row(self) -> int:
        item = self.current
        if item is None:
            return 0
        for index, proposal in enumerate(item.evaluation.proposals):
            if proposal.open:
                return index
        return 0

    #: How wide the two value columns are allowed to be.  Truncated rather than
    #: left to the table's horizontal scroll: a book title is longer than the
    #: dialog, and the first thing scrolled off the right edge was the state
    #: column - the one non-colour cue that says "stale" or "invalid".
    VALUE_WIDTH = 44

    @staticmethod
    def _cell(value: str | None, *, width: int = VALUE_WIDTH) -> str:
        """A tag value as one table cell: shortened first, then escaped.

        In that order deliberately.  Escaping doubles the length of a value
        full of brackets and can put a backslash at the cut, which would escape
        whatever the table draws next.
        """

        text = value or ""
        if len(text) > width:
            text = text[: width - 1].rstrip() + "…"
        return escape(text)

    def _row(self, proposal: Proposal) -> tuple[str, ...]:
        """One field, with its change marked three ways over.

        Colour, a marker glyph and a word: the requirement is that a proposed
        value is visually distinct, and colour alone would not survive a
        monochrome terminal or a colour-blind reader.
        """

        label = dict(aiclean.CLEANABLE_FIELDS).get(proposal.field, proposal.field)
        now = self._cell(proposal.original_value) or "—"
        state = _STATE_LABEL.get(proposal.disposition, str(proposal.disposition))

        if proposal.clears_the_field:
            marker = f"[{CLEARED_COLOUR}]-[/{CLEARED_COLOUR}]"
            proposed = f"[{CLEARED_COLOUR}](clear this field)[/{CLEARED_COLOUR}]"
        else:
            marker = f"[{PROPOSED_COLOUR}]+[/{PROPOSED_COLOUR}]"
            proposed = (
                f"[{PROPOSED_COLOUR}]{self._cell(proposal.proposed_value)}[/{PROPOSED_COLOUR}]"
            )

        if proposal.disposition in (ReviewStatus.STALE, ReviewStatus.INVALID):
            state = f"[{TROUBLE_COLOUR}]{state}[/{TROUBLE_COLOUR}]"
            marker = f"[{TROUBLE_COLOUR}]![/{TROUBLE_COLOUR}]"
        elif not proposal.open:
            marker = "[dim]·[/dim]"
            state = f"[dim]{state}[/dim]"
            proposed = (
                f"[dim]{self._cell(proposal.accepted_value or proposal.proposed_value)}[/dim]"
            )

        return (
            marker,
            label,
            f"[{ORIGINAL_COLOUR}]{now}[/{ORIGINAL_COLOUR}]",
            proposed,
            state,
        )

    def _status(self, message: str) -> None:
        try:
            self.query_one("#status", Static).update(message)
        except Exception:  # pragma: no cover
            LOGGER.debug("dropped a review status message: %s", message)

    @on(DataTable.RowHighlighted, "#fields")
    def _field_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Say why a field is marked stale or invalid, as it is highlighted.

        The state column has room for one word.  "invalid" on its own invites
        the user to accept it harder; the note says the field was empty and
        cleaning does not fill in an empty field, which is the sentence that
        tells them to edit it or reject it.
        """

        proposal = self._selected()
        if proposal is None or not proposal.note:
            self._status("")
            return
        if proposal.disposition in (ReviewStatus.STALE, ReviewStatus.INVALID):
            self._status(
                f"[{TROUBLE_COLOUR}]! "
                f"{escape(dict(aiclean.CLEANABLE_FIELDS).get(proposal.field, proposal.field))}: "
                f"{escape(proposal.note)}[/{TROUBLE_COLOUR}]"
            )
        else:
            self._status("")

    def _selected(self) -> Proposal | None:
        item = self.current
        if item is None:
            return None
        table = self.query_one("#fields", DataTable)
        row = table.cursor_row
        if not 0 <= row < len(item.evaluation.proposals):
            return None
        return item.evaluation.proposals[row]

    # ------------------------------------------------------------ decisions #

    def _refresh_item(self, evaluation: Evaluation | None) -> None:
        """Replace the current item's evaluation with a freshly read one."""

        item = self.current
        if item is None or evaluation is None:
            self.repaint()
            return
        item.evaluation = evaluation
        self.repaint()

    def _commit(self, proposals: Sequence[Proposal], values: dict[int, str | None] | None = None) -> None:
        item = self.current
        if item is None or not proposals:
            return
        if item.unavailable:
            self._status(f"[{TROUBLE_COLOUR}]{escape(item.unavailable)}[/{TROUBLE_COLOUR}]")
            return
        if self.busy:
            self._status("[dim]still writing the last decision…[/dim]")
            return

        self.busy = True
        self._status("[dim]writing…[/dim]")
        self.app.ai_commit(item, list(proposals), values or {}, self._committed)

    def _committed(self, outcome: Any, evaluation: Evaluation | None) -> None:
        """Called back on the interface thread once a decision is written."""

        self.busy = False
        self._refresh_item(evaluation)
        if outcome is None:
            return
        if outcome.failed:
            self._status(f"[red]{escape(outcome.failed)}[/red]")
            return
        parts = []
        if outcome.applied:
            parts.append(f"[{PROPOSED_COLOUR}]wrote {len(outcome.applied)} field(s)[/{PROPOSED_COLOUR}]")
        for name, reason in outcome.refused:
            parts.append(f"[{TROUBLE_COLOUR}]{escape(name)}: {escape(reason)}[/{TROUBLE_COLOUR}]")
        self._status(" · ".join(parts) or "nothing to do")
        self._advance_if_done()

    def _advance_if_done(self) -> None:
        item = self.current
        if item is not None and not item.open_proposals:
            self.action_next_book()

    def action_accept_field(self) -> None:
        proposal = self._selected()
        if proposal is None:
            return
        if not proposal.open:
            self._status(f"[dim]already {_STATE_LABEL.get(proposal.disposition, '')}[/dim]")
            return
        self._commit([proposal])

    def action_reject_field(self) -> None:
        proposal = self._selected()
        if proposal is None or not proposal.open:
            return
        item = self.current
        assert item is not None
        self.app.ai_reject(item, [proposal], self._rejected)

    def action_edit_field(self) -> None:
        proposal = self._selected()
        if proposal is None or not proposal.open:
            return
        label = dict(aiclean.CLEANABLE_FIELDS).get(proposal.field, proposal.field)

        def chosen(value: str | None) -> None:
            if value is None:
                return
            self._commit([proposal], {proposal.id: value or None})

        self.app.push_screen(
            ProposalEditScreen(
                proposal.field, label, proposal.original_value, proposal.proposed_value
            ),
            chosen,
        )

    def action_accept_book(self) -> None:
        item = self.current
        if item is None:
            return
        self._commit(item.open_proposals)

    def action_reject_book(self) -> None:
        item = self.current
        if item is None or not item.open_proposals:
            return
        self.app.ai_reject(item, item.open_proposals, self._rejected)

    def _rejected(self, count: int, evaluation: Evaluation | None) -> None:
        self._refresh_item(evaluation)
        self._status(f"[dim]rejected {count} proposal(s); kept in the audit trail[/dim]")
        self._advance_if_done()

    def action_skip(self) -> None:
        """Leave this book pending and move on.

        Skipped is not a decision: the proposals stay open, the book stays in
        the queue, and ``R`` in triage comes back to it after a restart.
        """

        if self.current is None:
            return
        self._status("[dim]left pending[/dim]")
        self.action_next_book()

    def action_next_book(self) -> None:
        if not self.items:
            return
        for offset in range(1, len(self.items) + 1):
            candidate = (self.position + offset) % len(self.items)
            if self.items[candidate].open_proposals:
                self.position = candidate
                self.repaint()
                return
        # Nothing open anywhere: the queue is finished.
        self._status("[dim]every proposal has been decided[/dim]")
        self.dismiss(None)

    def action_previous_book(self) -> None:
        if not self.items:
            return
        for offset in range(1, len(self.items) + 1):
            candidate = (self.position - offset) % len(self.items)
            if self.items[candidate].open_proposals:
                self.position = candidate
                self.repaint()
                return

    def action_accept_all_remaining(self) -> None:
        """The bulk approval.  Asks first, and says how much it is about to do.

        It takes exactly the same path as accepting one field, book by book, so
        the stale check, the required-field check and the audit rows all still
        happen.  What it skips is the keystrokes, not the safeguards.
        """

        outstanding = self.outstanding()
        books = len(outstanding)
        fields = sum(len(item.open_proposals) for item in outstanding)
        if not fields:
            self._status("[dim]nothing left to accept[/dim]")
            return

        from .screens import ConfirmScreen

        def go(confirmed: bool) -> None:
            if not confirmed:
                self._status("nothing written")
                return
            self.busy = True
            self._status("[dim]accepting everything that is still valid…[/dim]")
            self.app.ai_commit_all(outstanding, self._bulk_finished)

        self.app.push_screen(
            ConfirmScreen(
                f"Accept {fields} proposed change(s) across {books} book(s)?",
                "every proposal that is still valid is written without being shown; "
                "stale and invalid ones are refused and reported",
            ),
            go,
        )

    def _bulk_finished(self, report: Any, items: Sequence[ReviewItem]) -> None:
        self.busy = False
        self.items = list(items)
        self.position = min(self.position, max(0, len(self.items) - 1))
        if self.outstanding():
            # Land on the first book that still needs attention, which after a
            # bulk accept is a stale or invalid one.
            for index, item in enumerate(self.items):
                if item.open_proposals:
                    self.position = index
                    break
        self.repaint()
        self._status(report or "")
        if not self.outstanding():
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#accept-book")
    def _accept_book(self) -> None:
        self.action_accept_book()

    @on(Button.Pressed, "#reject-book")
    def _reject_book(self) -> None:
        self.action_reject_book()

    @on(Button.Pressed, "#skip")
    def _skip(self) -> None:
        self.action_skip()

    @on(Button.Pressed, "#accept-all")
    def _accept_all(self) -> None:
        self.action_accept_all_remaining()

    @on(Button.Pressed, "#close")
    def _close(self) -> None:
        self.action_close()
