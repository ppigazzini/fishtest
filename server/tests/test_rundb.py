"""Test RunDb persistence and run lifecycle behavior."""

import copy
import gzip
import json
import random
import sys
import unittest
from datetime import UTC, datetime, timedelta
from itertools import product
from typing import Annotated
from unittest import mock

import annotated_types as at
import test_support
from bson.objectid import ObjectId
from pymongo import DESCENDING
from pymongo.errors import ExecutionTimeout
from valgebra import Validator
from valgebra_jsonschema.sample import Sampler

import fishtest.github_api as gh
from fishtest.api import WORKER_VERSION
from fishtest.run_cache import Prio
from fishtest.rundb import author_malus, cpu_bonus
from fishtest.schemas import (
    FLOAT_MAX,
    REPORT_LIMIT,
    books_schema,
    run_args_schema,
    runs_schema,
    ufloat,
)
from fishtest.spsa_handler import _pack_flips, _unpack_flips
from fishtest.stats import stat_util
from fishtest.util import remaining_hours

# The hours that a run or a queue has left: a number, which a TC can take past the
# float range. The malus is what multiplies an index.
HOURS = Validator(Annotated[int | float, at.Ge(0)])
MALUS = Validator(Annotated[float, at.Ge(0.0), at.Le(1.0)])
BONUS = Validator(Annotated[float, at.Ge(1.0), at.Le(1.2)])
# What the kvstore holds for the authors of the open runs: the product of the two.
AUTHOR_FACTORS = Validator(dict[str, Annotated[float, at.Ge(0.0), at.Le(1.2)]])

# A thread at the reference speed gives up to 24 CPU hours a day.
CPU_HOURS = {"type": "number", "minimum": 0, "maximum": 1_000_000}

# The runs of an author, those of the others, and the hours to empty the queue.
_COUNT = {"type": "integer", "minimum": 0, "maximum": 10_000}
_MALUS_FIELDS = {
    "runs": _COUNT,
    "others": _COUNT,
    "hours": {
        "anyOf": [
            {"type": "number", "minimum": 0, "maximum": 10_000},
            {"enum": [0.0, FLOAT_MAX]},
        ]
    },
}
MALUS_CALL = {
    "type": "object",
    "properties": _MALUS_FIELDS,
    "required": list(_MALUS_FIELDS),
}


class CreateRunDBTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rundb = test_support.get_rundb()
        test_support.cleanup_test_rundb(
            cls.rundb,
            clear_pgndb=True,
            clear_runs=True,
            drop_runs=True,
            close_conn=False,
        )

    @classmethod
    def tearDownClass(cls):
        test_support.cleanup_test_rundb(
            cls.rundb,
            clear_pgndb=True,
            clear_runs=True,
            drop_runs=True,
        )

    def setUp(self):
        random.seed()
        self.remote_addr = "127.0.0.1"
        self.rundb.runs.create_index(
            [("last_updated", DESCENDING), ("tc_base", DESCENDING)],
            name="finished_ltc_runs",
            partialFilterExpression={
                "finished": True,
                "tc_base": {"$gte": self.rundb.ltc_lower_bound},
                "deleted": False,
            },
        )
        self.rundb.runs.create_index(
            [("args.info", "text")],
            name="finished_runs_text",
            default_language="none",
            partialFilterExpression={"finished": True, "deleted": False},
        )
        self.chunk_size = 200
        self.worker_info = {
            "uname": "Linux 5.11.0-40-generic",
            "architecture": ["64bit", "ELF"],
            "concurrency": 1,
            "max_memory": 5702,
            "min_threads": 1,
            "username": "TestWorkerUser",
            "version": WORKER_VERSION,
            "python_version": [
                sys.version_info.major,
                sys.version_info.minor,
                sys.version_info.micro,
            ],
            "gcc_version": [
                9,
                3,
                0,
            ],
            "unique_key": "amaya-5a28-4b7d-b27b-d78d97ecf11a",
            "near_github_api_limit": False,
            "modified": True,
            "ARCH": "?",
            "nps": 0.0,
            "remote_addr": self.remote_addr,
        }

    def tearDown(self):
        self.rundb.runs.delete_many({"args.username": "TestRunDbUser"})

    def _create_test_run(
        self,
        *,
        tc: str = "10+0.01",
        finished: bool = False,
        tests_repo: str = "https://github.com/15408be06cfa0ff6/Stockfish",
        master_repo: str | None = None,
        sprt: dict | None = None,
    ) -> str:
        num_tasks = 4
        num_games = num_tasks * self.chunk_size

        run_id = self.rundb.new_run(
            "master",
            "master",
            num_games,
            tc,
            tc,
            "book.pgn",
            "10",
            1,
            "",
            "",
            info="The ultimate patch",
            resolved_base="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            resolved_new="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            msg_base="Bad stuff",
            msg_new="Super stuff",
            base_signature="123456",
            new_signature="654321",
            base_nets=["nn-0000000000a0.nnue"],
            new_nets=["nn-0000000000a0.nnue", "nn-0000000000a1.nnue"],
            rescheduled_from="653db116cc309ae839563103",
            tests_repo=tests_repo,
            master_repo=master_repo,
            auto_purge=False,
            username="TestRunDbUser",
            start_time=datetime.now(UTC),
            sprt=sprt,
        )

        run = self.rundb.get_run(run_id)
        run["finished"] = finished
        task = {
            "num_games": self.chunk_size,
            "stats": {"wins": 0, "draws": 0, "losses": 0, "crashes": 0},
            "pending": True,
            "active": True,
        }
        run["tasks"].append(task)
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        return run_id

    def test_10_create_run(self):
        run_id_stc = self._create_test_run(finished=True)
        run_id_ltc = self._create_test_run()
        run = self.rundb.get_run(run_id_ltc)
        print(run["tasks"][0])
        self.assertTrue(run["tasks"][0]["active"])
        run["tasks"][0]["active"] = True
        run["tasks"][0]["worker_info"] = self.worker_info
        run["workers"] = run["cores"] = 1
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)

        self.assertTrue(self.rundb.get_run(run_id_stc)["finished"])

        for run in self.rundb.get_unfinished_runs():
            if run["args"]["username"] == "TestRunDbUser":
                print(run["args"])

    def test_11_get_unfinished_runs_keeps_default_projection_lightweight(self):
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        run["args"]["spsa"] = {
            "iter": 7,
            "param_history": [[{"theta": 12.0, "R": 0.08, "c": 1.5}]],
        }
        run["bad_tasks"] = [
            {"num_games": 0, "stats": {"wins": 0, "draws": 0, "losses": 0}}
        ]
        run["tasks"][0]["worker_info"] = self.worker_info
        run["tasks"][0]["last_updated"] = datetime.now(UTC)
        run["tasks"][0]["stats"] = {
            "wins": 1,
            "draws": self.chunk_size - 2,
            "losses": 1,
            "crashes": 0,
        }
        run["workers"] = run["cores"] = 1
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)

        unfinished_run = next(
            run for run in self.rundb.get_unfinished_runs() if str(run["_id"]) == run_id
        )

        self.assertNotIn("tasks", unfinished_run)
        self.assertNotIn("bad_tasks", unfinished_run)
        self.assertEqual(unfinished_run["args"]["spsa"]["iter"], 7)
        self.assertNotIn("param_history", unfinished_run["args"]["spsa"])

    def test_12_get_unfinished_runs_for_stats_returns_task_projection(self):
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        run["tasks"][0]["worker_info"] = self.worker_info
        run["tasks"][0]["last_updated"] = datetime.now(UTC)
        run["tasks"][0]["stats"] = {
            "wins": 2,
            "draws": self.chunk_size - 4,
            "losses": 2,
            "crashes": 0,
        }
        run["workers"] = run["cores"] = 1
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)

        unfinished_run = next(
            run
            for run in self.rundb.get_unfinished_runs_for_stats()
            if str(run["_id"]) == run_id
        )

        self.assertIn("tasks", unfinished_run)
        self.assertNotIn("results", unfinished_run)
        self.assertEqual(
            set(unfinished_run["args"].keys()),
            {"username", "tc", "threads"},
        )
        self.assertEqual(
            unfinished_run["tasks"][0]["worker_info"],
            {"username": self.worker_info["username"]},
        )
        self.assertIn("last_updated", unfinished_run["tasks"][0])
        self.assertIn("num_games", unfinished_run["tasks"][0])
        self.assertIn("stats", unfinished_run["tasks"][0])
        self.assertNotIn("active", unfinished_run["tasks"][0])

    def test_13_get_unfinished_runs_username_filter_is_pushed_to_query(self):
        self._create_test_run()
        self.addCleanup(
            self.rundb.runs.delete_many,
            {"args.username": "OtherRunDbUser"},
        )
        other_run_id = self.rundb.new_run(
            "master",
            "master",
            self.chunk_size * 4,
            "10+0.01",
            "10+0.01",
            "book.pgn",
            "10",
            1,
            "",
            "",
            info="The other patch",
            resolved_base="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            resolved_new="347d613b0e2c47f90cbf1c5a5affe97303f1ac3d",
            msg_base="Bad stuff",
            msg_new="Super stuff",
            base_signature="123456",
            new_signature="654321",
            base_nets=["nn-0000000000a0.nnue"],
            new_nets=["nn-0000000000a0.nnue", "nn-0000000000a1.nnue"],
            rescheduled_from="653db116cc309ae839563103",
            tests_repo="https://github.com/15408be06cfa0ff6/Stockfish",
            auto_purge=False,
            username="OtherRunDbUser",
            start_time=datetime.now(UTC),
        )
        other_run = self.rundb.get_run(other_run_id)
        other_run["tasks"].append(
            {
                "num_games": self.chunk_size,
                "stats": {"wins": 0, "draws": 0, "losses": 0, "crashes": 0},
                "pending": True,
                "active": True,
            }
        )
        self.rundb.buffer(other_run, priority=Prio.SAVE_NOW)

        unfinished_runs = list(self.rundb.get_unfinished_runs(username="TestRunDbUser"))
        unfinished_runs_for_stats = list(
            self.rundb.get_unfinished_runs_for_stats(username="TestRunDbUser")
        )

        self.assertTrue(unfinished_runs)
        self.assertEqual(len(unfinished_runs), 1)
        self.assertEqual(unfinished_runs[0]["args"]["username"], "TestRunDbUser")
        self.assertEqual(len(unfinished_runs_for_stats), 1)
        self.assertEqual(
            unfinished_runs_for_stats[0]["args"]["username"],
            "TestRunDbUser",
        )

    def test_14_new_run_canonicalizes_tests_repo(self):
        run_id = self._create_test_run(
            tests_repo="https://github.com/15408be06cfa0ff6/Stockfish/",
        )

        run = self.rundb.get_run(run_id)

        self.assertEqual(
            run["args"]["tests_repo"],
            "https://github.com/15408be06cfa0ff6/Stockfish",
        )

    def test_15_new_run_canonicalizes_master_repo(self):
        run_id = self._create_test_run(
            master_repo="https://github.com/official-stockfish/Stockfish/",
        )

        run = self.rundb.get_run(run_id)

        self.assertEqual(
            run["args"]["master_repo"],
            "https://github.com/official-stockfish/Stockfish",
        )

    def test_16_new_run_refuses_an_sprt_bound_that_is_not_finite(self):
        # The run form reads the bounds with `float()`, which takes "inf".
        def sprt(elo0):
            return stat_util.SPRT(
                alpha=0.05,
                beta=0.05,
                elo0=elo0,
                elo1=2.0,
                elo_model="normalized",
                batch_size=8,
            )

        self._create_test_run(sprt=sprt(0.0))
        with self.assertRaisesRegex(Exception, "does not validate"):
            self._create_test_run(sprt=sprt(float("inf")))

    def test_17_a_refused_run_names_each_bad_field(self):
        sprt = stat_util.SPRT(
            alpha=0.05,
            beta=0.05,
            elo0=float("nan"),
            elo1=float("inf"),
            elo_model="normalized",
            batch_size=8,
        )
        with self.assertRaises(Exception) as caught:
            self._create_test_run(sprt=sprt)
        self.assertIn("args.sprt.elo0", str(caught.exception))
        self.assertIn("args.sprt.elo1", str(caught.exception))

    def test_18_the_log_of_a_broken_cache_lists_its_first_entries(self):
        # The report stops at its first failures, in the cache's own order.
        broken = {f"host{i:03}-4cores-abcd{i:04}": None for i in range(100)}
        with (
            mock.patch.object(self.rundb, "wtt_map", broken),
            mock.patch.object(self.rundb.run_cache, "validate"),
            mock.patch.object(self.rundb.actiondb, "log_message") as log,
        ):
            self.rundb.validate_data_structures()
        message = log.call_args.kwargs["message"]
        listed = [name for name in broken if name in message]
        self.assertEqual(listed, list(broken)[:REPORT_LIMIT])

    def test_19_a_run_id_in_capitals_names_the_cached_run(self):
        # ObjectId reads hex in either case, so a URL may name a run in
        # capitals. The cache and the run lock key the run by the id the run
        # carries, which the cache schema states.
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        self.assertIs(self.rundb.get_run(run_id.upper()), run)
        self.assertIs(
            self.rundb.active_run_lock(run_id.upper()),
            self.rundb.active_run_lock(run_id),
        )
        cache = self.rundb.run_cache.run_cache
        with self.rundb.run_cache.run_cache_lock:
            del cache[run_id]
        self.assertEqual(self.rundb.get_run(run_id.upper())["_id"], run["_id"])
        self.assertIn(run_id, cache)
        self.assertNotIn(run_id.upper(), cache)
        self.rundb.run_cache.validate()

    def test_20_update_task(self):
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        run["tasks"][0]["active"] = True
        run["tasks"][0]["worker_info"] = self.worker_info
        run["workers"] = run["cores"] = 1
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        self.rundb.connections_counter[self.remote_addr] = 1
        run = self.rundb.update_task(
            self.worker_info,
            run_id,
            0,
            {
                "wins": 1,
                "losses": 1,
                "draws": self.chunk_size - 3,
                "crashes": 0,
                "time_losses": 0,
            },
            {},
        )
        self.assertFalse(run["task_alive"])
        self.assertTrue("error" in run)
        self.rundb.connections_counter[self.remote_addr] = 1
        run = self.rundb.update_task(
            self.worker_info,
            run_id,
            0,
            {
                "wins": 1,
                "losses": 1,
                "draws": self.chunk_size - 4,
                "crashes": 0,
                "time_losses": 0,
            },
            {},
        )
        self.assertFalse(run["task_alive"])
        self.assertTrue("info" in run)
        # revive task
        run_ = self.rundb.get_run(run_id)
        run_["tasks"][0]["active"] = True
        self.rundb.buffer(run_, priority=Prio.SAVE_NOW)
        self.rundb.connections_counter[self.remote_addr] = 1
        run = self.rundb.update_task(
            self.worker_info,
            run_id,
            0,
            {
                "wins": 1,
                "losses": 1,
                "draws": self.chunk_size - 4,
                "crashes": 0,
                "time_losses": 0,
            },
            {},
        )
        self.assertEqual(run, {"task_alive": True})
        run = self.rundb.update_task(
            self.worker_info,
            run_id,
            0,
            {
                "wins": 1,
                "losses": 1,
                "draws": self.chunk_size - 2,
                "crashes": 0,
                "time_losses": 0,
            },
            {},
        )
        self.assertEqual(run, {"task_alive": False})

    def test_21_the_run_writers_store_the_types_the_schema_states(self):
        # A field states the type it stores, so the writers that fill a live
        # run must store that type: the throughput and rate updates, the
        # scheduler's itp, and the finishing write, whose zeros are float
        # literals the finished-run rule pins. The helper's task is a stub no
        # worker was given, so the run is checked as new_run wrote it.
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        run["tasks"] = []
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        runs_schema.validate(run, limit=1)

        # The two updates walk every unfinished run, and the other tests leave
        # runs with stub tasks behind, so they are pointed at this one.
        with mock.patch.object(self.rundb, "unfinished_runs", {run_id}):
            self.rundb.update_nps_gpm()
            self.rundb.update_itp()
        runs_schema.validate(self.rundb.get_run(run_id), limit=1)

        self.rundb.set_inactive_run(self.rundb.get_run(run_id))
        runs_schema.validate(self.rundb.get_run(run_id), limit=1)

    def _sprt(self, elo0=0.0, elo1=2.0, llr=0.0):
        sprt = stat_util.SPRT(
            alpha=0.05,
            beta=0.05,
            elo0=elo0,
            elo1=elo1,
            elo_model="normalized",
            batch_size=8,
        )
        return {**sprt, "llr": llr}

    def _itp(self, *, games=0, workers=1, idle_hours=0, malus=1.0, **args):
        """Return the itp of a fresh STC SPRT that `args` changes."""
        run = {
            "args": {
                "username": "author",
                "tc": "10+0.1",
                "threads": 1,
                "throughput": 100,
                "num_games": 800_000,
                **({} if "spsa" in args else {"sprt": self._sprt()}),
                **args,
            },
            "results": {"wins": 0, "losses": 0, "draws": games},
            "workers": workers,
            "last_updated": datetime.now(UTC) - timedelta(hours=idle_hours),
        }
        self.rundb.calc_itp(run, malus)
        return run["args"]["itp"]

    def test_22_the_itp_is_the_index_over_the_cost_of_a_game(self):
        self.assertAlmostEqual(self._itp(), 100.0)
        self.assertAlmostEqual(self._itp(throughput=50), 50.0)
        self.assertAlmostEqual(self._itp(throughput=1000), 500.0)
        self.assertAlmostEqual(self._itp(throughput=0), 1.0)
        # The holding cost of each type of SPRT, over its TC ratio. The ratios 2
        # and 5 are the last ones of their types.
        for tc, threads, itp in (
            ("10+0.1", 2, 100.0 / 2),
            ("5+0.05", 8, 100.0 / 4),
            ("10+0.1", 5, 100.0 / 5),
            ("20+0.2", 8, 600.0 / 16),
            ("180+1.8", 1, 600.0 / 18),
            ("60+0.6", 8, 600.0 / 48),
            # A VSTC has no boost.
            ("5+0.05", 1, 100.0),
            ("1+0.01", 1, 100.0),
        ):
            with self.subTest(tc=tc, threads=threads):
                self.assertAlmostEqual(self._itp(tc=tc, threads=threads), itp)
        # The table of a new SPRT in docs/architecture.md
        simplification = self._sprt(elo0=-1.75, elo1=0.25)
        for tc, gain, simplify in (("10+0.1", 100, 119), ("60+0.6", 360, 177)):
            with self.subTest(tc=tc):
                self.assertEqual(round(self._itp(tc=tc)), gain)
                self.assertEqual(round(self._itp(tc=tc, sprt=simplification)), simplify)
        fresh = self._itp(games=30_000)
        near_pass = self._itp(sprt=self._sprt(llr=2.5), games=30_000)
        self.assertGreater(near_pass, 2 * fresh)
        low = self._itp(sprt=self._sprt(llr=-1.0), games=30_000)
        self.assertLess(low, fresh)
        # An LTC is the last stage of its patch, and an STC is not. The ratio 7 is
        # the last one of an LTC.
        ltc = self._itp(tc="60+0.6")
        self.assertGreater(ltc, 100.0)
        self.assertAlmostEqual(self._itp(threads=7) * 7, ltc * 6)
        self.assertLess(self._itp(threads=8), 100.0)
        ltc = self._itp(tc="60+0.6", games=30_000)
        near_pass = self._itp(tc="60+0.6", sprt=self._sprt(llr=2.5), games=30_000)
        self.assertGreater(near_pass, 10 * ltc)

    def test_23_a_patch_for_a_gain_costs_four_times_a_simplification(self):
        simplification = self._sprt(-1.75, 0.25)
        for tc, games, llr in (("10+0.1", 0, 0.0), ("60+0.6", 30_000, 1.0)):
            args = {"tc": tc, "games": games, "sprt": self._sprt(-1.75, 0.25, llr)}
            with self.subTest(tc=tc):
                itp = self._itp(**args)
                with mock.patch("fishtest.rundb.SIMPLIFICATION_HOLDING_COST", 1.0):
                    self.assertAlmostEqual(self._itp(**args), 4 * itp)
        # A new LTC for a gain goes before that of a simplification.
        ltc = self._itp(tc="60+0.6")
        self.assertGreater(ltc, self._itp(tc="60+0.6", sprt=simplification))
        # The types of few runs do not tell the two apart.
        for tc in ("5+0.05", "20+0.2"):
            with self.subTest(tc=tc):
                args = {"tc": tc, "threads": 8}
                itp = self._itp(sprt=simplification, **args)
                self.assertAlmostEqual(itp, self._itp(**args))

    def test_24_the_itp_of_a_run_with_no_sprt_is_over_the_games_left(self):
        for args in ({"sprt": None}, {"spsa": {}}):
            fresh = self._itp(num_games=60_000, **args)
            half = self._itp(num_games=60_000, games=30_000, **args)
            self.assertAlmostEqual(half, 2 * fresh)
        # With 141000 games left the ratio to a new STC is the holding cost.
        self.assertAlmostEqual(self._itp(sprt=None, num_games=141_000), 350.0)
        self.assertAlmostEqual(self._itp(spsa={}, num_games=141_000), 100.0)
        # An SPRT whose bounds are equal ends at its last game too.
        equal = {"sprt": self._sprt(elo0=1.0, elo1=1.0), "num_games": 60_000}
        self.assertAlmostEqual(self._itp(games=30_000, **equal), 2 * self._itp(**equal))

    def test_25_every_run_the_schema_admits_gets_an_itp_it_admits(self):
        # A run whose itp is not finite has no place in the order of the runs,
        # and an error in one run stops the update of all.
        run = copy.deepcopy(self.rundb.get_run(self._create_test_run()))
        shapes = [{}]
        shapes += [
            {"sprt": self._sprt(elo0, elo1, llr)}
            for elo0, elo1 in ((0.0, 0.0), (2.0, 0.0), (-FLOAT_MAX, FLOAT_MAX))
            for llr in (0.0, -FLOAT_MAX, FLOAT_MAX)
        ]
        tcs = ("0", "10+0.1", "9" * 308)
        for shape, tc, threads, throughput, games in product(
            shapes, tcs, (1, 1024), (0, 10**9), (0, 10**9)
        ):
            args = {
                **run["args"],
                **shape,
                "tc": tc,
                "threads": threads,
                "throughput": throughput,
            }
            case = {**run, "args": args, "results": {**run["results"], "wins": games}}
            run_args_schema.validate(args)
            HOURS.validate(remaining_hours(case))
            for malus in (0.0, 1.0):
                self.rundb.calc_itp(case, malus)
                run_args_schema.validate(args)
                self.assertIs(type(args["itp"]), float)

    def test_26_a_run_without_workers_gains_itp_until_it_is_served(self):
        low = {"sprt": self._sprt(llr=-1.0), "games": 100_000}
        for args in (low, {"sprt": None}, {"spsa": {}}, {"throughput": 400}):
            with self.subTest(args=args):
                served = self._itp(**args)
                self.assertAlmostEqual(self._itp(idle_hours=48, **args), served)
                for hours in (0, 1, 48):
                    itp = self._itp(workers=0, idle_hours=hours, **args)
                    self.assertAlmostEqual(itp, served + 0.5 * hours, places=3)
        # A run with a low LLR goes before a new one after some days, not hours.
        fresh = self._itp(workers=0)
        self.assertLess(self._itp(workers=0, idle_hours=24, **low), fresh)
        self.assertGreater(self._itp(workers=0, idle_hours=7 * 24, **low), fresh)

    def test_27_the_malus_multiplies_the_index_and_not_the_bonus(self):
        for args in ({}, {"tc": "60+0.6"}, {"sprt": None}, {"spsa": {}}):
            with self.subTest(args=args):
                itp = self._itp(malus=0.25, **args)
                self.assertAlmostEqual(itp, 0.25 * self._itp(**args))
        itp = self._itp(malus=0.25, workers=0, idle_hours=100)
        self.assertAlmostEqual(itp, 100.0 / 4 + 50.0, places=3)

    def test_36_the_time_a_run_was_finished_is_not_idle(self):
        run_id = self._create_test_run()
        run = self.rundb.get_run(run_id)
        run["tasks"] = []
        run["approved"], run["approver"] = True, "SomeApprover"
        run["last_updated"] = datetime.now(UTC) - timedelta(days=20)

        def idle_bonus():
            self.rundb.calc_itp(run, 0.0)
            runs_schema.validate(run)
            return run["args"]["itp"]

        waiting = 20 * 24 * 0.5
        self.assertAlmostEqual(idle_bonus(), waiting, delta=0.1)
        # A modify of a run in the queue keeps its wait.
        self.rundb.set_active_run(run)
        self.assertAlmostEqual(idle_bonus(), waiting, delta=0.1)
        # A modify or a purge of a finished run starts a new one.
        self.rundb.set_inactive_run(run)
        self.rundb.set_active_run(run)
        self.assertAlmostEqual(idle_bonus(), 0.0, delta=0.1)
        # The run has it in the database, for a restart of the server.
        self.rundb.run_cache.flush_all()
        run = self.rundb.runs.find_one({"_id": run["_id"]})
        self.assertAlmostEqual(idle_bonus(), 0.0, delta=0.1)

    def test_28_the_malus_grows_with_the_runs_and_the_hours_to_empty(self):
        # The table of docs/architecture.md, for a queue of 100 runs.
        for runs, row in (
            (0, (1.00, 1.00, 1.00, 1.00)),
            (1, (1.00, 1.00, 1.00, 1.00)),
            (2, (1.00, 0.99, 0.98, 0.95)),
            (10, (0.99, 0.91, 0.83, 0.62)),
            (40, (0.95, 0.61, 0.37, 0.08)),
        ):
            for hours, malus in zip((10, 100, 200, 500), row, strict=True):
                with self.subTest(runs=runs, hours=hours):
                    self.assertAlmostEqual(author_malus(runs, 100, hours), malus, 2)
        # An empty queue, and one that takes no time, have no malus.
        self.assertEqual(author_malus(0, 0, 0.0), 1.0)
        self.assertEqual(author_malus(40, 100, 0.0), 1.0)
        # Every queue has a malus from 0 to 1. One more run of the author, or a longer
        # queue, does not raise it.
        calls = Sampler(MALUS_CALL, random.Random(1)).draw(MALUS_CALL, 1000)
        self.assertGreater(len(calls), 900)
        for call in calls:
            with self.subTest(call=call):
                runs, hours = int(call["runs"]), float(call["hours"])
                queue_length = runs + int(call["others"])
                malus = author_malus(runs, queue_length, hours)
                more = author_malus(runs + 1, queue_length + 1, hours)
                longer = author_malus(runs, queue_length, 2 * hours)
                for value in (malus, more, longer):
                    MALUS.validate(value)
                self.assertLessEqual(more, malus)
                self.assertLessEqual(longer, malus)

    def _update_itp(self, *changes, fleet_cores=0.0):
        """Return the itp of runs open together, equal but for the changes of each.

        Each run has 800 core hours left and has 8 cores, so the fleet empties the
        queue in 100 hours. `fleet_cores` is the fleet before the update.
        """
        for key in ("fleet_cores", "author_factors"):
            self.addCleanup(self.rundb.kvstore.pop, key, None)
        base = self.rundb.get_run(self._create_test_run(sprt=self._sprt()))
        runs = {}
        for change in changes:
            run = copy.deepcopy(base) | {"_id": ObjectId(), "approved": True}
            run |= {"workers": 1, "cores": 8, "hours": 800}
            run |= change.get("run", {})
            run["args"] |= {"username": "aa", "priority": 0} | change.get("args", {})
            runs[str(run["_id"])] = run
        with (
            mock.patch.object(self.rundb, "unfinished_runs", set(runs)),
            mock.patch.object(self.rundb, "fleet_cores", fleet_cores),
            mock.patch.object(self.rundb, "get_run", runs.get),
            mock.patch.object(self.rundb, "buffer") as buffer,
            mock.patch("fishtest.rundb.remaining_hours", lambda run: run["hours"]),
        ):
            self.rundb.update_itp()
            ufloat.validate(self.rundb.fleet_cores)
        self.assertEqual(buffer.call_count, len(runs))
        for run in runs.values():
            run_args_schema.validate(run["args"])
        return [run["args"]["itp"] for run in runs.values()]

    def test_29_the_malus_is_for_the_runs_in_the_queue(self):
        alone = self._update_itp({})[0]
        other = {"args": {"username": "bb"}}
        itps = self._update_itp(*[{}] * 10, *[other] * 30)
        for itp in itps[:10]:
            self.assertAlmostEqual(itp, alone * (1 - 9 / 40))
        for itp in itps[10:]:
            self.assertAlmostEqual(itp, alone * (1 - 29 / 40))
        # The cores of the fleet and the hours left set the hours to empty the queue.
        for run, hours_to_empty in (
            ({"cores": 80}, 10),
            ({"hours": 1600}, 200),
            ({"cores": 80, "hours": 8000}, 100),
            ({"hours": 0}, 0),
        ):
            with self.subTest(run=run):
                mine, theirs = {"run": run}, other | {"run": run}
                itps = self._update_itp(mine, mine, mine, theirs)
                malus = author_malus(3, 4, hours_to_empty)
                self.assertAlmostEqual(itps[0], alone * malus)
                self.assertAlmostEqual(itps[3], alone)
        # The runs of an author are equal, whatever the cores that play each.
        itps = self._update_itp({"run": {"cores": 15}}, {"run": {"cores": 1}}, other)
        self.assertAlmostEqual(itps[0], alone * (1 - 1 / 3))
        self.assertAlmostEqual(itps[1], itps[0])
        # With no workers the malus is a number, and the idle bonus is added to it.
        itps = self._update_itp(*[{"run": {"workers": 0, "cores": 0}}] * 2)
        self.assertAlmostEqual(itps[0], alone * author_malus(2, 2, 1600), places=3)

        # A run that takes no worker from the others is not in the queue.
        for apart in ({"run": {"approved": False}}, {"args": {"priority": -1}}):
            with self.subTest(apart=apart):
                itps = self._update_itp({}, other, *[apart] * 7)
                self.assertEqual(itps, [alone] * 9)
                # Its hours are not counted, and its 8 cores are in the fleet.
                itps = self._update_itp({}, {}, other, apart)
                self.assertAlmostEqual(itps[0], alone * author_malus(2, 3, 75))

    def test_30_finish(self):
        run_id = self._create_test_run()
        print("run_id: {}".format(run_id))
        run = self.rundb.get_run(run_id)
        run["finished"] = True
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)
        self.assertTrue(self.rundb.get_run(run_id)["finished"])

    def test_31_a_stop_of_the_server_does_not_raise_the_malus(self):
        alone = self._update_itp({})[0]
        other = {"args": {"username": "bb"}}
        self._update_itp({}, {}, other)
        # A server that starts reads the 24 cores of the fleet.
        fleet_cores = test_support.get_rundb().fleet_cores
        self.assertEqual(fleet_cores, 24.0)
        # No worker is back: the fleet loses 1 part in 60 at each update.
        away = {"run": {"workers": 0, "cores": 0}}
        itps = self._update_itp(away, away, other | away, fleet_cores=fleet_cores)
        malus = author_malus(2, 3, 100 * 60 / 59)
        self.assertAlmostEqual(itps[0], alone * malus, places=3)
        # A fleet that grows counts at once, also where there was none.
        grown = {"run": {"cores": 80}}
        for before in (fleet_cores, 0.0):
            with self.subTest(before=before):
                itps = self._update_itp(grown, grown, other | grown, fleet_cores=before)
                self.assertAlmostEqual(itps[0], alone * author_malus(2, 3, 10))

    def test_40_list_LTC(self):
        self._create_test_run(finished=True)
        self._create_test_run(tc="40+0.4", finished=True)
        finished_runs = self.rundb.get_finished_runs(limit=3, ltc_only=True)[0]
        self.assertTrue(finished_runs)
        for run in finished_runs:
            print(run["args"]["tc"])
            self.assertGreaterEqual(run["tc_base"], self.rundb.ltc_lower_bound)

    def test_41_finished_text_search_finds_matches_beyond_max_count_window(self):
        now = datetime.now(UTC)
        docs = []
        for index in range(1000):
            docs.append(
                {
                    "_id": ObjectId(),
                    "finished": True,
                    "deleted": False,
                    "args": {
                        "username": "TestRunDbUser",
                        "info": f"recent scope row {index}",
                    },
                    "last_updated": now - timedelta(minutes=index),
                    "tc_base": self.rundb.ltc_lower_bound,
                }
            )
        docs.append(
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestRunDbUser",
                    "info": "needle outside cap",
                },
                "last_updated": now - timedelta(minutes=1001),
                "tc_base": self.rundb.ltc_lower_bound,
            }
        )

        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                text="needle",
                ltc_only=True,
                max_count=1000,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertIn("needle outside cap", finished_runs[0]["args"]["info"])
        finally:
            self.rundb.runs.delete_many(
                {"args.info": {"$regex": "^(recent scope row|needle outside cap)"}}
            )

    def test_42_finished_text_search_finds_matches_beyond_explicit_cap(self):
        now = datetime.now(UTC)
        docs = []
        for index in range(3):
            docs.append(
                {
                    "_id": ObjectId(),
                    "finished": True,
                    "deleted": False,
                    "args": {
                        "username": "TestRunDbUser",
                        "info": f"explicit cap row {index}",
                    },
                    "last_updated": now - timedelta(minutes=index),
                    "tc_base": self.rundb.ltc_lower_bound,
                }
            )
        docs.append(
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestRunDbUser",
                    "info": "explicit needle outside cap",
                },
                "last_updated": now - timedelta(minutes=4),
                "tc_base": self.rundb.ltc_lower_bound,
            }
        )

        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                text="needle",
                ltc_only=True,
                max_count=3,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertIn(
                "explicit needle outside cap", finished_runs[0]["args"]["info"]
            )
        finally:
            self.rundb.runs.delete_many(
                {
                    "args.info": {
                        "$regex": "^(explicit cap row|explicit needle outside cap)"
                    }
                }
            )

    def test_43_text_search_to_info_regex_single_word(self):
        result = self.rundb._text_search_to_info_regex("ltc")
        self.assertEqual(result, r"\bltc\b")

    def test_43b_text_search_to_info_regex_writes_a_nul_as_an_escape(self):
        # MongoDB refuses a pattern holding a NUL, and matches one as \x00.
        result = self.rundb._text_search_to_info_regex('a\x00b "c\x00 d"')
        self.assertEqual(result, r"\ba\x00b\b|c\x00\ d")

    def test_44_text_search_to_info_regex_multiple_words(self):
        result = self.rundb._text_search_to_info_regex("ltc lmr")
        self.assertEqual(result, r"\bltc\b|\blmr\b")

    def test_45_text_search_to_info_regex_quoted_phrase(self):
        result = self.rundb._text_search_to_info_regex('"branch search"')
        self.assertEqual(result, r"branch\ search")

    def test_46_text_search_to_info_regex_negation_returns_none(self):
        result = self.rundb._text_search_to_info_regex("-master ltc")
        self.assertIsNone(result)

    def test_47_text_search_to_info_regex_empty_returns_none(self):
        self.assertIsNone(self.rundb._text_search_to_info_regex(""))
        self.assertIsNone(self.rundb._text_search_to_info_regex("   "))

    def test_48_text_search_to_info_regex_special_chars_escaped(self):
        result = self.rundb._text_search_to_info_regex("a+b")
        self.assertEqual(result, r"\ba\+b\b")

    def test_49_finished_text_only_search_uses_text_index(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestRunDbUser",
                    "info": "regex path test needle here",
                },
                "last_updated": now - timedelta(minutes=10),
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestRunDbUser",
                    "info": "regex path test other row",
                },
                "last_updated": now - timedelta(minutes=5),
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                text="needle",
                ltc_only=True,
                max_count=1000,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertIn("needle", finished_runs[0]["args"]["info"])
        finally:
            self.rundb.runs.delete_many({"args.info": {"$regex": "^regex path test"}})

    def test_50_finished_username_plus_text_uses_regex_path(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestSearchUser50",
                    "info": "user text combo needle",
                },
                "last_updated": now - timedelta(minutes=1),
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestOtherUser50",
                    "info": "user text combo needle",
                },
                "last_updated": now - timedelta(minutes=2),
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                username="TestSearchUser50",
                text="needle",
                ltc_only=True,
                max_count=1000,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertEqual(finished_runs[0]["args"]["username"], "TestSearchUser50")
        finally:
            self.rundb.runs.delete_many({"args.info": {"$regex": "^user text combo"}})

    def test_51_finished_runs_filters_deleted_rows_after_query(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "TestDeletedFilterUser",
                    "info": "visible finished row",
                },
                "last_updated": now - timedelta(minutes=1),
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": True,
                "args": {
                    "username": "TestDeletedFilterUser",
                    "info": "deleted finished row",
                },
                "last_updated": now,
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                limit=10,
                username="TestDeletedFilterUser",
                max_count=1000,
            )
            self.assertEqual(count, 1)
            self.assertEqual(len(finished_runs), 1)
            self.assertEqual(finished_runs[0]["args"]["info"], "visible finished row")
        finally:
            self.rundb.runs.delete_many({"args.username": "TestDeletedFilterUser"})

    def test_52_finished_runs_default_limit_returns_all_matches(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "limit-zero-user",
                    "info": "limit zero visible row 1",
                },
                "last_updated": now,
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "limit-zero-user",
                    "info": "limit zero visible row 2",
                },
                "last_updated": now - timedelta(minutes=1),
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                username="limit-zero-user",
            )
            self.assertEqual(count, 2)
            self.assertEqual(len(finished_runs), 2)
            self.assertEqual(
                [run["args"]["info"] for run in finished_runs],
                ["limit zero visible row 1", "limit zero visible row 2"],
            )
        finally:
            self.rundb.runs.delete_many({"args.username": "limit-zero-user"})

    def test_53_finished_runs_limit_zero_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "limit must be None or a positive integer"
        ):
            self.rundb.get_finished_runs(limit=0)

    def test_54_finished_runs_multi_username_default_limit_returns_all(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "limit-zero-user-a",
                    "info": "multi limit zero row a",
                },
                "last_updated": now,
                "tc_base": self.rundb.ltc_lower_bound,
            },
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "limit-zero-user-b",
                    "info": "multi limit zero row b",
                },
                "last_updated": now - timedelta(minutes=1),
                "tc_base": self.rundb.ltc_lower_bound,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                usernames=["limit-zero-user-a", "limit-zero-user-b"],
            )
            self.assertEqual(count, 2)
            self.assertEqual(len(finished_runs), 2)
            self.assertEqual(
                [run["args"]["username"] for run in finished_runs],
                ["limit-zero-user-a", "limit-zero-user-b"],
            )
        finally:
            self.rundb.runs.delete_many(
                {"args.username": {"$in": ["limit-zero-user-a", "limit-zero-user-b"]}}
            )

    def test_55_finished_runs_multi_username_missing_last_updated_is_safe(self):
        now = datetime.now(UTC)
        docs = [
            {
                "_id": "z-has-last-updated",
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "heap-safe-user-a",
                    "info": "timestamped row",
                },
                "last_updated": now,
            },
            {
                "_id": "a-missing-last-updated",
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "heap-safe-user-b",
                    "info": "missing timestamp row",
                },
            },
            {
                "_id": "b-none-last-updated",
                "finished": True,
                "deleted": False,
                "args": {
                    "username": "heap-safe-user-c",
                    "info": "none timestamp row",
                },
                "last_updated": None,
            },
        ]
        self.rundb.runs.insert_many(docs)
        try:
            finished_runs, count = self.rundb.get_finished_runs(
                usernames=[
                    "heap-safe-user-a",
                    "heap-safe-user-b",
                    "heap-safe-user-c",
                ],
                limit=3,
            )
            self.assertEqual(count, 3)
            self.assertEqual(
                [run["args"]["username"] for run in finished_runs],
                [
                    "heap-safe-user-a",
                    "heap-safe-user-b",
                    "heap-safe-user-c",
                ],
            )
        finally:
            self.rundb.runs.delete_many(
                {
                    "args.username": {
                        "$in": [
                            "heap-safe-user-a",
                            "heap-safe-user-b",
                            "heap-safe-user-c",
                        ]
                    }
                }
            )

    def test_56_finished_runs_read_a_time_window(self):
        # `last_updated` holds the window's start and `until` leaves out its
        # end, on one user's runs, on several merged and on all of them.
        now = datetime.now(UTC).replace(microsecond=0)
        users = ["window-user-a", "window-user-b"]
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {"username": users[age % 2], "info": "window row"},
                "last_updated": now - timedelta(minutes=age),
            }
            for age in range(4)
        ]
        self.rundb.runs.insert_many(docs)
        start, end = now - timedelta(minutes=2), now - timedelta(minutes=1)
        try:
            for filters in (
                {"username": users[0]},
                {"usernames": users, "limit": 10},
                {},
            ):
                finished_runs, count = self.rundb.get_finished_runs(
                    **filters, last_updated=start, until=now
                )
                ages = [
                    (now - run["last_updated"]) // timedelta(minutes=1)
                    for run in finished_runs
                    if run["args"]["username"] in users
                ]
                expected = [1, 2] if "username" not in filters else [2]
                self.assertEqual(ages, expected, filters)
                if filters:
                    self.assertEqual(count, len(expected), filters)
            finished_runs, _ = self.rundb.get_finished_runs(
                usernames=users, limit=10, until=end
            )
            self.assertEqual(len(finished_runs), 2)
        finally:
            self.rundb.runs.delete_many({"args.username": {"$in": users}})

    def test_57_finished_runs_read_the_runs_that_set_an_arch_filter(self):
        now = datetime.now(UTC)
        user = "arch-filter-user"
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {"username": user, "info": "arch row", **arch_filter},
                "last_updated": now - timedelta(minutes=age),
            }
            for age, arch_filter in enumerate(
                (
                    {"arch_filter": "avx2"},
                    {"arch_filter": ""},
                    {"arch_filter": "avx2"},
                    {"arch_filter": "icl"},
                    {},
                )
            )
        ]
        self.rundb.runs.insert_many(docs)
        try:
            # A run that sets no filter, or an empty one, adds none.
            arch_filters = self.rundb.get_finished_runs_arch_filters(
                username=user, max_time_ms=2000
            )
            self.assertEqual(sorted(arch_filters), ["avx2", "icl"])
            finished_runs, count = self.rundb.get_finished_runs(
                username=user, arch_filters=["avx2"], max_time_ms=2000
            )
            self.assertEqual(count, 2)
            self.assertEqual(
                [run["_id"] for run in finished_runs], [docs[0]["_id"], docs[2]["_id"]]
            )
            # A count past its time bound is past it without the hint too, so
            # it is not read again.
            timeout = ExecutionTimeout("time limit exceeded")
            with (
                mock.patch.object(
                    self.rundb.runs, "count_documents", side_effect=timeout
                ) as count_documents,
                self.assertRaises(ExecutionTimeout),
            ):
                self.rundb.get_finished_runs(username=user, max_time_ms=1)
            count_documents.assert_called_once()
        finally:
            self.rundb.runs.delete_many({"args.username": user})

    def test_58_finished_runs_read_the_runs_that_set_an_option(self):
        user = "option-user"
        options = [
            ("Hash=16 nodestime=600", "Hash=16"),
            ("Hash=16", "SyzygyPath=/a.b"),
            ("nodestimeX=1", ""),
            ("a+b=1", ""),
            ("", "Threads=2 NODESTIME=10"),
            ("aab=1", ""),
        ]
        docs = [
            {
                "_id": ObjectId(),
                "finished": True,
                "deleted": False,
                "args": {"username": user, "new_options": new, "base_options": base},
                "last_updated": datetime.now(UTC),
            }
            for new, base in options
        ]
        self.rundb.runs.insert_many(docs)
        try:
            # A name matched whole and whatever its case, in either engine's
            # options, and as written: a pattern character matches itself.
            for option, expected in (
                ("nodestime", [0, 4]),
                ("SYZYGYPATH", [1]),
                ("a+b", [3]),
                ("aab", [5]),
                ("time", []),
            ):
                finished_runs, count = self.rundb.get_finished_runs(
                    username=user, option=option
                )
                ids = {run["_id"] for run in finished_runs}
                self.assertEqual(
                    sorted(i for i, doc in enumerate(docs) if doc["_id"] in ids),
                    expected,
                    option,
                )
                self.assertEqual(count, len(expected), option)
        finally:
            self.rundb.runs.delete_many({"args.username": user})

    def test_60_has_run_pgns_matches_only_the_run_task_pgns(self):
        run_id = "0123456789abcdef01234567"
        other_run_id = "0123456789abcdef01234568"
        self.assertFalse(self.rundb.has_run_pgns(run_id))

        self.rundb.upload_pgn(f"{other_run_id}-0", gzip.compress(b"pgn"))
        self.assertFalse(self.rundb.has_run_pgns(run_id))

        self.rundb.upload_pgn(f"{run_id}-3", gzip.compress(b"pgn"))
        self.assertTrue(self.rundb.has_run_pgns(run_id))

    def test_90_delete_runs(self):
        for run in self.rundb.runs.find():
            if run["args"]["username"] == "TestRunDbUser" and "deleted" not in run:
                print("del ")
                run["deleted"] = True
                run["finished"] = True
                for w in run["tasks"]:
                    w["pending"] = False
                self.rundb.buffer(run, priority=Prio.SAVE_NOW)

    def test_flips(self):
        random.seed(0)
        for _ in range(0, 100):
            L = random.randint(0, 1000)
            a = [random.choice((-1, 1)) for _ in range(0, L)]
            b = _pack_flips(a)
            self.assertTrue(isinstance(b, bytes))
            c = _unpack_flips(b, length=L)
            self.assertEqual(a, c)

    def test_32_the_bonus_grows_with_the_cpu_hours(self):
        # The table of docs/architecture.md.
        for hours, bonus in (
            (0, 1.00),
            (100, 1.01),
            (500, 1.03),
            (2000, 1.04),
            (10_000, 1.07),
            (100_000, 1.10),
        ):
            with self.subTest(hours=hours):
                self.assertAlmostEqual(cpu_bonus(hours), bonus, 2)
        # What the bonus makes up for, in a queue of 200 hours and in one of 50.
        self.assertGreaterEqual(cpu_bonus(100_000) * author_malus(5, 100, 200), 1)
        self.assertLess(cpu_bonus(100_000) * author_malus(6, 100, 200), 1)
        self.assertGreaterEqual(cpu_bonus(2750) * author_malus(10, 100, 50), 1)
        # More hours raise the bonus, and twice the hours less than double it. In a
        # long queue none makes up for the malus of 10 runs.
        for hours in Sampler(CPU_HOURS, random.Random(1)).draw(CPU_HOURS, 1000):
            with self.subTest(hours=hours):
                bonus, more, double = map(cpu_bonus, (hours, hours + 1, 2 * hours))
                for value in (bonus, more, double):
                    BONUS.validate(value)
                self.assertLess(bonus, more)
                self.assertLessEqual(double - 1, 2 * (bonus - 1))
                self.assertLess(double * author_malus(10, 100, 200), 1)

    def test_33_the_bonus_is_for_the_cpu_hours_of_the_author(self):
        top_month = self.rundb.userdb.top_month
        self.addCleanup(top_month.delete_many, {})
        rows = {"aa": 300.0, "bb": 0, "other": 9000.0}
        top_month.insert_many(
            {"username": name, "cpu_hours": hours} for name, hours in rows.items()
        )
        # An author with no row has no bonus.
        authors = ("aa", "bb", "cc")
        self.assertEqual(
            self.rundb.userdb.get_cpu_hours(authors), {"aa": 300.0, "bb": 0}
        )
        itps = self._update_itp(*[{"args": {"username": name}} for name in authors])
        self.assertAlmostEqual(itps[0], 1.02 * itps[2])
        self.assertAlmostEqual(itps[1], itps[2])
        # The malus counts against the bonus.
        itps = self._update_itp({}, {}, {"args": {"username": "cc"}})
        self.assertAlmostEqual(itps[0], 1.02 * author_malus(2, 3, 100) * itps[2])
        # An author whose runs all wait for an approval has the bonus too.
        waiting = {"run": {"approved": False}}
        itps = self._update_itp(waiting, {"args": {"username": "cc"}})
        self.assertAlmostEqual(itps[0], 1.02 * itps[1])

    def test_34_the_pending_runs_are_in_the_order_of_the_workers(self):
        start = datetime(2027, 1, 1, tzinfo=UTC)
        # The priority, the itp and the hour of the start of each run.
        order = [(1, 10.0, 3), (0, 90.0, 2), (0, 80.0, 0), (0, 80.0, 1), (-1, 300.0, 0)]
        runs = [
            {
                "workers": 0,
                "args": {"priority": priority, "itp": itp, "username": "aa"},
                "start_time": start + timedelta(hours=hour),
            }
            for priority, itp, hour in order
        ]
        shuffled = random.Random(1).sample(runs, len(runs))
        self.assertNotEqual(shuffled, runs)
        with mock.patch.object(
            self.rundb, "get_unfinished_runs", return_value=shuffled
        ):
            pending = self.rundb.aggregate_unfinished_runs()[0]["pending"]
        self.assertEqual(pending, runs)

    def test_35_a_run_comes_with_the_factor_of_its_author(self):
        top_month = self.rundb.userdb.top_month
        self.addCleanup(top_month.delete_many, {})
        top_month.insert_many({"username": u, "cpu_hours": 300.0} for u in ("aa", "bb"))
        # A run that waits for an approval counts for no malus, and its author has the
        # bonus. An old username can hold any character.
        waiting = {"args": {"username": "bb"}, "run": {"approved": False}}
        with mock.patch("fishtest.schemas.legacy_usernames", {"$c.c"}):
            self._update_itp({}, {}, {"args": {"username": "$c.c"}}, waiting)
        factors = self.rundb.kvstore["author_factors"]
        AUTHOR_FACTORS.validate(factors)
        bonus, malus = cpu_bonus(300), author_malus(2, 3, 3 * 800 / 32)
        self.assertEqual(factors, {"aa": malus * bonus, "bb": bonus, "$c.c": 1.0})

        # An author whose first run came after the last update has no factor yet.
        for name, factor in {**factors, "new": 1.0}.items():
            run = {"workers": 0, "start_time": None}
            run["args"] = {"priority": 0, "itp": 100.0, "username": name}
            with (
                self.subTest(name=name),
                mock.patch.object(
                    self.rundb, "get_unfinished_runs", return_value=[run]
                ),
            ):
                pending = self.rundb.aggregate_unfinished_runs()[0]["pending"]
                self.assertEqual(pending[0]["author_factor"], factor)


