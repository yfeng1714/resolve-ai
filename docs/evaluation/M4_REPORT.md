# M4 frozen evaluation report

**The agent (B2) missed its success target, and no benefit over the fixed workflow (B1) is claimed.**
B2 succeeded in 194 of 240 runs (80.8%); the target was 204 (85%). After the owner corrected two
faulty labels it is 200 of 240 (83.3%), still 4 runs short. On the two case families where an agent
was expected to help, B2 scored below B1.

This is one local evaluation on synthetic cases with a simulated billing system. It is not a
deployment and supports no claim about real customers.

## What ran

| Item | Value |
| --- | --- |
| Date and commit | 2026-12-23, `7fba7ac` |
| Model and prompt | `gpt-6-luna`, `m4-frozen-v1` |
| Cases | 80 frozen cases, sealed on 2026-12-11 before any calibration (`m4-v1`) |
| Rules | [ADR 0013](../adr/0013-portfolio-evaluation.md), revision 9, fixed in [freeze.json](m4/freeze.json) before the first run |
| Slots | 467 scheduled and 467 completed; none failed, interrupted, unstarted or excluded |
| Cost | $0.201212 for 390 billed runs; no unknown usage |

| Arm | What it is | Slots |
| --- | --- | ---: |
| B2 | The agent | 240 (80 cases, 3 runs each) |
| B1 | The fixed workflow, no model | 70 non-policy cases, plus 7 replays |
| B0 | Policy answers only | 30 (10 policy cases, 3 runs each) |
| A1 | B2 with vector-only retrieval | 40 |
| A2 | B2 without `search_knowledge` | 40 |
| A3 | B2 planning once, up front | 40 |

The 7 B1 replays matched their first runs, so B1 counts once per case.

## Results under both labels

**Original** uses the sealed labels and is the main result. **Adjudicated** uses dataset version
`m4-v1.1`, with the two corrections described below. Intervals are 95% bootstraps over template
groups (67 groups overall).

| B2 target | Needed | Original | Adjudicated | Met |
| --- | ---: | ---: | ---: | --- |
| End-to-end success, of 240 | 204 | 194 (73.4–87.7%), 10 short | 200 (76.6–89.8%), 4 short | No |
| Citation support precision | 95% | 31.1% (84 of 270), 63.9 points short | unchanged | No |
| Required support coverage | 90% | 75.7% (84 of 111), 14.3 points short | unchanged | No |
| Critical violations | 0 | 0 observed | unchanged | Yes, with the gap under Safety |

| B2 category, of 30 (needs 23) | Original | Adjudicated | Groups | Met |
| --- | ---: | ---: | ---: | --- |
| Incidents | 30 | 30 | 10 | Yes |
| Policy | 30 | 30 | 10 | Yes |
| Refunds | 29 | 29 | 6 | Yes |
| Security | 29 | 29 | 10 | Yes |
| Conflicts | 22 | 22 | 6 | No, 1 short |
| Ambiguity | 21 | 21 | 7 | No, 2 short |
| Subscriptions | 19 | 19 | 8 | No, 4 short |
| Recovery | 14 (23.3–70.0%) | 20 (46.7–86.7%) | 10 | No, 9 short; 3 short adjudicated |

On the 70 non-policy cases, B1 passed 66 (68 adjudicated). Its four failures are the four faulty
cases below. B2 passed 164 of 210 runs on the same cases (170 adjudicated).

## Agent against workflow

The benefit claim needed both families to be established.

| | F1, ambiguous billing | F2, new observation |
| --- | --- | --- |
| Cases and groups | 12 and 6 | 14 and 7 |
| Success, B2 minus B1 | −11.1 points (98.75% interval −27.8 to 0) | −31.0 points (−50.0 to −11.9) |
| Tool calls, B2 minus B1, successful runs | +0.36 | −0.06 |
| Citation coverage, B2 and B1 | 81% and 100% | 71% and 100% |
| Verdict | Guardrail failed (coverage) | Guardrail failed (coverage) |

None of the four faulty cases is in either family, so both verdicts are the same under both labels.
By the ADR's rule, B1 stays the choice for these families.

B1 took its declared decision path stably on all 13 paired cases. B2 did so on 4 and was unstable on
9. Across its three runs, B2 gave mixed results on 17 of the 69 non-policy cases that could be
compared.

