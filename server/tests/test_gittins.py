"""Test the Gittins index of an SPRT against what the theory states."""

import random
import unittest
from itertools import product
from typing import Annotated
from unittest import mock

import annotated_types as at
import numpy as np
from valgebra import Validator
from valgebra_jsonschema.sample import Sampler

from fishtest.schemas import FLOAT_MAX, sfloat, ufloat
from fishtest.stats import gittins

GAINER = {"elo0": 0.0, "elo1": 2.0, "llr": 0.0}
SIMPLIFICATION = {"elo0": -1.75, "elo1": 0.25, "llr": 0.0}
TC_TYPES = ("STC", "SMP-STC", "LTC", "longer")


def rows_of(schema, length):
    return Annotated[list[schema], at.Len(length, length)]


# What the module holds: a chance in % for each drift, and tables of finite numbers
# above 0.
CHANCES = Validator(rows_of(Annotated[int, at.Ge(0), at.Le(100)], len(gittins._DRIFTS)))
TABLE = Validator(rows_of(rows_of(sfloat, len(gittins._LLR)), len(gittins._WORK)))

# Every call that the schema of a run admits: near the bounds, and at its limits.
_REAL = {
    "anyOf": [
        {"type": "number", "minimum": -3, "maximum": 3},
        {"type": "number", "minimum": -FLOAT_MAX, "maximum": FLOAT_MAX},
        {"enum": [0.0, -FLOAT_MAX, FLOAT_MAX]},
    ]
}
_GAMES = [{"type": "integer", "minimum": 1, "maximum": 10**6}, {"const": 2**63 - 1}]
_FIELDS = {
    "tc_type": {"enum": list(TC_TYPES)},
    "elo0": _REAL,
    "elo1": _REAL,
    "llr": _REAL,
    "games": {"anyOf": [*_GAMES, {"const": 0}]},
    "games_left": {"anyOf": _GAMES},
}
CALL = {"type": "object", "properties": _FIELDS, "required": list(_FIELDS)}


def index(tc_type="STC", sprt=GAINER, games=0, games_left=800_000, **changes):
    return gittins.sprt_index(tc_type, sprt | changes, games, games_left)


def drift_chances(drift):
    """Return the chances of SPRTs that all have the drift."""
    return tuple(100 * (gittins._DRIFTS == drift))


def row_of(games):
    """Return where a run of an SPRT with bounds 2 normalized Elo apart is in a table."""
    work = games * (2 * gittins._DELTA) ** 2
    row = np.interp(work, gittins._WORK, np.arange(len(gittins._WORK)))
    before = np.minimum(row.astype(int), len(gittins._WORK) - 2)
    return before, row - before


def going_on(kind, passes, rejection, prices, states):
    """Return the value of going on with an SPRT in each state, and that of a new one.

    The value is that of the best rule for when to stop, by backward induction, with a
    column for each price of a unit of work. The walk is not the one of the module:
    each step ends half a column away, after the mean work of its drift. The number of
    its steps and its LLR, the state, give the chances of the drifts.
    """
    half = 2 * gittins._HALF
    step = gittins.BOUND / half
    llr = np.linspace(-gittins.BOUND, gittins.BOUND, 2 * half + 1)
    move = gittins._DRIFTS * step
    still = move == 0
    work = step**2 * np.where(still, 1.0, np.tanh(move) / np.where(still, 1.0, move))
    up = 1 / (1 + np.exp(-2 * move))
    new = gittins._CHANCES[kind] * np.exp(np.outer(llr[1:-1], gittins._DRIFTS))
    # A walk is at an even column after an even number of steps.
    done = np.array([games for games, _ in states]) * (2 * gittins._DELTA) ** 2
    steps = (2 * np.round(done / step**2 / 2)).astype(int)
    columns = [np.abs(llr[::2] - x).argmin() * 2 - 1 for _, x in states]

    value = np.zeros((len(llr), len(prices)))
    value[0], value[-1] = rejection, passes
    result = np.zeros((len(states), len(prices)))
    # No walk of the states goes on for longer than 15 units of work at these prices.
    for n in range(int(15 / step**2), -1, -1):
        chances = new * np.cosh(move) ** -float(n)
        chances /= chances.sum(axis=1, keepdims=True)
        rises = (chances @ up)[:, None]
        now = rises * value[2:] + (1 - rises) * value[:-2]
        now -= np.outer(chances @ work, prices)
        value[1:-1] = np.maximum(now, 0.0)
        for state in np.flatnonzero(steps == n):
            result[state] = now[columns[state]]
    return result, value[half]


