"""Minimize the paid-run image. This operates only inside the official builder."""
from pathlib import Path
import shutil
import sys

src=Path(sys.argv[1]).resolve()
if src != Path("/opt/harness/src") or not (src/"harness.py").is_file():
    raise SystemExit("Expected the evaluator's isolated build tree")
runtime={
    "LICENSE","package.json","package-lock.json","node_modules","requirements.txt","submission.yaml","shell-references.mjs","study_shell_kit.py","structure_review.py","station_solver.py","ep_equipment_rates.py","formula_caches.py","schedule_inputs.py","segment_contract.py","index_escalation.py","trench_quantities.py",
    "serve.py","taskbridge.py","task-tools.ts","harness.py","check_deliverables.py","review-tools.ts",
    "profile_review.py","design_evidence.py","nominal_crossings.py","submitted_raceway.py",
    "delivery-progress.ts","delivery_contract.py","study-tools.ts","study_review.py","study_sources.py",
    "study_package.py","cost_formulas.py","evidence_register.py","corridor_cost.py","corridor_extract.py","drawing_route.py","mv_study.py","electrical_sizing.py","package_runtime.py",
}
for p in src.iterdir():
    if p.name not in runtime:
        if p.is_dir() and not p.is_symlink():shutil.rmtree(p)
        else:p.unlink()
