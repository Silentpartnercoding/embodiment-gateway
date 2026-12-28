# Robotics stack notes (save for later)

Record of the Candy evaluation of the "20 free robotics repos" thread
(@Sprytixl) against Embodiment Gateway, kept so later work can pick it up
without re-doing the review. Nothing here changes the Gateway core: the core
stays hardware-neutral and does not import ROS 2, MuJoCo, LeRobot, or any
simulator. Every integration below lives, or would live, in an adapter.

## Keep / already covered

- **LeRobot** — already covered by `adapters/so101`, which is the only
  package that knows LeRobot, Feetech motors, ports, and calibration. Hardware
  support is opt-in through `embodiment-so101[hardware]`.
- **MuJoCo** (Apache-2.0) — already covered for humanoid simulation by
  `adapters/berkeley-humanoid-lite`. Exact status found in that adapter:
  - It does not depend on the `mujoco` Python package directly and does not
    vendor upstream code. `OfficialMujocoBackend` lazily imports
    `MujocoSimulator` from the upstream
    `berkeley_humanoid_lite.environments` package, pinned to Berkeley
    Humanoid Lite source revision
    `984741a3623c93b0583ccfdc479f1f8b1c4d900e` (assets
    `fc90fedd008b1e56a22e3c5221548d6b24f49707`, low-level
    `652777cc7c49884e7cd7ddfada758dc1979bf627`).
  - The upstream simulator needs `torch` for its action tensors.
  - `HumanoidLiteSimulationProfile` accepts backends `mujoco`,
    `isaaclab`, and `mock`; the profile digest fills `calibration_id`.
  - CI uses `MockHumanoidLiteBackend`; the adapter is always
    `hardware=false`.
  - A standalone, digest-pinned MuJoCo adapter (deterministic headless CPU
    simulation for reproducible receipts) is not built yet; add one only if a
    non-humanoid MuJoCo model needs gating.

## Borrow (implemented)

- **ROS 2 + ros2_control** (Apache-2.0) — implemented as `adapters/ros2`
  (`embodiment-ros2`). It sends bounded joint trajectories to a
  `ros2_control` `JointTrajectoryController`, so one gateway adapter can
  gate any ROS 2 arm, rover, or other joint-commanded robot. The default
  transport is a ROS-free mock; the `rclpy` bridge is lazy and explicit.
  See [`adapters/ros2/README.md`](../adapters/ros2/README.md).

## Watch / save for later

- **Genesis** (`Genesis-Embodied-AI/Genesis`, Apache-2.0) — fast,
  Python-native physics and world simulation; a candidate if high-speed
  parallel simulation rollouts are needed later.
- **Isaac Lab** — only when GPU clusters are available and needed.

## Deferred / skip for now

- **01 BUILD** (`KiCad`, `FreeCAD`, `ODrive`, `PlatformIO`) and
  **02 BOOT** (`Zephyr`, `ESP-IDF`, `micro-ROS`): only needed when
  designing custom circuit boards and firmware. Off-the-shelf robots such as
  the SO-101 skip all of it. Licenses vary by project; check each before use.
- **03 SEE** (`librealsense`, `OpenCV`, `Open3D`, `Ultralytics YOLO`):
  perception only; defer until an adapter needs depth or vision input.
  **License risk: Ultralytics YOLO is AGPL-3.0**, which carries obligations
  for commercial or network-served use unless a commercial license is bought.
- **04 MOVE** (`Nav2`, `MoveIt 2`, `PX4`): defer until targeting wheeled
  rovers (Nav2), complex multi-axis collision planning (MoveIt 2), or drones
  (PX4). These would sit behind the ROS 2 adapter's controller boundary, not
  inside the Gateway core.
