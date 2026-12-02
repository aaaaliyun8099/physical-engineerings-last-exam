# Reopening engineering deliverables before an agent finishes

**Working draft.** Submission commit and original development-set results are pending.

An engineering agent can write a convincing explanation and still deliver a workbook that omits a required sheet, or a model generator that fails when invoked by the reviewer. We added a check between Pi's first final answer and the competition's `done` message. Our experiment asks whether reopening the actual files catches enough omissions to justify a second model call.

## What the starter run shows

In the organizers' published Pi/Claude Opus 5.5 run, the mean of 29 task scores is **0.4912**. Four tasks scored zero, 23 received partial credit and two received full credit. These figures describe that specific starter run. [Official starter manifest](https://github.com/physical-engineerings-last-exam/submission-template/blob/22c26a93a9e4974b16e4351faab0e860ff9fb24f/artifacts/manifest.json)

One zero came from data-hall MEP routing. The agent delivered a Python generator that writes an IFC4 building model. Reopening the generated model confirms that cabinets and route segments exist. The task also tests collisions and network connectivity. The public run records the final score without identifying the failed check. We therefore use this case to test the limits of file verification: opening the file supports a claim about readability, while proving that its pipe network serves the building requires geometry and connectivity evidence. [Original instructions and run](https://github.com/physical-engineerings-last-exam/submission-template/tree/22c26a93a9e4974b16e4351faab0e860ff9fb24f/artifacts/data-hall-mep-routing)

## Agent design

![Figure 1. How the agent checks a deliverable and handles a discrepancy.](figures/architecture.png)

After reading the task, the agent records the required output paths and explicit structural requirements. The declaration is fixed for the remainder of the task. Pi works through the evaluator's tools. At its first completion, a separate Python checker reopens the outputs inside the task container. For a ZIP containing a workbook, it can check the member path and worksheet names. For a submitted generator, it can run the script against a temporary output and inspect the generated file.

A demonstrated mismatch triggers at most one repair when time permits. The agent receives the expected and observed values, then the checker runs again against the original declaration. A missing dependency, undeclared contract or task with only application-side deliverables is reported as unverified. The checker can itself miss a requirement omitted from the declaration. [Harness integration](../harness.py) · [Task-side checker](../check_deliverables.py)

## Evaluation and cost

In an offline smoke test we applied our checker to two public starter deliverables. It reran the data-hall generator with IfcOpenShell 0.8.4 and found 128 cabinets in its IFC4 output. It also opened the workbook inside the conveyance-study ZIP and read its 11 sheets. The IFC file passed this structural test even though the starter's competition score for that task was zero. This result illustrates the limits of a successful structural check. Neither replay involved a model call.

The paired pilot uses the electrical conveyance-study workbook and the data-hall routing generator. We run identical code with verification enabled and disabled, holding the model, task revision and judge fixed. We will report per-task score changes, elapsed seconds, extra output tokens and which reported defects were repaired. For cross-model analysis we will repeat the 29-task comparison on a second available model and identify tasks where the direction of the effect changes. [Reproduction instructions](evaluation.md)

**Results pending.** Original paired scores, second-model coverage and first-party cost measurements have yet to be recorded. Figure 2 will show mean development score against estimated model cost per task, with actual spend reported separately. Figure 3 will attribute lost credit across all 29 candidate tasks using grader or trajectory evidence and identify cases with an unresolved cause. Open limitations include timed repairs, omitted requirements and geometry errors that pass structural checks.

[Media Gallery cover](figures/cover.png) — Data Hall A, rendered from the official starter IFC4 model; colors identify the three services.
