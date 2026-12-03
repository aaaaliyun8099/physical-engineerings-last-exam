"""Stage only runtime code and dependency manifests inside the official build container."""
from pathlib import Path
import shutil
import sys


def main():
    source=Path(sys.argv[1]).resolve(strict=True)
    if source!=Path("/opt/harness/src") or not (source/"submission.yaml").is_file():
        raise SystemExit("runtime staging runs only in the PLE build container")
    keep={
        "LICENSE","package-lock.json","package.json","requirements.txt","submission.yaml",
        "serve.py","harness.py","taskbridge.py","task-tools.ts","review-tools.ts","delivery-progress.ts",
        "delivery_contract.py","check_deliverables.py","geometry_audit.py","ifc-route-tools.ts",
        "ifc_fitting_action.py","route_repair.py","routing_review.py","fitting_geometry.py",
        "rectilinear_planner.py","network_ifc.py","scene_background.py",
        "generate_from_scenes.py","scene_action.py","scene_recovery.py","ifc_schema_validation.py","stable_ifc_ids.py","ifc_id_stability.py","inlet_gate.py","inlet_anchors.py","inlet-rules.ts","service_tiers.py","row_occupancy.py","tee_geometry.py","tee_network.py","tee_realize.py","branch_corridors.py",
    }
    for name in keep:
        member=source/name
        if not member.is_file() or member.is_symlink():
            raise SystemExit("missing required regular runtime source: "+name)
    for entry in source.iterdir():
        if entry.name in keep:continue
        if entry.is_symlink() or not entry.is_dir():entry.unlink()
        else:shutil.rmtree(entry)


if __name__=="__main__":
    main()
