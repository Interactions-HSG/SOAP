"""Reliability statistics, the three workflows and the ``soap reliability`` hooks.

The reference values in this file were computed once with pingouin 0.7.0
(``intraclass_corr``, ``cronbach_alpha``), scikit-learn 1.10.0
(``cohen_kappa_score``) and scipy 1.18.1 (``stats.f.ppf``) and are hard-coded,
so the test-suite needs none of these libraries.
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

import pytest

from soap import reliability as rel
from soap.classifiers.base import BlockedResponse, Classifier
from soap.classifiers.mock import MockClassifier
from soap.config import ConfigError
from soap.database import MEDIA_DOWNLOADED, MEDIA_FAILED, Database
from soap.models import Classification, Post

# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------
# The worked example of Shrout & Fleiss (1979, Table 2): 6 targets, 4 judges.
SHROUT_FLEISS = [[9, 2, 5, 8], [6, 1, 3, 2], [8, 4, 6, 8], [7, 1, 2, 6], [10, 5, 6, 9], [6, 2, 4, 7]]

# 30 posts x 5 repeats on a 1-5 scale (the default shape of an intra-rater test).
NOISY_30X5 = [
    [1, 2, 2, 1, 1], [2, 2, 2, 2, 2], [2, 2, 3, 3, 4], [5, 4, 5, 4, 5], [1, 1, 1, 1, 1], [4, 5, 4, 4, 4],
    [4, 2, 2, 2, 2], [4, 2, 3, 3, 3], [5, 5, 5, 5, 4], [2, 1, 2, 3, 2], [4, 4, 5, 3, 4], [5, 4, 3, 4, 4],
    [5, 5, 5, 5, 4], [3, 4, 3, 2, 2], [5, 4, 5, 5, 5], [2, 2, 2, 1, 2], [1, 1, 2, 1, 1], [4, 4, 3, 4, 4],
    [3, 2, 3, 4, 4], [3, 3, 2, 4, 4], [4, 4, 4, 4, 5], [3, 1, 2, 2, 1], [4, 4, 5, 5, 4], [5, 4, 5, 5, 4],
    [3, 3, 2, 2, 2], [5, 5, 5, 5, 5], [4, 4, 5, 5, 4], [1, 2, 2, 2, 1], [3, 1, 3, 1, 2], [1, 1, 1, 2, 1],
]  # fmt: skip
NOISY_12X2 = [[1, 1], [3, 2], [5, 3], [4, 4], [2, 2], [2, 2], [4, 5], [4, 4], [2, 2], [1, 2], [4, 5], [3, 5]]
# Raters who do not agree at all: every coefficient is negative.
BINARY_25X4 = [
    [0, 1, 1, 1], [0, 1, 1, 0], [0, 1, 1, 0], [1, 0, 1, 0], [1, 0, 0, 1], [0, 0, 1, 1], [0, 0, 1, 1],
    [0, 0, 1, 0], [0, 0, 1, 0], [0, 0, 1, 1], [0, 0, 1, 0], [0, 0, 0, 1], [0, 0, 0, 0], [0, 1, 0, 0],
    [0, 1, 0, 1], [1, 0, 0, 0], [0, 1, 1, 1], [0, 0, 1, 0], [0, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 1],
    [0, 1, 1, 0], [0, 0, 0, 1], [1, 1, 0, 0], [0, 0, 0, 0],
]  # fmt: skip

# matrix, {kind: (ICC, CI low, CI high)} from pingouin.intraclass_corr, Cronbach's alpha from pingouin.cronbach_alpha
PINGOUIN = {
    "shrout_fleiss": (
        SHROUT_FLEISS,
        {
            "ICC(1,1)": (0.165742, -0.132932, 0.722560),
            "ICC(2,1)": (0.289764, 0.018787, 0.761084),
            "ICC(3,1)": (0.714841, 0.342465, 0.945858),
            "ICC(1,k)": (0.442797, -0.884442, 0.912415),
            "ICC(2,k)": (0.620051, 0.071137, 0.927232),
            "ICC(3,k)": (0.909316, 0.675675, 0.985892),
        },
        0.909316,
    ),
    "noisy_30x5": (
        NOISY_30X5,
        {
            "ICC(1,1)": (0.814345, 0.714124, 0.894183),
            "ICC(2,1)": (0.814442, 0.714288, 0.894231),
            "ICC(3,1)": (0.816588, 0.716708, 0.895688),
            "ICC(1,k)": (0.956392, 0.925872, 0.976879),
            "ICC(2,k)": (0.956419, 0.925927, 0.976891),
            "ICC(3,k)": (0.957010, 0.926738, 0.977238),
        },
        0.957010,
    ),
    "noisy_12x2": (
        NOISY_12X2,
        {
            "ICC(1,1)": (0.734940, 0.326745, 0.914706),
            "ICC(2,1)": (0.732794, 0.301839, 0.915032),
            "ICC(3,1)": (0.721116, 0.279699, 0.910864),
            "ICC(1,k)": (0.847222, 0.492551, 0.955453),
            "ICC(2,k)": (0.845794, 0.463711, 0.955631),
            "ICC(3,k)": (0.837963, 0.437132, 0.953353),
        },
        0.837963,
    ),
    "binary_25x4": (
        BINARY_25X4,
        {
            "ICC(1,1)": (-0.093168, -0.190598, 0.081034),
            "ICC(2,1)": (-0.073171, -0.169264, 0.097907),
            "ICC(3,1)": (-0.078947, -0.181942, 0.102126),
            "ICC(1,k)": (-0.517241, -1.780441, 0.260748),
            "ICC(2,k)": (-0.375000, -1.375553, 0.302716),
            "ICC(3,k)": (-0.413793, -1.602395, 0.312700),
        },
        -0.413793,
    ),
}

# a, b, {weights: kappa} from sklearn.metrics.cohen_kappa_score(a, b, weights=..., labels=<full scale>)
KAPPA_A30 = [4, 3, 2, 2, 3, 1, 5, 4, 2, 4, 1, 5, 4, 3, 2, 1, 2, 2, 4, 5, 3, 3, 4, 4, 5, 2, 1, 2, 3, 4]
KAPPA_B30 = [5, 2, 5, 2, 2, 1, 5, 5, 1, 3, 1, 5, 3, 4, 1, 2, 1, 3, 4, 5, 4, 3, 5, 4, 1, 3, 1, 2, 3, 5]
SKLEARN = {
    "30_posts_1_to_5": (KAPPA_A30, KAPPA_B30, {None: 0.262295, "linear": 0.518828, "quadratic": 0.649573}),
    "15_posts_1_to_5": (
        [4, 2, 1, 2, 3, 4, 2, 3, 3, 3, 1, 2, 2, 5, 2],
        [4, 2, 1, 1, 3, 3, 2, 3, 3, 2, 2, 1, 3, 5, 2],
        {None: 0.457831, "linear": 0.661654, "quadratic": 0.831461},
    ),
    # only 1, 2 and 5 occur: distances must come from the scale, not from the rank of the observed categories
    "unused_categories": (
        [1, 1, 2, 5, 5, 2, 1, 5, 2, 1, 5, 5],
        [1, 2, 2, 5, 1, 2, 1, 5, 5, 1, 2, 5],
        {None: 0.5, "linear": 0.507463, "quadratic": 0.529148},
    ),
    "worse_than_chance": (
        [1, 2, 1, 2, 1, 2],
        [2, 1, 2, 1, 2, 1],
        {None: -1.0, "linear": -1.0, "quadratic": -1.0},
    ),
    "one_rater_constant": ([4, 4, 4, 4, 4], [4, 5, 4, 3, 4], {None: 0.0, "linear": 0.0, "quadratic": 0.0}),
}


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------
def test_icc_reproduces_the_published_shrout_fleiss_example():
    published = {
        "ICC(1,1)": 0.17,
        "ICC(2,1)": 0.29,
        "ICC(3,1)": 0.71,
        "ICC(1,k)": 0.44,
        "ICC(2,k)": 0.62,
        "ICC(3,k)": 0.91,
    }
    for kind, value in published.items():
        assert round(rel.icc(SHROUT_FLEISS, kind), 2) == value, kind


@pytest.mark.parametrize("name", PINGOUIN)
def test_icc_alpha_and_intervals_match_pingouin(name):
    matrix, expected, alpha = PINGOUIN[name]
    for kind, (value, low, high) in expected.items():
        assert rel.icc(matrix, kind) == pytest.approx(value, abs=1e-6), kind
        assert rel.icc_confidence_interval(matrix, kind) == pytest.approx((low, high), abs=1e-6), kind
    assert rel.cronbach_alpha(matrix) == pytest.approx(alpha, abs=1e-6)
    # Cronbach's alpha and ICC(3,k) are the same number
    assert rel.cronbach_alpha(matrix) == pytest.approx(rel.icc(matrix, "ICC(3,k)"), abs=1e-12)


def test_icc_kind_can_be_written_in_several_ways():
    expected = rel.icc(SHROUT_FLEISS, "ICC(2,1)")
    for alias in ("icc(2,1)", "ICC2", "2,1", "ICC(A,1)", " ICC (2, 1) "):
        assert rel.icc(SHROUT_FLEISS, alias) == expected
    assert (
        rel.icc(SHROUT_FLEISS, "ICC3k")
        == rel.icc(SHROUT_FLEISS, "ICC(C,k)")
        == rel.icc(SHROUT_FLEISS, "ICC(3,k)")
    )
    assert rel.icc(SHROUT_FLEISS) == expected  # ICC(2,1) is the default
    with pytest.raises(ValueError, match="Unknown ICC kind"):
        rel.icc(SHROUT_FLEISS, "ICC(4,1)")


def test_icc_models_differ_where_they_should():
    # every rater is exactly one point stricter than the previous one
    shifted = [[1, 2, 3], [2, 3, 4], [3, 4, 5], [1, 2, 3], [2, 3, 4], [3, 4, 5]]
    assert rel.icc(shifted, "ICC(3,1)") == 1.0  # consistency ignores the constant shift
    assert rel.icc(shifted, "ICC(2,1)") == pytest.approx(0.444444, abs=1e-6)  # absolute agreement does not
    assert rel.icc(shifted, "ICC(2,k)") == pytest.approx(0.705882, abs=1e-6)
    assert rel.cronbach_alpha(shifted) == 1.0
    # works for small and for non-integer input
    assert rel.icc([[1, 2], [4, 5]], "ICC(2,1)") == pytest.approx(0.9)
    assert rel.icc([[1.5, 2.5], [4.0, 5.0]], "ICC(3,1)") == 1.0


@pytest.mark.parametrize("function", [rel.cronbach_alpha, rel.icc, rel.icc_confidence_interval])
def test_too_little_data_gives_none(function):
    assert function([]) is None
    assert function([[1, 2, 3]]) is None  # one post
    assert function([[1], [2], [3]]) is None  # one rater


def test_zero_variance_gives_none_instead_of_a_division_error():
    identical = [[3, 3, 3]] * 5
    for kind in rel.ICC_KINDS:
        assert rel.icc(identical, kind) is None
        assert rel.icc_confidence_interval(identical, kind) is None
    assert rel.cronbach_alpha(identical) is None
    assert rel.icc([[0.1, 0.1], [0.1, 0.1], [0.1, 0.1]], "ICC(3,1)") is None  # no rounding noise with floats

    # the posts do not differ on average, the raters just disagree: the "average" forms have no denominator
    same_means = [[1, 2, 3], [3, 1, 2], [2, 3, 1], [3, 2, 1]]
    assert rel.icc(same_means, "ICC(3,1)") == pytest.approx(-0.5)
    assert rel.icc(same_means, "ICC(3,k)") is None
    assert rel.icc(same_means, "ICC(2,k)") is None
    assert rel.cronbach_alpha(same_means) is None
    assert rel.icc_confidence_interval(same_means, "ICC(3,1)") is None


def test_perfect_agreement_is_one_and_has_no_interval():
    perfect = [[1, 1, 1], [2, 2, 2], [5, 5, 5], [3, 3, 3]]
    for kind in rel.ICC_KINDS:
        assert rel.icc(perfect, kind) == 1.0
        assert rel.icc_confidence_interval(perfect, kind) is None
    assert rel.cronbach_alpha(perfect) == 1.0


def test_a_single_deviating_rating_gives_zero_not_garbage():
    matrix = [[3, 3, 3]] * 9 + [[3, 3, 4]]
    assert rel.icc(matrix, "ICC(3,1)") == 0.0
    assert rel.cronbach_alpha(matrix) == 0.0
    assert rel.icc_confidence_interval(matrix, "ICC(3,1)") == pytest.approx((-0.281285, 0.473821), abs=1e-6)


@pytest.mark.parametrize(
    "bad", [[[1, 2], [3]], [[1, None], [2, 3]], [[1, float("nan")], [2, 3]], [[1, "2"], [2, 3]]]
)
def test_incomplete_or_non_numeric_matrices_are_rejected(bad):
    with pytest.raises(ValueError):
        rel.icc(bad, "ICC(3,1)")
    with pytest.raises(ValueError):
        rel.cronbach_alpha(bad)


def test_confidence_level_changes_the_interval():
    low90, high90 = rel.icc_confidence_interval(NOISY_12X2, "ICC(3,1)", confidence=0.90)
    low95, high95 = rel.icc_confidence_interval(NOISY_12X2, "ICC(3,1)")
    assert low95 < low90 < rel.icc(NOISY_12X2, "ICC(3,1)") < high90 < high95
    with pytest.raises(ValueError):
        rel.icc_confidence_interval(NOISY_12X2, "ICC(3,1)", confidence=95)


@pytest.mark.parametrize(
    ("p", "df1", "df2", "expected"),
    [
        (0.95, 1, 30, 4.1708767857666915),
        (0.975, 5, 20, 3.289055845680407),
        (0.975, 94, 376, 1.3573463490570639),
        (0.975, 3.7, 49, 3.145368385644495),  # the ICC(2,1) interval needs fractional degrees of freedom
        (0.995, 5, 2, 199.29964912224258),
    ],
)
def test_f_quantile_matches_scipy(p, df1, df2, expected):
    assert rel._f_quantile(p, df1, df2) == pytest.approx(expected, rel=1e-9)
    with pytest.raises(ValueError):
        rel._f_quantile(p, 0, df2)


@pytest.mark.parametrize("name", SKLEARN)
def test_cohen_kappa_matches_scikit_learn(name):
    a, b, expected = SKLEARN[name]
    for weights, value in expected.items():
        assert rel.cohen_kappa(a, b, weights) == pytest.approx(value, abs=1e-6), weights
        assert rel.cohen_kappa(b, a, weights) == pytest.approx(value, abs=1e-6), weights  # symmetric


def test_cohen_kappa_special_cases():
    assert rel.cohen_kappa([1, 2, 3, 4, 5], [1, 2, 3, 4, 5]) == 1.0
    assert rel.cohen_kappa([1, 2, 3, 4, 5], [1, 2, 3, 4, 5], "quadratic") == 1.0
    assert rel.cohen_kappa(["yes", "no", "yes"], ["yes", "no", "no"]) == pytest.approx(
        0.4
    )  # labels need not be numbers
    assert rel.cohen_kappa([True, False, True, True], [True, False, False, True]) == pytest.approx(0.5)
    # undefined: nothing rated, or both raters only ever used the same single category
    assert rel.cohen_kappa([], []) is None
    for weights in (None, "linear", "quadratic"):
        assert rel.cohen_kappa([4, 4, 4], [4, 4, 4], weights) is None
    with pytest.raises(ValueError, match="same posts"):
        rel.cohen_kappa([1, 2], [1])
    with pytest.raises(ValueError, match="weights"):
        rel.cohen_kappa([1, 2], [1, 2], weights="cubic")


def test_percent_agreement_and_mean_absolute_error():
    a, b = [5, 4, 1, 2, 3], [5, 5, 3, 2, 1]
    assert rel.percent_agreement(a, b) == pytest.approx(0.4)
    assert rel.percent_agreement(a, b, tolerance=1) == pytest.approx(0.6)
    assert rel.percent_agreement(a, b, tolerance=2) == 1.0
    assert rel.percent_agreement(["x", "y"], ["x", "z"]) == 0.5
    assert rel.mean_absolute_error(a, b) == pytest.approx(1.0)
    assert rel.mean_absolute_error(a, a) == 0.0
    assert rel.percent_agreement([], []) is None
    assert rel.mean_absolute_error([], []) is None
    with pytest.raises(ValueError):
        rel.percent_agreement([1], [1, 2])
    with pytest.raises(ValueError):
        rel.mean_absolute_error([1], [1, 2])


def test_pairwise_agreement_across_repeats():
    matrix = [[5, 5, 5], [1, 1, 2], [4, 5, 3]]  # 3 pairs per post
    assert rel.pairwise_agreement(matrix) == pytest.approx(4 / 9)
    assert rel.pairwise_agreement(matrix, tolerance=1) == pytest.approx(8 / 9)
    assert rel.pairwise_agreement([]) is None
    assert rel.pairwise_agreement([[3], [4]]) is None  # a single rating per post: no pairs


def test_like_decision_helpers():
    human, llm = [5, 5, 1, 1, 3, 4, 1, 3, 2, 3], [5, 4, 1, 2, 3, 5, 1, 4, 2, 3]
    decision = rel.like_decision_agreement(human, llm, threshold=4)
    assert decision.agreement == pytest.approx(0.9)
    assert decision.kappa == pytest.approx(0.782609, abs=1e-6)  # sklearn on the two yes/no lists
    assert rel.like_decision_agreement(human, llm, threshold=3).agreement == 1.0
    # nobody would like anything: agreement is perfect, kappa is undefined
    assert rel.like_decision_agreement([1, 2], [2, 1], threshold=4) == (1.0, None)
    assert rel.like_decision_agreement([], [], threshold=4) == (None, None)

    matrix = [[5, 5, 4], [1, 2, 3], [3, 4, 4], [4, 4, 4]]
    assert rel.like_decision_consistency(matrix, threshold=4) == 0.75
    assert rel.like_decision_consistency(matrix, threshold=3) == 0.75
    assert rel.like_decision_consistency([], threshold=4) is None


# ---------------------------------------------------------------------------
# Helpers for the workflow tests
# ---------------------------------------------------------------------------
TEXTS = ["cute kittens and cats", "football highlights", "two kittens playing", "stock market news",
         "a cat video, cute", "weather forecast"]  # fmt: skip


def collect(
    settings,
    puppet: str = "kitty",
    texts=TEXTS,
    scores=None,
    persona: str = "kittens",
    platform: str = "demo",
):
    """Store text posts as if ``puppet`` had seen them; ``scores`` become the LLM's ratings."""
    posts = [
        Post(
            platform=platform,
            post_id=f"p{index:02d}",
            url=f"https://social.example/p/{index:02d}",
            author=f"creator_{index}",
            text=text,
            media_type="text",
        )
        for index, text in enumerate(texts)
    ]
    with Database(settings.database_path) as db:
        run = db.start_run(puppet, platform, persona)
        db.record_feed(run, puppet, posts)
        for post, score in zip(posts, scores or []):
            if score is not None:
                db.add_classification(post.db_id, run, persona, llm_rating(score))
    return posts


