# ruff: noqa: ANN201, ANN206, D100, D101, D102, E501, INP001, PT009
"""Test `/tests` and `/tests/user/{username}` UI route contracts."""

import copy
import html
import random
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, ClassVar, Literal
from unittest.mock import patch

import test_support
from annotated_types import Ge
from ui_user_test_case import UiUserTestCase
from valgebra import Validator
from valgebra_jsonschema.sample import Sampler

from fishtest import views
from fishtest.http.settings import UI_STATE_COOKIE_MAX_AGE_SECONDS
from fishtest.run_cache import Prio
from fishtest.stats.gittins import is_simplification


class TestTestsHomepage(UiUserTestCase):
    username = "TestHomepageUser"

    def setUp(self):
        super().setUp()
        test_support.authenticate_client(self.client, username=self.username)

    def test_tests_homepage_hidden_workers_count_recomputes_filtered_value(self):
        now = datetime.now(UTC)
        docs = [
            {
                "username": self.username,
                "country_code": "us",
                "concurrency": 2,
                "unique_key": "joekey-aaaa-bbbb",
                "nps": 2_500_000,
                "max_memory": 4096,
                "uname": "Linux",
                "worker_arch": "x86-64",
                "gcc_version": [13, 2, 0],
                "compiler": "g++",
                "python_version": [3, 12, 0],
                "version": 100,
                "modified": False,
                "task_id": 1,
                "last_updated": now,
                "run": {"_id": "run-joe", "args": {"new_tag": "main"}},
            },
            {
                "username": "TestPeerUser",
                "country_code": "it",
                "concurrency": 4,
                "unique_key": "otherkey-cccc-dddd",
                "nps": 3_000_000,
                "max_memory": 8192,
                "uname": "Windows 11",
                "worker_arch": "x86-64",
                "gcc_version": [13, 2, 0],
                "compiler": "clang",
                "python_version": [3, 11, 0],
                "version": 101,
                "modified": False,
                "task_id": 2,
                "last_updated": now - timedelta(seconds=30),
                "run": {"_id": "run-other", "args": {"new_tag": "dev"}},
            },
        ]
        aggregate_result = ({"pending": [], "active": []}, 0.0, 0, 0, 0, 2)

        self.client.cookies.set("machines_q", "windows")
        self.client.cookies.set("machines_state", "Show")

        with (
            patch.object(
                self.rundb,
                "aggregate_unfinished_runs",
                return_value=aggregate_result,
            ),
            patch.object(self.rundb, "get_machines", return_value=docs),
        ):
            homepage = self.client.get("/tests")

        self.assertEqual(homepage.status_code, 200)
        self.assertIn("Workers - 2 (1)", homepage.text)

    def test_tests_homepage_live_run_tables_recomputes_filtered_workers_count_label(
        self,
    ):
        now = datetime.now(UTC)
        docs = [
            {
                "username": self.username,
                "country_code": "us",
                "concurrency": 2,
                "unique_key": "joekey-aaaa-bbbb",
                "nps": 2_500_000,
                "max_memory": 4096,
                "uname": "Linux",
                "worker_arch": "x86-64",
                "gcc_version": [13, 2, 0],
                "compiler": "g++",
                "python_version": [3, 12, 0],
                "version": 100,
                "modified": False,
                "task_id": 1,
                "last_updated": now,
                "run": {"_id": "run-joe", "args": {"new_tag": "main"}},
            },
            {
                "username": "TestPeerUser",
                "country_code": "it",
                "concurrency": 4,
                "unique_key": "otherkey-cccc-dddd",
                "nps": 3_000_000,
                "max_memory": 8192,
                "uname": "Windows 11",
                "worker_arch": "x86-64",
                "gcc_version": [13, 2, 0],
                "compiler": "clang",
                "python_version": [3, 11, 0],
                "version": 101,
                "modified": False,
                "task_id": 2,
                "last_updated": now - timedelta(seconds=30),
                "run": {"_id": "run-other", "args": {"new_tag": "dev"}},
            },
        ]
        runs = {"pending": [], "active": []}
        aggregate_result = (runs, 0.0, 0, 0, 0, 2)

        self.client.cookies.set("machines_q", "windows")

        with (
            patch.object(
                self.rundb,
                "aggregate_unfinished_runs",
                return_value=aggregate_result,
            ),
            patch.object(self.rundb, "get_machines", return_value=docs),
        ):
            response = self.client.get(
                "/tests?live=run_tables",
                headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            )

        # No runs left to poll for: a 200 that deletes the polling driver.
        self.assertEqual(response.status_code, 200)
        self.assertIn("Workers - 2 (1)", response.text)
        self.assertIn(
            '<div id="run-tables-poller" hx-swap-oob="delete"></div>',
            response.text,
        )
        self.assertIn(
            '<template id="finished-tbody" hx-swap-oob="innerHTML">', response.text
        )
        self.assertNotIn("<tbody", response.text)

    def test_a_run_without_workers_shows_its_itp_in_place_of_its_cores(self):
        self._create_run()
        self._create_run(approved=False)
        for path in ("/tests", f"/tests/user/{self.username}"):
            for live in (False, True):
                with self.subTest(path=path, live=live):
                    response = self.client.get(
                        f"{path}?live=run_tables" if live else path,
                        headers={"HX-Request": "true"} if live else {},
                    )
                    self.assertEqual(response.status_code, 200)
                    label = "itp: 100.0 (x1.00) prio: 0"
                    self.assertEqual(response.text.count(label), 2)
                    self.assertNotIn("cores: 0", response.text)

    def test_tests_homepage_machines_filters_render_and_persist(self):
        now = datetime.now(UTC)
        docs = [
            {
                "username": self.username,
                "country_code": "us",
                "concurrency": 2,
                "unique_key": "joekey-aaaa-bbbb",
                "nps": 2_500_000,
                "max_memory": 4096,
                "uname": "Linux",
                "worker_arch": "x86-64",
                "gcc_version": [13, 2, 0],
                "compiler": "g++",
                "python_version": [3, 12, 0],
                "version": 100,
                "modified": False,
                "task_id": 1,
                "last_updated": now,
                "run": {"_id": "run-joe", "args": {"new_tag": "main"}},
            }
        ]

        self._login_user()
        with patch.object(self.rundb, "get_machines", return_value=docs):
            set_state_response = self.client.get(
                "/tests/machines?sort=machine&order=asc&page=2&my_workers=1&q=linux"
            )

        self.assertEqual(set_state_response.status_code, 200)

        homepage = self.client.get("/tests")
        self.assertEqual(homepage.status_code, 200)
        self.assertIn('id="machines-filters"', homepage.text)
        self.assertIn('id="machines_q"', homepage.text)
        self.assertIn('placeholder="Filter any column"', homepage.text)
        self.assertIn('value="linux"', homepage.text)
        self.assertIn('id="machines_my_workers"', homepage.text)
        self.assertIn('id="machines_sort" name="sort" value="machine"', homepage.text)
        self.assertIn('id="machines_order" name="order" value="asc"', homepage.text)
        self.assertIn('id="machines_page" name="page" value="1"', homepage.text)
        self.assertIn("checked", homepage.text)
        self.assertIn(
            f'data-toggle-cookie-max-age="{UI_STATE_COOKIE_MAX_AGE_SECONDS}"',
            homepage.text,
        )
        self.assertIn("static/js/tests_homepage.js", homepage.text)
        self.assertNotIn("document.activeElement?.id !== 'machines_q'", homepage.text)
        self.assertIn(
            "visibilitychange[document.visibilityState === 'visible' && document.getElementById('machines-panel').classList.contains('show')] from:document",
            homepage.text,
        )
        self.assertIn('hx-get="/tests?live=run_tables"', homepage.text)

    def test_tests_user_page_uses_canonical_live_run_tables_url(self):
        self._create_run()

        response = self.client.get(f"/tests/user/{self.username}?success_only=1")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'hx-get="/tests/user/{self.username}?success_only=1&amp;live=run_tables"',
            response.text,
        )

    def test_tests_user_page_live_url_omits_stray_username_query(self):
        self._create_run()

        response = self.client.get(
            f"/tests/user/{self.username}?username=TestPeerUser&success_only=1",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'hx-get="/tests/user/{self.username}?success_only=1&amp;live=run_tables"',
            response.text,
        )
        self.assertNotIn("username=TestPeerUser", response.text)

    def test_tests_user_hx_filter_fragment_keeps_notification_and_toggle_hooks(self):
        self._create_run()

        response = self.client.get(
            f"/tests/user/{self.username}?success_only=1",
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('id="tests-user-filters"', response.text)
        self.assertIn('id="notification_', response.text)
        self.assertIn('data-toggle-cookie-name="', response.text)
        self.assertIn(
            f'data-toggle-cookie-max-age="{UI_STATE_COOKIE_MAX_AGE_SECONDS}"',
            response.text,
        )

    def test_notifications_js_reinitializes_after_htmx_swaps(self):
        js_path = (
            Path(__file__).resolve().parents[1]
            / "fishtest"
            / "static"
            / "js"
            / "notifications.js"
        )
        js_source = js_path.read_text(encoding="utf-8")

        self.assertNotIn("onHtmxSwap(", js_source)
        self.assertNotIn("htmx:oobAfterSwap", js_source)
        self.assertNotIn('addEventListener("htmx:after:init"', js_source)
        self.assertIn('notification.dataset.notificationReady = "1"', js_source)

        # htmx calls back for <body> at init and for every root a swap inserts.
        self.assertIn("htmx.onLoad(initializeNotificationButtons);", js_source)
        # Without htmx the page initializes its bells once, from the document.
        self.assertIn("if (window.htmx) {", js_source)
        self.assertEqual(js_source.count("initializeNotificationButtons(document)"), 1)

    def test_htmx_swap_helpers_filter_by_target_and_status(self):
        js_path = (
            Path(__file__).resolve().parents[1]
            / "fishtest"
            / "static"
            / "js"
            / "application.js"
        )
        js_source = js_path.read_text(encoding="utf-8")

        self.assertIn("function onHtmxSwap(matches, callback)", js_source)
        self.assertIn('document.addEventListener("htmx:before:swap"', js_source)

        # Interleaved responses: the pair is joined through detail.ctx.
        self.assertIn("const pending = new WeakMap();", js_source)
        self.assertIn("pending.get(ctx)", js_source)
        self.assertIn("pending.set(ctx, targets)", js_source)
        self.assertIn("pending.delete(ctx)", js_source)

        self.assertIn("function htmxSwapSucceeded(event)", js_source)
        self.assertIn("status < 400", js_source)

        self.assertIn("function resolveHtmxSwapTarget(target)", js_source)
        self.assertIn("document.getElementById(target.id)", js_source)
        self.assertIn("targets.map(resolveHtmxSwapTarget).filter(Boolean)", js_source)

    def test_aborted_requests_are_distinguished_from_failures(self):
        js_dir = Path(__file__).resolve().parents[1] / "fishtest" / "static" / "js"
        js_source = (js_dir / "application.js").read_text(encoding="utf-8")

        self.assertIn("function htmxRequestAborted(event)", js_source)
        self.assertIn('"AbortError"', js_source)

        # Every htmx:error handler that resets load state must consult it.
        detail = (
            Path(__file__).resolve().parents[1]
            / "fishtest"
            / "templates"
            / "tests_view.html.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("htmxRequestAborted(event)", detail)

    def test_page_shell_survives_a_history_restore(self):
        # A back or forward navigation swaps a refetched <body> and runs its
        # inline scripts again, and every element a listener was bound to at
        # load time is replaced. Pushed views therefore carry no inline
        # script in <body>, and the shell controls are delegated.
        for url in (
            "/nns",
            "/contributors",
            "/contributors/monthly",
            "/workers/show",
            "/actions",
            "/tests/finished",
            f"/tests/user/{self.username}",
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = response.text[response.text.index("<body") :]
                for chunk in body.split("<script")[1:]:
                    tag = chunk.split(">", 1)[0]
                    self.assertIn("src=", tag, "inline <script> inside <body>")

        js_path = (
            Path(__file__).resolve().parents[1]
            / "fishtest"
            / "static"
            / "js"
            / "application.js"
        )
        js_source = js_path.read_text(encoding="utf-8")
        for selector in (
            "#sun",
            "#moon",
            "#logout",
            "#fallback_button",
            "#error_button",
        ):
            self.assertIn(f'e.target.closest("{selector}")', js_source)
        self.assertNotIn('getElementById("logout")?.addEventListener', js_source)
        self.assertNotIn('addEventListener("click", () => setTheme(', js_source)

    def test_error_responses_do_not_push_url_or_retitle_the_page(self):
        js_path = (
            Path(__file__).resolve().parents[1]
            / "fishtest"
            / "static"
            / "js"
            / "application.js"
        )
        js_source = js_path.read_text(encoding="utf-8")

        # The swap and the history push are declared on the body element, so
        # only the title and the out-of-band elements are left to the guard.
        self.assertNotIn("htmx:before:history:update", js_source)
        self.assertIn('ctx.title = "";', js_source)
        self.assertIn("event.detail.tasks.length = 0;", js_source)

        base = (
            Path(__file__).resolve().parents[1]
            / "fishtest"
            / "templates"
            / "base.html.j2"
        ).read_text(encoding="utf-8")
        self.assertIn('hx-status:4xx:inherited="swap:none push:false"', base)
        self.assertIn('hx-status:5xx:inherited="swap:none push:false"', base)
        self.assertNotIn("noSwap", base)

    def test_swap_listeners_do_not_react_to_unrelated_requests(self):
        js_dir = Path(__file__).resolve().parents[1] / "fishtest" / "static" / "js"

        # The sidebar badge polls on every page, so a bare listener fires on a
        # timer in every one of these files. notifications.js reacts to every
        # inserted root through htmx.onLoad() instead of a swap listener, and
        # tests_homepage.js triggers a load and listens to no swap at all.
        for name in (
            "contributors.js",
            "live_elo.js",
            "spsa.js",
            "notifications.js",
            "tests_homepage.js",
        ):
            with self.subTest(script=name):
                source = (js_dir / name).read_text(encoding="utf-8")
                self.assertNotIn('addEventListener("htmx:after:swap"', source)
                if name not in {"notifications.js", "tests_homepage.js"}:
                    self.assertIn("onHtmxSwap(", source)


# A run with any arguments the filters read, and the values it has.
_RUN = {
    "type": "object",
    "properties": {
        "kind": {"enum": ["sprt", "spsa", "numgames"]},
        "base": {"type": "number", "minimum": 0.01, "maximum": 1000},
        "increment": {"type": "number", "minimum": 0, "maximum": 10},
        "threads": {"type": "integer", "minimum": 1, "maximum": 256},
        "elo0": {"type": "number", "minimum": -10, "maximum": 10},
        "elo1": {"type": "number", "minimum": -10, "maximum": 10},
        "priority": {"type": "integer", "minimum": -100, "maximum": 100},
    },
}
_RUN["required"] = list(_RUN["properties"])
_TC = Literal["stc", "ltc", "vltc"]
_THREADS = Literal["st", "smp"]
_PRIO = Literal["prio-negative", "prio-zero", "prio-positive"]
_FILTER_VALUES = Validator(
    tuple[Literal["sprt"], Literal["gain", "simply"], _TC, _THREADS, _PRIO]
    | tuple[Literal["spsa", "numgames"], _TC, _THREADS, _PRIO],
)


class TestRunFilters(UiUserTestCase):
    """The filters of the Active and the Queued tables."""

    username = "TestRunFiltersUser"
    # The runs of a table, in its order, and the values of each.
    RUNS = (
        ("10+0.1", 1, 1, (0.0, 2.0), "sprt gain stc st prio-positive"),
        ("10+0.1", 1, 0, (-1.75, 0.25), "sprt simply stc st prio-zero"),
        ("5+0.05", 8, 0, (0.0, 2.0), "sprt gain stc smp prio-zero"),
        ("60+0.6", 1, 0, (0.5, 2.5), "sprt gain ltc st prio-zero"),
        ("60+0.6", 1, 0, (-1.75, 0.25), "sprt simply ltc st prio-zero"),
        ("20+0.2", 8, 0, (-1.75, 0.25), "sprt simply ltc smp prio-zero"),
        ("180+1.8", 1, 0, "spsa", "spsa vltc st prio-zero"),
        ("60+0.6", 8, -1, None, "numgames vltc smp prio-negative"),
        ("10+0.1", 2, -10, (-1.0, 1.0), "sprt gain stc smp prio-negative"),
    )
    # The places of the runs of the user in this list
    MINE = frozenset({1, 4, 8})
    PANELS = (("active", "Active"), ("paused", "Queued"))
    GROUPS: ClassVar = views._RUN_FILTER_GROUPS | views._AUTHOR_FILTER_GROUP
    VALUES: ClassVar = frozenset().union(*GROUPS.values())

    def setUp(self):
        super().setUp()
        test_support.authenticate_client(self.client, username=self.username)

    def _runs(self, workers):
        runs = []
        for i, (tc, threads, priority, test, _) in enumerate(self.RUNS):
            args = {"tc": tc, "threads": threads}
            args["username"] = self.username if i in self.MINE else "SomeOtherUser"
            args["priority"] = priority
            args |= {"new_tag": f"branch-{i}", "tests_repo": self.tests_repo}
            args |= dict.fromkeys(("resolved_base", "resolved_new"), "0" * 40)
            args |= {"base_tag": "master", "num_games": 1000}
            if test == "spsa":
                args["spsa"] = {"iter": 1, "num_iter": 10}
            elif test:
                bounds = {"elo0": test[0], "elo1": test[1], "llr": 0.0}
                limits = {"lower_bound": -2.94, "upper_bound": 2.94, "state": ""}
                args["sprt"] = bounds | limits
            runs.append(
                {
                    "_id": f"{workers}-{i}",
                    "args": args,
                    "start_time": datetime.now(UTC),
                    "finished": False,
                    "approved": True,
                    "cores": 8 * workers,
                    "workers": workers,
                    "results": {"wins": 0, "losses": 0, "draws": 0},
                },
            )
        return runs

    def _tables(self, *, empty=False, path="/tests"):
        """Return the page and the answer of its poll."""
        runs = {"pending": self._runs(0), "active": self._runs(1)}
        if empty:
            runs = {"pending": [], "active": []}
        with patch.object(
            self.rundb,
            "aggregate_unfinished_runs",
            return_value=(runs, 0.0, 0, 0, 0, 0),
        ):
            page = self.client.get(path)
            poll = self.client.get(
                f"{path}?live=run_tables",
                headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            )
        self.assertEqual((page.status_code, poll.status_code), (200, 200))
        return page.text, poll.text

    def _rows(self, text, panel):
        """Return the values of each row of a table, and whether it is hidden."""
        body = re.search(rf'id="{panel}-tbody".*?</(tbody|template)>', text, re.DOTALL)
        rows = re.findall(
            r'<tr id="run-[^"]+" data-filter-values="([^"]+)"( hidden)?>',
            body.group(0),
        )
        return [(values, bool(hidden)) for values, hidden in rows]

    def test_the_values_of_a_run(self):
        # A value is in one group only.
        self.assertEqual(len(self.VALUES), sum(map(len, self.GROUPS.values())))
        self.assertEqual(
            [" ".join(views._run_filter_values(run)) for run in self._runs(0)],
            [values for *_, values in self.RUNS],
        )
        for drawn in Sampler(_RUN, random.Random(1)).draw(_RUN, 500):  # noqa: S311
            with self.subTest(drawn=drawn):
                tc = f"{drawn['base']:.2f}+{drawn['increment']:.2f}"
                args = {key: drawn[key] for key in ("threads", "priority")}
                args["tc"] = tc
                if drawn["kind"] == "sprt":
                    args["sprt"] = {key: drawn[key] for key in ("elo0", "elo1")}
                elif drawn["kind"] == "spsa":
                    args["spsa"] = {}
                values = views._run_filter_values({"args": args})
                _FILTER_VALUES.validate(values)
                self.assertEqual(values[0], drawn["kind"])
                if sprt := args.get("sprt"):
                    simplification = is_simplification("STC", sprt)
                    self.assertEqual("simply" in values, simplification)
                self.assertLessEqual(set(values), self.VALUES)

    def test_the_tc_and_the_threads_are_the_test_types_of_the_form(self):
        form = Path(views.__file__).with_name("templates") / "tests_run.html.j2"
        types = re.findall(
            r'"name": "(V?[SL]TC)( SMP)?",\s+"tc": "([^"]+)".*?"threads": (\d+)',
            form.read_text(encoding="utf-8"),
            re.DOTALL,
        )
        self.assertEqual(len(types), 6)
        for name, smp, tc, threads in types:
            with self.subTest(name=name + smp):
                args = {"tc": tc, "threads": int(threads), "priority": 0}
                want = ("numgames", name.lower(), "smp" if smp else "st", "prio-zero")
                self.assertEqual(views._run_filter_values({"args": args}), want)

    def test_a_ratio_on_the_border_of_the_form_has_one_class(self):
        # Ratios of 4 in the reals, and a little above it as a float
        for tc, threads in (("8+0.08", 5), ("4+0.04", 10), ("2+0.02", 20)):
            args = {"tc": tc, "threads": threads, "priority": 0}
            self.assertIn("stc", views._run_filter_values({"args": args}))

    def test_a_table_hides_the_runs_with_an_unchecked_value(self):
        values = [
            f"{values} {'mine' if i in self.MINE else 'others'}"
            for i, (*_, values) in enumerate(self.RUNS)
        ]
        for cookie, shown in (
            ("", 9),
            ("spsa", 8),
            ("gain", 5),
            ("simply,spsa,numgames", 4),
            # The STC SMP is an STC with more threads.
            ("st,ltc,vltc", 2),
            ("prio-zero", 3),
            ("prio-negative,prio-positive", 6),
            ("sprt,spsa,numgames", 0),
            ("others", 3),
            ("mine", 6),
            ("others,prio-negative", 2),
            # A value no run has, and one that is not a checkbox.
            (",<b>,all", 9),
        ):
            hidden = self.VALUES & set(cookie.split(","))
            want = [(v, not hidden.isdisjoint(v.split())) for v in values]
            self.assertEqual(sum(not is_hidden for _, is_hidden in want), shown)
            for panel, heading in self.PANELS:
                with self.subTest(cookie=cookie, panel=panel):
                    self.client.cookies.clear()
                    test_support.authenticate_client(
                        self.client, username=self.username
                    )
                    self.client.cookies.set(f"{panel}_hidden_runs", cookie)
                    count = f"9 ({shown})" if hidden else "9"
                    page, poll = self._tables()
                    for text in (page, poll):
                        # The rows stay in the order of the table.
                        self.assertEqual(self._rows(text, panel), want)
                        self.assertIn(f">{heading} - {count} tests</span>", text)
                        # The other table has a cookie of its own.
                        other = "paused" if panel == "active" else "active"
                        rows = self._rows(text, other)
                        self.assertEqual(rows, [(v, False) for v in values])
                    for value in self.VALUES:
                        box = re.search(
                            rf'id="{panel}-filter-{value}"[^>]*>', page
                        ).group(0)
                        self.assertEqual(" checked" in box, value not in hidden)
                    box = re.search(rf'id="{panel}-filter-all"[^>]*>', page).group(0)
                    self.assertEqual(" checked" in box, not hidden)

    def test_an_anonymous_visitor_has_no_author_checkboxes(self):
        self.client.cookies.clear()
        # What the user saved before the logout hides no run.
        self.client.cookies.set("paused_hidden_runs", "others,spsa")
        runs = {"pending": self._runs(0), "active": self._runs(1)}
        with patch.object(
            self.rundb,
            "aggregate_unfinished_runs",
            return_value=(runs, 0.0, 0, 0, 0, 0),
        ):
            page = self.client.get("/tests").text
        rows = self._rows(page, "paused")
        self.assertEqual(rows, [(values, "spsa" in values) for *_, values in self.RUNS])
        self.assertIn(">Queued - 9 (8) tests</span>", page)
        for panel, _ in self.PANELS:
            self.assertIn(f'id="{panel}-filter-gain"', page)
            self.assertNotIn(f'id="{panel}-filter-others"', page)

    def test_the_filters_are_on_the_homepage_with_or_without_runs(self):
        for empty in (False, True):
            page, _ = self._tables(empty=empty)
            for panel, _ in self.PANELS:
                self.assertIn(f'id="{panel}-filter-gain"', page)
        self.assertNotIn('id="pending-filter-', page)
        page, poll = self._tables(path=f"/tests/user/{self.username}")
        for text in (page, poll):
            self.assertNotIn("-filter-gain", text)
            self.assertNotIn("data-filter-values", text)

    def test_the_script_gets_the_tables_and_the_cookies(self):
        page, _ = self._tables()
        self.assertRegex(
            page, r'<script src="/static/js/run_filters\.js[^"]*"></script>'
        )
        blocks = re.findall(r'<div class="run-filters mb-2"([^>]*)>', page)
        found = [dict(re.findall(r'data-([a-z-]+)="([^"]*)"', b)) for b in blocks]
        want = [
            {
                "panel": panel,
                "heading": heading,
                "hidden-cookie": f"{panel}_hidden_runs",
                "panel-cookie": f"{panel}_run_filters_panel",
                "cookie-max-age": str(UI_STATE_COOKIE_MAX_AGE_SECONDS),
            }
            for panel, heading in self.PANELS
        ]
        self.assertCountEqual(found, want)
        for panel, _ in self.PANELS:
            for target in ("tbody", "count"):
                self.assertEqual(page.count(f'id="{panel}-{target}"'), 1)

    def test_the_checkboxes_stay_out_of_view(self):
        self.client.cookies.set("paused_run_filters_panel", "hidden")
        page, _ = self._tables()
        self.assertRegex(page, r'id="paused-filters-panel"\s+class="[a-z-]+" hidden>')
        self.assertRegex(page, r'id="active-filters-panel"\s+class="[a-z-]+">')
        self.assertEqual(
            page.count(
                'aria-expanded="false"\n          aria-controls="paused-filters-panel"'
            ),
            1,
        )

    def test_a_run_list_has_no_delete_button(self):
        original_state = self._set_approver_state()
        self.addCleanup(self._restore_approver_state, *original_state)
        for path in ("/tests", f"/tests/user/{self.username}"):
            for text in self._tables(path=path):
                self.assertNotIn("/tests/delete", text)

    def test_the_queued_table_is_in_a_scrolling_window(self):
        window = (
            r'<div class="overflow-auto queue-panel-scroll mb-3" tabindex="0"'
            r' role="region" aria-labelledby="paused-count">\s+<table[^>]*>'
        )
        for path in ("/tests", f"/tests/user/{self.username}"):
            page, _ = self._tables(path=path)
            self.assertEqual(page.count("queue-panel-scroll"), 1)
            self.assertRegex(page, window + r'\s+<thead></thead>\s+<tbody id="paused-')


_QUEUE = {
    "type": "array",
    "minItems": 1,
    "maxItems": 30,
    "items": {
        "type": "object",
        "properties": {
            "mine": {"type": "boolean"},
            "approved": {"type": "boolean"},
            "workers": {"type": "integer", "minimum": 0, "maximum": 1},
            "llr": {"type": "number", "minimum": -3, "maximum": 3},
            "priority": {"type": "integer", "minimum": -1, "maximum": 1},
            "itp": {"type": "integer", "minimum": 99, "maximum": 101},
            # Printable text of some lines, with markup
            "info": {"type": "string", "pattern": "^([ -~]|\n|<br>|&lt;){0,300}$"},
        },
    },
}
_QUEUE["items"]["required"] = list(_QUEUE["items"]["properties"])
# The position, the id and the state of a row.
_ROWS = Validator(list[tuple[Annotated[int, Ge(1)], str, bool]])


# The message of a run in a table that cuts it, with the button that the script shows.
_CUT_MESSAGE = (
    r'^\s*<div class="run-info-cut">\s*<div>(.*)</div>\s*'
    r"<button[^>]*\shidden\s*>more</button>\s*</div>\s*$"
)


class TestRunPositions(UiUserTestCase):
    """The position of a run in the tables of the unfinished runs."""

    username = "TestRunPositionsUser"
    POSITION = r'class="run-position">(\d+)</td>'
    HEADINGS: ClassVar = {
        "pending": "Pending approval",
        "paused": "Queued",
        "active": "Active",
    }
    DATE = r'class="run-date">\s+(\d\d-\d\d-\d\d)\s+</td>'

    def setUp(self):
        super().setUp()
        test_support.authenticate_client(self.client, username=self.username)

    def _runs(self, queue):
        now = datetime.now(UTC)
        sprt = {"elo0": 0.0, "elo1": 2.0, "lower_bound": -2.94, "upper_bound": 2.94}
        sprt |= {"alpha": 0.05, "beta": 0.05, "state": ""}
        results = {"wins": 0, "losses": 0, "draws": 0, "pentanomial": 5 * [0]}
        return [
            {
                "_id": f"{i:024x}",
                "args": {
                    "username": self.username if run["mine"] else "SomeOtherUser",
                    "priority": run["priority"],
                    "itp": run["itp"],
                    "tc": "10+0.1",
                    "threads": 1,
                    "num_games": 1000,
                    "new_tag": "branch",
                    "base_tag": "master",
                    "resolved_base": "0" * 40,
                    "resolved_new": "0" * 40,
                    "tests_repo": self.tests_repo,
                    "sprt": sprt | {"llr": run["llr"]},
                    "info": run["info"],
                },
                "start_time": now - timedelta(minutes=i),
                "finished": False,
                "approved": run["approved"],
                "workers": run["workers"],
                "cores": run["workers"],
                "results": results,
            }
            for i, run in enumerate(queue)
        ]

    def _panel(self, run):
        """Return the panel of a run that is not finished."""
        if run["workers"]:
            return "active"
        return "paused" if run["approved"] else "pending"

    def _tables(self, path, runs):
        """Return the rows of each table in the page, after a check of the poll.

        The heading of a table counts its rows, and the poll of a page with no rows is
        the last one. A row has the whole message of its run, and a button for it where
        the style cuts the message: in every table but the one of the pending runs.
        """
        messages = {run["_id"]: run["args"]["info"] for run in runs}
        tables = []
        for url, headers in (
            (path, {}),
            (
                f"{path}?live=run_tables",
                {"HX-Request": "true", "HX-Request-Type": "partial"},
            ),
        ):
            with patch.object(
                self.rundb,
                "get_unfinished_runs",
                return_value=copy.deepcopy(runs),
            ):
                text = self.client.get(url, headers=headers).text
            tables.append({})
            for panel in ("pending", "paused", "active"):
                body = re.search(
                    rf'id="{panel}-tbody".*?</(?:tbody|template)>', text, re.DOTALL
                ).group(0)
                self.assertNotIn("run-date", body)
                rows = re.findall(
                    rf'<tr id="run-(\w+)"([^>]*)>\s+<td [^>]*{self.POSITION}', body
                )
                self.assertEqual(len(rows), body.count("<tr id="))
                tables[-1][panel] = [
                    (int(position), run_id, attributes.endswith(" hidden"))
                    for run_id, attributes, position in rows
                ]
                _ROWS.validate(tables[-1][panel])
                cells = re.findall(r'<td class="run-info">(.*?)</td>', body, re.DOTALL)
                for (run_id, *_), cell in zip(rows, cells, strict=True):
                    cut = re.search(_CUT_MESSAGE, cell, re.DOTALL)
                    self.assertEqual(cut is None, panel == "pending")
                    self.assertEqual("<button" in cell, panel != "pending")
                    message = cut.group(1) if cut else cell
                    self.assertEqual(
                        html.unescape(message.replace("<br>", "\n")).strip(),
                        messages[run_id].strip(),
                    )
                if not headers:
                    # The page of a user has the number of each row too.
                    table = text[: text.index(f'<tbody id="{panel}-tbody"')]
                    self.assertEqual(
                        "run-table-numbered" in table[table.rindex("<table") :],
                        panel == "pending" or path != "/tests",
                    )
                count = str(len(rows))
                if path == "/tests" and f"{panel}_hidden_runs" in self.client.cookies:
                    count += f" ({sum(not hidden for *_, hidden in tables[-1][panel])})"
                heading = re.search(rf'id="{panel}-count"[^>]*>\s*([^<]+?)\s*<', text)
                self.assertEqual(
                    heading.group(1), f"{self.HEADINGS[panel]} - {count} tests"
                )
        self.assertEqual(*tables)
        last = '<div id="run-tables-poller" hx-swap-oob="delete">' in text
        self.assertEqual(last, not any(tables[0].values()))
        return tables[0]

    def test_a_position_is_the_same_on_every_page_and_with_filters(self):
        user_path = f"/tests/user/{self.username}"
        drawn = Sampler(_QUEUE, random.Random(1)).draw(_QUEUE, 12)  # noqa: S311
        # A user with no unfinished runs
        drawn.append([run | {"mine": False} for run in drawn[0]])
        for queue in drawn:
            with self.subTest(queue=queue):
                runs = self._runs(queue)
                mine = {
                    r["_id"] for r in runs if r["args"]["username"] == self.username
                }
                queued = [r for r in runs if self._panel(r) == "paused"]
                keys = {
                    r["_id"]: (
                        -r["args"]["priority"],
                        -r["args"]["itp"],
                        r["start_time"],
                    )
                    for r in runs
                }
                self.client.cookies.delete("active_hidden_runs")
                self.client.cookies.delete("paused_hidden_runs")
                tables = self._tables("/tests", runs)
                for panel, rows in tables.items():
                    want = {r["_id"] for r in runs if self._panel(r) == panel}
                    self.assertEqual({run_id for _, run_id, _ in rows}, want)
                    places = [position for position, *_ in rows]
                    if panel == "pending":
                        self.assertEqual(places, sorted(places))
                    else:
                        self.assertEqual(places, list(range(1, len(rows) + 1)))
                    # Workers take these approved runs before the run.
                    for position, run_id, _ in rows if panel != "active" else ():
                        before = [r for r in queued if keys[r["_id"]] < keys[run_id]]
                        self.assertEqual(position, len(before) + 1)

                # The page of the user has the same positions, for a part of the rows.
                self.assertEqual(
                    self._tables(user_path, runs),
                    {
                        k: [r for r in rows if r[1] in mine]
                        for k, rows in tables.items()
                    },
                )

                # A filter hides rows and leaves the positions.
                for panel in ("active", "paused"):
                    self.client.cookies.set(f"{panel}_hidden_runs", "prio-zero")
                zero = {r["_id"] for r in runs if r["args"]["priority"] == 0}
                self.assertEqual(
                    self._tables("/tests", runs),
                    {
                        panel: [
                            (n, i, panel != "pending" and i in zero) for n, i, _ in rows
                        ]
                        for panel, rows in tables.items()
                    },
                )

    def test_a_finished_run_shows_its_date(self):
        finished = self.rundb.get_run(self._create_run())
        self.rundb.set_inactive_run(finished)
        date = finished["start_time"].strftime("%y-%m-%d")
        for failed, panel in ((False, "finished"), (True, "failed")):
            finished["failed"] = failed
            self.rundb.buffer(finished, priority=Prio.SAVE_NOW)
            for path in ("/tests", f"/tests/user/{self.username}"):
                with self.subTest(panel=panel, path=path):
                    text = self.client.get(path).text
                    row = re.search(
                        rf'id="{panel}-tbody">\s+<tr id="run-{finished["_id"]}">.*?</tr>',
                        text,
                        re.DOTALL,
                    ).group(0)
                    self.assertEqual(re.findall(self.DATE, row), [date])
                    self.assertNotIn("run-position", row)
                    self.assertEqual("run-info-more" in row, panel == "finished")

    def test_a_swap_leaves_the_popover_of_the_messages(self):
        for path in (
            "/tests",
            "/tests?page=2",
            f"/tests/user/{self.username}",
            "/tests/finished",
        ):
            with self.subTest(path=path):
                page = self.client.get(path).text
                self.assertEqual(page.count('id="run-info-popover"'), 1)
                self.assertEqual(page.count("/static/js/run_info.js"), 1)
                fragment = self.client.get(path, headers={"HX-Request": "true"}).text
                if "<html" not in fragment:
                    self.assertNotIn("run-info-popover", fragment)
                    self.assertNotIn("run_info.js", fragment)
