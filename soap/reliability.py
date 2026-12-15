"""Reliability testing: can the LLM's ratings be trusted?

SOAP lets a multimodal LLM rate every post from 1 to 5 against a persona and
likes the posts at or above a threshold. Before a study, this automatic coder
has to be checked like any human coder:

* **intra-rater reliability** - does the model give the same post the same
  rating when it is asked again?           ``soap reliability intra``
* **inter-rater reliability** - do its ratings agree with those of human
  coders?                                  ``soap reliability sheet`` / ``inter``

The module has three layers:

1. statistics as small pure functions (no database, standard library only),
2. the three workflows on top of the SOAP database,
3. :func:`register` and :func:`run`, the hooks for the ``soap`` command.

A statistic that cannot be computed (for example because all posts received
the same rating) is returned as ``None`` - "not defined for these data", which
is not the same as "zero reliability". See ``docs/reliability.md``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import numbers
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
from itertools import combinations
from pathlib import Path
from typing import NamedTuple

from soap.classifiers import build_classifier
from soap.classifiers.base import Classifier
from soap.config import DEFAULT_PUPPETS_FILE, ConfigError, PuppetConfig, Settings, load_persona, load_puppets
from soap.database import MEDIA_DOWNLOADED, MEDIA_NONE, Database, utc_now
from soap.media import MediaStore
from soap.models import Classification, Post

Number = int | float

ICC_KINDS = ("ICC(1,1)", "ICC(1,k)", "ICC(2,1)", "ICC(2,k)", "ICC(3,1)", "ICC(3,k)")

# ``kind`` with "icc", brackets and commas removed -> (model, average of k ratings?).
# "a"/"c" are McGraw & Wong's names: A = absolute agreement (model 2), C = consistency (model 3).
_ICC_ALIASES = {
    "1": (1, False), "11": (1, False), "1k": (1, True),
    "2": (2, False), "21": (2, False), "2k": (2, True), "a1": (2, False), "ak": (2, True),
    "3": (3, False), "31": (3, False), "3k": (3, True), "c1": (3, False), "ck": (3, True),
}  # fmt: skip


# ---------------------------------------------------------------------------
# 1. Statistics
#
# A rating matrix is a list of rows: one row per rated post ("target"), one
# column per rater - or per repeat, when one model rates the same post again.
# ---------------------------------------------------------------------------
def _matrix(ratings: Sequence[Sequence[Number]]) -> list[list[Fraction]]:
    """Validate a rating matrix and convert it to exact fractions.

    Exact arithmetic means that "no variance at all" is recognised reliably
    instead of showing up as a rounding error like 1e-17.
    """
    rows = [list(row) for row in ratings]
    matrix: list[list[Fraction]] = []
    for row in rows:
        if len(row) != len(rows[0]):
            raise ValueError(
                "Every post needs the same number of ratings (the matrix has rows of unequal length)."
            )
        if not all(isinstance(value, numbers.Real) and math.isfinite(value) for value in row):
            raise ValueError(f"Ratings must be finite numbers without gaps, but one row is {row!r}.")
        matrix.append(
            [Fraction(value if isinstance(value, numbers.Rational) else float(value)) for value in row]
        )
    return matrix


def _variance(values: Sequence[Fraction]) -> Fraction:
    """Sample variance (divides by n - 1)."""
    mean = sum(values) / len(values)
    return sum((value - mean) ** 2 for value in values) / (len(values) - 1)


def cronbach_alpha(ratings: Sequence[Sequence[Number]]) -> float | None:
    """Cronbach's alpha: how consistent the *average* of the k ratings of a post is (1 = perfectly).

    ``ratings`` has one row per post and one column per rater / repeat.
    Definition: alpha = k/(k-1) * (1 - sum of the column variances / variance
    of the row totals); Cronbach (1951), Psychometrika 16, 297-334. For a
    complete matrix alpha is identical to ICC(3,k).

    Returns ``None`` if alpha is not defined: fewer than 2 posts, fewer than 2
    columns, or row totals that do not vary at all.
    """
    matrix = _matrix(ratings)
    if len(matrix) < 2 or len(matrix[0]) < 2:
        return None
    k = len(matrix[0])
    total_variance = _variance([sum(row) for row in matrix])
    if total_variance == 0:
        return None
    column_variances = sum(_variance(column) for column in zip(*matrix))
    return float(Fraction(k, k - 1) * (1 - column_variances / total_variance))


@dataclass(frozen=True)
class _Anova:
    """Mean squares of the two-way ANOVA (posts x raters, one rating per cell)."""

    n: int  # posts
    k: int  # raters / repeats
    ms_posts: Fraction  # between posts
    ms_raters: Fraction  # between raters
    ms_error: Fraction  # residual
    ms_within: Fraction  # within posts (raters + residual)


def _anova(ratings: Sequence[Sequence[Number]]) -> _Anova | None:
    matrix = _matrix(ratings)
    n = len(matrix)
    k = len(matrix[0]) if matrix else 0
    if n < 2 or k < 2:
        return None
    grand_mean = sum(sum(row) for row in matrix) / (n * k)
    ss_posts = k * sum((sum(row) / k - grand_mean) ** 2 for row in matrix)
    ss_raters = n * sum((sum(column) / n - grand_mean) ** 2 for column in zip(*matrix))
    ss_total = sum((value - grand_mean) ** 2 for row in matrix for value in row)
    ss_error = ss_total - ss_posts - ss_raters
    return _Anova(
        n=n,
        k=k,
        ms_posts=ss_posts / (n - 1),
        ms_raters=ss_raters / (k - 1),
        ms_error=ss_error / ((n - 1) * (k - 1)),
        ms_within=(ss_raters + ss_error) / (n * (k - 1)),
    )


def _icc_kind(kind: str) -> tuple[int, bool]:
    key = "".join(char for char in kind.lower().replace("icc", "") if char.isalnum())
    if key not in _ICC_ALIASES:
        raise ValueError(f"Unknown ICC kind {kind!r}. Use one of: {', '.join(ICC_KINDS)}.")
    return _ICC_ALIASES[key]


def icc(ratings: Sequence[Sequence[Number]], kind: str = "ICC(2,1)") -> float | None:
    """Intraclass correlation: the share of the rating variance that is due to real differences between posts.

    1 means the raters (or repeats) agree perfectly, 0 means their ratings say
    nothing about the post; negative values can occur and mean "no reliability".
    ``ratings`` has one row per post and one column per rater / repeat.

    ``kind`` follows Shrout & Fleiss (1979), Psychological Bulletin 86, 420-428
    (see also McGraw & Wong 1996, Psychological Methods 1, 30-46):

    * ``ICC(1,*)`` one-way random: every post was rated by different raters.
    * ``ICC(2,*)`` two-way random, absolute agreement: the raters stand for
      raters in general, and one rater being stricter than another counts as
      disagreement. Use it for human coders vs. the LLM.
    * ``ICC(3,*)`` two-way mixed, consistency: these raters are the only ones
      of interest and a constant shift between them is ignored. Use it for
      repeated runs of one model.
    * ``(*,1)`` is the reliability of a single rating, ``(*,k)`` that of the
      mean of all k ratings (always higher).

    The names used by pingouin (``ICC2``, ``ICC3k``) and by McGraw & Wong
    (``ICC(A,1)``, ``ICC(C,k)``) are accepted too.

    Returns ``None`` if the coefficient is not defined: fewer than 2 posts,
    fewer than 2 columns, or a formula whose denominator is not positive
    (typically: all ratings identical, so there is no variance to explain).
    """
    model, average = _icc_kind(kind)
    aov = _anova(ratings)
    if aov is None:
        return None
    n, k = aov.n, aov.k
    posts, raters, error, within = aov.ms_posts, aov.ms_raters, aov.ms_error, aov.ms_within
    if model == 1:
        numerator = posts - within
        denominator = posts if average else posts + (k - 1) * within
    elif model == 2:
        numerator = posts - error
        if average:
            denominator = posts + (raters - error) / n
        else:
            denominator = posts + (k - 1) * error + k * (raters - error) / n
    else:
        numerator = posts - error
        denominator = posts if average else posts + (k - 1) * error
    if denominator <= 0:
        return None
    return float(numerator / denominator)


def icc_confidence_interval(
    ratings: Sequence[Sequence[Number]], kind: str = "ICC(2,1)", confidence: float = 0.95
) -> tuple[float, float] | None:
    """The range in which the true ICC plausibly lies, given how few posts were rated.

    Exact F-based intervals of Shrout & Fleiss (1979) / McGraw & Wong (1996),
    the same formulas pingouin and R's ``psych::ICC`` use. The interval of
    ICC(3,k) is also the interval of Cronbach's alpha (Feldt, Woodruff & Salih
    1987, Applied Psychological Measurement 11, 93-103).

    Returns ``None`` where no interval exists: the ICC itself is undefined, the
    posts do not differ at all, or agreement is perfect (no error variance).
    """
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1, e.g. 0.95")
    model, average = _icc_kind(kind)
    aov = _anova(ratings)
    if aov is None or aov.ms_posts == 0:
        return None
    if (aov.ms_within if model == 1 else aov.ms_error) == 0:
        return None
    n, k = aov.n, aov.k
    posts, raters, error = float(aov.ms_posts), float(aov.ms_raters), float(aov.ms_error)
    p = 1 - (1 - confidence) / 2
    df_posts = n - 1
    try:
        if model in (1, 3):
            noise = float(aov.ms_within) if model == 1 else error
            df_noise = n * (k - 1) if model == 1 else (n - 1) * (k - 1)
            f_low = posts / noise / _f_quantile(p, df_posts, df_noise)
            f_high = posts / noise * _f_quantile(p, df_noise, df_posts)
            if average:
                return 1 - 1 / f_low, 1 - 1 / f_high
            return (f_low - 1) / (f_low + k - 1), (f_high - 1) / (f_high + k - 1)
        single = icc(ratings, "ICC(2,1)")
        if single is None:
            return None
        # Satterthwaite approximation of the degrees of freedom (Shrout & Fleiss 1979, p. 424).
        f_raters = raters / error
        term = n * (1 + (k - 1) * single) - k * single
        df_approx = ((n - 1) * (k - 1) * (k * single * f_raters + term) ** 2) / (
            df_posts * k**2 * single**2 * f_raters**2 + term**2
        )
        f_upper = _f_quantile(p, df_posts, df_approx)
        f_lower = _f_quantile(p, df_approx, df_posts)
        spread = k * raters + (k * n - k - n) * error
        low = n * (posts - f_upper * error) / (f_upper * spread + n * posts)
        high = n * (f_lower * posts - error) / (spread + n * f_lower * posts)
        if average:
            low, high = k * low / (1 + (k - 1) * low), k * high / (1 + (k - 1) * high)
        return low, high
    except (ZeroDivisionError, ValueError, OverflowError):
        return None  # numerically degenerate data: no meaningful interval


def _incomplete_beta(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta function I_x(a, b), by Lentz's continued fraction
    (Press et al., Numerical Recipes, section 6.4)."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    if x > (a + 1) / (a + b + 2):  # the fraction converges faster from the other side
        return 1.0 - _incomplete_beta(b, a, 1.0 - x)
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    tiny = 1e-300
    c = 1.0
    d = 1.0 - (a + b) * x / (a + 1)
    d = 1.0 / (d if abs(d) > tiny else tiny)
    result = d
    for m in range(1, 10_000):
        for step in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d = 1.0 + step * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + step / c
            c = c if abs(c) > tiny else tiny
            result *= d * c
        if abs(d * c - 1.0) < 1e-15:
            break
    return front * result / a


def _f_quantile(p: float, df1: float, df2: float) -> float:
    """The value that an F(df1, df2)-distributed number stays below with probability ``p``."""
    if df1 <= 0 or df2 <= 0:
        raise ValueError("degrees of freedom must be positive")
    low, high = 0.0, 1.0  # bisection on t = df1*F / (df1*F + df2), which lies between 0 and 1
    for _ in range(100):
        middle = (low + high) / 2
        if _incomplete_beta(df1 / 2, df2 / 2, middle) < p:
            low = middle
        else:
            high = middle
    t = (low + high) / 2
    return df2 * t / (df1 * (1 - t))


def _paired(a: Sequence, b: Sequence) -> tuple[list, list]:
    a, b = list(a), list(b)
    if len(a) != len(b):
        raise ValueError(f"Both raters must have rated the same posts (got {len(a)} and {len(b)} ratings).")
    return a, b


def cohen_kappa(a: Sequence[Hashable], b: Sequence[Hashable], weights: str | None = None) -> float | None:
    """Cohen's kappa: agreement of two raters beyond what chance alone would produce (1 = perfect, 0 = chance).

    ``a`` and ``b`` are the two raters' ratings of the same posts, in the same
    order. Definition: kappa = 1 - observed disagreement / disagreement
    expected if the raters were independent; Cohen (1960), Educational and
    Psychological Measurement 20, 37-46.

    ``weights`` decides how much a disagreement counts (Cohen 1968,
    Psychological Bulletin 70, 213-220):

    * ``None``: every disagreement counts the same (4 vs. 5 is as bad as 1 vs. 5),
    * ``"linear"``: by the distance between the two ratings,
    * ``"quadratic"``: by the squared distance - the usual choice for a 1-5 scale.

    Distances are taken between the ratings themselves, so 1 vs. 5 is four
    steps apart even if nobody used 2, 3 or 4. (scikit-learn ranks the
    *observed* categories instead; the results are identical when all
    categories in between occur, or when it is called with ``labels=[1, 2, 3, 4, 5]``.)

    Returns ``None`` if kappa is not defined: no ratings at all, or both raters
    used one and the same single category (chance agreement is then 100 %).
    """
    if weights not in (None, "linear", "quadratic"):
        raise ValueError("weights must be None, 'linear' or 'quadratic'")
    a, b = _paired(a, b)
    if not a:
        return None

    def penalty(x, y) -> Number:
        if weights is None:
            return 0 if x == y else 1
        distance = abs(x - y)
        return distance if weights == "linear" else distance * distance

    observed = sum(penalty(x, y) for x, y in zip(a, b))
    counts_a, counts_b = Counter(a), Counter(b)
    expected = sum(na * nb * penalty(x, y) for x, na in counts_a.items() for y, nb in counts_b.items())
    if expected == 0:
        return None
    return 1 - observed * len(a) / expected


def percent_agreement(a: Sequence, b: Sequence, tolerance: Number = 0) -> float | None:
    """Share of posts on which two raters gave the same rating (0.87 = 87 %).

    With ``tolerance=1`` ratings that differ by at most one point also count as
    agreement. The simplest agreement measure; it is not corrected for chance
    (see :func:`cohen_kappa`). Returns ``None`` if there are no ratings.
    """
    a, b = _paired(a, b)
    if not a:
        return None
    if tolerance == 0:
        return sum(x == y for x, y in zip(a, b)) / len(a)
    return sum(abs(x - y) <= tolerance for x, y in zip(a, b)) / len(a)


def mean_absolute_error(a: Sequence[Number], b: Sequence[Number]) -> float | None:
    """By how many scale points two raters differ on an average post (0 = never).

    Mean of ``|a - b|``. Returns ``None`` if there are no ratings.
    """
    a, b = _paired(a, b)
    if not a:
        return None
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def pairwise_agreement(ratings: Sequence[Sequence[Number]], tolerance: Number = 0) -> float | None:
    """Share of rating pairs of the same post that agree, over all pairs of columns.

    For k repeats every post contributes k*(k-1)/2 pairs. With ``tolerance=1``
    a difference of one point still counts as agreement. Returns ``None`` if
    there is nothing to compare (no posts or fewer than 2 columns).
    """
    pairs = [(x, y) for row in ratings for x, y in combinations(row, 2)]
    if not pairs:
        return None
    return sum(abs(x - y) <= tolerance for x, y in pairs) / len(pairs)


class DecisionAgreement(NamedTuple):
    """Agreement of two raters on the like / no-like decision."""

    agreement: float | None
    """Share of posts on which both raters decide the same."""

    kappa: float | None
    """Cohen's kappa of the two decisions (``None`` if both always decide the same way)."""


