"""Hardware-neutral ros2_control adapter for the Embodiment Gateway.

The Gateway core sees only its small adapter protocol. Everything ROS 2
specific (rclpy, trajectory_msgs, controller topics, joint-state layout) stays
inside this plugin and is imported lazily, only when the explicit ROS 2 bridge
is constructed and connected.

Every command is checked against a digest-bound ``Ros2ControlProfile``: the
joint allowlist, position/velocity/effort clamps, and trajectory duration and
point limits. The profile digest occupies the gateway's ``calibration_id``
slot, so a changed controller surface cannot silently reuse an approved
sandbox. Any out-of-bounds value, unknown joint, or missing/mismatched digest
binding fails closed before a trajectory is sent.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence

from embodiment_gateway import (
    EmbodimentAdapterManifest,
    EmbodimentContractError,
    EmbodimentExecutionError,
    canonical_digest,
    is_digest,
)


ROS2_CONTROL_INTERFACE = "trajectory_msgs/msg/JointTrajectory"


def _finite(number: Any, *, label: str) -> float:
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        raise EmbodimentContractError(f"{label} must be numeric")
    value = float(number)
    if not math.isfinite(value):
        raise EmbodimentContractError(f"{label} must be finite")
    return value


def _positive_int(value: Any, *, label: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EmbodimentContractError(f"{label} must be an integer")
    if not 1 <= value <= maximum:
        raise EmbodimentContractError(f"{label} must be between 1 and {maximum}")
    return value


def _limit_map(
    value: Mapping[str, Any],
    joints: tuple[str, ...],
    *,
    label: str,
    pair: bool,
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != set(joints):
        raise EmbodimentContractError(f"{label} must exactly match the joint allowlist")
    result: dict[str, Any] = {}
    for joint in joints:
        raw = value[joint]
        if pair:
            if not isinstance(raw, (tuple, list)) or len(raw) != 2:
                raise EmbodimentContractError(f"{label}.{joint} must be [minimum, maximum]")
            lower = _finite(raw[0], label=f"{label}.{joint}.minimum")
            upper = _finite(raw[1], label=f"{label}.{joint}.maximum")
            if lower >= upper:
                raise EmbodimentContractError(f"{label}.{joint} minimum must be below maximum")
            result[joint] = (lower, upper)
        else:
            limit = _finite(raw, label=f"{label}.{joint}")
            if limit <= 0:
                raise EmbodimentContractError(f"{label}.{joint} must be positive")
            result[joint] = limit
    return result


@dataclass(frozen=True)
class Ros2ControlProfile:
    """Exact ros2_control surface a human-approved sandbox is bound to."""

    controller_name: str
    joint_names: tuple[str, ...]
    position_limits: Mapping[str, tuple[float, float]]
    velocity_limits: Mapping[str, float]
    effort_limits: Mapping[str, float]
    trajectory_duration_seconds: float
    max_trajectory_duration_seconds: float
    max_trajectory_points: int
    max_trajectories_per_run: int
    command_interface: str = ROS2_CONTROL_INTERFACE

    def __post_init__(self) -> None:
        if not isinstance(self.controller_name, str) or not self.controller_name.strip():
            raise EmbodimentContractError("controller_name is required")
        if self.command_interface != ROS2_CONTROL_INTERFACE:
            raise EmbodimentContractError("unsupported ros2_control command interface")
        joints = tuple(self.joint_names)
        if (
            not joints
            or len(joints) != len(set(joints))
            or any(not isinstance(j, str) or not j.strip() for j in joints)
        ):
            raise EmbodimentContractError("joint_names must be unique non-empty names")
        object.__setattr__(self, "joint_names", joints)
        object.__setattr__(
            self,
            "position_limits",
            _limit_map(self.position_limits, joints, label="position_limits", pair=True),
        )
        object.__setattr__(
            self,
            "velocity_limits",
            _limit_map(self.velocity_limits, joints, label="velocity_limits", pair=False),
        )
        object.__setattr__(
            self,
            "effort_limits",
            _limit_map(self.effort_limits, joints, label="effort_limits", pair=False),
        )
        duration = _finite(self.trajectory_duration_seconds, label="trajectory_duration_seconds")
        maximum = _finite(
            self.max_trajectory_duration_seconds, label="max_trajectory_duration_seconds"
        )
        if duration <= 0 or maximum <= 0:
            raise EmbodimentContractError("trajectory durations must be positive")
        if duration > maximum:
            raise EmbodimentContractError(
                "trajectory_duration_seconds exceeds max_trajectory_duration_seconds"
            )
        _positive_int(self.max_trajectory_points, label="max_trajectory_points", maximum=1_000)
        _positive_int(
            self.max_trajectories_per_run, label="max_trajectories_per_run", maximum=10_000
        )

    def payload(self) -> dict[str, Any]:
        return {
            "controller_name": self.controller_name,
            "command_interface": self.command_interface,
            "joint_names": list(self.joint_names),
            "position_limits": {
                joint: list(self.position_limits[joint]) for joint in self.joint_names
            },
            "velocity_limits": {joint: self.velocity_limits[joint] for joint in self.joint_names},
            "effort_limits": {joint: self.effort_limits[joint] for joint in self.joint_names},
            "trajectory_duration_seconds": float(self.trajectory_duration_seconds),
            "max_trajectory_duration_seconds": float(self.max_trajectory_duration_seconds),
            "max_trajectory_points": self.max_trajectory_points,
            "max_trajectories_per_run": self.max_trajectories_per_run,
        }

    @property
    def digest(self) -> str:
        return canonical_digest(self.payload())

    def positions(self, value: Mapping[str, Any], *, label: str) -> dict[str, float]:
        """Validate a joint map against the allowlist and position clamps."""
        if not isinstance(value, Mapping):
            raise EmbodimentContractError(f"{label} must be a joint mapping")
        unknown = sorted(set(value) - set(self.joint_names))
        if unknown:
            raise EmbodimentContractError(
                f"{label} names joints outside the allowlist: {unknown}"
            )
        missing = sorted(set(self.joint_names) - set(value))
        if missing:
            raise EmbodimentContractError(f"{label} is missing allowlisted joints: {missing}")
        result: dict[str, float] = {}
        for joint in self.joint_names:
            number = _finite(value[joint], label=f"{label}.{joint}")
            lower, upper = self.position_limits[joint]
            if not lower <= number <= upper:
                raise EmbodimentContractError(
                    f"{label}.{joint} must be within [{lower:g}, {upper:g}]"
                )
            result[joint] = number
        return result

    def trajectory(
        self,
        current: Mapping[str, float],
        target: Mapping[str, float],
        *,
        duration_seconds: float | None = None,
        efforts: Mapping[str, float] | None = None,
    ) -> dict[str, Any]:
        """Build one bounded single-point JointTrajectory-shaped command.

        The implied average velocity of every joint is checked against the
        velocity clamp, and any commanded effort against the effort clamp.
        """
        start = self.positions(current, label="current")
        goal = self.positions(target, label="target")
        duration = _finite(
            self.trajectory_duration_seconds if duration_seconds is None else duration_seconds,
            label="duration_seconds",
        )
        if duration <= 0:
            raise EmbodimentContractError("trajectory duration must be positive")
        if duration > self.max_trajectory_duration_seconds:
            raise EmbodimentContractError(
                "trajectory duration exceeds max_trajectory_duration_seconds"
            )
        velocities: dict[str, float] = {}
        for joint in self.joint_names:
            velocity = (goal[joint] - start[joint]) / duration
            if abs(velocity) > self.velocity_limits[joint]:
                raise EmbodimentContractError(
                    f"target.{joint} implies velocity {velocity:g} beyond "
                    f"+/-{self.velocity_limits[joint]:g}"
                )
            velocities[joint] = velocity
        effort_values = {joint: 0.0 for joint in self.joint_names}
        if efforts is not None:
            if not isinstance(efforts, Mapping) or set(efforts) != set(self.joint_names):
                raise EmbodimentContractError("efforts must exactly match the joint allowlist")
            for joint in self.joint_names:
                effort = _finite(efforts[joint], label=f"efforts.{joint}")
                if abs(effort) > self.effort_limits[joint]:
                    raise EmbodimentContractError(
                        f"efforts.{joint} exceeds +/-{self.effort_limits[joint]:g}"
                    )
                effort_values[joint] = effort
        points = [
            {
                "positions": [goal[joint] for joint in self.joint_names],
                "velocities": [velocities[joint] for joint in self.joint_names],
                "effort": [effort_values[joint] for joint in self.joint_names],
                "time_from_start": duration,
            }
        ]
        if len(points) > self.max_trajectory_points:
            raise EmbodimentContractError("trajectory exceeds max_trajectory_points")
        return {
            "controller_name": self.controller_name,
            "joint_names": list(self.joint_names),
            "points": points,
        }


class Ros2ControlTransport(Protocol):
    """Transport seam; no Gateway types cross it."""

    transport_id: str
    hardware: bool

    def connect(self) -> None: ...
    def observe(self) -> Mapping[str, float]: ...
    def send_trajectory(self, trajectory: Mapping[str, Any]) -> Mapping[str, float]: ...
    def halt(self) -> None: ...
    def disconnect(self) -> None: ...


class MockRos2ControlTransport:
    """Deterministic, ROS-free ros2_control stand-in for CI and dry runs."""

    transport_id = "mock"
    hardware = False

    def __init__(self, joint_names: Sequence[str], initial_pose: Mapping[str, float]) -> None:
        self.joint_names = tuple(joint_names)
        self._state = {joint: float(initial_pose[joint]) for joint in self.joint_names}
        self.connected = False
        self.trajectories: list[dict[str, Any]] = []
        self.halts = 0

    def connect(self) -> None:
        self.connected = True

    def observe(self) -> Mapping[str, float]:
        if not self.connected:
            raise EmbodimentExecutionError("mock ros2_control transport is not connected")
        return dict(self._state)

    def send_trajectory(self, trajectory: Mapping[str, Any]) -> Mapping[str, float]:
        if not self.connected:
            raise EmbodimentExecutionError("mock ros2_control transport is not connected")
        if tuple(trajectory["joint_names"]) != self.joint_names:
            raise EmbodimentExecutionError("trajectory joints do not match the transport")
        point = trajectory["points"][-1]
        self._state = {
            joint: float(point["positions"][index])
            for index, joint in enumerate(self.joint_names)
        }
        self.trajectories.append(
            {
                "controller_name": trajectory["controller_name"],
                "joint_names": list(trajectory["joint_names"]),
                "points": [dict(item) for item in trajectory["points"]],
            }
        )
        return dict(self._state)

    def halt(self) -> None:
        self.halts += 1

    def disconnect(self) -> None:
        self.connected = False


def _duration_parts(seconds: float) -> tuple[int, int]:
    whole = int(seconds)
    nanos = int(round((seconds - whole) * 1e9))
    if nanos >= 1_000_000_000:
        whole += 1
        nanos -= 1_000_000_000
    return whole, nanos


class RclpyRos2ControlBridge:
    """Lazy bridge to a live ros2_control JointTrajectoryController.

    Publishes ``trajectory_msgs/msg/JointTrajectory`` on
    ``/<controller_name>/joint_trajectory`` and reads ``/joint_states``.
    ``rclpy`` and the message packages are imported only inside ``connect``.
    Motion additionally requires ``physical_execution_enabled=True``.
    """

    transport_id = "rclpy"
    hardware = True

    def __init__(
        self,
        *,
        controller_name: str,
        joint_names: Sequence[str],
        physical_execution_enabled: bool = False,
        state_timeout_seconds: float = 5.0,
        node_name: str = "embodiment_ros2_adapter",
    ) -> None:
        if not controller_name.strip() or not joint_names:
            raise EmbodimentContractError("controller_name and joint_names are required")
        self.controller_name = controller_name
        self.joint_names = tuple(joint_names)
        self._physical_execution_enabled = physical_execution_enabled
        self.state_timeout_seconds = float(state_timeout_seconds)
        self.node_name = node_name
        self._rclpy: Any | None = None
        self._node: Any | None = None
        self._publisher: Any | None = None
        self._trajectory_type: Any | None = None
        self._point_type: Any | None = None
        self._state: dict[str, float] | None = None
        self._owns_rclpy = False

    def _on_joint_state(self, message: Any) -> None:
        names = list(getattr(message, "name", []))
        positions = list(getattr(message, "position", []))
        if len(names) != len(positions):
            return
        lookup = dict(zip(names, positions))
        if all(joint in lookup for joint in self.joint_names):
            self._state = {joint: float(lookup[joint]) for joint in self.joint_names}

    def connect(self) -> None:
        if self._node is not None:
            return
        try:
            import rclpy  # type: ignore[import-not-found]
            from sensor_msgs.msg import JointState  # type: ignore[import-not-found]
            from trajectory_msgs.msg import (  # type: ignore[import-not-found]
                JointTrajectory,
                JointTrajectoryPoint,
            )
        except ImportError as error:
            raise EmbodimentExecutionError(
                "ROS 2 support is unavailable; source a ROS 2 environment that "
                "provides rclpy, sensor_msgs, and trajectory_msgs"
            ) from error
        if not rclpy.ok():
            rclpy.init(args=None)
            self._owns_rclpy = True
        node = rclpy.create_node(self.node_name)
        self._publisher = node.create_publisher(
            JointTrajectory, f"/{self.controller_name}/joint_trajectory", 10
        )
        node.create_subscription(JointState, "/joint_states", self._on_joint_state, 10)
        self._rclpy = rclpy
        self._node = node
        self._trajectory_type = JointTrajectory
        self._point_type = JointTrajectoryPoint
        deadline = time.monotonic() + self.state_timeout_seconds
        while self._state is None:
            rclpy.spin_once(node, timeout_sec=0.05)
            if time.monotonic() >= deadline:
                self.disconnect()
                raise EmbodimentExecutionError(
                    "no /joint_states message covered every allowlisted joint"
                )

    def observe(self) -> Mapping[str, float]:
        if self._node is None:
            raise EmbodimentExecutionError("ROS 2 bridge is not connected")
        self._rclpy.spin_once(self._node, timeout_sec=0.01)
        if self._state is None:
            raise EmbodimentExecutionError("ROS 2 bridge has no joint state")
        return dict(self._state)

    def _message(self, joint_names: Sequence[str], point_data: Mapping[str, Any]) -> Any:
        message = self._trajectory_type()
        message.joint_names = list(joint_names)
        point = self._point_type()
        point.positions = [float(value) for value in point_data["positions"]]
        point.velocities = [float(value) for value in point_data["velocities"]]
        point.effort = [float(value) for value in point_data["effort"]]
        point.time_from_start.sec, point.time_from_start.nanosec = _duration_parts(
            float(point_data["time_from_start"])
        )
        message.points = [point]
        return message

    def send_trajectory(self, trajectory: Mapping[str, Any]) -> Mapping[str, float]:
        if self._node is None:
            raise EmbodimentExecutionError("ROS 2 bridge is not connected")
        if not self._physical_execution_enabled:
            raise EmbodimentExecutionError("physical execution is disabled for this adapter")
        for item in trajectory["points"]:
            self._publisher.publish(self._message(trajectory["joint_names"], item))
        duration = float(trajectory["points"][-1]["time_from_start"])
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            self._rclpy.spin_once(self._node, timeout_sec=0.02)
        return self.observe()

    def halt(self) -> None:
        if self._node is None or self._state is None or not self._physical_execution_enabled:
            return
        try:
            self._publisher.publish(
                self._message(
                    self.joint_names,
                    {
                        "positions": [self._state[joint] for joint in self.joint_names],
                        "velocities": [0.0] * len(self.joint_names),
                        "effort": [0.0] * len(self.joint_names),
                        "time_from_start": 0.1,
                    },
                )
            )
        except Exception:
            pass

    def disconnect(self) -> None:
        node, self._node = self._node, None
        if node is not None:
            try:
                node.destroy_node()
            except Exception:
                pass
        if self._owns_rclpy and self._rclpy is not None:
            try:
                self._rclpy.shutdown()
            except Exception:
                pass
        self._owns_rclpy = False
        self._publisher = None
        self._state = None


class Ros2ControlAdapter:
    """Adapter implementing the neutral Gateway protocol over ros2_control."""

    def __init__(
        self,
        *,
        profile: Ros2ControlProfile,
        transport: Ros2ControlTransport | None = None,
        robot_family: str = "ros2-control",
        robot_id: str = "ros2-mock",
        calibration_id: str | None = None,
        initial_pose: Mapping[str, float] | None = None,
    ) -> None:
        if not robot_family.strip() or not robot_id.strip():
            raise EmbodimentContractError("robot_family and robot_id are required")
        bound = profile.digest if calibration_id is None else calibration_id
        if not is_digest(bound):
            raise EmbodimentContractError(
                "calibration_id must be the sha256 digest of the ros2_control profile"
            )
        if bound != profile.digest:
            raise EmbodimentContractError(
                "calibration_id does not bind the ros2_control profile digest"
            )
        if transport is None:
            start = initial_pose or {
                joint: min(
                    max(0.0, profile.position_limits[joint][0]),
                    profile.position_limits[joint][1],
                )
                for joint in profile.joint_names
            }
            transport = MockRos2ControlTransport(
                profile.joint_names, profile.positions(start, label="initial_pose")
            )
        hardware = getattr(transport, "hardware", None)
        if not isinstance(hardware, bool):
            raise EmbodimentContractError("transport must declare a boolean hardware flag")
        if isinstance(transport, RclpyRos2ControlBridge) and (
            transport.controller_name != profile.controller_name
            or transport.joint_names != profile.joint_names
        ):
            raise EmbodimentContractError("ROS 2 bridge does not match the bound profile")
        self.profile = profile
        self.transport = transport
        self.manifest = EmbodimentAdapterManifest(
            adapter_id="embodiment-ros2.ros2-control",
            adapter_version="1.0.0",
            robot_family=robot_family,
            robot_id=robot_id,
            calibration_id=bound,
            hardware=hardware,
            transport=f"ros2_control:{getattr(transport, 'transport_id', 'unknown')}",
        )
        self.connected = False
        self.trajectories_sent = 0

    def _require_binding(self) -> None:
        if self.manifest.calibration_id != self.profile.digest:
            raise EmbodimentExecutionError(
                "ros2_control profile digest binding is missing or changed"
            )

    def connect(self) -> None:
        self._require_binding()
        self.transport.connect()
        try:
            self.profile.positions(self.transport.observe(), label="initial_observation")
        except Exception:
            self.transport.disconnect()
            raise
        self.connected = True
        self.trajectories_sent = 0

    def observe(self) -> Mapping[str, float]:
        if not self.connected:
            raise EmbodimentExecutionError("ros2_control adapter is not connected")
        return self.profile.positions(self.transport.observe(), label="observation")

    def send_joint_target(self, target: Mapping[str, float]) -> Mapping[str, float]:
        if not self.connected:
            raise EmbodimentExecutionError("ros2_control adapter is not connected")
        self._require_binding()
        if self.trajectories_sent + 1 > self.profile.max_trajectories_per_run:
            raise EmbodimentExecutionError("trajectory step budget exceeded")
        current = self.profile.positions(self.transport.observe(), label="current")
        trajectory = self.profile.trajectory(current, target)
        self.trajectories_sent += 1
        sent = self.transport.send_trajectory(trajectory)
        return self.profile.positions(sent, label="sent_observation")

    def halt(self) -> None:
        self.transport.halt()

    def disconnect(self) -> None:
        try:
            self.transport.disconnect()
        finally:
            self.connected = False