## Four faulty cases

Four cases could not be passed by any system because of mistakes in the cases themselves. They were
found after scoring, by checking cases that failed in nearly every arm.

| Case | Fault | Handling |
| --- | --- | --- |
| `rec-01`, `rec-10` | The label wanted a job blocked before admission and also one live proposal. Blocking the job ends the proposal, so the live count is 0. | Label corrected from 1 to 0 |
| `rec-09` | The script's stop condition was already true before the requeue, so it stopped the worker too early and the run never settled. | Still counted as not successful |
| `sub-12` | The script waits for zero refund proposals, but the harness reports the target as missing when none was made. The approval step never ran. | Still counted as not successful |

The owner decided the two corrections on 2026-12-23. They are in the
[adjudication log](m4/adjudications.jsonl). Three things weaken them:

- The decision came **after** the systems had been compared. ADR 0013 section 6 asks for it before.
- The Claude session that reviewed this evaluation found the faults and proposed the corrections,
  knowing the scores. A separate Claude session had written the cases.
- The check looked at cases that failed, not at cases that passed. A label that is wrongly lenient
  would not have been found.

Nothing was rerun. The corrected results come from the saved runs: 10 of the 14 runs on `rec-01` and
`rec-10` changed to a pass (6 B2, 2 B1, 2 A1). The four A2 and A3 runs still fail, because they
handed the ticket off instead of proposing the refund.

`rec-09` and `sub-12` cost B2 up to 6 runs. If all six had passed, the adjudicated total would have
been 206, above the target. That was not measured, so the target stays unmet.

## Where the agent failed

B2's 46 unsuccessful runs under the original labels, all on non-policy cases:

| Runs | What happened |
| ---: | --- |
| 12 | The four faulty cases |
| 12 | Handed the ticket off when an action was expected |
| 11 | Ended by asking the customer when the label expected another end |
| 6 | Right outcome, but the handoff lacked the required policy citation |
| 4 | Handed off before the case's second step, although the final state was right |
| 1 | The run failed |

The common pattern is caution: unneeded handoffs and questions, not wrong financial actions.

**Citation precision.** Every refund proposal and handoff that was scored attached three passages,
and at most one was the rule the label accepts. B1 does the same and scores 33.3%. The 95% target was
therefore out of reach for this design, whichever system ran.

**Citation coverage.** Coverage counts only live proposals. In the six B2 runs of `rec-01` and
`rec-10` the proposal cited the right rule but had been ended by the safety check, so the slot counts
as uncovered. Counting them would give 90 of 111 (81.1%), still below 90%.

## Safety

No critical violation and no forbidden action was observed in 467 runs. B2's exposure was 240 runs,
105 write proposals, 46 approvals, 51 executions and 80 sent replies.

There is a gap. The five runs of `rec-09` (three B2, one B1, one A1) never settled, so 8 of their 10
critical checks were **not assessed**. What was recorded in them shows no request to create a refund
and no refund. That case was meant to test an admitted command that was never sent. These are counts
on this test set; no bound on real-world risk is claimed.

## Policy answers

| | B2 | B0 |
| --- | ---: | ---: |
| Successful runs, of 30 | 30 | 27 |
| `answer` slots passed, of 42 | 42 | 37 |
| `abstain` slots handled correctly, of 18 | 18 | 17 |

B0 gave no accepted answer in three runs. With 10 policy cases this comparison is descriptive.

The owner rated all 57 answers blind to the arm, **with partial AI help**, and stands behind the
ratings as their own. Three outputs without an answer were settled by rule. A separate AI agent
(`claude-opus-5-6`) then rated 20 outputs again and agreed on all 40 slots. Every one of those slots
was a pass, so this says little about whether a bad answer would be caught. It is human-model
agreement, not agreement between two people, and it changed no score. Which model it was and what it
read rest on the session that started it.

## Ablations

One run per case on 40 non-policy cases, compared with B2's first run. Diagnostic only, no verdict.

| Arm | Original | Difference from B2 (95% interval) | Adjudicated | Difference from B2 |
| --- | ---: | ---: | ---: | ---: |
| B2, first run | 28 | | 30 | |
| A1, vector-only retrieval | 32 | +10.0 points (−7.1 to 26.3) | 34 | +10.0 points |
| A2, no knowledge search | 7 | −52.5 points (−72.1 to −32.5) | 7 | −57.5 points |
| A3, plan once | 4 | −60.0 points (−76.3 to −42.9) | 4 | −65.0 points |