def llm_rating(score: int, reasoning: str = "SECRET-LLM-REASONING") -> Classification:
    return Classification(status="ok", score=score, reasoning=reasoning, model="fake-model", prompt="p")


class ScriptedClassifier(Classifier):
    """Answers from a script: ``{"text of the post": ["5:why", "4:why", ...]}``.

    An entry can also be an exception (the request fails) or any text that is
    not a rating. Posts without a script are always rated 1.
    """

    provider = "scripted"

    def __init__(self, script: dict[str, list] | None = None) -> None:
        super().__init__(model="scripted-model")
        self.script = {text: list(answers) for text, answers in (script or {}).items()}
        self.calls: list[tuple[str, list[Path]]] = []

    def _ask(self, prompt: str, media_files: list[Path]) -> tuple[str, bool]:
        self.calls.append((prompt, media_files))
        for text, answers in self.script.items():
            if f"Post description: {text}\n" in prompt and answers:
                answer = answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer, bool(media_files)
        return "1:not related", bool(media_files)


def rating_rows(settings, batch: str | None = None) -> list[tuple]:
    with Database(settings.database_path) as db:
        return [
            tuple(row)
            for row in db.conn.execute(
                """SELECT p.post_id, r.repeat, r.status, r.score, r.persona, r.model, r.batch
                     FROM reliability_ratings r JOIN posts p ON p.id = r.post_ref
                    WHERE (? IS NULL OR r.batch = ?) ORDER BY r.id""",
                (batch, batch),
            )
        ]


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def write_csv(path: Path, rows: list[dict[str, str]], **kwargs) -> None:
    with path.open("w", newline="", encoding=kwargs.pop("encoding", "utf-8")) as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]), **kwargs)
        writer.writeheader()
        writer.writerows(rows)


