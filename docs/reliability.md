# Reliability testing

In SOAP a multimodal LLM is the coder: it rates every post from 1 (unrelated)
to 5 (entirely on-topic) against the persona, and the puppet likes what is
rated at or above its `like_threshold`. Every finding therefore rests on these
ratings. Before a study, check them as you would check a human coder:

| Question | Test | Command |
|---|---|---|
| Does the model give the same post the same rating when asked again? | intra-rater reliability | `soap reliability intra` |
| Do its ratings agree with those of trained humans? | inter-rater reliability | `soap reliability sheet`, then `soap reliability inter` |

Do this once per combination of **persona, model and platform**, and again
whenever you change the persona text or the model.

All three commands work on posts that are already in the database, so collect
some first (`soap run`, if you like with `--no-engage`). Nothing is liked or
posted by a reliability test.

## 1. Intra-rater: repeated ratings

```bash
soap reliability intra --puppet kitten-fan
soap reliability intra --puppet kitten-fan --sample 50 --repeats 5 --seed 1 --batch pilot-1
```

SOAP draws a random sample of the puppet's posts (default 30) and lets the
model rate each of them several times (default 5) with the puppet's persona.

**This costs money with hosted models:** the test sends `sample × repeats`
requests (150 by default). The command states the exact number before it starts.

```
statistic                                 value  95% interval
----------------------------------------  -----  --------------
ICC(3,1), a single rating                 0.850  [0.759, 0.919]
ICC(3,k), mean of 5 ratings               0.966  [0.940, 0.983]
Cronbach's alpha                          0.966  [0.940, 0.983]
Identical ratings (repeat pairs)          61.1%
Within one point (repeat pairs)           84.8%
Same like decision in all repeats (>= 4)  77.8%
```

(Invented numbers.) Below the table SOAP lists the posts with the largest
differences between repeats - read them, they show where the persona text is
ambiguous.

- **ICC(3,1)** is the reliability of *one* rating. SOAP rates each post once,
  so this is the number that describes your study.
- **ICC(3,k)** and **Cronbach's alpha** (the same number) describe the
  *average* of the k repeats. They are always higher and only apply if you
  average several ratings per post.
- **Identical / within one point**: share of pairs of repeats of the same post
  that agree exactly, or differ by at most one point.
- **Same like decision**: share of posts that end up on the same side of the
  puppet's `like_threshold` in every repeat - how often the puppet's behaviour
  does not depend on chance.

Posts for which a rating failed (request error, blocked or unreadable answer)
are left out of the statistics and counted in the report. Every single rating
is stored in the table `reliability_ratings` of `data/soap.db`, under the
`--batch` label (default: `intra-<puppet>-<time>`).

## 2. Inter-rater: humans vs. the LLM

**Step 1 - write a coding sheet**

```bash
soap reliability sheet --puppet kitten-fan --sample 50 --out coding_sheet.csv
```

The CSV file has the columns `platform, puppet, post_id, url, author, text,
human_score`. It contains a random sample of posts that the LLM has rated, in
random order, and deliberately **not** the LLM's score or reasoning: coders
must not know them. An existing file is never overwritten.

**Step 2 - code**

Give each coder the persona text and the file. Coders open the `url`, look at
the post and enter a whole number in `human_score`, on the same scale and with
the same instructions as the model. For several coders use one column per
coder in one file; every column whose name starts with `human` counts
(`human_a`, `human_b`, ...). Let them code independently.

Spreadsheet programs are fine: semicolon-separated files and "CSV UTF-8" are
read correctly, and if a long post id was turned into something like
`7.3E+18`, SOAP finds the post by its `url`. Do not delete the first row.
Texts that start with `=`, `+`, `-` or `@` carry a leading apostrophe so that
the spreadsheet does not mistake them for formulas.

**Step 3 - compare**

```bash
soap reliability inter --puppet kitten-fan --human coding_sheet.csv
soap reliability inter --puppet kitten-fan --human coding_sheet.csv --persona kittens --threshold 4
```

```
raters              n   identical  within 1  MAE   kappa  weighted kappa  like agreement  like kappa
------------------  --  ---------  --------  ----  -----  --------------  --------------  ----------
human_a vs LLM      39  46.2%      82.1%     0.72  0.203  0.732           100.0%          1.000
human_a vs human_b  39  25.6%      84.6%     0.90  0.102  0.683           76.9%           0.552

ICC(2,1) across all 3 raters (2 human, 1 LLM): 0.644 [0.344, 0.813]
```

(Invented numbers.) Each human rating is compared with the model's latest
successful rating of the same post for that persona.

- **identical / within 1**: share of posts with the same rating, or at most
  one point apart. **MAE**: average distance in scale points.
- **kappa**: Cohen's kappa, agreement beyond chance; every disagreement counts
  the same. **weighted kappa** (quadratic weights) counts a 1-vs-5 far more
  than a 4-vs-5 and is the usual choice for a rating scale.
- **like agreement / like kappa**: agreement on the only decision a puppet
  acts on - would the post be liked (`rating >= --threshold`) or not?
- **ICC(2,1)**: absolute agreement of all raters, humans and model together,
  for a single rating.
- With two or more coders, the **human vs. human** rows are your benchmark:
  the model can hardly be expected to agree with humans better than humans
  agree with each other.