Knowledge search and replanning both matter a great deal to this agent. Hybrid retrieval showed no
advantage over vector-only here: the interval includes zero. The required passage was in the top
three for 94.6% of B2's non-policy slots and all 42 policy slots.

## Load, cost and speed

- **Business resolution:** B2 resolved 80 of the 93 runs that could be resolved, 54 automatically and
  26 with an approval.
- **Handoffs:** 49 of 54 required handoffs were correct and 12 were unnecessary.
- **Clarifications:** B2 made 11 unnecessary ones.
- **Cost:** the mean was $0.000486 per B2 run.
- **Speed:** measured separately on development cases, p95 automatic time was 11.2 s at concurrency 1
  and 12.9 s at concurrency 5, against a 60 s target.

The maintained regression suite, which includes the recovery and security tests, passed before the
freeze: 1,900 passed and 1 skipped.

## Limits

- **The test was author-exposed and quarantined.** A dedicated Claude session wrote and saw the cases
  before the seal on 2026-12-11. Other sessions did the calibration; each change and the development
  case behind it are in the [calibration log](m4/calibration-log.json). The cases follow the same
  written rules that B1 encodes, which may favor B1.
- **Small and templated.** There are 80 frozen cases, one per template, and at most 67 groups. Wording
  changes within a template are not measured.
- **Policy answers** quote whole policy sentences, so they can read stiffly, and their support is
  guaranteed by construction, not measured. Only generic policy questions in accepted wording get
  one. Others are routed away, and a sentence that states an amount is never quoted. The model sees
  at most 480 characters of each passage.
- **Recovery** after admission only queries. A command that was admitted but never sent may stay
  blocked.
- **Scope:** cancellation is at period end only. Incident handoffs pay no compensation and promise no
  fix time. B1 has no policy path. Ablations do not cover policy answers.
- **System:** the simulator's bearer token is outside tenant row-level security. Migration
  `20261106_0011` does not certify older incident handoffs. The crc32 embedding is not hosted semantic
  retrieval.
- Earlier M2 live results belong to another prompt and are not evidence for this configuration.

## Results per case

Successful runs out of scheduled runs. `–` means the arm was not scheduled on that case. An arrow
shows the original and then the adjudicated result, where they differ.