# ---------------------------------------------------------------------------
# Intra-rater workflow
# ---------------------------------------------------------------------------
INTRA_SCRIPT = {
    "cute kittens and cats": ["5:a", "5:b", "5:c"],
    "football highlights": ["1:a", "1:b", "2:c"],
    "two kittens playing": ["3:a", "4:b", "4:c"],
    "stock market news": ["2:a", "2:b", "2:c"],
    "a cat video, cute": ["4:a", "5:b", "3:c"],
    "weather forecast": ["1:a", "1:b", "1:c"],
}
INTRA_MATRIX = [[5, 5, 5], [1, 1, 2], [3, 4, 4], [2, 2, 2], [4, 5, 3], [1, 1, 1]]


def test_intra_rates_every_post_repeatedly_and_reports_the_statistics(make_settings, make_puppet):
    settings = make_settings()
    collect(settings, scores=[5, 1, 3, 1, 5, 1])
    classifier = ScriptedClassifier(INTRA_SCRIPT)
    progress: list[tuple[int, int]] = []

    result = rel.run_intra(
        settings, make_puppet("demo", name="kitty"), classifier, sample_size=6, repeats=3, seed=1, batch="pilot",
        progress=lambda done, total: progress.append((done, total)),
    )  # fmt: skip

    assert len(classifier.calls) == 18
    assert progress == [(0, 6), (1, 6), (2, 6), (3, 6), (4, 6), (5, 6), (6, 6)]
    assert (result.batch, result.puppet, result.platform) == ("pilot", "kitty", "demo")
    assert (result.persona, result.model) == ("kittens", "scripted-model")
    assert (result.repeats, result.seed, result.like_threshold) == (3, 1, 4)
    assert (result.posts_sampled, result.ratings_total) == (6, 18)
    assert (result.ratings_failed, result.posts_excluded, result.posts_without_media) == (0, 0, 0)
    assert result.post_ids == ["p00", "p01", "p02", "p03", "p04", "p05"]
    assert result.matrix == INTRA_MATRIX

    # reference values: pingouin on INTRA_MATRIX
    assert result.icc3_1 == pytest.approx(0.893281, abs=1e-6)
    assert result.icc3_1_ci == pytest.approx((0.632532, 0.982841), abs=1e-6)
    assert result.icc3_k == pytest.approx(0.961702, abs=1e-6)
    assert result.icc3_k_ci == pytest.approx((0.837767, 0.994214), abs=1e-6)
    assert result.cronbach_alpha == pytest.approx(0.961702, abs=1e-6)
    assert result.exact_agreement == pytest.approx(11 / 18)
    assert result.within_one_agreement == pytest.approx(17 / 18)
    assert result.decision_consistency == pytest.approx(4 / 6)  # two posts cross the like threshold of 4

    # every single rating is stored, under the batch label, in the module's own table
    rows = rating_rows(settings)
    assert len(rows) == 18
    assert [row[:4] for row in rows if row[0] == "p04"] == [
        ("p04", 1, "ok", 4),
        ("p04", 2, "ok", 5),
        ("p04", 3, "ok", 3),
    ]
    assert {row[4:] for row in rows} == {("kittens", "scripted-model", "pilot")}
    # ... and the ratings of the normal run are untouched
    with Database(settings.database_path) as db:
        stored = [row[0] for row in db.conn.execute("SELECT score FROM classifications ORDER BY id")]
    assert stored == [5, 1, 3, 1, 5, 1]


