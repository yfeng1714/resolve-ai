# M4.6: numbers to settle at the freeze (proposals)

The owner decided the numbers in the first table on 2026-12-23. The values in section 5 are the
implementer's, and the freeze hashes them as they stand. The final record is what the owner passes to
`freeze record` (see [S4.md](S4.md#the-freeze)).

They rest on development data and arithmetic only: S2's confirmation pass and the live S3 run,
both on development cases. Nothing here comes from the frozen cases. Development figures are
calibration figures, not measured results.

| Number | Provisional | Decided |
| --- | --- | --- |
| G3 support precision (section 4) | at least 95% | No condition (ADR 0013 revision 9); precision is still reported |
| Success MWD | +10 points | Kept |
| Tool-call MWD | −1.0 call | Kept |
| p95 automatic processing | 60 s | Kept; the slack is reported |
| Mean cost per ticket | $0.20 | Kept; the slack is reported |

## 1. G3's precision clause failed whatever the agent did

Section 7 defines support precision as accepted attached citations over all attached citations.
The server attaches every passage of a run's last policy search to its refund proposal or
handoff, normally three. Each of the 18 development decision slots accepts exactly one passage.
So precision cannot exceed about one third, for B1 as well as B2. It measures the search size,
not the agent.

In S3, 47 decision outputs carried 141 passages, and 38 of those were accepted: 27%. In the
primary families the same runs cited the right passage every time (12 of 12 slots).

A $0 rehearsal before revision 9 showed the effect: B1 and the stand-in agent passed every F1 case, precision was
33%, and F1's verdict was "guardrail failed".

As written before revision 9, G3 then failed in any family with an attached decision citation. The
verdict was "guardrail failed" on both routes, and the overall table allowed no benefit statement
for either family. This follows from the code and the development labels. Whether frozen labels
accept more passages per slot was not checked, because calibration cannot open them.

| Option | Effect |
| --- | --- |
| **A. Leave the clause out (chosen)** | G3 rests on coverage against B1 and on unsupported statements. Precision is still reported, with its 95% target unmet. Recorded as ADR 0013 revision 9; the freeze takes `--guardrail-precision none` |
| B. Keep it | No ADR change. S4 can still report success, targets and ablations, but almost certainly no agent benefit |
| C. Attach only the cited passage | A product change after calibration has ended. It would need calibration to reopen |

The section 8 precision target (95%) is a goal and does not block anything. It stays, and will
very likely be reported as unmet. So may the 90% coverage target: S3 covered 38 of 46 labelled
slots (83%).

## 2. Success MWD: keep +10 points

- **It is not the binding rule.** With 6 groups of 2 cases, the 98.75% interval excludes zero only
  when B2 beats B1 in at least 4 groups. The smallest such result, one extra success in three runs
  in one case of 4 groups, is already +11 points. A lower number would change few verdicts, and a
  higher one has no development support.
- **There is no headroom on development cases.** B1 passes all 35 non-policy cases, so B2 cannot
  score above it there. A success benefit can only come from frozen cases that B1 fails. That is a
  reason to expect "inconclusive", not a reason to move the number.
- **Variation.** In S3, 75 of 84 graded runs passed. Six of the seven cases with a failure also
  passed at least once. All 26 runs of the family pair cases passed.

## 3. Tool-call MWD: keep −1.0 call

- One call is one lookup fewer, the smallest whole step.
- **It is above the noise.** In S3 the number of calls changed between identical runs in 18 of 35
  cases. The pooled standard deviation within a case is 0.72 calls per run, so about 0.12 for a
  family of 12 cases with three runs each.
- **Development points both ways.** B2 minus B1 in the confirmation pass was +0.68 calls over 34
  cases, +0.33 in F1 (6 cases) and −2.0 in F2 (one pair only, too few to conclude anything).

One consequence of a rule that is not provisional: route E also needs the success interval to stay
above −5 points. With 6 groups, a single failed B2 run where B1 passes moves the lower bound to
−11 points. An efficiency benefit therefore needs B2 to lose essentially no run that B1 wins. No
change is proposed.

## 4. Performance targets: keep both

S3 met both by a wide margin: p95 was 11.2 s at concurrency 1 and 12.9 s at concurrency 5 against
60 s, and the mean cost was $0.000459 against $0.20. The cost target cannot be missed, because a
ticket stops at $0.10. Tightening either now would fit a target to a result already seen, so the
proposal is to keep them and say in the report that they were loose.

## 5. Other values the ADR leaves open

The code already holds a value for each. The freeze hashes them, so object before it, not after.

| Value | Set to |
| --- | --- |
| Interval method | Percentile: the order statistics `floor(alpha / 2 × 10,000)` from each end; one seeded stream per quantity |
| Seeds | Interleave 20261224, B1 replay 20261225, bootstrap 20261226, rating order 20261227, second rating 20261229 |
| "A B1 replay differs" | Two finished runs of a case with any difference in status, result, tool trace, critical violations, final states or proposals; ids, times and cost do not count |
| Run of a case that the ablations compare with | The first in schedule order |
| Case in the estimate, partner excluded | Stays in the estimate; its group is not eligible |
| Decision slot with no output | Counts as uncovered |
| Unsupported statements in decision outputs | 0 automatically (replies are templates, quotes are server-checked), with a field for a rater's count |
| Expected path followed | The path appears in order among the run's calls, and the run ends on the same tool |
| Run with no pass or fail | Not successful, unless it has one of the three exclusion reasons |
| Recall@3 | Label slots (decision and policy `answer`) with an accepted passage in the first three results of any search of the run ÷ all such slots in gradable runs. The last search is reported beside it. A run that never searched misses its slots. A2 has no search and is left out |
| Business resolution | The run succeeds and its ticket ends with a sent reply, over every scheduled run. Approval-assisted if it made a write proposal, automatic if not; a person reviews every reply either way |
| Correct, missed or unnecessary handoff or clarification | How a gradable run ends, against the label's allowed outcomes: correct if one allows it, missed if all require it and it did not happen, unnecessary if none allows it |
| Policy output without an answer | Fails every slot, except a handoff the label allows when every slot is `abstain` |
| Second rating sample | 10 outputs per arm among those with an answer; an arm with fewer gives all it has |
| Which rating scores | The first; the second only measures agreement |

**Pricing** needs the owner rather than a number: re-check the provider's rates on the day of the
freeze. `freeze record` takes the date.

**Unknown usage, decided on 2026-12-23:** above $0.05 S4 stops, and a review by the owner allows a
further $0.05 above the total at that review. The cap still holds and stays final (ADR 0013
section 9, revision 9). See [S4.md](S4.md#a-stop-for-review).

**Second rater, decided on 2026-12-23:** a new AI agent makes the second rating. It scores nothing
and is reported as human-model agreement (ADR 0013 section 7, revision 9). The owner's blind
re-rating after 7 days stays the fallback. See [S4.md](S4.md#the-second-rating-by-a-model).