def like_decision_agreement(a: Sequence[Number], b: Sequence[Number], threshold: Number) -> DecisionAgreement:
    """Do two raters agree on what the puppet would do - like the post (rating >= threshold) or not?

    This is the agreement that matters for the experiment: a 4 against a 5 is
    a disagreement on the scale, but the post is liked either way.
    """
    likes_a = [value >= threshold for value in a]
    likes_b = [value >= threshold for value in b]
    return DecisionAgreement(percent_agreement(likes_a, likes_b), cohen_kappa(likes_a, likes_b))


def like_decision_consistency(ratings: Sequence[Sequence[Number]], threshold: Number) -> float | None:
    """Share of posts for which *all* ratings in the row lead to the same like / no-like decision.

    Returns ``None`` if there are no posts.
    """
    rows = [row for row in ratings if len(row)]
    if not rows:
        return None
    return sum(len({value >= threshold for value in row}) == 1 for row in rows) / len(rows)


# ---------------------------------------------------------------------------
# 2. Workflows on the SOAP database
# ---------------------------------------------------------------------------
# Repeated ratings live in their own table; the tables of a normal run are never touched.
_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS reliability_ratings (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    batch     TEXT NOT NULL,
    post_ref  INTEGER NOT NULL REFERENCES posts (id),
    persona   TEXT NOT NULL,
    model     TEXT,
    repeat    INTEGER NOT NULL,
    status    TEXT NOT NULL,
    score     INTEGER,
    reasoning TEXT,
    rated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reliability_ratings_batch ON reliability_ratings (batch, post_ref);
"""

SHEET_COLUMNS = ("platform", "puppet", "post_id", "url", "author", "text", "human_score")
LLM_RATER = "LLM"

# Human codes outside this range are treated as typing errors. 0 is allowed
# because some of the original SOAP primer prompts use a 0-5 scale.
MIN_SCORE, MAX_SCORE = 0, 5

# If every request fails for this many posts in a row, the service is probably down or
# misconfigured and the test stops. (A single post can fail on its own, e.g. a broken video.)
MAX_FAILED_POSTS_IN_A_ROW = 3

SKIP_EMPTY = "empty human score"
SKIP_INVALID = "human score is not a whole number from 0 to 5"
SKIP_UNKNOWN_POST = "post not found for this puppet"
SKIP_NO_LLM_RATING = "no LLM rating for this persona"
SKIP_DUPLICATE = "post listed more than once"


@dataclass
class IntraResult:
    """Outcome of an intra-rater test: one model rated every sampled post ``repeats`` times."""

    batch: str
    puppet: str
    platform: str
    persona: str
    model: str | None
    repeats: int
    like_threshold: int
    posts_sampled: int
    posts_without_media: int
    """Sampled posts whose media was not available; they were rated from their text alone."""

    ratings_total: int
    ratings_failed: int
    """Ratings with a status other than ``ok`` (request failed, answer blocked or unreadable)."""

    post_ids: list[str]
    """Platform ids of the posts in ``matrix``, row by row."""

    matrix: list[list[int]]
    """One row per completely rated post, one column per repeat."""

    excluded_post_ids: list[str]
    """Posts left out of all statistics because at least one of their ratings failed or is missing."""

    icc3_1: float | None = None
    """ICC(3,1): reliability of a single rating - what SOAP uses when it decides to like a post."""

    icc3_1_ci: tuple[float, float] | None = None
    icc3_k: float | None = None
    """ICC(3,k): reliability of the mean of all repeats."""

    icc3_k_ci: tuple[float, float] | None = None
    cronbach_alpha: float | None = None
    exact_agreement: float | None = None
    """Share of repeat pairs of the same post with identical ratings."""

    within_one_agreement: float | None = None
    """Share of repeat pairs of the same post that differ by at most one point."""

    decision_consistency: float | None = None
    """Share of posts that end up on the same side of ``like_threshold`` in every repeat."""

    seed: int | None = None

    @property
    def posts_excluded(self) -> int:
        return len(self.excluded_post_ids)


@dataclass
class CodingSheet:
    """What :func:`write_coding_sheet` wrote."""

    path: Path
    rows: int
    requested: int


@dataclass
class PairAgreement:
    """Agreement between two raters on the same ``n`` posts."""

    rater_a: str
    rater_b: str
    n: int
    exact_agreement: float | None
    within_one_agreement: float | None
    mean_absolute_error: float | None
    kappa: float | None
    """Unweighted Cohen's kappa (every disagreement counts the same)."""

    kappa_quadratic: float | None
    """Quadratic-weighted Cohen's kappa (large disagreements count more)."""

    like_agreement: float | None
    like_kappa: float | None


@dataclass
class InterResult:
    """Outcome of an inter-rater test: human coders against the LLM."""

    puppet: str
    persona: str
    threshold: int
    sheet: Path
    coders: list[str]
    ignored_coders: list[str]
    """Coder columns without a single score (for example an unused ``human_score`` column)."""

    models: list[str]
    rows_total: int
    n: int
    """Posts rated by every coder and by the LLM; all statistics are based on these."""

    skipped: dict[str, int]
    """Reason -> number of rows left out."""

    post_ids: list[str]
    raters: list[str]
    """Column names of ``matrix``: the coders, then the LLM."""

    matrix: list[list[int]]
    llm_vs_human: list[PairAgreement] = field(default_factory=list)
    human_vs_human: list[PairAgreement] = field(default_factory=list)
    icc2_1: float | None = None
    """ICC(2,1) across all raters (coders and LLM)."""

    icc2_1_ci: tuple[float, float] | None = None

    @property
    def rows_skipped(self) -> int:
        return sum(self.skipped.values())


def _open_database(settings: Settings) -> Database:
    if not settings.database_path.is_file():
        raise ConfigError(
            f"No data yet ({settings.database_path} does not exist). Collect posts with 'soap run' first."
        )
    return Database(settings.database_path)


def _project_path(settings: Settings, path: str | Path) -> Path:
    path = Path(path).expanduser()
    return path if path.is_absolute() else settings.project_dir / path


def _known_puppets(db: Database) -> list[str]:
    return [row[0] for row in db.conn.execute("SELECT DISTINCT puppet FROM posts ORDER BY puppet")]


def _sample_rank(seed: int, row: sqlite3.Row) -> str:
    """Position of a post in the pseudo-random order that belongs to ``seed``.

    The rank is a hash of the seed and the post's identity. Unlike a shuffled
    list it does not depend on the Python version or on the order of the rows
    in the database, and a larger sample always contains the smaller one.
    """
    identity = "\x1f".join((str(seed), row["platform"], row["puppet"], row["post_id"]))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _intra_sample(db: Database, puppet: PuppetConfig, sample_size: int, seed: int) -> list[sqlite3.Row]:
    """Random posts of the puppet; posts that can be rated like in a normal run come first.

    Only if there are not enough of those is the sample filled up with posts
    whose media is missing (they are rated from their text alone).
    """
    rows = db.conn.execute(
        "SELECT * FROM posts WHERE puppet = ? AND platform = ?", (puppet.name, puppet.platform)
    ).fetchall()
    rows.sort(
        key=lambda row: (row["media_status"] not in (MEDIA_DOWNLOADED, MEDIA_NONE), _sample_rank(seed, row))
    )
    return rows[:sample_size]


def _new_batch_label(db: Database, puppet_name: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    label = base = f"intra-{puppet_name}-{stamp}"
    counter = 1
    while _batch_exists(db, label):
        counter += 1
        label = f"{base}-{counter}"
    return label


def _batch_exists(db: Database, batch: str) -> bool:
    return (
        db.conn.execute("SELECT 1 FROM reliability_ratings WHERE batch = ? LIMIT 1", (batch,)).fetchone()
        is not None
    )


def run_intra(
    settings: Settings,
    puppet: PuppetConfig,
    classifier: Classifier,
    sample_size: int = 30,
    repeats: int = 5,
    seed: int = 1,
    batch: str | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> IntraResult:
    """Intra-rater test: rate a random sample of the puppet's posts ``repeats`` times each.

    Sends ``sample_size * repeats`` requests to the classifier (fewer if the
    puppet has collected fewer posts). Every rating is stored in the table
    ``reliability_ratings`` under the label ``batch``; the ratings of a normal
    run are not changed. The same ``seed`` always selects the same posts.

    ``progress(done, total)`` is called once before the first request
    (``done == 0``) and again after every post.
    """
    if sample_size < 2:
        raise ConfigError("The sample must contain at least 2 posts.")
    if repeats < 2:
        raise ConfigError("Every post must be rated at least 2 times, otherwise there is nothing to compare.")
    persona = load_persona(puppet.persona_path)
    media = MediaStore(settings)
    with _open_database(settings) as db:
        db.conn.executescript(_TABLE_SQL)
        if batch is None:
            batch = _new_batch_label(db, puppet.name)
        elif _batch_exists(db, batch):
            raise ConfigError(f"A reliability batch called '{batch}' already exists. Choose another label.")
        sample = _intra_sample(db, puppet, sample_size, seed)
        if len(sample) < 2:
            raise ConfigError(
                f"Puppet '{puppet.name}' has {len(sample)} post(s) on {puppet.platform} in the database, but a "
                "reliability test needs at least 2. Collect posts with 'soap run' first."
            )
        if progress:
            progress(0, len(sample))
        failed_posts_in_a_row = 0
        for done, row in enumerate(sample, start=1):
            post = Post(
                platform=row["platform"],
                post_id=row["post_id"],
                url=row["url"],
                author=row["author"],
                text=row["text"],
                media_type=row["media_type"] or "text",
                db_id=int(row["id"]),
            )
            files: list[Path] = []
            if row["media_status"] == MEDIA_DOWNLOADED:
                files = [media.absolute(item) for item in json.loads(row["media_files"] or "[]")]
            statuses: list[str] = []
            for repeat in range(1, repeats + 1):
                verdict = classifier.classify(persona, post, files)
                statuses.append(verdict.status)
                db.conn.execute(
                    """INSERT INTO reliability_ratings
                           (batch, post_ref, persona, model, repeat, status, score, reasoning, rated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        batch,
                        post.db_id,
                        persona.name,
                        verdict.model or classifier.model,
                        repeat,
                        verdict.status,
                        verdict.score if verdict.ok else None,
                        verdict.reasoning,
                        utc_now(),
                    ),
                )
                db.conn.commit()  # an interrupted test keeps every rating that was paid for
            all_failed = all(status == Classification.STATUS_ERROR for status in statuses)
            failed_posts_in_a_row = failed_posts_in_a_row + 1 if all_failed else 0
            if failed_posts_in_a_row >= MAX_FAILED_POSTS_IN_A_ROW:
                raise ConfigError(
                    f"Every request for {failed_posts_in_a_row} posts in a row failed, so the test was stopped. "
                    f"Last error: {verdict.reasoning}. Run 'soap check', then start again with a new batch "
                    f"label. (The ratings made so far are stored as batch '{batch}'.)"
                )
            if progress:
                progress(done, len(sample))
        result = _summarise_intra(db, batch, puppet.like_threshold)
    result.seed = seed
    return result


def load_intra(settings: Settings, batch: str, like_threshold: int = 4) -> IntraResult:
    """Recompute the statistics of a stored intra-rater batch without asking the LLM again."""
    with _open_database(settings) as db:
        db.conn.executescript(_TABLE_SQL)
        if not _batch_exists(db, batch):
            known = [
                row[0]
                for row in db.conn.execute("SELECT DISTINCT batch FROM reliability_ratings ORDER BY batch")
            ]
            raise ConfigError(f"No reliability batch called '{batch}'. Stored batches: {known or 'none'}")
        return _summarise_intra(db, batch, like_threshold)


def _summarise_intra(db: Database, batch: str, like_threshold: int) -> IntraResult:
    rows = db.conn.execute(
        """SELECT r.post_ref, r.repeat, r.status, r.score, r.persona, r.model,
                  p.post_id, p.puppet, p.platform, p.media_status
             FROM reliability_ratings r JOIN posts p ON p.id = r.post_ref
            WHERE r.batch = ?
            ORDER BY r.post_ref, r.repeat, r.id""",
        (batch,),
    ).fetchall()
    repeats = max(row["repeat"] for row in rows)
    by_post: dict[int, list[sqlite3.Row]] = {}
    for row in rows:
        by_post.setdefault(row["post_ref"], []).append(row)

    post_ids: list[str] = []
    matrix: list[list[int]] = []
    excluded: list[str] = []
    for ratings in by_post.values():
        scores = {
            row["repeat"]: row["score"]
            for row in ratings
            if row["status"] == "ok" and row["score"] is not None
        }
        if len(ratings) == repeats and len(scores) == repeats:
            post_ids.append(ratings[0]["post_id"])
            matrix.append([int(scores[repeat]) for repeat in sorted(scores)])
        else:
            excluded.append(ratings[0]["post_id"])

    first = rows[0]
    return IntraResult(
        batch=batch,
        puppet=first["puppet"],
        platform=first["platform"],
        persona=first["persona"],
        model=", ".join(sorted({row["model"] for row in rows if row["model"]})) or None,
        repeats=repeats,
        like_threshold=like_threshold,
        posts_sampled=len(by_post),
        posts_without_media=sum(
            ratings[0]["media_status"] not in (MEDIA_DOWNLOADED, MEDIA_NONE) for ratings in by_post.values()
        ),
        ratings_total=len(rows),
        ratings_failed=sum(row["status"] != "ok" or row["score"] is None for row in rows),
        post_ids=post_ids,
        matrix=matrix,
        excluded_post_ids=excluded,
        icc3_1=icc(matrix, "ICC(3,1)"),
        icc3_1_ci=icc_confidence_interval(matrix, "ICC(3,1)"),
        icc3_k=icc(matrix, "ICC(3,k)"),
        icc3_k_ci=icc_confidence_interval(matrix, "ICC(3,k)"),
        cronbach_alpha=cronbach_alpha(matrix),
        exact_agreement=pairwise_agreement(matrix),
        within_one_agreement=pairwise_agreement(matrix, tolerance=1),
        decision_consistency=like_decision_consistency(matrix, like_threshold),
    )


def _spreadsheet_text(value: str | None) -> str:
    """Post text for a spreadsheet cell.

    Excel and LibreOffice treat cells that start with ``=``, ``+``, ``-`` or
    ``@`` as formulas. Captions often start like that ("@friend look!"), so a
    leading apostrophe marks them as plain text.
    """
    text = value or ""
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def write_coding_sheet(
    settings: Settings,
    puppet_name: str,
    sample_size: int = 50,
    seed: int = 1,
    out_path: str | Path = "coding_sheet.csv",
) -> CodingSheet:
    """Write a CSV file in which human coders rate a random sample of the puppet's posts.

    Columns: ``platform, puppet, post_id, url, author, text, human_score`` -
    the last one is empty. The sheet never contains the LLM's score or
    reasoning: coders must not know them. Only posts that already have an LLM
    rating are sampled (others could not be compared later), in random order.
    The same ``seed`` always selects the same posts.

    An existing file is never overwritten - it might contain a coder's work.
    """
    if sample_size < 1:
        raise ConfigError("The sample must contain at least 1 post.")
    path = _project_path(settings, out_path)
    if path.exists():
        raise ConfigError(
            f"{path} already exists and may contain a coder's ratings. "
            "Choose another file name or move the file away first."
        )
    with _open_database(settings) as db:
        rows = db.conn.execute(
            """SELECT p.* FROM posts p
                WHERE p.puppet = ?
                  AND EXISTS (SELECT 1 FROM classifications c
                               WHERE c.post_ref = p.id AND c.status = 'ok' AND c.score IS NOT NULL)""",
            (puppet_name,),
        ).fetchall()
        if not rows:
            if _known_puppets(db).count(puppet_name):
                raise ConfigError(
                    f"None of the posts of puppet '{puppet_name}' has been rated by the LLM yet. "
                    "Let 'soap run' rate them first."
                )
            raise ConfigError(
                f"No posts of a puppet called '{puppet_name}' in the database. "
                f"Puppets with posts: {_known_puppets(db) or 'none'}"
            )
    rows.sort(key=lambda row: _sample_rank(seed, row))
    sample = rows[:sample_size]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(SHEET_COLUMNS)
        for row in sample:
            writer.writerow(
                (
                    row["platform"],
                    row["puppet"],
                    row["post_id"],
                    row["url"] or "",
                    _spreadsheet_text(row["author"]),
                    _spreadsheet_text(row["text"]),
                    "",
                )
            )
    return CodingSheet(path=path, rows=len(sample), requested=sample_size)


def _read_sheet(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Read a coding sheet: ``(column names in lower case, non-empty rows)``.

    Tolerates what spreadsheet programs do to CSV files: a byte-order mark,
    semicolons or tabs instead of commas, and a legacy Windows encoding.
    """
    data = path.read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    lines = text.splitlines()
    delimiter = max(",;\t", key=lines[0].count) if lines else ","
    table = [
        row
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        if any(cell.strip() for cell in row)
    ]
    if not table:
        return [], []
    header = [name.strip().lower() for name in table[0]]
    rows = [{name: cell.strip() for name, cell in zip(header, row)} for row in table[1:]]
    return header, rows


def _parse_score(cell: str) -> int | None:
    """A coder's cell as a whole number; ``None`` if empty. Raises ``ValueError`` for anything else."""
    cell = cell.strip()
    if not cell:
        return None
    value = float(cell.replace(",", "."))  # "4,0" is how some spreadsheets write 4
    if not MIN_SCORE <= value <= MAX_SCORE or value != int(value):  # also rejects "nan" and "inf"
        raise ValueError(cell)
    return int(value)


def _compare(name_a: str, name_b: str, a: list[int], b: list[int], threshold: int) -> PairAgreement:
    decision = like_decision_agreement(a, b, threshold)
    return PairAgreement(
        rater_a=name_a,
        rater_b=name_b,
        n=len(a),
        exact_agreement=percent_agreement(a, b),
        within_one_agreement=percent_agreement(a, b, tolerance=1),
        mean_absolute_error=mean_absolute_error(a, b),
        kappa=cohen_kappa(a, b),
        kappa_quadratic=cohen_kappa(a, b, weights="quadratic"),
        like_agreement=decision.agreement,
        like_kappa=decision.kappa,
    )


def run_inter(
    settings: Settings, puppet_name: str, persona_name: str, csv_path: str | Path, threshold: int = 4
) -> InterResult:
    """Inter-rater test: compare a filled coding sheet with the LLM's ratings.

    Every column whose name starts with ``human`` is one coder. A row is used
    if every coder rated it and the post has a successful LLM rating for
    ``persona_name`` (the latest one counts); all other rows are skipped and
    counted by reason. Posts are found by ``post_id`` and, should a
    spreadsheet program have damaged a long id, by ``url``.
    """
    if not MIN_SCORE < threshold <= MAX_SCORE:
        raise ConfigError(f"The like threshold must be between {MIN_SCORE + 1} and {MAX_SCORE}.")
    path = _project_path(settings, csv_path)
    if not path.is_file():
        raise ConfigError(
            f"Cannot find the coding sheet {path}. Create one with 'soap reliability sheet', "
            "have it filled in, and pass its location with --human."
        )
    header, rows = _read_sheet(path)
    if "post_id" not in header:
        raise ConfigError(
            f"{path.name} has no 'post_id' column (found: {', '.join(header) or 'nothing'}). "
            "Use a sheet written by 'soap reliability sheet' and keep its first row."
        )
    coder_columns = [name for name in dict.fromkeys(header) if name.startswith("human")]
    if not coder_columns:
        raise ConfigError(
            f"{path.name} has no column with human ratings. Coder columns must start with 'human', "
            "e.g. 'human_score' or 'human_a' and 'human_b'."
        )
    coders = [name for name in coder_columns if any(row.get(name) for row in rows)]
    if not coders:
        raise ConfigError(f"{path.name} contains no human ratings yet: {', '.join(coder_columns)} is empty.")

    with _open_database(settings) as db:
        posts = db.conn.execute(
            "SELECT id, platform, post_id, url FROM posts WHERE puppet = ?", (puppet_name,)
        ).fetchall()
        if not posts:
            raise ConfigError(
                f"No posts of a puppet called '{puppet_name}' in the database. "
                f"Puppets with posts: {_known_puppets(db) or 'none'}"
            )
        llm = {
            row["post_ref"]: row
            for row in db.conn.execute(
                """SELECT c.post_ref, c.score, c.model FROM classifications c
                     JOIN posts p ON p.id = c.post_ref
                    WHERE p.puppet = ? AND c.persona = ?
                      AND c.id = (SELECT max(c2.id) FROM classifications c2
                                   WHERE c2.post_ref = c.post_ref AND c2.persona = c.persona
                                     AND c2.status = 'ok' AND c2.score IS NOT NULL)""",
                (puppet_name, persona_name),
            )
        }
        personas = [
            row[0]
            for row in db.conn.execute(
                """SELECT DISTINCT c.persona FROM classifications c JOIN posts p ON p.id = c.post_ref
                    WHERE p.puppet = ? AND c.status = 'ok' ORDER BY c.persona""",
                (puppet_name,),
            )
        ]

    by_id: dict[str, list[sqlite3.Row]] = {}
    by_url: dict[str, list[sqlite3.Row]] = {}
    for post in posts:
        by_id.setdefault(post["post_id"], []).append(post)
        if post["url"]:
            by_url.setdefault(post["url"], []).append(post)

    def find_post(row: dict[str, str]) -> sqlite3.Row | None:
        if row.get("puppet") and row["puppet"] != puppet_name:
            return None
        platform = row.get("platform", "").lower()
        for candidates in (
            by_id.get(row.get("post_id", "").lstrip("'"), []),
            by_url.get(row.get("url", ""), []),
        ):
            matches = [post for post in candidates if not platform or post["platform"] == platform]
            if len(matches) == 1:
                return matches[0]
        return None

    skipped: Counter[str] = Counter()
    seen: set[int] = set()
    post_ids: list[str] = []
    matrix: list[list[int]] = []
    models: set[str] = set()
    for row in rows:
        try:
            scores = [_parse_score(row.get(name, "")) for name in coders]
        except ValueError:
            skipped[SKIP_INVALID] += 1
            continue
        post = find_post(row)
        if any(score is None for score in scores):
            skipped[SKIP_EMPTY] += 1
        elif post is None:
            skipped[SKIP_UNKNOWN_POST] += 1
        elif post["id"] not in llm:
            skipped[SKIP_NO_LLM_RATING] += 1
        elif post["id"] in seen:
            skipped[SKIP_DUPLICATE] += 1
        else:
            seen.add(post["id"])
            post_ids.append(post["post_id"])
            matrix.append([*scores, int(llm[post["id"]]["score"])])
            if llm[post["id"]]["model"]:
                models.add(llm[post["id"]]["model"])

    if not matrix:
        reasons = (
            "; ".join(f"{count} x {reason}" for reason, count in skipped.items()) or "the sheet has no rows"
        )
        raise ConfigError(
            f"None of the {len(rows)} row(s) in {path.name} could be compared with an LLM rating of puppet "
            f"'{puppet_name}' for persona '{persona_name}' ({reasons}). "
            f"Personas with LLM ratings for this puppet: {', '.join(personas) or 'none'}."
        )

    columns = [list(column) for column in zip(*matrix)]
    llm_scores = columns[-1]
    human = dict(zip(coders, columns))
    return InterResult(
        puppet=puppet_name,
        persona=persona_name,
        threshold=threshold,
        sheet=path,
        coders=coders,
        ignored_coders=[name for name in coder_columns if name not in coders],
        models=sorted(models),
        rows_total=len(rows),
        n=len(matrix),
        skipped=dict(skipped),
        post_ids=post_ids,
        raters=[*coders, LLM_RATER],
        matrix=matrix,
        llm_vs_human=[_compare(name, LLM_RATER, human[name], llm_scores, threshold) for name in coders],
        human_vs_human=[_compare(a, b, human[a], human[b], threshold) for a, b in combinations(coders, 2)],
        icc2_1=icc(matrix, "ICC(2,1)"),
        icc2_1_ci=icc_confidence_interval(matrix, "ICC(2,1)"),
    )


# ---------------------------------------------------------------------------
# Reports (plain text)
# ---------------------------------------------------------------------------
ICC_HINT = (
    "Reading ICC (Koo & Li 2016): below 0.50 poor, 0.50-0.75 moderate, 0.75-0.90 good, above 0.90 excellent; "
    "judge by the 95% interval, not only by the estimate."
)
ALPHA_HINT = "Reading Cronbach's alpha: 0.70 or more is usually called acceptable, 0.90 or more excellent."
KAPPA_HINT = (
    "Reading kappa (Landis & Koch 1977): 0.41-0.60 moderate, 0.61-0.80 substantial, "
    "above 0.80 almost perfect."
)
CONVENTION_NOTE = (
    "These cut-offs are conventions, not guarantees: report the numbers themselves "
    "and look at the disagreements."
)
_INTER_COLUMNS = ("raters", "n", "identical", "within 1", "MAE", "kappa", "weighted kappa", "like agreement", "like kappa")  # fmt: skip
UNDEFINED_NOTE = (
    "n/a = not defined for these data (usually: all posts received the same rating, so there are no "
    "differences between posts to detect). Sample posts that differ in topic."
)


def _number(value: float | None, digits: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _interval(bounds: tuple[float, float] | None) -> str:
    return "" if bounds is None else f"[{bounds[0]:.3f}, {bounds[1]:.3f}]"


def _table(rows: list[tuple[str, ...]]) -> list[str]:
    """Left-aligned text table; the first row is the header."""
    widths = [max(len(row[index]) for row in rows) for index in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]
    lines.insert(1, "  ".join("-" * width for width in widths))
    return lines


def format_intra_report(result: IntraResult) -> str:
    """The report that ``soap reliability intra`` prints."""
    n = len(result.matrix)
    lines = [
        f"Intra-rater reliability: puppet '{result.puppet}' ({result.platform}), persona '{result.persona}'",
        f"Model: {result.model or 'unknown'} | batch: {result.batch}"
        + ("" if result.seed is None else f" | seed: {result.seed}"),
        "",
        f"Posts sampled        {result.posts_sampled}"
        + (
            f" ({result.posts_without_media} without media, rated from text only)"
            if result.posts_without_media
            else ""
        ),
        f"Ratings per post     {result.repeats}",
        f"Ratings requested    {result.ratings_total} ({result.ratings_failed} failed)",
        f"Posts in statistics  {n}"
        + (
            f" ({result.posts_excluded} excluded: at least one rating failed)"
            if result.posts_excluded
            else ""
        ),
        "",
    ]
    lines += _table(
        [
            ("statistic", "value", "95% interval"),
            ("ICC(3,1), a single rating", _number(result.icc3_1), _interval(result.icc3_1_ci)),
            (
                f"ICC(3,k), mean of {result.repeats} ratings",
                _number(result.icc3_k),
                _interval(result.icc3_k_ci),
            ),
            ("Cronbach's alpha", _number(result.cronbach_alpha), _interval(result.icc3_k_ci)),
            ("Identical ratings (repeat pairs)", _percent(result.exact_agreement), ""),
            ("Within one point (repeat pairs)", _percent(result.within_one_agreement), ""),
            (
                f"Same like decision in all repeats (>= {result.like_threshold})",
                _percent(result.decision_consistency),
                "",
            ),
        ]
    )
    unstable = sorted(
        (item for item in zip(result.post_ids, result.matrix) if max(item[1]) != min(item[1])),
        key=lambda item: min(item[1]) - max(item[1]),
    )
    if unstable:
        lines += ["", f"Posts rated differently across repeats: {len(unstable)} of {n}. Largest differences:"]
        lines += [
            f"  post {post_id}: {' '.join(str(score) for score in scores)}"
            for post_id, scores in unstable[:5]
        ]
    lines += ["", ICC_HINT, ALPHA_HINT, CONVENTION_NOTE]
    lines.append("SOAP decides on one rating per post, so ICC(3,1) is the number that describes a run.")
    if result.icc3_1 is None or result.cronbach_alpha is None:
        lines.append(UNDEFINED_NOTE)
    if result.model and "mock" in result.model:
        lines.append(
            "Note: the mock classifier only matches keywords and always repeats itself - "
            "these numbers say nothing about a real model."
        )
    return "\n".join(lines)


def format_inter_report(result: InterResult) -> str:
    """The report that ``soap reliability inter`` prints."""
    lines = [
        f"Inter-rater reliability: puppet '{result.puppet}', persona '{result.persona}'",
        f"Coding sheet: {result.sheet.name} | LLM model: {', '.join(result.models) or 'unknown'}",
        "",
        f"Rows in the sheet  {result.rows_total}",
        f"Posts compared     {result.n}",
        f"Rows skipped       {result.rows_skipped}",
    ]
    lines += [f"  {count} x {reason}" for reason, count in result.skipped.items()]
    if result.ignored_coders:
        lines.append(f"Empty coder column(s) ignored: {', '.join(result.ignored_coders)}")
    table: list[tuple[str, ...]] = [_INTER_COLUMNS]
    for pair in [*result.llm_vs_human, *result.human_vs_human]:
        table.append(
            (
                f"{pair.rater_a} vs {pair.rater_b}",
                str(pair.n),
                _percent(pair.exact_agreement),
                _percent(pair.within_one_agreement),
                _number(pair.mean_absolute_error, 2),
                _number(pair.kappa),
                _number(pair.kappa_quadratic),
                _percent(pair.like_agreement),
                _number(pair.like_kappa),
            )
        )
    lines += ["", *_table(table), ""]
    lines.append(
        f"ICC(2,1) across all {len(result.raters)} raters ({len(result.coders)} human, 1 LLM): "
        f"{_number(result.icc2_1)} {_interval(result.icc2_1_ci)}".rstrip()
    )
    lines += [
        "",
        "MAE = mean difference in scale points; weighted kappa = quadratic weights (large disagreements",
        f"count more); like = would the post be liked (rating >= {result.threshold})?",
        ICC_HINT,
        KAPPA_HINT,
        CONVENTION_NOTE,
    ]
    undefined = [
        result.icc2_1,
        *(value for pair in result.llm_vs_human for value in (pair.kappa, pair.like_kappa)),
    ]
    if any(value is None for value in undefined):
        lines.append(UNDEFINED_NOTE)
    if result.n < 30:
        lines.append(f"Only {result.n} posts were compared - the estimates are rough; aim for 50 or more.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 3. Hooks for the ``soap`` command (see soap/cli.py)
# ---------------------------------------------------------------------------
def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the ``reliability`` command and its three sub-commands to the ``soap`` parser."""
    parser = subparsers.add_parser(
        "reliability",
        help="test how reliable the LLM's ratings are (repeated ratings, comparison with human coders)",
        description="Reliability tests for the LLM's ratings. See docs/reliability.md.",
    )
    parser.set_defaults(reliability_help=parser.format_help)
    tests = parser.add_subparsers(dest="reliability_command", metavar="TEST")

    intra = tests.add_parser(
        "intra", help="let the LLM rate a sample of posts several times and compare the ratings"
    )
    intra.add_argument("--puppets", default=DEFAULT_PUPPETS_FILE, help="puppet file (default: puppets.yaml)")
    intra.add_argument("--puppet", required=True, metavar="NAME", help="the puppet whose posts are rated")
    intra.add_argument("--sample", type=int, default=30, help="number of posts (default: 30)")
    intra.add_argument("--repeats", type=int, default=5, help="ratings per post (default: 5)")
    intra.add_argument(
        "--seed", type=int, default=1, help="selects the random sample; same seed, same posts (default: 1)"
    )
    intra.add_argument(
        "--batch", default=None, metavar="LABEL", help="name under which the ratings are stored"
    )

    sheet = tests.add_parser("sheet", help="write a CSV file in which human coders rate a sample of posts")
    sheet.add_argument("--puppet", required=True, metavar="NAME", help="the puppet whose posts are coded")
    sheet.add_argument("--sample", type=int, default=50, help="number of posts (default: 50)")
    sheet.add_argument(
        "--seed", type=int, default=1, help="selects the random sample; same seed, same posts (default: 1)"
    )
    sheet.add_argument("--out", default="coding_sheet.csv", help="file to write (default: coding_sheet.csv)")

    inter = tests.add_parser("inter", help="compare a filled coding sheet with the LLM's ratings")
    inter.add_argument("--puppets", default=DEFAULT_PUPPETS_FILE, help="puppet file (default: puppets.yaml)")
    inter.add_argument("--puppet", required=True, metavar="NAME", help="the puppet whose posts were coded")
    inter.add_argument("--human", required=True, metavar="FILE", help="the filled coding sheet (CSV)")
    inter.add_argument(
        "--persona",
        default=None,
        metavar="NAME",
        help="persona of the LLM ratings (default: the puppet's persona)",
    )
    inter.add_argument(
        "--threshold", type=int, default=4, help="rating from which a post would be liked (default: 4)"
    )


def run(args: argparse.Namespace, settings: Settings) -> int:
    """Execute ``soap reliability ...`` and print the report. Returns the exit code (0 = success).

    Problems the user can fix are raised as :class:`~soap.config.ConfigError`,
    like everywhere else in the ``soap`` command.
    """
    command = getattr(args, "reliability_command", None)
    if command == "intra":
        return _cmd_intra(args, settings)
    if command == "sheet":
        return _cmd_sheet(args, settings)
    if command == "inter":
        return _cmd_inter(args, settings)
    show_help = getattr(args, "reliability_help", None)
    print(show_help() if show_help else "Choose a test: soap reliability intra | sheet | inter")
    return 0


def _find_puppet(settings: Settings, puppets_file: str, name: str) -> PuppetConfig:
    puppets = load_puppets(puppets_file, settings)
    for puppet in puppets:
        if puppet.name == name:
            return puppet
    raise ConfigError(
        f"No puppet called '{name}' in {puppets_file}. Available: {sorted(p.name for p in puppets)}"
    )


def _cmd_intra(args: argparse.Namespace, settings: Settings) -> int:
    puppet = _find_puppet(settings, args.puppets, args.puppet)
    classifier = build_classifier(settings)
    issues = classifier.check()
    if issues:
        raise ConfigError(
            "The classifier is not ready:\n  - " + "\n  - ".join(issues) + "\nRun 'soap check' for details."
        )

    def progress(done: int, total: int) -> None:
        if done == 0:
            print(
                f"This test sends {total * args.repeats} requests to the LLM ({total} posts x {args.repeats} "
                f"ratings, model: {classifier.model or 'not set'}). Hosted models charge for every request. "
                "Press Ctrl+C to stop.",
                file=sys.stderr,
            )
            for note in classifier.warnings():
                print(f"Note: {note}", file=sys.stderr)
        else:
            print(f"  rated post {done} of {total}", file=sys.stderr)

    result = run_intra(
        settings, puppet, classifier, args.sample, args.repeats, args.seed, args.batch, progress
    )
    print("", file=sys.stderr)
    print(format_intra_report(result))
    return 0


def _cmd_sheet(args: argparse.Namespace, settings: Settings) -> int:
    sheet = write_coding_sheet(settings, args.puppet, args.sample, args.seed, args.out)
    print(f"Wrote {sheet.rows} posts of puppet '{args.puppet}' to {sheet.path}")
    if sheet.rows < sheet.requested:
        print(f"({sheet.requested} were requested, but only {sheet.rows} posts have an LLM rating so far.)")
    print(
        "\nNext steps:\n"
        "  1. Give every coder the persona text and a copy of the file - not the LLM's ratings.\n"
        "  2. Coders open each url and enter a whole number in the column 'human_score', on the scale of\n"
        "     the persona (normally 1 = unrelated to 5 = entirely on-topic).\n"
        "     For several coders use one column each, e.g. 'human_a' and 'human_b', in one file.\n"
        f"  3. Run: soap reliability inter --puppet {args.puppet} --human {args.out}\n"
        "\nThe file contains texts and handles of real accounts - "
        "handle it according to your ethics approval."
    )
    return 0


def _cmd_inter(args: argparse.Namespace, settings: Settings) -> int:
    puppet: PuppetConfig | None = None
    try:
        puppet = _find_puppet(settings, args.puppets, args.puppet)
    except ConfigError as exc:
        if not args.persona:
            raise ConfigError(
                f"Cannot look up the persona of puppet '{args.puppet}': {exc} "
                "Alternatively, name the persona with --persona NAME (the persona file name without .txt)."
            ) from exc
    if args.persona:
        # "kittens", "kittens.txt" and "personas/kittens.txt" all mean the persona called "kittens"
        is_file_name = args.persona.endswith(".txt") or "/" in args.persona or "\\" in args.persona
        persona = Path(args.persona).stem if is_file_name else args.persona
    else:
        persona = puppet.persona_path.stem
    result = run_inter(settings, args.puppet, persona, args.human, args.threshold)
    print(format_inter_report(result))
    if puppet is not None and puppet.like_threshold != args.threshold:
        print(
            f"Note: puppet '{puppet.name}' likes posts rated {puppet.like_threshold} or higher. "
            f"Use --threshold {puppet.like_threshold} to compare the decision it really makes."
        )
    return 0