def test_intra_excludes_posts_with_failed_ratings_and_counts_them(make_settings, make_puppet):
    settings = make_settings()
    collect(settings)
    script = dict(INTRA_SCRIPT)
    script["football highlights"] = ["1:a", "I cannot rate this.", "2:c"]  # unreadable answer
    script["stock market news"] = [TimeoutError("no answer"), "2:b", BlockedResponse("safety filter")]

    puppet = make_puppet("demo", name="kitty")
    result = rel.run_intra(settings, puppet, ScriptedClassifier(script), 6, 3, batch="b")

    assert (result.posts_sampled, result.ratings_total, result.ratings_failed) == (6, 18, 3)
    assert result.excluded_post_ids == ["p01", "p03"] and result.posts_excluded == 2
    assert result.post_ids == ["p00", "p02", "p04", "p05"]
    assert result.matrix == [[5, 5, 5], [3, 4, 4], [4, 5, 3], [1, 1, 1]]
    assert result.icc3_1 == pytest.approx(rel.icc(result.matrix, "ICC(3,1)"))
    statuses = [(row[1], row[2], row[3]) for row in rating_rows(settings) if row[0] == "p03"]
    assert statuses == [(1, "error", None), (2, "ok", 2), (3, "blocked", None)]
    assert ("p01", 2, "parse_error", None) in [row[:4] for row in rating_rows(settings)]

    report = rel.format_intra_report(result)
    assert "18 (3 failed)" in report and "2 excluded" in report


def test_intra_sample_is_reproducible_and_seed_dependent(make_settings, make_puppet):
    settings = make_settings()
    collect(settings, texts=[f"post number {index}" for index in range(40)])
    collect(settings, puppet="other", texts=["someone else's post"])
    puppet = make_puppet("demo", name="kitty")

    def sample(size: int, seed: int) -> list[str]:
        result = rel.run_intra(settings, puppet, MockClassifier(), sample_size=size, repeats=2, seed=seed)
        return result.post_ids

    first = sample(10, seed=1)
    assert len(first) == 10 and len(set(first)) == 10
    assert sample(10, seed=1) == first  # same seed, same posts
    assert set(sample(10, seed=2)) != set(first)  # another seed, another sample
    assert set(first) < set(sample(25, seed=1))  # a larger sample contains the smaller one
    assert len(sample(500, seed=1)) == 40  # never more than there is, never another puppet's posts
    # the sample is not simply the first rows of the table
    assert sorted(first) != [f"p{index:02d}" for index in range(10)]


def test_intra_prefers_posts_that_can_be_rated_with_their_media(make_settings, make_puppet):
    settings = make_settings()
    video = settings.media_dir / "demo" / "kitty" / "clip.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"not really a video")
    with Database(settings.database_path) as db:
        run = db.start_run("kitty", "demo", "kittens")
        posts = [
            Post(platform="demo", post_id=f"v{index}", text=f"video {index}", media_type="video")
            for index in range(8)
        ]
        posts.append(Post(platform="demo", post_id="t0", text="only text", media_type="text"))
        db.record_feed(run, "kitty", posts)
        db.set_media(posts[0].db_id, MEDIA_DOWNLOADED, ["media/demo/kitty/clip.mp4"])
        db.set_media(posts[1].db_id, MEDIA_FAILED, error="gone")  # posts 2-7 stay 'pending'
    puppet = make_puppet("demo", name="kitty")

    classifier = ScriptedClassifier()
    ready = rel.run_intra(settings, puppet, classifier, sample_size=2, repeats=2, seed=3)
    assert sorted(ready.post_ids) == ["t0", "v0"] and ready.posts_without_media == 0
    # the downloaded file reaches the classifier, the text post has none
    files_seen = {tuple(files) for prompt, files in classifier.calls}
    assert files_seen == {(video,), ()}

    filled_up = rel.run_intra(settings, puppet, ScriptedClassifier(), sample_size=4, repeats=2, seed=3)
    assert {"t0", "v0"} < set(filled_up.post_ids) and filled_up.posts_without_media == 2
    assert "2 without media" in rel.format_intra_report(filled_up)


def test_intra_with_the_mock_classifier_is_perfectly_consistent(make_settings, make_puppet):
    settings = make_settings()
    collect(settings)
    puppet = make_puppet("demo", name="kitty")
    result = rel.run_intra(settings, puppet, MockClassifier(), sample_size=6, repeats=3)
    assert result.matrix == [[5, 5, 5], [1, 1, 1], [3, 3, 3], [1, 1, 1], [3, 3, 3], [1, 1, 1]]
    assert (result.icc3_1, result.icc3_k, result.cronbach_alpha) == (1.0, 1.0, 1.0)
    assert (result.exact_agreement, result.decision_consistency) == (1.0, 1.0)
    assert result.icc3_1_ci is None  # no interval without any disagreement
    assert result.batch.startswith("intra-kitty-")
    assert "these numbers say nothing about a real model" in rel.format_intra_report(result)