class UpdateBooksTest(unittest.TestCase):
    BOOK = {
        "total": 10,
        "white": 4,
        "black": 6,
        "min_depth": None,
        "max_depth": 8,
        "sri": "sha384-" + "A" * 64,
    }

    @classmethod
    def setUpClass(cls):
        cls.rundb = test_support.get_rundb()

    def setUp(self):
        stored = self.rundb.kvstore.get("books")
        loaded = self.rundb.books
        self.addCleanup(setattr, self.rundb, "books", loaded)
        if stored is None:
            self.addCleanup(self.rundb.kvstore.pop, "books", None)
        else:
            self.addCleanup(self.rundb.kvstore.__setitem__, "books", stored)

    def _update_books_from(self, books):
        download = mock.patch.object(
            gh, "download_from_github", return_value=json.dumps(books).encode()
        )
        with download:
            self.rundb.update_books()

    def test_a_book_gaining_a_field_is_stored_with_the_declared_fields(self):
        self._update_books_from({"UHO.epd": {**self.BOOK, "description": "x"}})
        self.assertEqual(self.rundb.books, {"UHO.epd": self.BOOK})
        self.assertEqual(self.rundb.kvstore["books"], {"UHO.epd": self.BOOK})
        self.assertIn(self.rundb.books, books_schema)

    def test_a_book_missing_a_field_keeps_the_stored_books(self):
        self._update_books_from({"UHO.epd": self.BOOK})
        self._update_books_from({"UHO2.epd": {"total": 10}})
        self.assertEqual(self.rundb.books, {"UHO.epd": self.BOOK})
        self.assertEqual(self.rundb.kvstore["books"], {"UHO.epd": self.BOOK})


if __name__ == "__main__":
    unittest.main()
