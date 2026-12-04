"""Keep only the harness sources in the official builder before installing dependencies."""
import shutil
import sys
from pathlib import Path


BUILD_SOURCE = Path("/opt/harness/src")

RUNTIME_FILES = frozenset({
    "LICENSE",
    "package-lock.json",
    "package.json",
    "requirements.txt",
    "submission.yaml",
    # Shared server and Pi extensions.
    "check_deliverables.py",
    "delivery-progress.ts",
    "delivery_contract.py",
    "harness.py",
    "model_policy.py",
    "review-tools.ts",
    "serve.py",
    "shell-references.mjs",
    "task-tools.ts",
    "taskbridge.py",
    # IFC construction and independent geometry review.
    "branch_corridors.py",
    "drawing-regions.ts",
    "drawing_regions.py",
    "fitting_geometry.py",
    "generate_from_scenes.py",
    "geometry_audit.py",
    "ifc-route-tools.ts",
    "ifc_fitting_action.py",
    "ifc_id_stability.py",
    "ifc_schema_validation.py",
    "inlet-rules.ts",
    "inlet_anchors.py",
    "inlet_gate.py",
    "network_ifc.py",
    "rectilinear_planner.py",
    "route_repair.py",
    "routing_review.py",
    "row_occupancy.py",
    "scene_action.py",
    "scene_background.py",
    "scene_recovery.py",
    "service_tiers.py",
    "stable_ifc_ids.py",
    "tee_geometry.py",
    "tee_network.py",
    "tee_realize.py",
    # Electrical study, source evidence and workbook review.
    "corridor_cost.py",
    "corridor_extract.py",
    "cost_formulas.py",
    "design_evidence.py",
    "drawing_route.py",
    "electrical_sizing.py",
    "ep_equipment_rates.py",
    "evidence_register.py",
    "formula_caches.py",
    "index_escalation.py",
    "mv_study.py",
    "nominal_crossings.py",
    "profile_review.py",
    "schedule_inputs.py",
    "segment_contract.py",
    "station_solver.py",
    "structure_review.py",
    "study-tools.ts",
    "study_package.py",
    "study_review.py",
    "study_shell_kit.py",
    "study_sources.py",
    "submitted_raceway.py",
    "trench_quantities.py",
})


def stage(source):
    source = Path(source).resolve(strict=True)
    if source != BUILD_SOURCE:
        raise ValueError(f"Runtime packaging requires the isolated {BUILD_SOURCE} build directory")
    for name in sorted(RUNTIME_FILES):
        path = source / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing regular runtime source: {name}")
    for path in source.iterdir():
        if path.name in RUNTIME_FILES:
            continue
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: package_runtime.py BUILD_SOURCE")
    stage(sys.argv[1])