def test_intra_statistics_are_undefined_when_all_posts_get_the_same_rating(make_settings, make_puppet):
    settings = make_settings()
    collect(settings, texts=["football", "weather", "stock market"])
    puppet = make_puppet("demo", name="kitty")
    result = rel.run_intra(settings, puppet, MockClassifier(), sample_size=3, repeats=2)
    assert result.matrix == [[1, 1], [1, 1], [1, 1]]
    assert (result.icc3_1, result.icc3_k, result.cronbach_alpha) == (None, None, None)
    assert result.exact_agreement == 1.0
    report = rel.format_intra_report(result)
    assert "n/a" in report and "not defined for these data" in report


def test_intra_refuses_to_start_when_it_cannot_work(make_settings, make_puppet):
    settings = make_settings()
    puppet = make_puppet("demo", name="kitty")
    with pytest.raises(ConfigError, match="No data yet"):
        rel.run_intra(settings, puppet, MockClassifier())
    assert not settings.database_path.exists()  # asking does not create an empty database

    collect(settings, puppet="other")
    with pytest.raises(ConfigError, match="has 0 post"):
        rel.run_intra(settings, puppet, MockClassifier())
    collect(settings)
    with pytest.raises(ConfigError, match="at least 2 times"):
        rel.run_intra(settings, puppet, MockClassifier(), repeats=1)
    with pytest.raises(ConfigError, match="at least 2 posts"):
        rel.run_intra(settings, puppet, MockClassifier(), sample_size=1)
    assert rating_rows(settings) == []

    rel.run_intra(settings, puppet, MockClassifier(), sample_size=2, repeats=2, batch="pilot")
    with pytest.raises(ConfigError, match="'pilot' already exists"):
        rel.run_intra(settings, puppet, MockClassifier(), sample_size=2, repeats=2, batch="pilot")
    # without a label every test gets its own batch, even within the same second
    first = rel.run_intra(settings, puppet, MockClassifier(), sample_size=2, repeats=2)
    second = rel.run_intra(settings, puppet, MockClassifier(), sample_size=2, repeats=2)
    assert first.batch != second.batch


def test_intra_stops_when_the_classifier_keeps_failing(make_settings, make_puppet):
    settings = make_settings()
    collect(settings)
    puppet = make_puppet("demo", name="kitty")

    class Broken(Classifier):
        calls = 0

        def _ask(self, prompt, media_files):
            Broken.calls += 1
            raise ConnectionError("wrong API key")

    with pytest.raises(ConfigError, match="3 posts in a row failed.*wrong API key.*batch 'b'"):
        rel.run_intra(settings, puppet, Broken("broken"), sample_size=6, repeats=4, batch="b")
    assert Broken.calls == 12  # three posts, not all six
    assert len(rating_rows(settings, "b")) == 12  # what was done is kept
    assert {row[2] for row in rating_rows(settings, "b")} == {"error"}

    # one post that cannot be rated at all (say, a broken video) does not stop the test
    script = dict(INTRA_SCRIPT)
    script["stock market news"] = [ValueError("unsupported file")] * 3
    result = rel.run_intra(settings, puppet, ScriptedClassifier(script), sample_size=6, repeats=3, batch="c")
    assert result.excluded_post_ids == ["p03"] and len(result.matrix) == 5 and result.ratings_failed == 3


def test_load_intra_recomputes_a_stored_batch(make_settings, make_puppet):
    settings = make_settings()
    collect(settings)
    puppet = make_puppet("demo", name="kitty")
    original = rel.run_intra(settings, puppet, ScriptedClassifier(INTRA_SCRIPT), 6, 3, batch="pilot")
    loaded = rel.load_intra(settings, "pilot", like_threshold=3)
    assert loaded.matrix == original.matrix and loaded.icc3_1 == original.icc3_1
    assert loaded.seed is None
    # with a like threshold of 3 instead of 4 no post changes sides between repeats
    assert (original.decision_consistency, loaded.decision_consistency) == (pytest.approx(4 / 6), 1.0)
    with pytest.raises(ConfigError, match="No reliability batch called 'nope'.*pilot"):
        rel.load_intra(settings, "nope")


# ---------------------------------------------------------------------------
# Coding sheet
# ---------------------------------------------------------------------------
def test_coding_sheet_has_the_documented_columns_and_hides_the_llm(make_settings):
    settings = make_settings()
    collect(settings, scores=[5, 1, 3, None, 5, 1])
    sheet = rel.write_coding_sheet(settings, "kitty", sample_size=50, seed=1, out_path="sheets/coding.csv")

    assert sheet.path == settings.project_dir / "sheets" / "coding.csv"
    assert (sheet.rows, sheet.requested) == (5, 50)
    raw = sheet.path.read_text(encoding="utf-8")
    assert raw.splitlines()[0] == "platform,puppet,post_id,url,author,text,human_score"
    rows = read_csv(sheet.path)
    # only posts the LLM has rated (p03 has no rating), each once, with an empty column for the coder
    assert sorted(row["post_id"] for row in rows) == ["p00", "p01", "p02", "p04", "p05"]
    assert {row["human_score"] for row in rows} == {""}
    by_id = {row["post_id"]: row for row in rows}
    assert by_id["p02"] == {
        "platform": "demo", "puppet": "kitty", "post_id": "p02", "url": "https://social.example/p/02",
        "author": "creator_2", "text": "two kittens playing", "human_score": "",
    }  # fmt: skip
    # coders must be blind: nothing of the LLM's verdict is in the file
    assert "SECRET-LLM-REASONING" not in raw and "fake-model" not in raw
    assert "score" not in raw.replace("human_score", "")


def test_coding_sheet_sample_is_reproducible_and_shuffled(make_settings):
    settings = make_settings()
    collect(settings, texts=[f"post {index}" for index in range(40)], scores=[3] * 40)

    def sample(seed: int, size: int, name: str) -> list[str]:
        sheet = rel.write_coding_sheet(settings, "kitty", sample_size=size, seed=seed, out_path=name)
        return [row["post_id"] for row in read_csv(sheet.path)]

    first = sample(1, 12, "a.csv")
    assert len(first) == len(set(first)) == 12
    assert sample(1, 12, "b.csv") == first
    assert sample(2, 12, "c.csv") != first
    assert sample(1, 20, "d.csv")[:12] == first
    assert first != sorted(first)  # not in the order in which the feed showed them


def test_coding_sheet_survives_difficult_text(make_settings):
    settings = make_settings()
    texts = [
        'Kätzchen 猫 "so süß", wirklich;\nzweite Zeile',
        "@friend look at this",
        '=HYPERLINK("https://evil.example")',
        "-50% today only",
        "",
    ]
    posts = collect(settings, texts=texts, scores=[5, 4, 1, 1, 2])
    with Database(settings.database_path) as db:
        db.conn.execute(
            "UPDATE posts SET author = '+plus_handle', url = NULL, text = NULL WHERE id = ?",
            (posts[4].db_id,),
        )
        db.conn.commit()
    sheet = rel.write_coding_sheet(settings, "kitty", out_path="sheet.csv")

    by_id = {row["post_id"]: row for row in read_csv(sheet.path)}
    assert by_id["p00"]["text"] == texts[0]  # umlauts, CJK, quotes, semicolon and line break intact
    # cells a spreadsheet would run as a formula are marked as text
    assert by_id["p01"]["text"] == "'@friend look at this"
    assert by_id["p02"]["text"].startswith("'=HYPERLINK")
    assert by_id["p03"]["text"] == "'-50% today only"
    assert (by_id["p04"]["author"], by_id["p04"]["url"], by_id["p04"]["text"]) == ("'+plus_handle", "", "")
    assert len(by_id) == 5


