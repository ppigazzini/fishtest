"""The Gittins index of an SPRT.

The index of a job is the highest rate at which work on it lowers its holding cost,
over all the rules for when to stop the work:

    index(x) = sup_Y (hold(x) - hold(x, Y)) / serve(x, Y)

With one server and Poisson arrivals, serving the job with the highest index first
minimizes the mean holding cost of the queue: Z. Scully, M. Harchol-Balter, "The
Gittins Policy in the M/G/1 Queue", arXiv:2111.10703, Definition IV.2 and Theorem V.1.

Holding cost: an SPRT costs the worth of its end until its LLR reaches a bound, and 0
after it. The end is unknown until then, so the cost is the mean by the chances of a
pass and of a rejection (Section V-A, Equation V.1). Work does not change the mean of
these chances, so the index is the highest mean worth of the end per unit of work.

Stages: the short and the long test of a patch are one job. Z. Scully, M.
Harchol-Balter, A. Scheller-Wolf, "Optimal Scheduling and Exact Response Time Analysis
for Multistage Jobs", arXiv:1805.06865, Theorem 4.2, and Corollary 4.5 for a second
stage that only a pass of the first one starts. A pass of the long test is worth 1. A
pass of the short one is worth what is left of the long one after the price of its
games. A rejection of either is worth REJECTION times the chance that a new long test
passes.

Work: one game is delta^2 units, where delta = (elo1 - elo0) * ln(10) / 800 in
normalized Elo. In these units the LLR is a random walk of variance 1, with the drift
1/2 where the true Elo is elo1 and -1/2 where it is elo0: M. Van den Bergh, "The SPRT
for a Brownian motion", Section 2, https://www.cantate.be/Fishtest/sprta.pdf. The drift
is unknown. After s units of work at the LLR, the chance of the drift x is in
proportion to that of a new run times exp(x * LLR - x^2 * s / 2).
"""

import math
from functools import cache

import numpy as np

BOUND = math.log(19)  # alpha = beta = 0.05

# Of 100 rejected STC gainers of 2026 with no other test of the same idea open, 3.3
# are followed by a test of that idea that passes.
REJECTION = 0.033

# The chance, in %, that a new SPRT has each drift, by the TC of the test and whether
# it is a simplification: maximum likelihood on the SPRTs of 2024 to 2026, over all the
# distributions on these drifts. J. Kiefer, J. Wolfowitz, "Consistency of the Maximum
# Likelihood Estimator in the Presence of Infinitely Many Incidental Parameters",
# Annals of Mathematical Statistics 27(4), 1956, https://doi.org/10.1214/aoms/1177728066
_DRIFTS = np.array([-8, -5, -3, -2, -1.5, -1, -0.5, 0, 0.5, 1, 2, 4])
_CHANCES = {
    ("STC", False): (7, 1, 7, 0, 13, 14, 43, 9, 2, 3, 0, 1),
    ("STC", True): (9, 1, 9, 0, 8, 3, 15, 16, 30, 7, 1, 1),
    # Few runs: the chances of all the STC.
    ("SMP-STC", False): (7, 1, 8, 0, 11, 14, 40, 10, 4, 4, 0, 1),
    ("LTC", False): (1, 1, 1, 8, 0, 29, 45, 7, 4, 3, 0, 1),
    ("LTC", True): (1, 0, 2, 4, 0, 0, 9, 11, 70, 0, 3, 0),
    # Few runs: a normal distribution.
    ("longer", False): (1, 6, 13, 10, 8, 9, 9, 9, 8, 10, 11, 6),
}
# The second stage of a patch, and the cost of a game of it against the first.
_NEXT = {
    ("STC", False): (("LTC", False), 6.0),
    ("STC", True): (("LTC", True), 6.0),
    ("SMP-STC", False): (("longer", False), 4.0),
}

