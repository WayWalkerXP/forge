"""The settings, progress and review screens, driven headlessly.

What these guard is the part of the feature a unit test cannot reach: that the
keys exist and do something, that a decision made on the review screen is the
*only* thing that writes a tag, and that every one of these screens actually
fits inside its own dialog.  textual fails silently more often than it raises,
so a screen whose buttons are laid out below the bottom edge passes every
functional test ever written about it.
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from tests.helpers import TempCaseMixin, copy_mp3, requires_ffmpeg, write_config
from tests.test_ai import FakeSession, answer

from forge import aiclean, aiclient, config as config_mod, tags
from forge.aistore import AiStore, CREDENTIAL_REF, ReviewStatus

try:
    import textual  # noqa: F401

    HAVE_TEXTUAL = True
except ImportError:  # pragma: no cover
    HAVE_TEXTUAL = False

requires_textual = unittest.skipUnless(HAVE_TEXTUAL, "textual is required")


class FakeClient:
    """An :class:`forge.aiclient.AiClient` as the queue uses one."""

    def __init__(self, replies=None, error=None) -> None:
        self.replies = list(replies or [])
        self.error = error
        self.calls: list[dict] = []
        self.mode = "json_schema"

    def chat(self, messages, *, model, schema=None, schema_name="", max_tokens=1024):
        self.calls.append({"messages": messages, "model": model})
        if self.error is not None:
            raise self.error
        reply = self.replies.pop(0) if self.replies else {}
        return aiclient.ChatReply(text=json.dumps(reply), model=model, mode="json_schema")

    def close(self) -> None:
        pass

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *exc: object) -> None:
        pass


class AiCaseMixin(TempCaseMixin):
    """A configured install with one book in the source directory."""

    def setUp(self) -> None:
        super().setUp()
        self.cfg = config_mod.load(write_config(self.root))
        self.book_path = self.cfg.source_dir / "book.mp3"
        copy_mp3(self.book_path, seconds=1)
        tags.write_metadata(
            self.book_path,
            {
                "album": "A Book: An Epic Adventure",
                "title": "A Book: An Epic Adventure",
                "author": "A Writer, B Person - Narrator",
                "series": "A Book Series: An Epic Adventure",
            },
        )

    def enable_ai(self, **overrides) -> None:
        values = {"enabled": True, "base_url": "http://box:8080", "model": "tiny-1"}
        values.update(overrides)
        with AiStore(self.cfg.ai_db_path) as store:
            store.save_config(**values)

    def app(self):
        from forge.tui.app import TriageApp

        return TriageApp(self.cfg, self.cfg.source_dir)

    async def ready(self, pilot) -> None:
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    def install_client(self, client):
        """Make every run of the queue use *client*."""

        from forge import airun

        patch = mock.patch.object(
            airun.RunContext, "client", lambda _self, **kwargs: client
        )
        patch.start()
        self.addCleanup(patch.stop)
        return client

    def cleaning_answer(self, **fields):
        key = self.key()
        return answer(key, **fields)

    def key(self) -> str:
        from forge.scan import book_key

        return book_key(self.book_path)


# --------------------------------------------------------------------------- #
# Keys
# --------------------------------------------------------------------------- #


@requires_ffmpeg
@requires_textual
class Keybindings(AiCaseMixin, unittest.IsolatedAsyncioTestCase):
    def test_the_new_keys_do_not_collide_with_the_old_ones(self) -> None:
        from forge.tui.app import TriageApp

        keys = [binding.key for binding in TriageApp.BINDINGS]
        self.assertEqual(len(keys), len(set(keys)), f"a key is bound twice: {keys}")
        for key in ("c", "C", "R", "comma"):
            self.assertIn(key, keys)

    def test_the_footer_offers_the_cleaning_keys(self) -> None:
        # Integrated into the help the interface already shows, rather than
        # being a key you have to know about.
        from forge.tui.app import TriageApp

        shown = {b.key: b.description for b in TriageApp.BINDINGS if b.show}
        self.assertIn("c", shown)
        self.assertIn("R", shown)
        self.assertIn("comma", shown)

    async def test_cleaning_with_ai_switched_off_says_what_to_do(self) -> None:
        from textual.widgets import Static

        before = self.book_path.read_bytes()
        async with self.app().run_test() as pilot:
            await self.ready(pilot)
            await pilot.press("c")
            await self.ready(pilot)
            rendered = str(pilot.app.query_one("#status", Static).renderable)

        self.assertIn("switched off", rendered)
        self.assertEqual(self.book_path.read_bytes(), before)

    async def test_cleaning_without_a_model_says_which_part_is_missing(self) -> None:
        from textual.widgets import Static

        self.enable_ai(model="")
        async with self.app().run_test() as pilot:
            await self.ready(pilot)
            await pilot.press("c")
            await self.ready(pilot)
            rendered = str(pilot.app.query_one("#status", Static).renderable)
        self.assertIn("model", rendered)

    async def test_cleaning_marked_books_with_nothing_marked_explains_itself(self) -> None:
        from textual.widgets import Static

        self.enable_ai()
        async with self.app().run_test() as pilot:
            await self.ready(pilot)
            await pilot.press("C")
            await self.ready(pilot)
            rendered = str(pilot.app.query_one("#status", Static).renderable)
        self.assertIn("nothing marked", rendered)


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


@requires_ffmpeg
@requires_textual
class SettingsScreenFlow(AiCaseMixin, unittest.IsolatedAsyncioTestCase):
    async def open_settings(self, pilot):
        await self.ready(pilot)
        await pilot.press("comma")
        await pilot.pause(0.2)
        return pilot.app.screen

    async def test_the_comma_key_opens_the_settings_screen(self) -> None:
        from forge.tui.ai_screens import SettingsScreen

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            self.assertIsInstance(screen, SettingsScreen)

    async def test_every_control_fits_inside_the_dialog(self) -> None:
        # Horizontal and Vertical default to height: 1fr, so a row without an
        # explicit height claims an equal share and pushes the save button off
        # the bottom while every functional test still passes.
        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            box = screen.query_one("#box")
            for widget_id in ("#sections", "#buttons", "#heading"):
                widget = screen.query_one(widget_id)
                with self.subTest(widget=widget_id):
                    self.assertGreater(widget.size.height, 0)
                    self.assertTrue(
                        box.content_region.contains_region(widget.region),
                        f"{widget_id} at {widget.region} is outside {box.content_region}",
                    )

    async def test_the_api_key_field_is_masked(self) -> None:
        from textual.widgets import Input

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            self.assertTrue(screen.query_one("#api-key", Input).password)

    async def test_enabling_ai_without_an_endpoint_is_refused(self) -> None:
        from textual.widgets import Static, Switch

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#enabled", Switch).value = True
            screen.action_save()
            await pilot.pause()
            self.assertIn("base URL", str(screen.query_one("#feedback", Static).renderable))
            # Still open, nothing saved.
            self.assertIs(pilot.app.screen, screen)

    async def test_enabling_ai_without_a_model_is_refused(self) -> None:
        from textual.widgets import Input, Static, Switch

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#enabled", Switch).value = True
            screen.query_one("#base-url", Input).value = "http://box:8080"
            screen.action_save()
            await pilot.pause()
            self.assertIn("model", str(screen.query_one("#feedback", Static).renderable))

    async def test_fetching_models_fills_the_dropdown(self) -> None:
        from textual.widgets import Input, Select, Static

        session = FakeSession(models=("tiny-1", "tiny-2"))
        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#base-url", Input).value = "http://box:8080"
            with mock.patch(
                "forge.tui.ai_screens.AiClient",
                lambda url, key=None, **kw: aiclient.AiClient(url, key, session=session),
            ):
                screen.action_fetch()
                await pilot.app.workers.wait_for_complete()
                await pilot.pause(0.2)

            self.assertEqual(screen.offered, ("tiny-1", "tiny-2"))
            select = screen.query_one("#model", Select)
            select.value = "tiny-2"
            await pilot.pause()
            self.assertEqual(screen.chosen_model, "tiny-2")
            self.assertIn("2 model", str(screen.query_one("#feedback", Static).renderable))

    async def test_an_endpoint_with_no_models_is_reported_rather_than_blank(self) -> None:
        from textual.widgets import Input, Static

        session = FakeSession(models=())
        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#base-url", Input).value = "http://box:8080"
            with mock.patch(
                "forge.tui.ai_screens.AiClient",
                lambda url, key=None, **kw: aiclient.AiClient(url, key, session=session),
            ):
                screen.action_fetch()
                await pilot.app.workers.wait_for_complete()
                await pilot.pause(0.2)
            self.assertIn("no models", str(screen.query_one("#feedback", Static).renderable))

    async def test_a_connection_failure_is_reported_on_the_screen(self) -> None:
        import requests
        from textual.widgets import Input, Static

        session = FakeSession(fail=requests.ConnectionError("refused"))
        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#base-url", Input).value = "http://box:8080"
            with mock.patch(
                "forge.tui.ai_screens.AiClient",
                lambda url, key=None, **kw: aiclient.AiClient(url, key, session=session),
            ):
                screen.action_fetch()
                await pilot.app.workers.wait_for_complete()
                await pilot.pause(0.2)
            self.assertIn("could not reach", str(screen.query_one("#feedback", Static).renderable))

    async def test_a_selected_model_that_vanished_is_not_silently_replaced(self) -> None:
        from textual.widgets import Input, Static

        self.enable_ai(model="gone-1")
        session = FakeSession(models=("tiny-1", "tiny-2"))
        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            self.assertEqual(screen.query_one("#base-url", Input).value, "http://box:8080")
            with mock.patch(
                "forge.tui.ai_screens.AiClient",
                lambda url, key=None, **kw: aiclient.AiClient(url, key, session=session),
            ):
                screen.action_fetch()
                await pilot.app.workers.wait_for_complete()
                await pilot.pause(0.2)
            feedback = str(screen.query_one("#feedback", Static).renderable)
            self.assertIn("gone-1", feedback)
            self.assertIn("not one of them", feedback)
            # Still selected, and still in the list: nothing was swapped in
            # behind the user's back.
            self.assertEqual(screen.chosen_model, "gone-1")
            self.assertEqual(screen.offered, ("gone-1", "tiny-1", "tiny-2"))

    async def test_saving_persists_the_settings_and_the_model(self) -> None:
        from textual.widgets import Input, Switch

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#enabled", Switch).value = True
            screen.query_one("#base-url", Input).value = "http://box:9000/v1"
            screen.offered = ("tiny-7",)
            screen.chosen_model = "tiny-7"
            screen.action_save()
            await self.ready(pilot)

        with AiStore(self.cfg.ai_db_path) as store:
            config = store.config()
        self.assertTrue(config.enabled)
        self.assertEqual(config.base_url, "http://box:9000/v1")
        self.assertEqual(config.model, "tiny-7")

    async def test_cancelling_changes_nothing(self) -> None:
        from textual.widgets import Input, Switch

        self.enable_ai()
        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#enabled", Switch).value = False
            screen.query_one("#base-url", Input).value = "http://elsewhere"
            await pilot.press("escape")
            await self.ready(pilot)

        with AiStore(self.cfg.ai_db_path) as store:
            config = store.config()
        self.assertTrue(config.enabled)
        self.assertEqual(config.base_url, "http://box:8080")

    async def test_the_api_key_is_stored_outside_the_database(self) -> None:
        from textual.widgets import Input, Switch

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#enabled", Switch).value = True
            screen.query_one("#base-url", Input).value = "http://box:8080"
            screen.query_one("#api-key", Input).value = "sk-topsecret"
            screen.offered = ("tiny-1",)
            screen.chosen_model = "tiny-1"
            screen.action_save()
            await self.ready(pilot)

        with AiStore(self.cfg.ai_db_path) as store:
            self.assertEqual(store.config().credential_ref, CREDENTIAL_REF)
        self.assertNotIn(b"sk-topsecret", self.cfg.ai_db_path.read_bytes())

        from forge import airun

        self.assertEqual(airun.api_key_for(self.cfg), "sk-topsecret")
        # And not in plaintext anywhere under the state directory either.
        for path in self.cfg.state_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"sk-topsecret", path.read_bytes(), str(path))

    async def test_removing_the_stored_key_removes_it(self) -> None:
        from forge import airun
        from textual.widgets import Input, Switch

        airun.credential_store(self.cfg).set(CREDENTIAL_REF, "sk-old")
        self.enable_ai(credential_ref=CREDENTIAL_REF)

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen._remove_key()
            screen.action_save()
            await self.ready(pilot)

        self.assertIsNone(airun.api_key_for(self.cfg))
        with AiStore(self.cfg.ai_db_path) as store:
            self.assertIsNone(store.config().credential_ref)

    async def test_the_prompt_editor_starts_from_the_active_revision(self) -> None:
        from textual.widgets import TextArea

        with AiStore(self.cfg.ai_db_path) as store:
            store.save_prompt(aiclean.PROMPT_PURPOSE, "My own policy.", aiclean.DEFAULT_PROMPT)

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            self.assertEqual(screen.query_one("#prompt", TextArea).text, "My own policy.")
            self.assertIn("r2", screen.opened_with.prompt_label)

    async def test_restore_default_puts_the_shipped_prompt_in_the_editor(self) -> None:
        from textual.widgets import TextArea

        with AiStore(self.cfg.ai_db_path) as store:
            store.save_prompt(aiclean.PROMPT_PURPOSE, "My own policy.", aiclean.DEFAULT_PROMPT)

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.action_restore_prompt()
            await pilot.pause()
            self.assertEqual(
                screen.query_one("#prompt", TextArea).text, aiclean.DEFAULT_PROMPT
            )

    async def test_an_edited_prompt_becomes_a_new_revision_on_save(self) -> None:
        from textual.widgets import TextArea

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#prompt", TextArea).text = "Only remove the word Unabridged."
            screen.action_save()
            await self.ready(pilot)

        with AiStore(self.cfg.ai_db_path) as store:
            history = store.prompt_history(aiclean.PROMPT_PURPOSE)
            self.assertEqual([r.revision for r in history], [2, 1])
            self.assertEqual(history[0].text, "Only remove the word Unabridged.")
            self.assertEqual(store.config().active_prompt_id, history[0].id)

    async def test_saving_an_unchanged_prompt_adds_no_revision(self) -> None:
        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.action_save()
            await self.ready(pilot)

        with AiStore(self.cfg.ai_db_path) as store:
            self.assertEqual(len(store.prompt_history(aiclean.PROMPT_PURPOSE)), 1)

    async def test_an_empty_prompt_is_refused(self) -> None:
        from textual.widgets import Static, TextArea

        async with self.app().run_test(size=(120, 40)) as pilot:
            screen = await self.open_settings(pilot)
            screen.query_one("#prompt", TextArea).text = "   "
            screen.action_save()
            await pilot.pause()
            self.assertIn("cannot be empty", str(screen.query_one("#feedback", Static).renderable))


# --------------------------------------------------------------------------- #
# Processing and review
# --------------------------------------------------------------------------- #


@requires_ffmpeg
@requires_textual
class CleaningAndReviewing(AiCaseMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enable_ai()

    async def clean_current(self, pilot, client):
        self.install_client(client)
        await self.ready(pilot)
        await pilot.press("c")
        await pilot.app.workers.wait_for_complete()
        await pilot.pause(0.3)
        return pilot.app.screen

    async def test_cleaning_one_book_opens_the_review_screen(self) -> None:
        from forge.tui.ai_screens import AiReviewScreen

        client = FakeClient([self.cleaning_answer(album="A Book", title="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            self.assertIsInstance(screen, AiReviewScreen)
            self.assertEqual(len(client.calls), 1)
            # Nothing is written by processing alone.
            self.assertEqual(
                tags.read_metadata(self.book_path).album, "A Book: An Epic Adventure"
            )

    async def test_the_review_screen_fits_its_dialog(self) -> None:
        client = FakeClient([self.cleaning_answer(album="A Book", title="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            box = screen.query_one("#box")
            for widget_id in ("#fields", "#buttons", "#heading", "#provenance"):
                widget = screen.query_one(widget_id)
                with self.subTest(widget=widget_id):
                    self.assertGreater(widget.size.height, 0)
                    self.assertTrue(
                        box.content_region.contains_region(widget.region),
                        f"{widget_id} at {widget.region} is outside {box.content_region}",
                    )

    async def test_the_review_screen_names_the_model_and_the_prompt(self) -> None:
        from textual.widgets import Static

        client = FakeClient([self.cleaning_answer(album="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            provenance = str(screen.query_one("#provenance", Static).renderable)
        self.assertIn("tiny-1", provenance)
        self.assertIn("metadata_cleanup r1", provenance)
        self.assertIn("box:8080", provenance)

    async def test_a_proposed_value_is_marked_in_colour_and_in_text(self) -> None:
        # Colour is required, and colour alone is not enough: this is read over
        # SSH in whatever palette the terminal happens to have.
        client = FakeClient([self.cleaning_answer(album="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            proposal = screen.current.evaluation.proposals[0]
            row = screen._row(proposal)
        self.assertIn("green", row[3])
        self.assertIn("+", row[0])
        self.assertIn("proposed", row[4])

    async def test_an_invalid_proposal_says_why_and_cannot_be_accepted(self) -> None:
        """The whole loop for a proposal forge will not write.

        A real model, on its first hour against this prompt, proposed a series
        for a book that had none.  The review screen has to say what is wrong,
        refuse the keystroke that would accept it, and leave the field alone.
        """

        from textual.widgets import Static

        tags.write_metadata(self.book_path, {"series": ""})
        client = FakeClient([self.cleaning_answer(series="An Invented Series")])
        async with self.app().run_test(size=(120, 36)) as pilot:
            screen = await self.clean_current(pilot, client)

            status = screen.query_one("#status", Static)
            self.assertIn("was empty", str(status.renderable))

            await pilot.press("a")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.3)

            self.assertIsNone(tags.read_metadata(self.book_path).series)
            self.assertIn("was empty", str(pilot.app.screen.query_one("#status", Static).renderable))

    async def test_the_state_column_is_not_scrolled_off_the_right_edge(self) -> None:
        """Long values must not push the state word out of view.

        A book title is longer than the dialog, and with the cells untruncated
        the table scrolled horizontally - taking the state column with it.  That
        column is the non-colour cue that says "stale" or "invalid", so losing
        it loses the only thing distinguishing a proposal that will be written
        from one that will be refused.
        """

        from textual.widgets import DataTable

        tags.write_metadata(
            self.book_path,
            {"album": "A Book: " + "An Extremely Long Marketing Subtitle " * 6},
        )
        client = FakeClient([self.cleaning_answer(album="A Book")])
        async with self.app().run_test(size=(120, 36)) as pilot:
            screen = await self.clean_current(pilot, client)
            table = screen.query_one("#fields", DataTable)
            self.assertLessEqual(
                table.virtual_size.width,
                table.scrollable_content_region.width,
                "the review table is wider than its dialog",
            )

    async def test_a_proposal_to_clear_a_field_looks_different_again(self) -> None:
        client = FakeClient([self.cleaning_answer(series=None)])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            row = screen._row(screen.current.evaluation.proposals[0])
        self.assertIn("clear this field", row[3])
        self.assertIn("-", row[0])

    async def test_accepting_one_field_writes_only_that_field(self) -> None:
        client = FakeClient(
            [self.cleaning_answer(album="A Book", series="A Book Series")]
        )
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            await pilot.press("a")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.2)

        after = tags.read_metadata(self.book_path)
        self.assertEqual(after.album, "A Book")
        self.assertEqual(after.series, "A Book Series: An Epic Adventure")

    async def test_rejecting_a_field_writes_nothing_but_is_recorded(self) -> None:
        client = FakeClient([self.cleaning_answer(album="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            await pilot.press("r")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.2)

        self.assertEqual(tags.read_metadata(self.book_path).album, "A Book: An Epic Adventure")
        with AiStore(self.cfg.ai_db_path) as store:
            dispositions = [p.disposition for p in store.pending()] or [
                p.disposition
                for e in store.evaluations_for_book(self.key())
                for p in e.proposals
            ]
        self.assertIn(ReviewStatus.REJECTED, dispositions)

    async def test_accepting_the_whole_book_writes_every_field(self) -> None:
        client = FakeClient(
            [
                self.cleaning_answer(
                    album="A Book", title="A Book", author="A Writer",
                    series="A Book Series",
                )
            ]
        )
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.clean_current(pilot, client)
            await pilot.press("A")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.3)

        after = tags.read_metadata(self.book_path)
        self.assertEqual(
            (after.album, after.title, after.author, after.series),
            ("A Book", "A Book", "A Writer", "A Book Series"),
        )
        with AiStore(self.cfg.ai_db_path) as store:
            self.assertEqual(store.pending_count(), (0, 0))

    async def test_an_invalid_proposal_is_shown_as_invalid_and_not_written(self) -> None:
        client = FakeClient([self.cleaning_answer(author=None)])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            row = screen._row(screen.current.evaluation.proposals[0])
            self.assertIn("invalid", row[4])
            await pilot.press("A")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.2)

        self.assertEqual(
            tags.read_metadata(self.book_path).author, "A Writer, B Person - Narrator"
        )

    async def test_a_proposal_edited_before_acceptance_writes_the_edit(self) -> None:
        from forge.tui.ai_screens import ProposalEditScreen
        from textual.widgets import Input

        client = FakeClient([self.cleaning_answer(album="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            await pilot.press("e")
            await pilot.pause(0.2)
            editor = pilot.app.screen
            self.assertIsInstance(editor, ProposalEditScreen)
            editor.query_one("#value", Input).value = "A Rather Better Book"
            editor.action_save()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.3)

        self.assertEqual(tags.read_metadata(self.book_path).album, "A Rather Better Book")
        with AiStore(self.cfg.ai_db_path) as store:
            proposals = [
                p for e in store.evaluations_for_book(self.key()) for p in e.proposals
            ]
        self.assertIs(proposals[0].disposition, ReviewStatus.MODIFIED)

    async def test_the_editor_refuses_to_blank_a_required_field(self) -> None:
        from textual.widgets import Input, Static

        from forge.tui.ai_screens import ProposalEditScreen

        screen = ProposalEditScreen("album", "Album", "A Book", "A Better Book")

        client = FakeClient([self.cleaning_answer(album="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.clean_current(pilot, client)
            await pilot.press("e")
            await pilot.pause(0.2)
            editor = pilot.app.screen
            editor.query_one("#value", Input).value = "   "
            editor.action_save()
            await pilot.pause(0.2)
            self.assertIs(pilot.app.screen, editor)
            self.assertIn(
                "must not be blank", str(editor.query_one("#problem", Static).renderable)
            )

    async def test_a_book_with_nothing_to_change_opens_no_review(self) -> None:
        from forge.tui.ai_screens import AiReviewScreen
        from textual.widgets import Static

        client = FakeClient([self.cleaning_answer()])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            self.assertNotIsInstance(screen, AiReviewScreen)
            status = str(pilot.app.query_one("#status", Static).renderable)
        self.assertIn("already clean", status)

    async def test_a_failed_evaluation_is_reported_and_writes_nothing(self) -> None:
        from textual.widgets import Static

        before = self.book_path.read_bytes()
        client = FakeClient([{"nonsense": True}])
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.clean_current(pilot, client)
            status = str(pilot.app.query_one("#status", Static).renderable)
        self.assertIn("1 failed", status)
        self.assertEqual(self.book_path.read_bytes(), before)

    async def test_a_rejected_api_key_is_reported_without_the_key(self) -> None:
        from textual.widgets import Static

        client = FakeClient(error=aiclient.AiAuthError("the inference server rejected the API key"))
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.clean_current(pilot, client)
            status = str(pilot.app.query_one("#status", Static).renderable)
        self.assertIn("rejected the API key", status)

    async def test_a_stale_proposal_is_refused_at_the_point_of_acceptance(self) -> None:
        from textual.widgets import Static

        client = FakeClient([self.cleaning_answer(album="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            screen = await self.clean_current(pilot, client)
            # Something else edits the file between the evaluation and the
            # keypress - a second forge, a tag editor, a shelve run.
            tags.write_metadata(self.book_path, {"album": "Chosen By Hand"})
            await pilot.press("a")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.3)
            status = str(screen.query_one("#status", Static).renderable)

        self.assertEqual(tags.read_metadata(self.book_path).album, "Chosen By Hand")
        self.assertIn("changed since the evaluation", status)

    async def test_pending_proposals_are_reachable_again_after_a_restart(self) -> None:
        from forge.tui.ai_screens import AiReviewScreen
        from textual.widgets import Static

        client = FakeClient([self.cleaning_answer(album="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.clean_current(pilot, client)
            await pilot.press("escape")
            await pilot.pause(0.2)

        # A whole new app, as a restart would be.
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.ready(pilot)
            status = str(pilot.app.query_one("#status", Static).renderable)
            self.assertIn("waiting to be reviewed", status)
            await pilot.press("R")
            await pilot.pause(0.3)
            self.assertIsInstance(pilot.app.screen, AiReviewScreen)
            # No second request was needed to get back to them.
            self.assertEqual(len(client.calls), 1)

    async def test_reviewing_with_nothing_pending_says_so(self) -> None:
        from textual.widgets import Static

        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.ready(pilot)
            await pilot.press("R")
            await self.ready(pilot)
            status = str(pilot.app.query_one("#status", Static).renderable)
        self.assertIn("no AI proposals", status)

    async def test_skipping_leaves_the_book_pending(self) -> None:
        client = FakeClient([self.cleaning_answer(album="A Book")])
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.clean_current(pilot, client)
            await pilot.press("s")
            await pilot.pause(0.2)
            await pilot.press("escape")
            await pilot.pause(0.2)

        with AiStore(self.cfg.ai_db_path) as store:
            self.assertEqual(store.pending_count(), (1, 1))

    async def test_closing_the_review_keeps_what_was_already_decided(self) -> None:
        client = FakeClient(
            [self.cleaning_answer(album="A Book", series="A Book Series")]
        )
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.clean_current(pilot, client)
            await pilot.press("a")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.2)
            await pilot.press("escape")
            await pilot.pause(0.2)

        self.assertEqual(tags.read_metadata(self.book_path).album, "A Book")
        with AiStore(self.cfg.ai_db_path) as store:
            self.assertEqual(store.pending_count(), (1, 1))


@requires_ffmpeg
@requires_textual
class BulkAcceptance(AiCaseMixin, unittest.IsolatedAsyncioTestCase):
    """The deliberate "accept everything" path, which still checks everything."""

    def setUp(self) -> None:
        super().setUp()
        self.enable_ai()
        self.second = self.cfg.source_dir / "second.mp3"
        copy_mp3(self.second, seconds=1)
        tags.write_metadata(
            self.second,
            {"album": "Another Book (Unabridged)", "author": "C Writer", "title": "Another Book (Unabridged)"},
        )

    def second_key(self) -> str:
        from forge.scan import book_key

        return book_key(self.second)

    async def mark_both_and_clean(self, pilot, client):
        self.install_client(client)
        await self.ready(pilot)
        await pilot.press("M")  # mark everything shown
        await pilot.pause()
        await pilot.press("C")
        await pilot.app.workers.wait_for_complete()
        await pilot.pause(0.4)
        return pilot.app.screen

    def replies(self):
        return [
            answer(key, album=album, title=album)
            for key, album in (
                (self.key(), "A Book"),
                (self.second_key(), "Another Book"),
            )
        ]

    async def test_marked_books_are_each_one_request(self) -> None:
        client = FakeClient(self.replies())
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.mark_both_and_clean(pilot, client)
        self.assertEqual(len(client.calls), 2)
        # Each request carries one book and no other.
        first = json.dumps(client.calls[0]["messages"])
        self.assertIn(self.key(), first)
        self.assertNotIn(self.second_key(), first)

    async def test_bulk_acceptance_asks_first(self) -> None:
        from forge.tui.screens import ConfirmScreen

        client = FakeClient(self.replies())
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.mark_both_and_clean(pilot, client)
            await pilot.press("Y")
            await pilot.pause(0.2)
            confirm = pilot.app.screen
            self.assertIsInstance(confirm, ConfirmScreen)
            # It says how much it is about to do.
            self.assertIn("2 book", confirm.question)
            await pilot.press("escape")
            await pilot.pause(0.2)

        # Declined, so nothing was written.
        self.assertEqual(tags.read_metadata(self.book_path).album, "A Book: An Epic Adventure")

    async def test_confirming_bulk_acceptance_writes_every_valid_proposal(self) -> None:
        client = FakeClient(self.replies())
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.mark_both_and_clean(pilot, client)
            await pilot.press("Y")
            await pilot.pause(0.2)
            await pilot.press("y")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.5)

        self.assertEqual(tags.read_metadata(self.book_path).album, "A Book")
        self.assertEqual(tags.read_metadata(self.second).album, "Another Book")
        with AiStore(self.cfg.ai_db_path) as store:
            self.assertEqual(store.pending_count(), (0, 0))

    async def test_bulk_acceptance_cannot_bypass_validation(self) -> None:
        client = FakeClient(
            [
                answer(self.key(), album="A Book"),
                answer(self.second_key(), author=None),
            ]
        )
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.mark_both_and_clean(pilot, client)
            await pilot.press("Y")
            await pilot.pause(0.2)
            await pilot.press("y")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.5)

        self.assertEqual(tags.read_metadata(self.book_path).album, "A Book")
        # The one that would have blanked an author did not.
        self.assertEqual(tags.read_metadata(self.second).author, "C Writer")

    async def test_bulk_acceptance_cannot_overwrite_a_newer_edit(self) -> None:
        client = FakeClient(self.replies())
        async with self.app().run_test(size=(140, 40)) as pilot:
            await self.mark_both_and_clean(pilot, client)
            tags.write_metadata(self.second, {"album": "Chosen By Hand"})
            await pilot.press("Y")
            await pilot.pause(0.2)
            await pilot.press("y")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause(0.5)

        self.assertEqual(tags.read_metadata(self.book_path).album, "A Book")
        self.assertEqual(tags.read_metadata(self.second).album, "Chosen By Hand")
        with AiStore(self.cfg.ai_db_path) as store:
            stale = [
                p
                for e in store.evaluations_for_book(self.second_key())
                for p in e.proposals
                if p.disposition is ReviewStatus.STALE
            ]
        self.assertTrue(stale)


# --------------------------------------------------------------------------- #
# Guards
# --------------------------------------------------------------------------- #


@requires_textual
class AiScreenConstruction(unittest.TestCase):
    """Every screen must be constructible.

    textual's Widget and DOMNode carry read-only properties - ``region``,
    ``visible``, ``title`` and friends - and assigning to one of them in
    ``__init__`` raises before any of the screen's own code runs.
    """

    def test_every_ai_screen_constructs(self) -> None:
        from forge.aistore import Evaluation, EvaluationStatus, Proposal
        from forge.tui.ai_screens import (
            AiProgressScreen,
            AiReviewScreen,
            ProposalEditScreen,
            ReviewItem,
            SettingsScreen,
            SettingsSnapshot,
        )

        evaluation = Evaluation(
            id=1, run_id=1, book_key="k", book_path="/b.m4b", display_name="b.m4b",
            prompt_revision_id=1, model="m", endpoint="http://box/v1",
            created_at="2026-12-07T00:00:00+00:00", status=EvaluationStatus.PROPOSED,
            proposals=(
                Proposal(id=1, evaluation_id=1, field="album", original_value="X", proposed_value="Y"),
            ),
        )

        for label, build in (
            ("SettingsScreen", lambda: SettingsScreen(SettingsSnapshot())),
            (
                "SettingsScreen(configured)",
                lambda: SettingsScreen(
                    SettingsSnapshot(
                        enabled=True, base_url="http://box/v1", model="m",
                        models=("m",), has_key=True, key_location="a keyring",
                        prompt_text="x", prompt_label="metadata_cleanup r1",
                    )
                ),
            ),
            ("AiProgressScreen", lambda: AiProgressScreen(3)),
            ("ProposalEditScreen", lambda: ProposalEditScreen("album", "Album", "X", "Y")),
            ("AiReviewScreen", lambda: AiReviewScreen([ReviewItem(evaluation=evaluation)])),
            ("AiReviewScreen(empty)", lambda: AiReviewScreen([])),
        ):
            with self.subTest(screen=label):
                build()


# The "does an attribute shadow a read-only textual property" guard lives in
# tests/test_tui.py and covers every screen module, this one included: one
# guard for one class of bug, rather than two that can drift apart.


if __name__ == "__main__":
    unittest.main()
