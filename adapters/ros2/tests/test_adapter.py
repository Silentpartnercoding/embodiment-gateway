from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from embodiment_gateway import (
    EmbodimentContractError,
    EmbodimentExecutionError,
    EmbodimentPlan,
    EmbodimentReceiptLog,
    NamedPose,
    RootJudgment,
    RootJudgmentEmbodimentGateway,
    SandboxAuthorization,
    canonical_digest,
    verify_embodiment_receipt,
)
from embodiment_ros2 import (
    MockRos2ControlTransport,
    RclpyRos2ControlBridge,
    Ros2ControlAdapter,
    Ros2ControlProfile,
)
from embodiment_ros2.cli import DEMO_JOINTS, demo_profile, main


JOINTS = DEMO_JOINTS


def profile(**overrides) -> Ros2ControlProfile:
    base = demo_profile()
    return dataclasses.replace(base, **overrides) if overrides else base


def fixture(adapter: Ros2ControlAdapter, *, verdict: str = "true", run_id: str = "ros2-test-1"):
    judgment = RootJudgment(
        subject_id="hypothesis:ros2",
        issuer="fixture:root-judge",
        verdict=verdict,
        support_roots=("root:1", "root:2"),
        challenge_roots=(),
        flip_budget=2,
        conflicting_roots=(),
        unattributed_claims=0,
        issued_at="2026-08-15T00:00:00+00:00",
    )
    sandbox = SandboxAuthorization(
        authorization_id="sandbox:ros2",
        robot_family=adapter.manifest.robot_family,
        robot_id=adapter.manifest.robot_id,
        calibration_id=adapter.manifest.calibration_id,
        poses=(
            NamedPose("home", {joint: 0.0 for joint in JOINTS}),
            NamedPose("reach", {"joint_1": 0.3, "joint_2": -0.2, "joint_3": 0.1}),
        ),
        allowed_transitions=(("START", "home"), ("home", "reach"), ("reach", "home")),
        max_pose_actions=3,
        max_motor_commands=40,
        max_normalized_delta_per_command=0.1,
        pose_tolerance=0.1,
        settle_timeout_seconds=0.5,
        poll_interval_seconds=0.01,
        approved_by="fixture:operator",
        approval_receipt_digest=canonical_digest({"scope": "mock-only"}),
        armed=True,
        workspace_cleared=True,
        external_estop_attested=True,
        physical_execution_authorized=True,
    )
    plan = EmbodimentPlan(
        run_id=run_id,
        hypothesis_id=judgment.subject_id,
        experiment_id="experiment:ros2",
        judgment_digest=judgment.digest,
        sandbox_digest=sandbox.digest,
        pose_sequence=("home", "reach", "home"),
        expected_final_pose="home",
    )
    return judgment, plan, sandbox


def run_gateway(adapter, journal_path, **kwargs):
    judgment, plan, sandbox = fixture(adapter, **kwargs)
    return RootJudgmentEmbodimentGateway().run(
        judgment, plan, sandbox, adapter, journal=EmbodimentReceiptLog(journal_path)
    )