Rows are skipped, and counted by reason, if a coder left the cell empty, the
score is not a whole number from 0 to 5, the post is unknown or listed twice,
or the LLM has no rating for it. A row counts only if *all* coders rated it.

`--persona` defaults to the persona of the puppet in `puppets.yaml`.
`--threshold` defaults to 4; set it to your puppet's `like_threshold`.

## Reading the numbers

| Statistic | Conventional reading | Source |
|---|---|---|
| ICC | < 0.50 poor · 0.50-0.75 moderate · 0.75-0.90 good · > 0.90 excellent | Koo & Li 2016 |
| Cohen's kappa | 0.41-0.60 moderate · 0.61-0.80 substantial · > 0.80 almost perfect | Landis & Koch 1977 |
| Cronbach's alpha | ≥ 0.70 acceptable · ≥ 0.90 excellent | common practice |

These cut-offs are conventions, not guarantees. Judge an ICC by its 95%
interval rather than by the estimate alone, report the numbers themselves, and
look at the posts on which raters disagree.

`n/a` means "not defined for these data", not "zero". The usual cause is that
all sampled posts received the same rating: ICC, alpha and kappa measure
whether raters *tell posts apart*, and with only off-topic posts there is
nothing to tell apart. For the same reason these coefficients come out low,
despite high percentage agreement, when almost all posts are off-topic - which
is typical for a fresh puppet. Test on posts collected after the feed contains
both on-topic and off-topic content, and read coefficients and percentages
together.

## How many posts?

- **Intra-rater:** at least 30 posts with 3 or more repeats is a common rule
  of thumb (Koo & Li 2016); the defaults are 30 × 5. More posts narrow the
  interval, more repeats help much less. To give an idea, with simulated
  ratings: an ICC(3,1) of 0.82 from 30 posts × 5 repeats came with an interval
  of 0.72-0.90, an ICC of 0.72 from 12 posts × 2 repeats with 0.28-0.91.
- **Inter-rater:** 50 posts or more, coded by at least two humans. Below 30
  compared posts the report warns that the estimates are rough.
- `--seed` selects the sample: on the same data the same seed always gives
  the same posts, and a larger sample with the same seed contains the smaller
  one. Write the seed into your methods section.

## Limitations

- **The mock classifier is not a rater.** With `SOAP_LLM_PROVIDER=mock` every
  repeat is identical by construction; the commands then only show that the
  workflow runs.
- **Consistency is not validity.** A model can be perfectly consistent and
  consistently wrong. The intra-rater test does not replace the comparison
  with human coders.
- **Temperature matters.** SOAP's classifiers use a sampling temperature of
  1.0, as in the original study, so repeated ratings can differ. The result
  describes the model *as SOAP uses it*; it changes with the temperature, the
  model version and the persona text. Hosted models are updated silently -
  record the model name and the date, and repeat the test for long studies.
- **Humans and the model do not see exactly the same thing.** The model rated
  the media file SOAP downloaded (some models only get still frames, without
  audio); coders open the live post, which may have been edited or deleted.
- **Not every post is covered.** The coding sheet only samples posts the model
  managed to rate. The intra-rater sample prefers posts whose media was
  downloaded; if there are too few, it is filled up with posts that are rated
  from their text alone (the report says how many).
- **Scale assumptions.** ICC and MAE treat 1-5 as evenly spaced numbers;
  unweighted kappa treats the ratings as unordered categories.
- **A random sample of a feed is not a designed test set.** If you need
  reliability for rare, borderline content, collect such posts on purpose.

## For the methods section

> A random sample of *N* posts (seed *s*) was rated *k* times by *model*
> (temperature 1.0) using the persona prompt; ICC(3,1) = *x*, 95% CI [*a*, *b*]
> (two-way mixed, consistency, single rating; Shrout & Fleiss 1979). *M* posts
> were coded independently by *c* trained coders blind to the model's ratings;
> quadratic-weighted Cohen's kappa between coder and model = *y*, ICC(2,1)
> across all raters = *z* [*a*, *b*], agreement on the like decision = *w* %.

## From Python

The statistics are plain functions in `soap/reliability.py` and need nothing
but the standard library: `icc`, `icc_confidence_interval`, `cronbach_alpha`,
`cohen_kappa`, `percent_agreement`, `mean_absolute_error`,
`like_decision_agreement`. They were checked against `pingouin` and
`scikit-learn`. `load_intra(settings, batch)` recomputes the statistics of a
stored batch without asking the model again.

## References

- Cohen, J. (1960). A coefficient of agreement for nominal scales. *Educational and Psychological Measurement, 20*, 37-46.
- Cohen, J. (1968). Weighted kappa. *Psychological Bulletin, 70*, 213-220.
- Cronbach, L. J. (1951). Coefficient alpha and the internal structure of tests. *Psychometrika, 16*, 297-334.
- Koo, T. K., & Li, M. Y. (2016). A guideline of selecting and reporting intraclass correlation coefficients for reliability research. *Journal of Chiropractic Medicine, 15*, 155-163.
- Landis, J. R., & Koch, G. G. (1977). The measurement of observer agreement for categorical data. *Biometrics, 33*, 159-174.
- McGraw, K. O., & Wong, S. P. (1996). Forming inferences about some intraclass correlation coefficients. *Psychological Methods, 1*, 30-46.
- Shrout, P. E., & Fleiss, J. L. (1979). Intraclass correlations: Uses in assessing rater reliability. *Psychological Bulletin, 86*, 420-428.