def test_coding_sheet_never_overwrites_and_explains_what_is_missing(make_settings):
    settings = make_settings()
    with pytest.raises(ConfigError, match="No data yet"):
        rel.write_coding_sheet(settings, "kitty")
    collect(settings, scores=[5, 1])
    collect(settings, puppet="unrated", texts=["nothing rated yet"])

    sheet = rel.write_coding_sheet(settings, "kitty", out_path="sheet.csv")
    sheet.path.write_text("a coder's work", encoding="utf-8")
    with pytest.raises(ConfigError, match="already exists"):
        rel.write_coding_sheet(settings, "kitty", out_path="sheet.csv")
    assert sheet.path.read_text(encoding="utf-8") == "a coder's work"

    with pytest.raises(ConfigError, match="No posts of a puppet called 'nobody'.*kitty"):
        rel.write_coding_sheet(settings, "nobody", out_path="x.csv")
    with pytest.raises(ConfigError, match="has been rated by the LLM yet"):
        rel.write_coding_sheet(settings, "unrated", out_path="x.csv")
    with pytest.raises(ConfigError, match="at least 1 post"):
        rel.write_coding_sheet(settings, "kitty", sample_size=0, out_path="x.csv")
    assert not (settings.project_dir / "x.csv").exists()


# ---------------------------------------------------------------------------
# Inter-rater workflow
# ---------------------------------------------------------------------------
LLM_SCORES = [5, 4, 1, 2, 3, 5, 1, 4, 2, 3]
HUMAN_SCORES = [5, 5, 1, 1, 3, 4, 1, 3, 2, 3]
SECOND_CODER = [4, 5, 2, 1, 3, 5, 1, 4, 3, 3]
TEN_TEXTS = [f"post {index}" for index in range(10)]


def filled_sheet(settings, name: str = "sheet.csv", **coders: list) -> tuple[Path, list[dict[str, str]]]:
    """A coding sheet for all ten posts in post order, with one column per coder."""
    path = rel.write_coding_sheet(settings, "kitty", out_path=name).path
    rows = sorted(read_csv(path), key=lambda row: row["post_id"])
    for row in rows:
        index = int(row["post_id"][1:])
        del row["human_score"]
        for coder, scores in coders.items():
            row[coder] = str(scores[index])
    write_csv(path, rows)
    return path, rows


def test_inter_compares_a_filled_sheet_with_the_llm(make_settings):
    settings = make_settings()
    collect(settings, texts=TEN_TEXTS, scores=LLM_SCORES)
    filled_sheet(settings, human_score=HUMAN_SCORES)

    result = rel.run_inter(settings, "kitty", "kittens", "sheet.csv", threshold=4)

    assert (result.n, result.rows_total, result.rows_skipped, result.skipped) == (10, 10, 0, {})
    assert (result.coders, result.raters) == (["human_score"], ["human_score", "LLM"])
    assert result.models == ["fake-model"]
    assert result.post_ids == [f"p{index:02d}" for index in range(10)]
    assert result.matrix == [list(pair) for pair in zip(HUMAN_SCORES, LLM_SCORES)]
    (pair,) = result.llm_vs_human
    assert (pair.rater_a, pair.rater_b, pair.n) == ("human_score", "LLM", 10)
    assert pair.exact_agreement == pytest.approx(0.6)
    assert pair.within_one_agreement == 1.0
    assert pair.mean_absolute_error == pytest.approx(0.4)
    # reference values: scikit-learn (kappa) and pingouin (ICC) on the two lists above
    assert pair.kappa == pytest.approx(0.5, abs=1e-6)
    assert pair.kappa_quadratic == pytest.approx(0.904762, abs=1e-6)
    assert pair.like_agreement == pytest.approx(0.9)
    assert pair.like_kappa == pytest.approx(0.782609, abs=1e-6)
    assert result.icc2_1 == pytest.approx(0.913462, abs=1e-6)
    assert result.icc2_1_ci == pytest.approx((0.708044, 0.977439), abs=1e-6)
    assert result.human_vs_human == []

    # the like decision depends on the threshold
    lenient = rel.run_inter(settings, "kitty", "kittens", "sheet.csv", threshold=3)
    assert lenient.llm_vs_human[0].like_agreement == 1.0


def test_inter_with_several_coders_in_a_spreadsheet_export(make_settings):
    """Two coders, an unused ``human_score`` column, and what Excel makes of a CSV file in
    many European locales: semicolons, a byte-order mark, capitalised headers and '4,0'."""
    settings = make_settings()
    collect(settings, texts=TEN_TEXTS, scores=LLM_SCORES)
    path, rows = filled_sheet(settings, Human_A=HUMAN_SCORES, **{"HUMAN B": SECOND_CODER})
    for row in rows:
        row["human_score"] = ""
        row["Human_A"] = row["Human_A"] + ",0"
    write_csv(path, rows, delimiter=";", encoding="utf-8-sig")

    result = rel.run_inter(settings, "kitty", "kittens", path)

    assert (result.n, result.coders, result.ignored_coders) == (10, ["human_a", "human b"], ["human_score"])
    assert result.raters == ["human_a", "human b", "LLM"]
    assert result.matrix == [list(row) for row in zip(HUMAN_SCORES, SECOND_CODER, LLM_SCORES)]
    assert [pair.rater_a for pair in result.llm_vs_human] == ["human_a", "human b"]
    assert {pair.rater_b for pair in result.llm_vs_human} == {"LLM"}
    assert result.llm_vs_human[1].kappa_quadratic == pytest.approx(0.871795, abs=1e-6)
    (humans,) = result.human_vs_human
    assert (humans.rater_a, humans.rater_b) == ("human_a", "human b")
    assert humans.kappa == pytest.approx(0.358974, abs=1e-6)
    assert humans.kappa_quadratic == pytest.approx(0.879227, abs=1e-6)
    assert result.icc2_1 == pytest.approx(0.895868, abs=1e-6)  # pingouin, three raters
    assert result.icc2_1_ci == pytest.approx((0.738015, 0.970093), abs=1e-6)

    report = rel.format_inter_report(result)
    assert "human_a vs LLM" in report and "human_a vs human b" in report
    assert "ICC(2,1) across all 3 raters (2 human, 1 LLM): 0.896 [0.738, 0.970]" in report
    assert "Empty coder column(s) ignored: human_score" in report


