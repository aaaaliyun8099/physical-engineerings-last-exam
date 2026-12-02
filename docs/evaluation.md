# Reproduce the development evaluation

Use Linux Git inside WSL2. Keep this checkout and the [official PLE kit](https://github.com/google-research/ple/tree/5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2) in the Linux filesystem. The commands below run from the kit directory and assume the candidate's source changes have been committed.

## Prepare the two runs

```bash
entry=../physical-engineerings-last-exam
control=../ple-control
git -C "$entry" worktree add --detach "$control" HEAD
uv tool install harbor==0.20.0 --with websockets
docker info --format 'CPUs={{.NCPU}} RAM(bytes)={{.MemTotal}}'
uv run python -m kit validate "$entry"
```

In the control worktree's `submission.yaml`, set `env.PLE_VERIFY_DELIVERABLES` to the string `"0"`. Keep it at `"1"` in the candidate. Use the same model, judge, dataset revision and settings in both runs. Keep HF and provider credentials in the kit's ignored `local.env`. Request access to the [development dataset](https://huggingface.co/datasets/google/physical-engineerings-last-exam) and configure a read token.

Under a zero-spend budget, use only a confirmed free model endpoint and, for rubric tasks, a confirmed free judge. Local evaluation on the default Google Cloud proxy bills its configured project. For a local-only provider, set the same development `model_api` in both evaluation worktrees and record it. For the submission, use one eligible `google-cloud/<id>` and disclose the development model and judge. [Provider settings](https://github.com/google-research/ple/blob/5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2/docs/models.md) · [Kaggle evaluation](https://www.kaggle.com/competitions/physical-engineerings-last-exam/overview/evaluation)

## Run the paired pilots

```bash
runs=$(mktemp -d "$PWD/runs-XXXXXXXX")
pilots=mv-conveyance-study,data-hall-mep-routing
pilot_data=()
if [ -n "${PLE_PILOT_TASKS_DIR:-}" ]; then pilot_data=(--tasks-dir "$PLE_PILOT_TASKS_DIR"); fi
uv run python eval/run.py "$control" --env-file local.env --trials 1 \
  --tasks "$pilots" "${pilot_data[@]}" --no-export --out "$runs/control"
uv run python eval/run.py "$entry" --env-file local.env --trials 1 \
  --tasks "$pilots" "${pilot_data[@]}" --no-export --out "$runs/candidate"
```

For previously downloaded pilot inputs, set `PLE_PILOT_TASKS_DIR` to the directory containing the two task folders. Preserve its dataset revision and keep the files outside the Git repository. The first task delivers a ZIP containing the engineering workbook. The second delivers an IFC-generating script. Both use programmatic grading. Compare each task's `score`, `measured`, `seconds` and `tokens` in the two `results.json` files. Keep the run directories and investigate unmeasured tasks before drawing conclusions.

## Export the candidate and finish the set

For the first original export in a checkout that still contains the template's `artifacts/`, move the entire starter folder into the external run directory (`mv "$entry/artifacts" "$runs/template-artifacts"`). This preserves the reference run and prevents stale template tasks from being counted. Once the candidate pilot has usable results, import **only the candidate** and run the outstanding IDs.

```bash
uv run python -m kit artifacts "$entry" --from "$runs/candidate"
remaining=$(uv run python - "$entry" <<'PY'
import json, pathlib, sys, yaml
tasks = yaml.safe_load(pathlib.Path("eval/dev_set.yaml").read_text())["tasks"]
manifest = json.loads((pathlib.Path(sys.argv[1]) / "artifacts/manifest.json").read_text())
print(",".join(task["id"] for task in tasks if task["id"] not in manifest["tasks"]))
PY
)
if [ -n "$remaining" ]; then
  uv run python eval/run.py "$entry" --env-file local.env --trials 1 \
    --tasks "$remaining" --out "$runs/remaining"
fi
uv run python -m kit artifacts "$entry"
```

For a retry, select the unresolved IDs from the run's `unmeasured` list and artifact review and use a **fresh** output directory. The kit merges successful subset exports. Record which of the 29 tasks have measured outcomes and which have usable artifacts. Run the second model on the same 29 tasks separately with `--no-export` when free quota permits. Keep the model comparison and the verification ablation separate in the writeup.

Commit the candidate and its exported artifacts. Run `uv run python -m kit check "$entry" --env-file local.env` on that checkout with the declared model endpoint available. This check calls the model. For a submission, use the exact checked commit in the Kaggle Writeup. [Official artifact checks](https://github.com/google-research/ple/blob/5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2/docs/artifacts.md)

## Build the two results figures

Use `docs/plot_results.py` with official `results.json` files for each configuration. Repeat `--run LABEL=file` to combine disjoint task subsets under the same label. The script requires 29 measured IDs per plotted configuration. Create a rates JSON keyed by the model identifier with numeric `input`, `cached_input`, and `output` USD per million tokens and a `source` with the price URL and date. The estimate covers agent model tokens. It prices cache writes as standard input because the results aggregate them; disclose any cache-write premiums, tiered prices, and judge costs separately.

Review residual failures in the candidate run. Prepare a CSV with `task_id,cause,evidence`, one primary cause and a supporting trace or grader reference for each task below full credit. Use `Unresolved` when the evidence cannot establish a cause. Run the following from the kit directory, substituting the paths to the completed experiments and metadata.

```bash
uv run --with matplotlib python "$entry/docs/plot_results.py" \
  --dev-set eval/dev_set.yaml --rates rates.json --failures failures.csv \
  --run Control=control/results.json --run Candidate=candidate/results.json \
  --candidate Candidate --out "$runs/figures"
```
