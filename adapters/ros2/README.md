# Embodiment ROS 2 (ros2_control)

This independently installable plugin connects the hardware-neutral Gateway
core contract in this repository to any robot driven by a ROS 2
`ros2_control` `JointTrajectoryController`: arms, rovers, or other
joint-commanded platforms. One adapter covers every such robot instead of one
adapter per motor controller. It implements the adapter protocol from the
Gateway core and cannot expand the approved sandbox.

The default transport is `MockRos2ControlTransport`, a deterministic,
ROS-free stand-in, so the package installs and its tests run with no ROS 2
dependency. `RclpyRos2ControlBridge` is the explicit hardware path: it
imports `rclpy`, `sensor_msgs`, and `trajectory_msgs` only when it
connects, publishes `trajectory_msgs/msg/JointTrajectory` on
`/<controller_name>/joint_trajectory`, reads `/joint_states`, and refuses
to publish motion unless `physical_execution_enabled=True`. ROS 2 itself is
installed from a ROS 2 distribution, not PyPI; the `[hardware]` extra marks
that explicit opt-in.

## Sandbox enforcement

A `Ros2ControlProfile` names the controller, the joint allowlist, per-joint
position limits, velocity limits, effort limits, the per-command trajectory
duration, the maximum trajectory duration, the maximum points per trajectory,
and the maximum trajectories per connection. Its digest occupies the gateway's
`calibration_id` slot, so a changed controller surface cannot silently reuse
an approved sandbox.

The adapter fails closed, before anything is sent, when:

- a target names a joint outside the allowlist or omits an allowlisted joint;
- a position is outside its clamp, or is not a finite number;
- the implied average velocity of a joint exceeds its velocity clamp;
- a supplied effort exceeds its effort clamp;
- the trajectory duration is non-positive or exceeds its maximum;
- the per-connection trajectory (step) budget is exhausted;
- `calibration_id` is missing, not a `sha256:` digest, or does not equal
  the profile digest, including when the profile is swapped after binding.

Receipts are produced by the Gateway core. Every v1 receipt, including failed
or not-executed runs, stays digest-sealed with `scientific_claim=false`,
`evidence_root_minted=false`, and `authority_scope=embodiment_health_only`.

It remains its own Python distribution but is developed and released from the
Embodiment Gateway repository. Run these commands from the repository root:

```bash
.venv/bin/pip install -e .
.venv/bin/pip install -e adapters/ros2
.venv/bin/python -m unittest discover -s adapters/ros2/tests -p 'test_*.py' -v
.venv/bin/embodiment-ros2 demo \
  --receipt-log /tmp/ros2-receipts.jsonl \
  --receipt-output /tmp/embodiment-inbox/ros2.receipt.json
```

Run bound files with the mock transport (default) or the ROS 2 bridge:

```bash
.venv/bin/embodiment-ros2 profile-digest profile.json
.venv/bin/embodiment-ros2 run judgment.json plan.json sandbox.json profile.json
.venv/bin/embodiment-ros2 run judgment.json plan.json sandbox.json profile.json \
  --adapter ros2 --execute-physical
```

The sandbox's `calibration_id` must equal the profile digest printed by
`profile-digest`.