def test_inter_skips_unusable_rows_and_says_why(make_settings):
    settings = make_settings()
    collect(settings, texts=TEN_TEXTS, scores=[*LLM_SCORES[:9], None])  # p09 has no LLM rating
    collect(settings, puppet="other", texts=["another puppet's post"], scores=[3])
    path, rows = filled_sheet(settings, human_score=HUMAN_SCORES)  # nine rows: p00-p08
    rows[1]["human_score"] = ""  # not coded yet
    rows[2]["human_score"] = "   "
    rows[3]["human_score"] = "maybe"
    rows[4]["human_score"] = "3.5"
    rows[5]["human_score"] = "9"
    rows[6]["human_score"] = "nan"
    rows[7]["human_score"] = "inf"
    rows.append({**rows[0], "post_id": "p09", "url": "", "human_score": "3"})  # never rated by the LLM
    rows.append({**rows[0], "post_id": "zzz", "url": "", "human_score": "3"})  # unknown post
    rows.append({**rows[0], "puppet": "other", "human_score": "3"})  # belongs to another puppet
    rows.append(dict(rows[0]))  # the same post twice
    write_csv(path, rows)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n,,,,,,\n\n")  # trailing empty lines are not rows

    result = rel.run_inter(settings, "kitty", "kittens", path)

    assert result.post_ids == ["p00", "p08"]
    assert (result.rows_total, result.n, result.rows_skipped) == (13, 2, 11)
    assert result.skipped == {
        rel.SKIP_EMPTY: 2,
        rel.SKIP_INVALID: 5,
        rel.SKIP_NO_LLM_RATING: 1,
        rel.SKIP_UNKNOWN_POST: 2,
        rel.SKIP_DUPLICATE: 1,
    }
    report = rel.format_inter_report(result)
    assert "Rows skipped       11" in report and "2 x empty human score" in report
    assert "Only 2 posts were compared" in report


def test_inter_uses_the_latest_successful_rating_of_the_persona(make_settings):
    settings = make_settings()
    posts = collect(settings, texts=["a", "b", "c"], scores=[1, 2, 3])
    with Database(settings.database_path) as db:
        unreadable = Classification(status="parse_error", raw_response="?")
        failed = Classification(status="error", reasoning="timeout")
        db.add_classification(posts[0].db_id, None, "kittens", llm_rating(5))  # a later rating replaces the 1
        db.add_classification(posts[0].db_id, None, "kittens", unreadable)  # ... a later failure does not
        db.add_classification(posts[1].db_id, None, "aviation", llm_rating(4))  # another persona: ignored
        db.add_classification(posts[2].db_id, None, "kittens", failed)
    path = settings.project_dir / "codes.csv"
    # the minimum a sheet needs: the post id and one coder column
    write_csv(path, [{"post_id": post.post_id, "human": "3"} for post in posts])

    result = rel.run_inter(settings, "kitty", "kittens", path)
    assert result.matrix == [[3, 5], [3, 2], [3, 3]]
    aviation = rel.run_inter(settings, "kitty", "aviation", path)
    assert aviation.matrix == [[3, 4]] and aviation.skipped == {rel.SKIP_NO_LLM_RATING: 2}
    # a single post: there is no variance between posts, so the ICC is undefined rather than wrong
    assert aviation.icc2_1 is None and aviation.icc2_1_ci is None
    report = rel.format_inter_report(aviation)
    assert "raters (1 human, 1 LLM): n/a" in report and "not defined for these data" in report


def test_inter_finds_posts_by_url_when_a_spreadsheet_damaged_the_id(make_settings):
    settings = make_settings()
    long_ids = [
        Post(
            platform="demo", post_id=str(7312345678901234567 + index), url=f"https://social.example/v/{index}"
        )
        for index in range(3)
    ]
    with Database(settings.database_path) as db:
        run = db.start_run("kitty", "demo", "kittens")
        db.record_feed(run, "kitty", long_ids)
        for post, score in zip(long_ids, (5, 3, 1)):
            db.add_classification(post.db_id, run, "kittens", llm_rating(score))
    path = settings.project_dir / "codes.csv"
    first, second, third = long_ids
    rows = [
        {"platform": "demo", "post_id": "7,31235E+18", "url": first.url, "human_score": "5"},  # id destroyed
        {
            "platform": "demo",
            "post_id": "'" + second.post_id,
            "url": "",
            "human_score": "2",
        },  # id marked as text
        {
            "platform": "tiktok",
            "post_id": third.post_id,
            "url": third.url,
            "human_score": "1",
        },  # wrong platform
    ]
    write_csv(path, rows, delimiter=";")
    result = rel.run_inter(settings, "kitty", "kittens", path)
    assert result.post_ids == [long_ids[0].post_id, long_ids[1].post_id]
    assert result.matrix == [[5, 5], [2, 3]]
    assert result.skipped == {rel.SKIP_UNKNOWN_POST: 1}  # same id, but on another platform


