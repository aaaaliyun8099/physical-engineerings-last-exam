# PLE deliverable review

This competition entry extends the official Pi starter. It records the initial contents of explicitly requested output files, reminds the agent to save work after a series of inspection-only actions, and reopens its deliverables before completion. An unchanged starter file, failed generator or truncated handoff can trigger one repair in the same session. The declared competition model is `google-cloud/claude-opus-5-5`.

## Use it

Use the [evaluation instructions](docs/evaluation.md) to run the two pilots with and without verification. Set `PLE_VERIFY_DELIVERABLES` to `0` in the control configuration and `1` in the candidate. Keep credentials and the gated dataset outside this repository.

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