class Ros2AdapterTest(unittest.TestCase):
    def test_import_needs_no_ros2(self) -> None:
        self.assertNotIn("rclpy", sys.modules)
        self.assertFalse(Ros2ControlAdapter(profile=profile()).manifest.hardware)

    def test_demo_exports_digest_sealed_v1_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "outbox" / "ros2.receipt.json"
            buffer = StringIO()
            with redirect_stdout(buffer):
                self.assertEqual(
                    main([
                        "demo",
                        "--receipt-log", str(root / "receipts.jsonl"),
                        "--receipt-output", str(output),
                    ]),
                    0,
                )
            receipt = json.loads(output.read_text(encoding="utf-8"))
            verified = verify_embodiment_receipt(receipt)
            self.assertTrue(verified["valid"])
            self.assertEqual(receipt["status"], "completed")
            self.assertFalse(verified["hardware"])
            self.assertIs(receipt["scientific_claim"], False)
            self.assertIs(receipt["evidence_root_minted"], False)
            self.assertEqual(receipt["authority_scope"], "embodiment_health_only")
            self.assertEqual(
                receipt["adapter_manifest"]["calibration_id"], demo_profile().digest
            )
            self.assertFalse(output.with_suffix(output.suffix + ".tmp").exists())

    def test_rejected_judgment_receipt_keeps_v1_flags(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            adapter = Ros2ControlAdapter(profile=profile())
            receipt = run_gateway(adapter, Path(directory) / "log.jsonl", verdict="false")
            self.assertEqual(receipt["status"], "not_executed")
            self.assertTrue(verify_embodiment_receipt(receipt)["valid"])
            self.assertIs(receipt["scientific_claim"], False)
            self.assertIs(receipt["evidence_root_minted"], False)
            self.assertEqual(receipt["authority_scope"], "embodiment_health_only")
            self.assertEqual(adapter.transport.trajectories, [])

    def test_mock_transport_records_bounded_joint_trajectories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            adapter = Ros2ControlAdapter(profile=profile())
            receipt = run_gateway(adapter, Path(directory) / "log.jsonl")
            self.assertEqual(receipt["status"], "completed")
            sent = adapter.transport.trajectories
            self.assertEqual(len(sent), receipt["motor_commands"])
            for trajectory in sent:
                self.assertEqual(trajectory["controller_name"], "joint_trajectory_controller")
                self.assertEqual(tuple(trajectory["joint_names"]), JOINTS)
                self.assertEqual(len(trajectory["points"]), 1)
                self.assertEqual(trajectory["points"][0]["time_from_start"], 0.5)

    def test_joint_allowlist_is_enforced(self) -> None:
        bound = profile()
        with self.assertRaises(EmbodimentContractError):
            bound.positions({"joint_1": 0.0, "joint_2": 0.0, "joint_9": 0.0}, label="target")
        with self.assertRaises(EmbodimentContractError):
            bound.positions({"joint_1": 0.0, "joint_2": 0.0}, label="target")

    def test_position_velocity_effort_and_duration_clamps_fail_closed(self) -> None:
        bound = profile()
        zero = {joint: 0.0 for joint in JOINTS}
        with self.assertRaises(EmbodimentContractError):
            bound.trajectory(zero, {**zero, "joint_1": 1.6})
        with self.assertRaises(EmbodimentContractError):
            bound.trajectory(zero, {**zero, "joint_1": float("nan")})
        slow = profile(velocity_limits={joint: 0.1 for joint in JOINTS})
        with self.assertRaises(EmbodimentContractError):
            slow.trajectory(zero, {**zero, "joint_2": 0.3})
        with self.assertRaises(EmbodimentContractError):
            bound.trajectory(zero, zero, efforts={**zero, "joint_3": 10.5})
        with self.assertRaises(EmbodimentContractError):
            bound.trajectory(zero, zero, efforts={"joint_1": 0.0})
        with self.assertRaises(EmbodimentContractError):
            bound.trajectory(zero, zero, duration_seconds=2.5)
        with self.assertRaises(EmbodimentContractError):
            bound.trajectory(zero, zero, duration_seconds=0.0)
        with self.assertRaises(EmbodimentContractError):
            profile(max_trajectory_points=0)
        with self.assertRaises(EmbodimentContractError):
            profile(trajectory_duration_seconds=3.0)

    def test_out_of_bounds_sandbox_pose_yields_failed_sealed_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tight = profile(position_limits={joint: (-0.15, 0.15) for joint in JOINTS})
            adapter = Ros2ControlAdapter(profile=tight)
            receipt = run_gateway(adapter, Path(directory) / "log.jsonl")
            self.assertEqual(receipt["status"], "failed")
            self.assertIn("within", receipt["error"])
            self.assertTrue(verify_embodiment_receipt(receipt)["valid"])
            self.assertTrue(
                all(
                    abs(value) <= 0.15
                    for trajectory in adapter.transport.trajectories
                    for value in trajectory["points"][0]["positions"]
                )
            )

    def test_step_budget_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            adapter = Ros2ControlAdapter(profile=profile(max_trajectories_per_run=2))
            receipt = run_gateway(adapter, Path(directory) / "log.jsonl")
            self.assertEqual(receipt["status"], "failed")
            self.assertIn("step budget", receipt["error"])
            self.assertEqual(len(adapter.transport.trajectories), 2)

    def test_missing_or_mismatched_digest_binding_fails_closed(self) -> None:
        bound = profile()
        for bad in ("", "profile-v1", "sha256:1234"):
            with self.assertRaises(EmbodimentContractError):
                Ros2ControlAdapter(profile=bound, calibration_id=bad)
        other = profile(controller_name="arm_controller")
        with self.assertRaises(EmbodimentContractError):
            Ros2ControlAdapter(profile=bound, calibration_id=other.digest)
        adapter = Ros2ControlAdapter(profile=bound, calibration_id=bound.digest)
        adapter.profile = other  # a swapped profile after binding
        with self.assertRaises(EmbodimentExecutionError):
            adapter.connect()
        self.assertFalse(adapter.transport.connected)

    def test_sandbox_bound_to_other_profile_cannot_execute(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            adapter = Ros2ControlAdapter(profile=profile())
            judgment, plan, sandbox = fixture(adapter)
            sandbox = dataclasses.replace(
                sandbox, calibration_id=profile(controller_name="arm_controller").digest
            )
            plan = dataclasses.replace(plan, sandbox_digest=sandbox.digest)
            receipt = RootJudgmentEmbodimentGateway().run(
                judgment, plan, sandbox, adapter,
                journal=EmbodimentReceiptLog(Path(directory) / "log.jsonl"),
            )
            self.assertEqual(receipt["status"], "not_executed")
            self.assertIn("calibration_id_mismatch", receipt["decision"]["reasons"])

    def test_ros2_bridge_is_lazy_and_publishes_joint_trajectory(self) -> None:
        published: list = []

        class Duration:
            sec = 0
            nanosec = 0

        class Point:
            def __init__(self):
                self.time_from_start = Duration()

        class Trajectory:
            def __init__(self):
                self.joint_names = []
                self.points = []

        state = {"joint_1": 0.0, "joint_2": 0.0, "joint_3": 0.0, "gripper": 0.0}

        class Node:
            def create_publisher(self, kind, topic, depth):
                self.topic = topic
                node = self

                class Publisher:
                    def publish(self, message):
                        published.append((node.topic, message))
                        for name, value in zip(message.joint_names, message.points[-1].positions):
                            state[name] = value

                return Publisher()

            def create_subscription(self, kind, topic, callback, depth):
                self.callback = callback
                message = types.SimpleNamespace(name=list(state), position=list(state.values()))
                callback(message)

            def destroy_node(self):
                return None

        rclpy = types.ModuleType("rclpy")
        rclpy.ok = lambda: True
        rclpy.init = lambda args=None: None
        rclpy.shutdown = lambda: None
        rclpy.create_node = lambda name: Node()
        def spin_once(node, timeout_sec=0.0):
            node.callback(types.SimpleNamespace(name=list(state), position=list(state.values())))

        rclpy.spin_once = spin_once
        sensor_msgs = types.ModuleType("sensor_msgs")
        sensor_msgs_msg = types.ModuleType("sensor_msgs.msg")
        sensor_msgs_msg.JointState = object
        trajectory_msgs = types.ModuleType("trajectory_msgs")
        trajectory_msgs_msg = types.ModuleType("trajectory_msgs.msg")
        trajectory_msgs_msg.JointTrajectory = Trajectory
        trajectory_msgs_msg.JointTrajectoryPoint = Point

        bridge = RclpyRos2ControlBridge(
            controller_name="joint_trajectory_controller", joint_names=JOINTS
        )
        with patch.dict(sys.modules, {"rclpy": None}):
            with self.assertRaises(EmbodimentExecutionError):
                bridge.connect()

        with patch.dict(
            sys.modules,
            {
                "rclpy": rclpy,
                "sensor_msgs": sensor_msgs,
                "sensor_msgs.msg": sensor_msgs_msg,
                "trajectory_msgs": trajectory_msgs,
                "trajectory_msgs.msg": trajectory_msgs_msg,
            },
        ), patch("embodiment_ros2.adapter.time.sleep"):
            bound = profile()
            adapter = Ros2ControlAdapter(profile=bound, transport=bridge)
            self.assertTrue(adapter.manifest.hardware)
            adapter.connect()
            with self.assertRaises(EmbodimentExecutionError):
                adapter.send_joint_target({joint: 0.05 for joint in JOINTS})
            self.assertEqual(published, [])
            bridge._physical_execution_enabled = True
            with patch("embodiment_ros2.adapter.time.monotonic", side_effect=[0.0, 1.0, 1.0, 1.0]):
                sent = adapter.send_joint_target({joint: 0.05 for joint in JOINTS})
            self.assertEqual(sent["joint_1"], 0.05)
            topic, message = published[0]
            self.assertEqual(topic, "/joint_trajectory_controller/joint_trajectory")
            self.assertEqual(tuple(message.joint_names), JOINTS)
            adapter.disconnect()

        mismatched = RclpyRos2ControlBridge(controller_name="other", joint_names=JOINTS)
        with self.assertRaises(EmbodimentContractError):
            Ros2ControlAdapter(profile=profile(), transport=mismatched)

    def test_cli_profile_digest_matches_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.json"
            path.write_text(json.dumps(demo_profile().payload()))
            buffer = StringIO()
            with redirect_stdout(buffer):
                self.assertEqual(main(["profile-digest", str(path)]), 0)
            self.assertEqual(json.loads(buffer.getvalue())["profile_digest"], demo_profile().digest)

    def test_mock_transport_requires_connection(self) -> None:
        transport = MockRos2ControlTransport(JOINTS, {joint: 0.0 for joint in JOINTS})
        with self.assertRaises(EmbodimentExecutionError):
            transport.observe()


if __name__ == "__main__":
    unittest.main()