def test_inter_explains_configuration_problems(make_settings):
    settings = make_settings()
    with pytest.raises(ConfigError, match="Cannot find the coding sheet"):
        rel.run_inter(settings, "kitty", "kittens", "missing.csv")

    path = settings.project_dir / "sheet.csv"
    path.write_text("id,rating\np00,5\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="no 'post_id' column"):
        rel.run_inter(settings, "kitty", "kittens", path)
    path.write_text("", encoding="utf-8")
    with pytest.raises(ConfigError, match="no 'post_id' column"):
        rel.run_inter(settings, "kitty", "kittens", path)
    path.write_text("post_id,rating\np00,5\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="must start with 'human'"):
        rel.run_inter(settings, "kitty", "kittens", path)
    path.write_text("post_id,human_score\np00,\np01,\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="no human ratings yet"):
        rel.run_inter(settings, "kitty", "kittens", path)

    path.write_text("post_id,human_score\np00,5\nnope,4\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="No data yet"):
        rel.run_inter(settings, "kitty", "kittens", path)
    collect(settings, scores=[5, 1, 3, 1, 5, 1])
    with pytest.raises(ConfigError, match="No posts of a puppet called 'nobody'.*kitty"):
        rel.run_inter(settings, "nobody", "kittens", path)
    with pytest.raises(
        ConfigError,
        match="None of the 2 row.*persona 'hiking'.*1 x no LLM rating.*ratings for this puppet: kittens",
    ):
        rel.run_inter(settings, "kitty", "hiking", path)
    path.write_text("post_id,human_score\nx1,5\nx2,4\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="None of the 2 row.*2 x post not found"):
        rel.run_inter(settings, "kitty", "kittens", path)
    for threshold in (0, 6):
        with pytest.raises(ConfigError, match="threshold must be between 1 and 5"):
            rel.run_inter(settings, "kitty", "kittens", path, threshold=threshold)


def test_inter_reads_sheets_in_other_dialects(make_settings):
    settings = make_settings()
    collect(settings, texts=["Kätzchen", "Fußball"], scores=[5, 1])
    path = settings.project_dir / "sheet.csv"
    # a legacy Windows encoding instead of UTF-8
    path.write_bytes("post_id;text;human_score\r\np00;Kätzchen;5\r\np01;Fußball;2\r\n".encode("cp1252"))
    assert rel.run_inter(settings, "kitty", "kittens", path).matrix == [[5, 5], [2, 1]]
    # tab-separated, as pasted from a spreadsheet
    path.write_text("post_id\ttext\thuman_score\np00\tone, two\t4\np01\tthree\t1\n", encoding="utf-8")
    assert rel.run_inter(settings, "kitty", "kittens", path).matrix == [[4, 5], [1, 1]]


# ---------------------------------------------------------------------------
# Command line hooks
# ---------------------------------------------------------------------------
@pytest.fixture
def parser() -> argparse.ArgumentParser:
    """A stand-in for the parser of soap/cli.py."""
    parser = argparse.ArgumentParser(prog="soap")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("status")
    rel.register(commands)
    return parser


@pytest.fixture
def study(project, make_settings):
    """A project with a puppet file and ten rated posts."""
    (project / "puppets.yaml").write_text(
        "puppets:\n  - {name: kitty, platform: demo, persona: personas/kittens.txt, like_threshold: 3}\n",
        encoding="utf-8",
    )
    settings = make_settings()
    collect(settings, texts=[*TEXTS, "cats", "dogs", "cute cats", "trains"], scores=STUDY_SCORES)
    return settings


STUDY_SCORES = [5, 1, 3, 1, 5, 1, 3, 1, 5, 1]


def soap(parser: argparse.ArgumentParser, settings, command_line: str) -> int:
    """Run ``soap reliability <command_line>`` the way soap/cli.py does."""
    return rel.run(parser.parse_args(["reliability", *command_line.split()]), settings)


def test_register_adds_the_three_subcommands_with_their_defaults(parser):
    args = parser.parse_args("reliability intra --puppet kitty".split())
    assert (args.command, args.reliability_command, args.puppet) == ("reliability", "intra", "kitty")
    assert (args.puppets, args.sample, args.repeats, args.seed, args.batch) == (
        "puppets.yaml",
        30,
        5,
        1,
        None,
    )
    args = parser.parse_args("reliability sheet --puppet kitty".split())
    assert (args.reliability_command, args.sample, args.seed, args.out) == (
        "sheet",
        50,
        1,
        "coding_sheet.csv",
    )
    args = parser.parse_args("reliability inter --puppet kitty --human codes.csv".split())
    assert (args.reliability_command, args.human, args.persona) == ("inter", "codes.csv", None)
    assert (args.threshold, args.puppets) == (4, "puppets.yaml")

    args = parser.parse_args(
        "reliability intra --puppets p.yaml --puppet k --sample 8 --repeats 3 --seed 7 --batch x".split()
    )
    assert (args.puppets, args.sample, args.repeats, args.seed, args.batch) == ("p.yaml", 8, 3, 7, "x")
    assert parser.parse_args(["status"]).command == "status"  # other commands are unaffected

    for incomplete in ("reliability intra", "reliability sheet", "reliability inter --puppet kitty"):
        with pytest.raises(SystemExit):
            parser.parse_args(incomplete.split())


def test_cli_without_a_test_shows_the_help(parser, make_settings, capsys):
    assert soap(parser, make_settings(), "") == 0
    out = capsys.readouterr().out
    assert "intra" in out and "sheet" in out and "inter" in out
    # a namespace that was not built by register() works too
    assert rel.run(argparse.Namespace(command="reliability"), make_settings()) == 0


def test_cli_intra_warns_about_the_cost_and_prints_a_report(parser, study, capsys):
    assert soap(parser, study, "intra --puppet kitty --sample 8 --repeats 3 --batch cli") == 0
    captured = capsys.readouterr()

    # the warning comes first, on stderr, with the number of requests (8 posts x 3 ratings)
    assert captured.err.startswith("This test sends 24 requests to the LLM (8 posts x 3 ratings")
    assert "charge" in captured.err and "rated post 8 of 8" in captured.err
    out = captured.out
    assert "Intra-rater reliability: puppet 'kitty' (demo), persona 'kittens'" in out
    assert "batch: cli" in out and "seed: 1" in out
    assert "ICC(3,1)" in out and "ICC(3,k), mean of 3 ratings" in out and "Cronbach's alpha" in out
    assert "Identical ratings" in out and "Within one point" in out
    assert "Same like decision in all repeats (>= 3)" in out  # the puppet's own like_threshold
    assert "Koo & Li 2016" in out and "conventions, not guarantees" in out
    assert "mock classifier" in out
    assert len(rating_rows(study, "cli")) == 24

    # fewer posts than requested: the warning states what will really be sent
    assert soap(parser, study, "intra --puppet kitty --sample 30 --repeats 2") == 0
    assert "This test sends 20 requests to the LLM (10 posts x 2 ratings" in capsys.readouterr().err


def test_cli_intra_reports_configuration_problems(parser, study, make_settings, capsys):
    with pytest.raises(ConfigError, match="No puppet called 'nobody'.*kitty"):
        soap(parser, study, "intra --puppet nobody")
    with pytest.raises(ConfigError, match="Cannot find other.yaml"):
        soap(parser, study, "intra --puppet kitty --puppets other.yaml")
    # a classifier that is not configured must not be asked 150 times
    unconfigured = make_settings(SOAP_LLM_PROVIDER="gemini")
    with pytest.raises(ConfigError, match="classifier is not ready"):
        soap(parser, unconfigured, "intra --puppet kitty")
    assert capsys.readouterr().err == ""  # nothing was announced ...
    with Database(study.database_path) as db:  # ... and nothing was sent or stored
        assert (
            db.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'reliability_ratings'").fetchone()
            is None
        )


def test_cli_sheet_then_inter(parser, study, capsys):
    assert soap(parser, study, "sheet --puppet kitty --sample 6 --out codes.csv") == 0
    out = capsys.readouterr().out
    assert "Wrote 6 posts of puppet 'kitty'" in out and "ethics approval" in out
    assert "soap reliability inter --puppet kitty --human codes.csv" in out

    path = study.project_dir / "codes.csv"
    rows = read_csv(path)
    assert len(rows) == 6
    llm = {f"p{index:02d}": score for index, score in enumerate(STUDY_SCORES)}
    for index, row in enumerate(rows):  # a coder who is sometimes one point stricter than the model
        row["human_score"] = str(max(1, llm[row["post_id"]] - index % 2))
    write_csv(path, rows)

    # the persona comes from the puppet file ...
    assert soap(parser, study, "inter --puppet kitty --human codes.csv") == 0
    out = capsys.readouterr().out
    assert "Inter-rater reliability: puppet 'kitty', persona 'kittens'" in out
    assert "Posts compared     6" in out and "human_score vs LLM" in out
    assert "ICC(2,1) across all 2 raters" in out and "(rating >= 4)" in out
    assert "Note: puppet 'kitty' likes posts rated 3 or higher. Use --threshold 3" in out
    assert "Koo & Li 2016" in out and "Landis & Koch 1977" in out and "conventions, not guarantees" in out
    # ... or from --persona, as a name or as the path of the persona file; the puppet file is then not needed
    for persona in ("kittens", "kittens.txt", "personas/kittens.txt"):
        options = f"--persona {persona} --threshold 3 --puppets missing.yaml"
        assert soap(parser, study, f"inter --puppet kitty --human codes.csv {options}") == 0
        assert "persona 'kittens'" in (out := capsys.readouterr().out) and "(rating >= 3)" in out
        assert "Note: puppet" not in out

    # asking for more posts than there are is not an error
    assert soap(parser, study, "sheet --puppet kitty --out all.csv") == 0
    assert "50 were requested, but only 10 posts have an LLM rating" in capsys.readouterr().out


def test_cli_inter_needs_to_know_the_persona(parser, study):
    (study.project_dir / "codes.csv").write_text("post_id,human_score\np00,5\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Cannot look up the persona of puppet 'kitty'.*--persona NAME"):
        soap(parser, study, "inter --puppet kitty --human codes.csv --puppets missing.yaml")
    with pytest.raises(ConfigError, match="No puppet called 'ghost'.*--persona NAME"):
        soap(parser, study, "inter --puppet ghost --human codes.csv")
    # a persona name with a dot is not mistaken for a file name
    with pytest.raises(ConfigError, match="for persona 'topic.v2'"):
        soap(parser, study, "inter --puppet kitty --human codes.csv --persona topic.v2")