_DELTA = math.log(10) / 800  # per normalized Elo between the bounds
_HALF = 20  # steps of the LLR from 0 to a bound
_STEP = BOUND / _HALF
_LLR = np.linspace(-BOUND, BOUND, 2 * _HALF + 1)
# The work done at each row of a table: one step at first, where the chances of the
# drift change fast, then more. The last row is past 800000 games with bounds 2
# normalized Elo apart.
_WORK = _STEP**2 * np.arange(230) * (1 + np.arange(230) / 40)
# From below the lowest index to above the highest one, but for the bounds: there the
# index has no limit, and _AT_BOUND stands for that of a pass worth 1.
_PRICES = 10.0 * 5000.0 ** (np.arange(-51, 1) / 47)
_AT_BOUND = 60.0


def chance_to_pass(chances):
    """Return the chance that a new SPRT passes, from the chances of its drift."""
    passes = 1 / (1 + np.exp(-2 * BOUND * _DRIFTS))
    return float(np.average(passes, weights=chances))


@cache
def _walk():
    """Return the walk of the LLR as matrices: its ends, its past and its moves.

    The LLR moves by _STEP up or down at random times, with variance 1 per unit of
    work. Weighted by exp(x * LLR - rate(x) * work), the walk with no drift is the one
    with drift x, so one matrix moves the runs of all the drifts.

    - ends: by drift, LLR and one of the chance to pass, the chance to be rejected and
      the mean work until then, each times exp(x * LLR). Theorem 1.1 of "The SPRT for a
      Brownian motion" gives them, with the drift of this walk, sinh(x * h) / h.
    - past: exp(-rate(x) * work), by row and drift.
    - moves: from a row to the next, the chance of each LLR from each LLR without a
      bound between. The sines are the eigenvectors of the matrix of one step.
    """
    drift = _DRIFTS[:, None]
    llr = _LLR[1:-1]
    still = drift == 0
    x = np.where(still, 1.0, drift)
    passes = np.expm1(-2 * x * (llr + BOUND)) / np.expm1(-4 * x * BOUND)
    work = ((2 * passes - 1) * BOUND - llr) * _STEP / np.sinh(x * _STEP)
    passes = np.where(still, (llr + BOUND) / (2 * BOUND), passes)
    work = np.where(still, BOUND**2 - llr**2, work)
    ends = np.stack([passes, 1 - passes, work], axis=-1)
    ends *= np.exp(drift * llr)[..., None]

    rate = (np.cosh(_DRIFTS * _STEP) - 1) / _STEP**2
    past = np.exp(-np.outer(_WORK, rate))

    angles = np.arange(1, 2 * _HALF) * math.pi / (2 * _HALF)
    sines = np.sin(np.outer(angles, np.arange(1, 2 * _HALF))) / math.sqrt(_HALF)
    rate = (1 - np.cos(angles)) / _STEP**2
    moves = sines * np.exp(-np.diff(_WORK)[:, None, None] * rate) @ sines
    return ends, past, moves.astype(np.float32)


def _highest_price(prices, value):
    """Return the price at which `value`, with the prices last, falls to 0.

    It is between two of the prices: on the line through the last two with a value
    above 0. The prices have a row for each entry of the axis before the last.
    """
    ends = value <= 0
    ends[..., -1] = True
    last = np.clip(ends.argmax(axis=-1) - 1, 1, prices.shape[1] - 2)
    near = last[..., None] + np.arange(-1, 2)
    low, high, _ = np.moveaxis(np.take_along_axis(value, near, axis=-1), -1, 0)
    row = np.arange(len(prices))[:, None]
    before, price, after = np.moveaxis(prices[row, near], -1, 0)
    line = (price - before) * high / np.maximum(low - high, 1e-30)
    return np.minimum(price + line, after)


