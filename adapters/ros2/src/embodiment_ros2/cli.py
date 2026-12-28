"""Standalone ROS 2 ros2_control embodiment commands; no Invention Graph imports."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from embodiment_gateway import (
    EmbodimentPlan,
    EmbodimentReceiptLog,
    NamedPose,
    RootJudgment,
    RootJudgmentEmbodimentGateway,
    SandboxAuthorization,
    canonical_digest,
)

from .adapter import RclpyRos2ControlBridge, Ros2ControlAdapter, Ros2ControlProfile


DEMO_JOINTS = ("joint_1", "joint_2", "joint_3")


def demo_profile() -> Ros2ControlProfile:
    return Ros2ControlProfile(
        controller_name="joint_trajectory_controller",
        joint_names=DEMO_JOINTS,
        position_limits={joint: (-1.5, 1.5) for joint in DEMO_JOINTS},
        velocity_limits={joint: 1.0 for joint in DEMO_JOINTS},
        effort_limits={joint: 10.0 for joint in DEMO_JOINTS},
        trajectory_duration_seconds=0.5,
        max_trajectory_duration_seconds=2.0,
        max_trajectory_points=1,
        max_trajectories_per_run=50,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="embodiment-ros2")
    commands = parser.add_subparsers(dest="command", required=True)

    demo = commands.add_parser("demo", help="run a ROS-free contract heartbeat")
    demo.add_argument("--run-id", default="embodiment-ros2-demo-1")
    demo.add_argument("--receipt-log", type=Path, default=Path("data/embodiment-receipts.jsonl"))
    demo.add_argument("--receipt-output", type=Path)

    wrap = commands.add_parser(
        "wrap-judgment",
        help="wrap a provider-neutral root verdict as a digest-bound handoff",
    )
    wrap.add_argument("verdict", type=Path)
    wrap.add_argument("--subject-id", required=True)
    wrap.add_argument("--issuer", required=True)
    wrap.add_argument("--output", type=Path, required=True)

    run = commands.add_parser("run", help="execute files bound to one external judgment")
    run.add_argument("judgment", type=Path)
    run.add_argument("plan", type=Path)
    run.add_argument("sandbox", type=Path)
    run.add_argument("profile", type=Path, help="ros2_control profile JSON")
    run.add_argument("--adapter", choices=("mock", "ros2"), default="mock")
    run.add_argument("--robot-family")
    run.add_argument("--robot-id")
    run.add_argument("--execute-physical", action="store_true")
    run.add_argument("--receipt-log", type=Path, default=Path("data/embodiment-receipts.jsonl"))
    run.add_argument("--receipt-output", type=Path)

    verify = commands.add_parser("verify", help="verify an intent/completion hash chain")
    verify.add_argument("receipt_log", type=Path)

    digest = commands.add_parser("profile-digest", help="print the digest of a profile JSON")
    digest.add_argument("profile", type=Path)
    return parser


def _load(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def load_profile(path: Path) -> Ros2ControlProfile:
    value = dict(_load(path))
    if isinstance(value.get("joint_names"), list):
        value["joint_names"] = tuple(value["joint_names"])
    return Ros2ControlProfile(**value)  # type: ignore[arg-type]


def _demo_fixture(run_id: str):
    judgment = RootJudgment(
        subject_id="hypothesis:embodiment-ros2-heartbeat",
        issuer="fixture:root-judge",
        verdict="true",
        support_roots=("fixture:root:1", "fixture:root:2"),
        challenge_roots=(),
        flip_budget=2,
        conflicting_roots=(),
        unattributed_claims=0,
        issued_at="2026-08-15T00:00:00+00:00",
    )
    profile = demo_profile()
    sandbox = SandboxAuthorization(
        authorization_id="sandbox:ros2-mock-v1",
        robot_family="ros2-control",
        robot_id="ros2-mock",
        calibration_id=profile.digest,
        poses=(
            NamedPose("home", {joint: 0.0 for joint in DEMO_JOINTS}),
            NamedPose("signal", {"joint_1": 0.3, "joint_2": -0.2, "joint_3": 0.1}),
        ),
        allowed_transitions=(("START", "home"), ("home", "signal"), ("signal", "home")),
        max_pose_actions=3,
        max_motor_commands=20,
        max_normalized_delta_per_command=0.1,
        pose_tolerance=0.1,
        settle_timeout_seconds=1.0,
        poll_interval_seconds=0.01,
        approved_by="fixture:operator",
        approval_receipt_digest=canonical_digest({"scope": "mock-only"}),
        armed=True,
        workspace_cleared=True,
        external_estop_attested=False,
        physical_execution_authorized=False,
    )
    plan = EmbodimentPlan(
        run_id=run_id,
        hypothesis_id=judgment.subject_id,
        experiment_id="experiment:embodiment-ros2-heartbeat",
        judgment_digest=judgment.digest,
        sandbox_digest=sandbox.digest,
        pose_sequence=("home", "signal", "home"),
        expected_final_pose="home",
        purpose="ROS-free ros2_control gateway heartbeat",
    )
    return judgment, plan, sandbox, Ros2ControlAdapter(profile=profile)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "wrap-judgment":
        judgment = RootJudgment.from_root_verdict(
            subject_id=args.subject_id,
            issuer=args.issuer,
            verdict_payload=_load(args.verdict),
            issued_at=datetime.now(timezone.utc).isoformat(),
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(judgment.payload(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        result: dict[str, object] = {
            "judgment_digest": judgment.digest,
            "written": str(args.output),
        }
    elif args.command == "verify":
        result = EmbodimentReceiptLog(args.receipt_log).verify()
    elif args.command == "profile-digest":
        profile = load_profile(args.profile)
        result = {"profile_digest": profile.digest, "calibration_id": profile.digest}
    else:
        if args.command == "demo":
            judgment, plan, sandbox, adapter = _demo_fixture(args.run_id)
        else:
            judgment = RootJudgment.parse(_load(args.judgment))
            plan = EmbodimentPlan.parse(_load(args.plan))
            sandbox = SandboxAuthorization.parse(_load(args.sandbox))
            profile = load_profile(args.profile)
            family = args.robot_family or sandbox.robot_family
            robot_id = args.robot_id or sandbox.robot_id
            transport = None
            if args.adapter == "ros2":
                transport = RclpyRos2ControlBridge(
                    controller_name=profile.controller_name,
                    joint_names=profile.joint_names,
                    physical_execution_enabled=args.execute_physical,
                )
            adapter = Ros2ControlAdapter(
                profile=profile,
                transport=transport,
                robot_family=family,
                robot_id=robot_id,
                calibration_id=sandbox.calibration_id,
            )
        journal = EmbodimentReceiptLog(args.receipt_log)
        receipt = RootJudgmentEmbodimentGateway().run(
            judgment,
            plan,
            sandbox,
            adapter,
            journal=journal,
        )
        if args.receipt_output:
            args.receipt_output.parent.mkdir(parents=True, exist_ok=True)
            temporary = args.receipt_output.with_suffix(args.receipt_output.suffix + ".tmp")
            temporary.write_text(
                json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            temporary.replace(args.receipt_output)
        result = {**receipt, "journal": journal.verify()}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
