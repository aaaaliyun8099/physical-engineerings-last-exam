# PLE deliverable review

This entry extends the official Pi starter with Hall A IFC routing and medium-voltage electrical estimating tools. It records the initial output state, checks the agent's actual deliverables and can request repairs within the same session. The default local development model is Zhipu GLM‑5.4.

## Use it

In the configured WSL2 environment, run `~/ple-run both` as user `ple` to solve and officially grade both tasks in sequence. Choose `~/ple-run hall` or `~/ple-run electrical` for a single task. Add `--provider deepseek` to opt into DeepSeek. Results include the provider, official score, token usage and exported deliverable. The historical A/B commands are in the [evaluation notes](docs/evaluation.md).

See the [Hall guide](docs/hall-a-wsl2-evaluation.md), [electrical guide](docs/mv-study-wsl2-evaluation.md) and [WSL2 login guide](docs/wsl2-start-stop-restart.md). Keep the private provider profiles and original task data outside Git. The official hosted competition uses its own supported model list.

The current `artifacts/` contains the official starter run. The [writeup draft](docs/writeup.md) identifies those results separately. Export a fresh candidate run and pass the official kit checks before submitting a commit on Kaggle.

## Files

| File | Purpose |
|---|---|
| `submission.yaml` | The model, and the install and start commands |
| `serve.py` | The WebSocket endpoint: hands each task to `harness.solve` |
| `harness.py` | Runs Pi on each task. Edit `NOTE` (prompt), `THINKING`, or `UNKNOWN_MODEL` (limits for a model Pi doesn't know) |
| `review-tools.ts`, `check_deliverables.py` | Register the required outputs and check their files in the task environment |
| `delivery_contract.py`, `delivery-progress.ts` | Recover explicit output paths from the brief and prompt for incremental writes |
| `task-tools.ts` | Points Pi's `read`, `write`, `edit` and `bash` tools at the task container |
| `taskbridge.py` | The competition protocol |
| `package.json`, `package-lock.json` | Pi 1.1.0 and every package it uses, pinned. To upgrade, edit `package.json`, run `npm install --package-lock-only`, commit both |
| `artifacts/` | The dev-set artifacts the portal grades, one folder per dev task |
| `AGENTS.md` | The full rules, for a coding agent working on your entry |