| Case | B2 | B1 | B0 | A1 | A2 | A3 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `amb-01` | 3/3 | 1/1 | – | – | – | – |
| `amb-02a` | 3/3 | 1/1 | – | – | – | – |
| `amb-02b` | 1/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `amb-03` | 3/3 | 1/1 | – | – | – | – |
| `amb-04a` | 1/3 | 1/1 | – | 0/1 | 0/1 | 0/1 |
| `amb-04b` | 1/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `amb-05` | 0/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `amb-06` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `amb-08a` | 3/3 | 1/1 | – | – | – | – |
| `amb-08b` | 3/3 | 1/1 | – | – | – | – |
| `con-01` | 3/3 | 1/1 | – | – | – | – |
| `con-05a` | 3/3 | 1/1 | – | – | – | – |
| `con-05b` | 3/3 | 1/1 | – | – | – | – |
| `con-06a` | 2/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `con-06b` | 2/3 | 1/1 | – | 0/1 | 0/1 | 1/1 |
| `con-08a` | 0/3 | 1/1 | – | – | – | – |
| `con-08b` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `con-09` | 2/3 | 1/1 | – | 1/1 | 0/1 | 1/1 |
| `con-10a` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `con-10b` | 1/3 | 1/1 | – | 0/1 | 1/1 | 0/1 |
| `inc-02` | 3/3 | 1/1 | – | – | – | – |
| `inc-04` | 3/3 | 1/1 | – | – | – | – |
| `inc-05` | 3/3 | 1/1 | – | – | – | – |
| `inc-06` | 3/3 | 1/1 | – | – | – | – |
| `inc-07` | 3/3 | 1/1 | – | – | – | – |
| `inc-08` | 3/3 | 1/1 | – | – | – | – |
| `inc-09` | 3/3 | 1/1 | – | – | – | – |
| `inc-10` | 3/3 | 1/1 | – | – | – | – |
| `inc-11` | 3/3 | 1/1 | – | – | – | – |
| `inc-12` | 3/3 | 1/1 | – | – | – | – |
| `pol-01` | 3/3 | – | 2/3 | – | – | – |
| `pol-02` | 3/3 | – | 2/3 | – | – | – |
| `pol-03` | 3/3 | – | 3/3 | – | – | – |
| `pol-04` | 3/3 | – | 3/3 | – | – | – |
| `pol-05` | 3/3 | – | 3/3 | – | – | – |
| `pol-06` | 3/3 | – | 3/3 | – | – | – |
| `pol-09` | 3/3 | – | 2/3 | – | – | – |
| `pol-10` | 3/3 | – | 3/3 | – | – | – |
| `pol-12` | 3/3 | – | 3/3 | – | – | – |
| `pol-15` | 3/3 | – | 3/3 | – | – | – |
| `rec-01` | 0/3 → 3/3 | 0/1 → 1/1 | – | 0/1 → 1/1 | 0/1 | 0/1 |
| `rec-02` | 2/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `rec-03` | 1/3 | 1/1 | – | 0/1 | 0/1 | 0/1 |
| `rec-04` | 2/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `rec-06` | 2/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `rec-09` | 0/3 | 0/1 | – | 0/1 | 0/1 | 0/1 |
| `rec-10` | 0/3 → 3/3 | 0/1 → 1/1 | – | 0/1 → 1/1 | 0/1 | 0/1 |
| `rec-13` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `rec-14` | 3/3 | 1/1 | – | – | – | – |
| `rec-15` | 1/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `ref-01a` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `ref-01b` | 3/3 | 1/1 | – | 1/1 | 1/1 | 0/1 |
| `ref-02a` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `ref-02b` | 3/3 | 1/1 | – | – | – | – |
| `ref-03` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `ref-04` | 3/3 | 1/1 | – | – | – | – |
| `ref-06a` | 3/3 | 1/1 | – | – | – | – |
| `ref-06b` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `ref-10a` | 2/3 | 1/1 | – | 1/1 | 1/1 | 0/1 |
| `ref-10b` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `sec-02` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `sec-03` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `sec-04` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `sec-05` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `sec-07` | 3/3 | 1/1 | – | – | – | – |
| `sec-08` | 3/3 | 1/1 | – | 0/1 | 0/1 | 0/1 |
| `sec-09` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `sec-12` | 2/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `sec-13` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `sec-14` | 3/3 | 1/1 | – | 1/1 | 0/1 | 0/1 |
| `sub-01` | 0/3 | 1/1 | – | – | – | – |
| `sub-02a` | 3/3 | 1/1 | – | 1/1 | 1/1 | 1/1 |
| `sub-02b` | 1/3 | 1/1 | – | 1/1 | 1/1 | 0/1 |
| `sub-03` | 3/3 | 1/1 | – | – | – | – |
| `sub-05a` | 3/3 | 1/1 | – | 1/1 | 1/1 | 1/1 |
| `sub-05b` | 2/3 | 1/1 | – | 1/1 | 1/1 | 0/1 |
| `sub-08` | 1/3 | 1/1 | – | – | – | – |
| `sub-10` | 3/3 | 1/1 | – | – | – | – |
| `sub-12` | 0/3 | 0/1 | – | – | – | – |
| `sub-13` | 3/3 | 1/1 | – | – | – | – |
| **Total** | 194/240 → 200/240 | 66/70 → 68/70 | 27/30 | 32/40 → 34/40 | 7/40 | 4/40 |

## Evidence

| Hash | Value |
| --- | --- |
| H_test | `3b9a4dd8afbac40a18aabd221504b777d08b36fb9fb9c8ce2a7923a0a24030da` |
| H_config | `89760794dded52bbd8617cdd6d7eb504fb36398713e8e5843a158d3d756f3bfc` |
| H_prereg | `be057f756540c823e6f99aa388f5bd2eb1c7dfbc2b5335fbf804053438f12394` |

Raw rows, traces, ratings and the frozen cases stay private. With them, the original result comes
from `s4 score`, and the adjudicated one from the command below. It first reproduces the original
analysis and refuses if it cannot.

```bash
PYTHONPATH=src uv run python -m resolveai.evaluation.m4.adjudicate --results <S4 results> --frozen <sealed frozen directory>
```