def solve(chances, passes, rejections, prices):
    """Return the index per unit of work, and the value of a new run by price.

    Each argument has a row for each type of SPRT: the chances of its drift, the worth
    of a pass at each price, that of a rejection, and the prices of a unit of work.
    The index has a row for the work done and a column for the LLR. It is the highest
    price at which it still pays to go on.

    The value of a run is that of going on to a bound, a matrix product for all the
    rows at once, plus that of the right to stop before. This gain is 0 at the bounds.
    From the last row back, it is what the next row gives, or what a stop now saves.
    """
    ends, past, moves = _walk()
    chances = np.array(chances, dtype=float)
    chances /= chances.sum(axis=1, keepdims=True)
    rejections = np.reshape(rejections, (-1, 1))
    worth = np.stack([passes, np.broadcast_to(rejections, prices.shape), -prices], 1)
    to_bound = np.einsum("tx,rx,xle->trle", chances, past, ends, optimize=True)
    types, rows, columns, _ = to_bound.shape
    value = to_bound.reshape(types, -1, 3).astype(np.float32) @ worth.astype(np.float32)
    # The types and the prices are one axis of the products of the walk.
    value = np.ascontiguousarray(value.swapaxes(0, 1)).reshape(rows, columns, -1)
    gain = np.maximum(-value[-1], 0.0)
    later = np.empty_like(gain)
    for move, now in zip(moves[::-1], value[-2::-1], strict=True):
        np.matmul(move, gain, out=later)
        np.negative(now, out=gain)
        np.maximum(gain, later, out=gain)
        now += later
    value = value.reshape(rows, columns, types, -1)

    index = np.empty((types, rows, columns + 2))
    index[..., 1:-1] = np.moveaxis(_highest_price(prices, value), 2, 0)
    index[..., 0] = rejections * _AT_BOUND
    end = np.where(passes[:, -1] > 0, _AT_BOUND, _highest_price(prices, passes))
    index[..., -1] = end[:, None]
    return index, np.maximum(value[0, _HALF - 1], 0.0)


@cache
def index_tables():
    """Return the index table and the worth of a rejection of each type of SPRT.

    Those of an STC and an LTC are over the index of a new STC for a gain, and those
    of the other types over that of a new SPRT of the type.
    """
    rejection = {}
    for kind in _CHANCES:
        last_stage, _ = _NEXT.get(kind, (kind, 1.0))
        rejection[kind] = REJECTION * chance_to_pass(_CHANCES[last_stage])

    # The last stages first, at the price of a unit of work in the first stage times
    # the cost of their games: a pass of a first stage is worth a new last one.
    costs = dict(_NEXT.values())
    prices = np.outer(list(costs.values()), _PRICES)
    tables, values = solve(
        [_CHANCES[kind] for kind in costs],
        np.ones_like(prices),
        [rejection[kind] for kind in costs],
        prices,
    )
    table = dict(zip(costs, tables, strict=True))
    new = dict(zip(costs, values, strict=True))
    tables, _ = solve(
        [_CHANCES[kind] for kind in _NEXT],
        np.stack([new[after] for after, _ in _NEXT.values()]),
        [rejection[kind] for kind in _NEXT],
        np.tile(_PRICES, (len(_NEXT), 1)),
    )
    table |= dict(zip(_NEXT, tables, strict=True))

    result = {}
    for kind in _CHANCES:
        unit = ("STC", False) if kind[0] in {"STC", "LTC"} else kind
        scale = float(table[unit][0, _HALF])
        result[kind] = table[kind] / scale, rejection[kind] / scale
    return result


def is_simplification(tc_type, sprt):
    """Return whether an SPRT is the STC or the LTC of a simplification.

    A simplification has its bounds around an Elo below 0. The other types have too
    few runs to tell the two apart.
    """
    return tc_type in {"STC", "LTC"} and sprt["elo0"] + sprt["elo1"] < 0


def sprt_index(tc_type, sprt, games, games_left):
    """Return the index of an SPRT per game, before the cost of a game.

    It is over that of a new SPRT with bounds 2 normalized Elo apart: an STC for a
    gain if `tc_type` is "STC" or "LTC", one of the type if it is "SMP-STC" or
    "longer". An SPRT that ends at its last game does not pass.
    """
    table, rejection = index_tables()[tc_type, is_simplification(tc_type, sprt)]
    delta = (sprt["elo1"] - sprt["elo0"]) * _DELTA
    work_per_game = min(delta * delta, 1.0)
    # Between two rows and two columns the index is on the line through them.
    row = np.interp(games * work_per_game, _WORK, np.arange(len(_WORK)))
    before = min(int(row), len(_WORK) - 2)
    low, high = (np.interp(sprt["llr"], _LLR, table[before + i]) for i in (0, 1))
    index = work_per_game * float(low + (row - before) * (high - low))
    return max(index, rejection / games_left) / (2 * _DELTA) ** 2
