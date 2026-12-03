//! Robot status subscriptions and health updates.

use super::*;
use tokio::time::{Instant as TokioInstant, sleep_until};

// The subscription requests 10 Hz. Allow ten missed periods before reconnecting.
const STATE_FRAME_TIMEOUT: Duration = Duration::from_secs(1);

pub(super) async fn policy_status_worker(socket: PathBuf, status_tx: watch::Sender<BrowserStatus>) {
    loop {
        if let Err(error) = run_policy_status_stream(&socket, &status_tx).await {
            if status_tx.borrow().motion_enabled.is_some() {
                tracing::warn!(%error, "motion status unavailable");
            } else {
                tracing::debug!(%error, "could not refresh rest and policy state");
            }
        }
        status_tx.send_modify(|status| {
            status.rest_phase = None;
            status.motion_enabled = None;
            status.motion_homed = None;
            status.active_skill = None;
            status.sitting = None;
            status.last_skill_timeout = None;
        });
        tokio::time::sleep(CONNECT_RETRY).await;
    }
}

async fn run_policy_status_stream(socket: &Path, status_tx: &watch::Sender<BrowserStatus>) -> Result<(), String> {
    let stream = UnixStream::connect(socket).await.map_err(|error| error.to_string())?;
    let (read, mut write) = stream.into_split();
    let mut reader = BufReader::new(read);
    let mut id = 40_000;
    loop {
        let policies: proto::PoliciesResult = timeout(
            Duration::from_millis(400),
            send_request(&mut reader, &mut write, id, &proto::Call::RobotPolicies),
        ).await.map_err(|_| "policy status timed out".to_owned())??;
        id += 1;
        status_tx.send_modify(|status| {
            status.rest_phase = policies.rest_phase;
            status.motion_enabled = policies.motion_enabled;
            status.motion_homed = policies.homed;
            status.active_skill = policies.active_skill;
            status.sitting = policies.sitting;
            status.last_skill_timeout = policies.last_skill_timeout;
            status.power_status_sequence = status.power_status_sequence.wrapping_add(1);
        });
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

pub(super) async fn status_stream_worker(socket: PathBuf, status_tx: watch::Sender<BrowserStatus>) {
    loop {
        let reason = match run_status_stream(&socket, &status_tx).await {
            Ok(()) => "robotd status stream stopped".to_owned(),
            Err(error) => error,
        };
        if status_tx.borrow().robotd_connected {
            tracing::warn!(%reason, "robot telemetry interrupted");
        }
        status_tx.send_modify(|status| {
            status.robotd_connected = false;
            status.connection_error = Some(reason);
            status.skills.clear();
            status.policy_unavailable = None;
            status.policy = None;
            status.imu_gyro = None;
            status.imu_quat = None;
            status.current_velocity = None;
            status.fallen = None;
            status.limp = None;
            status.loop_hz = None;
            status.loop_missed = None;
            status.bus_read_timeouts = None;
            status.tracking_phase = None;
            status.pickup_stage = None;
            status.head_feedback = None;
            status.head_positions = None;
            status.head_positions_at = None;
        });
        tokio::time::sleep(CONNECT_RETRY).await;
    }
}

pub(super) async fn obstacle_status_worker(socket: PathBuf, status_tx: watch::Sender<BrowserStatus>, control: Arc<Mutex<ControlState>>, lock: Arc<Mutex<()>>) {
    loop {
        if let Err(error) = run_obstacle_status_stream(&socket, &status_tx, &control, &lock).await {
            tracing::debug!(%error, "could not refresh single-zone distance");
        }
        let _guard = lock.lock().await;
        control.lock().await.obstacle = None;
        status_tx.send_modify(|status| {
            status.tof_distance_mm = None;
            status.tof_sensor_status = None;
            status.obstacle_active = None;
        });
        drop(_guard);
        tokio::time::sleep(CONNECT_RETRY).await;
    }
}

pub(super) async fn low_voltage_status_worker(socket: PathBuf, status_tx: watch::Sender<BrowserStatus>, lock: Arc<Mutex<()>>) {
    loop {
        if let Err(error) = run_low_voltage_status_stream(&socket, &status_tx, &lock).await {
            tracing::debug!(%error, "could not refresh low-voltage status");
        }
        tokio::time::sleep(CONNECT_RETRY).await;
    }
}

async fn run_low_voltage_status_stream(socket: &Path, status_tx: &watch::Sender<BrowserStatus>, lock: &Mutex<()>) -> Result<(), String> {
    let guard = lock.lock().await;
    let stream = match UnixStream::connect(socket).await {
        Ok(stream) => stream,
        Err(error) => {
            status_tx.send_modify(|status| status.low_voltage = None);
            return Err(format!("cannot reach robotd: {error}"));
        }
    };
    drop(guard);
    let (read, mut write) = stream.into_split();
    let mut reader = BufReader::new(read);
    let mut id = 30_000;
    loop {
        let guard = lock.lock().await;
        let result: proto::LowVoltageStatus = match timeout(
            Duration::from_millis(400),
            send_request(&mut reader, &mut write, id, &proto::Call::RobotLowVoltageStatus),
        ).await {
            Ok(Ok(result)) => result,
            Ok(Err(error)) => {
                status_tx.send_modify(|status| status.low_voltage = None);
                return Err(error);
            }
            Err(_) => {
                status_tx.send_modify(|status| status.low_voltage = None);
                return Err("low voltage status timed out".into());
            }
        };
        id += 1;
        status_tx.send_modify(|status| status.low_voltage = Some(BrowserLowVoltage {
            settings: result.settings,
            voltage_v: result.voltage_v,
            low_for_ms: result.low_for_ms,
            warning_active: result.warning_active,
            triggered: result.triggered,
        }));
        drop(guard);
        tokio::time::sleep(HEALTH_PERIOD).await;
    }
}

async fn run_obstacle_status_stream(
    socket: &Path,
    status_tx: &watch::Sender<BrowserStatus>,
    control: &Mutex<ControlState>,
    lock: &Mutex<()>,
) -> Result<(), String> {
    let stream = UnixStream::connect(socket)
        .await
        .map_err(|error| format!("cannot reach robotd: {error}"))?;
    let (read, mut write) = stream.into_split();
    let mut reader = BufReader::new(read);
    let mut id = 20_000;
    loop {
        let _guard = lock.lock().await;
        let obstacle: proto::ObstacleStatus = timeout(Duration::from_millis(400), send_request(
            &mut reader,
            &mut write,
            id,
            &proto::Call::RobotObstacleStatus,
        )).await.map_err(|_| "obstacle status timed out".to_string())??;
        id += 1;
        control.lock().await.obstacle = Some(proto::ObstacleParams {
            enabled: obstacle.enabled,
            threshold_mm: obstacle.threshold_mm,
            clear_delay_ms: obstacle.clear_delay_ms,
        });
        status_tx.send_modify(|status| {
            status.tof_distance_mm = obstacle.distance_mm;
            status.tof_sensor_status = Some(obstacle.sensor_status);
            status.obstacle_active = Some(obstacle.active);
        });
        drop(_guard);
        tokio::time::sleep(OBSTACLE_PERIOD).await;
    }
}

pub(super) async fn run_status_stream(
    socket: &Path,
    status_tx: &watch::Sender<BrowserStatus>,
) -> Result<(), String> {
    let stream = UnixStream::connect(socket)
        .await
        .map_err(|error| format!("cannot reach robotd at {}: {error}", socket.display()))?;
    let (read, mut write) = stream.into_split();
    let mut reader = BufReader::new(read);

    let subscription: proto::SubscribeResult = send_request(
        &mut reader,
        &mut write,
        10_002,
        &proto::Call::RobotSubscribe(proto::SubscribeParams {
            hz: Some(STATUS_STREAM_HZ),
            ..Default::default()
        }),
    )
    .await?;
    if !subscription.accepted {
        return Err("robotd refused the status subscription".to_owned());
    }

    let skills = subscription_skills(&subscription);
    status_tx.send_modify(|status| {
        status.policy_unavailable = subscription.unavailable;
        status.skills = skills;
    });

    let mut line = String::new();
    let mut deadline = TokioInstant::now() + STATE_FRAME_TIMEOUT;
    loop {
        line.clear();
        let bytes = tokio::select! {
            biased;
            _ = sleep_until(deadline) => return Err("robotd state stream timed out".to_owned()),
            result = reader.read_line(&mut line) => result.map_err(|error| format!("could not read robot state: {error}"))?,
        };
        if bytes == 0 {
            return Err("robotd closed the status stream".to_owned());
        }
        let Ok(request) = serde_json::from_str::<proto::Request>(&line) else {
            continue;
        };
        let Some(state) = request.as_state() else {
            continue;
        };
        deadline = TokioInstant::now() + STATE_FRAME_TIMEOUT;
        status_tx.send_modify(|status| {
            status.robotd_connected = true;
            status.connection_error = None;
            update_status_from_state(status, &state);
        });
    }
}

pub(super) fn subscription_skills(subscription: &proto::SubscribeResult) -> Vec<String> {
    let mut skills = subscription.skills.clone();
    skills.retain(|skill| !skill.is_empty());
    if subscription.ground_pick.is_some() && !skills.iter().any(|skill| skill == "ground_pick") {
        skills.push("ground_pick".into());
    }
    if subscription.sitstand.is_some() && !skills.iter().any(|skill| skill == "sit_toggle") {
        skills.push("sit_toggle".into());
    }
    skills
}

pub(super) fn update_status_from_state(status: &mut BrowserStatus, state: &proto::RobotState) {
    status.head_feedback_sequence = status.head_feedback_sequence.wrapping_add(1);
    status.head_positions = duck_control::manual_head::measured_position(state);
    status.head_feedback = status.head_positions.and_then(|measured| {
        let target = |joint| duck_control::hx::encode_position(joint, *state.targets.get(joint)?).ok();
        Some((measured, [target(6)?, target(7)?]))
    });
    status.head_positions_at = status.head_positions.map(|_| Instant::now());
    status.policy = Some(state.policy.clone());
    status.tracking_phase = state.tracking_phase;
    status.pickup_stage = state.pickup_stage;
    status.loop_hz = Some(state.control_loop.hz);
    status.loop_missed = Some(state.control_loop.missed);
    status.imu_gyro = state.imu.map(|imu| imu.gyro);
    status.imu_quat = state.imu.map(|imu| imu.quat);
    status.fallen = Some(state.safety.fallen);
    status.limp = Some(state.safety.limp);
    status.current_velocity = Some(state.movement.applied);
}

pub(super) async fn health_worker(socket: PathBuf, status_tx: watch::Sender<BrowserStatus>) {
    loop {
        match read_health(&socket).await {
            Ok((health, mode)) => {
                if let Err(error) = &mode {
                    tracing::debug!(%error, "could not refresh robot mode");
                }
                status_tx.send_modify(|status| {
                    update_status_from_health(status, &health);
                    status.robot_mode = mode.ok().map(|value| value.mode);
                });
            }
            Err(error) => {
                status_tx.send_modify(|status| {
                    clear_status_health(status);
                    status.robot_mode = None;
                });
                tracing::debug!(error = %error, "could not refresh robot health");
            }
        }
        tokio::time::sleep(HEALTH_PERIOD).await;
    }
}

async fn read_health(socket: &Path) -> Result<(proto::HealthResult, Result<proto::ModeResult, String>), String> {
    let stream = UnixStream::connect(socket)
        .await
        .map_err(|error| format!("cannot reach robotd at {}: {error}", socket.display()))?;
    let (read, mut write) = stream.into_split();
    let mut reader = BufReader::new(read);
    let health = send_request(&mut reader, &mut write, 10_003, &proto::Call::RobotHealth).await?;
    let mode = send_request(&mut reader, &mut write, 10_004, &proto::Call::RobotMode).await;
    Ok((health, mode))
}

pub(super) fn update_status_from_health(status: &mut BrowserStatus, health: &proto::HealthResult) {
    status.wing_flap_enabled = health.wing_flap_enabled;
    status.healthy = Some(health.healthy);
    status.health_degraded = Some(health.degraded);
    status.health_reason = health.reason.clone();
    status.battery_volts = health.battery.map(|battery| battery.volts);
    status.battery_percent = health.battery.map(|battery| battery.percent);
    status.motor_name = health.motors.as_ref().map(|motors| motors.hottest.clone());
    status.motor_id = health.motors.as_ref().and_then(|motors| {
        duck_control::model::joint_index(&motors.hottest).map(|index| duck_control::JOINT_IDS[index])
    });
    status.motor_temp_c = health.motors.as_ref().map(|motors| motors.max_c);
    status.cpu_temp_c = health.cpu_temp_c;
    status.health_loop_hz = health.control_loop.as_ref().and_then(|control| control.achieved_hz);
    status.health_loop_missed = health.control_loop.as_ref().map(|control| control.missed);
    status.bus_read_timeouts = health.bus.read_timeouts;
}

pub(super) fn clear_status_health(status: &mut BrowserStatus) {
    status.wing_flap_enabled = false;
    status.healthy = None;
    status.health_degraded = None;
    status.health_reason = None;
    status.battery_volts = None;
    status.battery_percent = None;
    status.motor_name = None;
    status.motor_id = None;
    status.motor_temp_c = None;
    status.cpu_temp_c = None;
    status.health_loop_hz = None;
    status.health_loop_missed = None;
    status.bus_read_timeouts = None;
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::net::UnixListener;

    async fn accept_subscription(listener: &UnixListener) -> OwnedWriteHalf {
        let (stream, _) = timeout(Duration::from_secs(3), listener.accept()).await.unwrap().unwrap();
        let (read, mut write) = stream.into_split();
        let mut request = String::new();
        BufReader::new(read).read_line(&mut request).await.unwrap();
        let request: serde_json::Value = serde_json::from_str(&request).unwrap();
        assert_eq!(request["method"], proto::method::ROBOT_SUBSCRIBE);
        let reply = serde_json::json!({
            "jsonrpc": "2.0", "id": request["id"], "result": {"accepted": true, "skills": ["walk"]},
        });
        write.write_all(format!("{reply}\n").as_bytes()).await.unwrap();
        write
    }

    #[tokio::test]
    async fn only_state_frames_keep_a_subscription_ready_and_reconnect_restores_it() {
        let path = std::env::temp_dir().join(format!("wd-state-stream-{}.sock", std::process::id()));
        let listener = UnixListener::bind(&path).unwrap();
        let (tx, mut rx) = watch::channel(BrowserStatus {
            rest_phase: Some(proto::RestPhase::Idle),
            motion_enabled: Some(true),
            motion_homed: Some(true),
            ..Default::default()
        });
        let worker = tokio::spawn(status_stream_worker(path.clone(), tx));
        let mut write = accept_subscription(&listener).await;
        let state = serde_json::json!({"jsonrpc":"2.0","method":"robot.state","params":{
            "t":1.0, "move":{"requested":[0,0,0], "applied":[0,0,0]}, "head":[0,0,0,0],
            "policy":"walk", "safety":{"fallen":false,"limp":false}, "loop":{"hz":50,"missed":0},
            "imu":{"gyro":[0,0,0], "quat":[1,0,0,0]},
            "joints":[], "targets":[]
        }});
        let frame = format!("{state}\n");
        {
            let ack = timeout(Duration::from_secs(2), rx.wait_for(|s| !s.skills.is_empty())).await.unwrap().unwrap();
            assert!(!ack.robotd_connected);
        }
        write.write_all(frame.as_bytes()).await.unwrap();
        timeout(Duration::from_secs(2), rx.wait_for(|status| status.robotd_connected))
            .await.unwrap().unwrap();
        let noise = tokio::spawn(async move {
            while write.write_all(b"{}\n").await.is_ok() {
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        });
        {
            let stale = timeout(Duration::from_secs(2), rx.wait_for(|s| !s.robotd_connected)).await.unwrap().unwrap();
            assert!(stale.connection_error.as_deref().unwrap().contains("timed out"));
            assert!(stale.imu_gyro.is_none() && stale.imu_quat.is_none() && stale.policy.is_none());
            assert_eq!(stale.rest_phase, Some(proto::RestPhase::Idle));
            assert_eq!(stale.motion_enabled, Some(true));
            assert_eq!(stale.motion_homed, Some(true));
        }
        noise.abort();
        let mut write = accept_subscription(&listener).await;
        write.write_all(frame.as_bytes()).await.unwrap();
        timeout(Duration::from_secs(2), rx.wait_for(|s| s.robotd_connected && s.policy.as_deref() == Some("walk")))
            .await.unwrap().unwrap();
        drop(write);
        let disconnected = timeout(Duration::from_secs(2), rx.wait_for(|status| !status.robotd_connected))
            .await.unwrap().unwrap();
        assert!(disconnected.policy.is_none() && disconnected.current_velocity.is_none());
        assert!(disconnected.imu_gyro.is_none() && disconnected.imu_quat.is_none());
        assert!(disconnected.fallen.is_none() && disconnected.limp.is_none());
        worker.abort();
        std::fs::remove_file(path).unwrap();
    }
}