class GittinsIndexTest(unittest.TestCase):
    def test_the_index_of_a_walk_with_no_drift_is_the_known_one(self):
        # A walk with no drift is `down` from a rejection and `up` from a pass. It
        # reaches a bound `near` away before it is k further from it with chance
        # k / (near + k), after the mean work near * k: the ratio is highest for the
        # lowest k. To go on to either bound takes the mean work down * up. A walk in
        # steps is below it, by more the nearer the bound.
        rejections = [gittins.REJECTION, 1.0]
        prices = np.tile(np.geomspace(1e-2, 60.0, 100), (2, 1))
        tables, _ = gittins.solve(
            [drift_chances(0)] * 2, np.ones_like(prices), rejections, prices
        )
        middle = np.abs(gittins._LLR) < gittins.BOUND / 2
        down = gittins.BOUND + gittins._LLR[middle]
        up = gittins.BOUND - gittins._LLR[middle]
        for rejection, table in zip(rejections, tables, strict=True):
            known = np.maximum(1 / up**2, rejection / down**2)
            go_on = (down + rejection * up) / (down + up) / (down * up)
            known = np.maximum(known, go_on)
            with self.subTest(rejection=rejection):
                self.assertLess((table[0][middle] / known).max(), 1.02)
                self.assertGreater((table[0][middle] / known).min(), 0.85)

    def test_the_chance_to_pass_is_that_of_the_bounds(self):
        # The drift is 1/2 where the true Elo is elo1, and beta is 0.05.
        self.assertAlmostEqual(gittins.chance_to_pass(drift_chances(0.5)), 0.95)
        self.assertAlmostEqual(gittins.chance_to_pass(drift_chances(-0.5)), 0.05)
        self.assertAlmostEqual(gittins.chance_to_pass(drift_chances(0)), 0.5)

    def test_the_walk_of_a_drift_gives_its_chance_to_pass_and_its_work(self):
        # From the middle. The mean of LLR - drift * work stays 0, so the work of a
        # test is the mean LLR at its end over the drift. The drift of a walk in
        # steps is sinh(x * h) / h, near x.
        ends, past, moves = gittins._walk()
        passes, rejected, work = ends[:, gittins._HALF - 1].T
        speed = np.sinh(gittins._DRIFTS * gittins._STEP) / gittins._STEP
        for i, drift in enumerate(gittins._DRIFTS):
            with self.subTest(drift=drift):
                known = gittins.chance_to_pass(drift_chances(drift))
                self.assertAlmostEqual(passes[i], known)
                self.assertAlmostEqual(rejected[i], 1 - known)
                end = gittins.BOUND * (2 * known - 1)
                self.assertAlmostEqual(work[i] * speed[i], end)
                # The matrix from a row to the next takes the work between them from
                # every LLR from which the walk does not reach a bound.
                left = past[0, i] * ends[i, :, 2] - moves[0] @ (
                    past[1, i] * ends[i, :, 2]
                )
                likelihood = np.exp(drift * gittins._LLR[1:-1])
                far = slice(12, -12)
                np.testing.assert_allclose(
                    left[far] / likelihood[far], gittins._WORK[1], rtol=2e-3
                )
        self.assertGreater(moves.min(), -1e-6)
        self.assertLess(moves.sum(axis=-1).max(), 1 + 1e-6)

    def test_the_module_holds_what_its_schemas_state(self):
        for kind, chances in gittins._CHANCES.items():
            with self.subTest(kind=kind):
                CHANCES.validate(list(chances))
                self.assertEqual(sum(chances), 100)
                table, rejection = gittins.index_tables()[kind]
                TABLE.validate(table.tolist())
                sfloat.validate(rejection)

    def test_every_call_a_run_admits_gets_an_index_the_itp_admits(self):
        calls = Sampler(CALL, random.Random(1)).draw(CALL, 2000)
        self.assertGreater(len(calls), 1900)
        for call in calls:
            with self.subTest(call=call), np.errstate(all="raise", under="ignore"):
                sprt = {key: float(call[key]) for key in ("elo0", "elo1", "llr")}
                value = index(call["tc_type"], sprt, call["games"], call["games_left"])
                ufloat.validate(value)
                # The index is a Python float, not a numpy one.
                self.assertIs(type(value), float)

    def test_the_index_is_over_that_of_a_new_run(self):
        self.assertAlmostEqual(index("STC", GAINER), 1.0)
        for tc_type in ("SMP-STC", "longer"):
            for sprt in (GAINER, SIMPLIFICATION):
                with self.subTest(tc_type=tc_type, sprt=sprt):
                    self.assertAlmostEqual(index(tc_type, sprt), 1.0)

    def test_the_ltc_of_a_patch_goes_before_its_stc(self):
        # Above the price at which a new LTC is not worth its games, the pass of the
        # STC is worth 0. So no STC on the side of the pass goes before a new LTC.
        for sprt in (GAINER, SIMPLIFICATION):
            new_ltc = index("LTC", sprt) / 6
            self.assertGreater(new_ltc, index("STC", sprt))
            for games, llr in product((0, 100_000, 400_000), (0.5, 1.5, 2.9)):
                with self.subTest(sprt=sprt, games=games, llr=llr):
                    stc = index("STC", sprt, games=games, llr=llr)
                    self.assertGreater(new_ltc, stc)

    def test_the_index_is_the_highest_price_at_which_it_pays_to_go_on(self):
        # Over all the rules for when to stop the STC and then the LTC: for a new run,
        # and for one that has played few games or many. The grids of the module take
        # some of the value. They take the most from a run that starts badly: its index
        # halves from 5000 to 7000 games, which are three steps of the module.
        tables = gittins.index_tables()
        states = (
            (0, 0.0),
            (6_000, -1.0),
            (15_000, -1.0),
            (15_000, 1.0),
            (100_000, 0.0),
        )
        above = np.array([1.25, 1.7, 1.25, 1.25, 1.25])
        for simplification in (False, True):
            stc, ltc = ("STC", simplification), ("LTC", simplification)
            (table, rejection), _ = tables[stc], tables[ltc]
            before, part = row_of(np.array([games for games, _ in states]))
            columns = [np.abs(gittins._LLR - llr).argmin() for _, llr in states]
            index = table[before, columns] * (1 - part)
            index += table[before + 1, columns] * part
            # The tables are over the index of a new STC for a gain, and so is the
            # worth of a pass here.
            worth = rejection / gittins.REJECTION
            worth /= gittins.chance_to_pass(gittins._CHANCES[ltc])
            prices = np.concatenate([index, above * index])
            _, ltc_worth = going_on(ltc, worth, rejection, 6 * prices, ())
            values, _ = going_on(stc, ltc_worth, rejection, prices, states)
            for i, (games, llr) in enumerate(states):
                with self.subTest(simplification=simplification, games=games, llr=llr):
                    self.assertGreater(values[i, i], 0)
                    self.assertLess(values[i, len(states) + i], 0)

    def test_the_index_of_a_young_run_follows_its_games(self):
        # A run that starts badly goes after a new one from 8000 games on. Before, its
        # drift may be a very low one, and its rejection near. The games change the
        # index with no jump.
        games = range(0, 40_000, 200)
        for tc_type, sprt in product(("STC", "LTC"), (GAINER, SIMPLIFICATION)):
            for llr in (-1.0, 0.0, 1.0):
                with self.subTest(tc_type=tc_type, sprt=sprt, llr=llr):
                    values = [index(tc_type, sprt, games=n, llr=llr) for n in games]
                    changes = np.abs(np.diff(np.log(values)))
                    self.assertLess(changes.max(), 0.15)
        for sprt in (GAINER, SIMPLIFICATION):
            for young in (8_000, 16_000):
                with self.subTest(sprt=sprt, games=young):
                    bad = index(sprt=sprt, games=young, llr=-0.6)
                    self.assertLess(bad, index(sprt=sprt))

    def test_the_prices_reach_below_every_index(self):
        # An index below the lowest price is a guess: lower prices change it.
        tables = gittins.index_tables()
        prices = gittins._PRICES
        below = prices[0] * (prices[0] / prices[1]) ** np.arange(12, 0, -1)
        self.addCleanup(gittins.index_tables.cache_clear)
        gittins.index_tables.cache_clear()
        with mock.patch.object(gittins, "_PRICES", np.append(below, prices)):
            lower = gittins.index_tables()
        for kind, (table, _) in tables.items():
            with self.subTest(kind=kind):
                np.testing.assert_allclose(table, lower[kind][0], rtol=1e-6)

    def test_a_type_that_passes_more_often_goes_first(self):
        for tc_type in ("STC", "LTC"):
            with self.subTest(tc_type=tc_type):
                self.assertGreater(
                    index(tc_type, SIMPLIFICATION), index(tc_type, GAINER)
                )

    def test_the_index_rises_towards_a_pass(self):
        for kind, (table, _) in gittins.index_tables().items():
            middle = table.shape[1] // 2
            with self.subTest(kind=kind):
                # The first row is that of the runs with no games: their LLR is 0.
                self.assertTrue((np.diff(table[1:, middle:], axis=1) > 0).all())

    def test_a_pass_of_the_last_stage_goes_before_one_of_the_first(self):
        for sprt in (GAINER, SIMPLIFICATION):
            first = index("STC", sprt, games=100_000, llr=2.6)
            last = index("LTC", sprt, games=100_000, llr=2.6)
            self.assertGreater(first, 1.0)
            self.assertGreater(last, 5 * first)

    def test_a_first_stage_is_worth_no_more_than_the_last_one_after_it(self):
        # Above the price at which a new LTC is not worth its games, the pass of the
        # STC is worth 0: no state on the side of the pass is worth more.
        price = gittins._PRICES
        worth = np.where(price < 0.1, 0.1 - price, 0.0)
        tables, _ = gittins.solve([drift_chances(0.5)], worth[None], [0.0], price[None])
        middle = tables.shape[2] // 2
        above = price[np.searchsorted(price, 0.1)]
        self.assertTrue((tables[0][:, middle:] <= above).all())

    def test_a_run_with_a_low_llr_goes_after_a_new_one_until_its_end_is_near(self):
        for sprt in (GAINER, SIMPLIFICATION):
            new = index(sprt=sprt)
            for games in (30_000, 100_000, 400_000):
                with self.subTest(sprt=sprt, games=games):
                    self.assertLess(index(sprt=sprt, games=games, llr=-1.0), new)
                    self.assertGreater(index(sprt=sprt, games=games, llr=-2.7), new)

    def test_a_simplification_has_its_bounds_around_an_elo_below_0(self):
        for tc_type in ("STC", "LTC"):
            with self.subTest(tc_type=tc_type):
                near = index(tc_type, elo0=-0.01, elo1=1.99)
                self.assertAlmostEqual(near, index(tc_type, GAINER))

    def test_a_rejection_near_its_end_goes_after_a_pass_near_its_end(self):
        for tc_type in ("LTC", "longer"):
            with self.subTest(tc_type=tc_type):
                rejection = index(tc_type, games=100_000, llr=-2.9)
                a_pass = index(tc_type, games=100_000, llr=2.9)
                self.assertGreater(a_pass, 10 * rejection)

    def test_the_index_follows_the_square_of_the_gap_between_the_bounds(self):
        self.assertAlmostEqual(index(elo1=1.0) * 4, 1.0)
        self.assertAlmostEqual(index(elo0=0.5, elo1=2.5), 1.0)

    def test_an_sprt_that_ends_at_its_last_game_is_rejected(self):
        # The bounds are equal, so no game changes the LLR.
        few = index(elo1=0.0, games_left=100)
        self.assertGreater(few, 0.0)
        self.assertAlmostEqual(index(elo1=0.0, games_left=200) * 2, few)


if __name__ == "__main__":
    unittest.main()
