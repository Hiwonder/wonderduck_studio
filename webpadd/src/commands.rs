//! Browser command handling and control-session handoff.

use super::*;

pub(super) async fn calibrate_tof(
    State(state): State<AppState>,
    axum::Json(params): axum::Json<proto::TofCalibrationParams>,
) -> axum::Json<proto::IntentResult> {
    let result = timeout(ACTION_TIMEOUT, async {
        let stream = UnixStream::connect(&state.socket).await.map_err(|error| error.to_string())?;
        let (read, mut write) = stream.into_split();
        send_request(&mut BufReader::new(read), &mut write, 1, &proto::Call::RobotCalibrateTof(params)).await
    }).await;
    axum::Json(match result {
        Ok(Ok(result)) => result,
        error => {
            tracing::warn!(?error, "ToF calibration request failed");
            proto::IntentResult::refused("ToF 校准请求失败，请重试")
        }
    })
}

pub(super) async fn leave_studio_workspace(session: u64, request_id: u64, return_tracking_head_home: bool, state: &AppState) -> ServerMessage {
    let failure = |reason| ServerMessage::StudioLeaveResult { request_id, accepted: false, reason: Some(reason) };
    let generation = {
        let mut control = state.control.lock().await;
        if control.owner != Some(session) {
            return ServerMessage::StudioLeaveResult { request_id, accepted: true, reason: None };
        }
        control.owner_closing = true;
        control.active = false;
        control.last_input = None;
        control.head_position = None;
        control.head_tracking_started = false;
        control.motion_tracking = None;
        control.coordinated_tracking_started = false;
        control.maze = None;
        control.vision_pending = None;
        control.human_generation
    };
    let mut return_error = None;
    if return_tracking_head_home && state.status.borrow().motion_enabled != Some(false)
        && state.status.borrow().limp != Some(true) && state.status.borrow().fallen != Some(true)
    {
        // The existing wire action stops autonomous motion before returning both head joints.
        match lease_request(state, session, generation, proto::HumanControlAction::PersonFollowHome).await {
            Ok(result) if result.accepted => {
                let home = &duck_control::hx::PHYSICAL_HOME_ENCODER_TARGETS[6..8];
                let mut status = state.status.clone();
                let mut last_sequence = status.borrow_and_update().head_feedback_sequence;
                let wait = async {
                    let mut arrivals = 0;
                    let mut heartbeat = tokio::time::interval(Duration::from_millis(200));
                    loop {
                        tokio::select! {
                            _ = heartbeat.tick() => {
                                let result = lease_request(state, session, generation, proto::HumanControlAction::Refresh).await?;
                                if !result.accepted {
                                    return Err("头部回位被其他操控中断".into());
                                }
                                continue;
                            }
                            result = status.changed() => result.map_err(|_| "舵机状态连接已关闭".to_owned())?,
                        }
                        let snapshot = status.borrow_and_update().clone();
                        if !snapshot.robotd_connected { return Err("机器人状态连接已断开".into()); }
                        if snapshot.head_feedback_sequence == last_sequence { continue; }
                        last_sequence = snapshot.head_feedback_sequence;
                        if snapshot.head_feedback.is_some_and(|(measured, target)|
                            (0..2).all(|axis| measured[axis].abs_diff(home[axis]) <= 20
                                && target[axis] == home[axis]))
                        { arrivals += 1; } else { arrivals = 0; }
                        if arrivals >= 2 { return Ok(()); }
                    }
                };
                return_error = match timeout(Duration::from_secs(8), wait).await {
                    Ok(Ok(())) => None,
                    Ok(Err(error)) => Some(error),
                    Err(_) => Some("头部回位超时，请检查舵机并重试".into()),
                };
            }
            // Another controller has taken over; never steal its lease to reposition the head.
            Ok(result) if result.reason.as_deref() == Some("not_owner") => {}
            Ok(result) => return_error = Some(result.reason.unwrap_or_else(|| "无法让头部回位".into())),
            Err(error) => return_error = Some(error),
        }
    }
    let result = lease_request(state, session, generation, proto::HumanControlAction::Abandon).await;
    {
        let mut control = state.control.lock().await;
        if control.owner == Some(session) && control.human_generation == generation {
            control.lose_human_control();
        }
    }
    match result {
        Ok(result) if result.accepted || result.reason.as_deref() == Some("not_owner") => {
            match return_error {
                Some(reason) => failure(reason),
                None => ServerMessage::StudioLeaveResult { request_id, accepted: true, reason: None },
            }
        }
        Ok(result) => failure(result.reason.unwrap_or_else(|| "无法停止当前页面的控制".into())),
        Err(error) => failure(error),
    }
}

pub(super) async fn dispatch_save_settings(
    request_id: u64, requested: settings::Settings, vision_base: Option<settings::VisionSettings>,
    state: &AppState,
) -> ServerMessage {
    let error = |reason| ServerMessage::SettingsResult {request_id, accepted: false, reason: Some(reason)};
    if !requested.valid() {
        return error("页面参数无效，未保存".into());
    }
    let mut guard = state.settings.lock().await;
    let mut pending = guard.clone();
    match tokio::task::spawn_blocking(move || pending.save(requested, vision_base).map(|()| pending)).await {
        Ok(Ok(saved)) => {
            *guard = saved;
            ServerMessage::SettingsResult {request_id, accepted: true, reason: None}
        },
        Ok(Err(reason)) => error(format!("参数保存失败：{reason}")),
        Err(reason) => error(format!("参数保存任务失败：{reason}")),
    }
}

pub(super) async fn dispatch_save_head_settings(request_id: u64, requested: settings::HeadTrackingSettings, state: &AppState) -> ServerMessage {
    let error = |reason| ServerMessage::SettingsResult { request_id, accepted: false, reason: Some(reason) };
    if !requested.valid() { return error("头部追踪参数无效，未保存".into()); }
    let mut guard = state.head_settings.lock().await;
    let mut pending = guard.clone();
    match tokio::task::spawn_blocking(move || pending.save(requested).map(|()| pending)).await {
        Ok(Ok(saved)) => { *guard = saved; ServerMessage::SettingsResult { request_id, accepted: true, reason: None } }
        Ok(Err(reason)) => error(format!("参数保存失败：{reason}")),
        Err(reason) => error(format!("参数保存任务失败：{reason}")),
    }
}

pub(super) async fn dispatch_save_coordinated_settings(request_id: u64, scope: settings::TrackingScope, requested: settings::CoordinatedTrackingSettings, state: &AppState) -> ServerMessage {
    let error = |reason| ServerMessage::SettingsResult { request_id, accepted: false, reason: Some(reason) };
    if !requested.valid() { return error("联合追踪参数无效，未保存".into()); }
    let store = match scope { settings::TrackingScope::Target => &state.coordinated_settings,
        settings::TrackingScope::Person => &state.person_coordinated_settings,
        settings::TrackingScope::PickupAfter => &state.pickup_after_settings };
    let mut guard = store.lock().await;
    let mut pending = guard.clone();
    match tokio::task::spawn_blocking(move || pending.save(requested).map(|()| pending)).await {
        Ok(Ok(saved)) => { *guard = saved; ServerMessage::SettingsResult { request_id, accepted: true, reason: None } }
        Ok(Err(reason)) => error(format!("参数保存失败：{reason}")),
        Err(reason) => error(format!("参数保存任务失败：{reason}")),
    }
}

pub(super) async fn dispatch_save_tracking_phases(request_id: u64, scope: settings::TrackingScope, requested: settings::TrackingPhaseSettings, state: &AppState) -> ServerMessage {
    let error = |reason| ServerMessage::SettingsResult { request_id, accepted: false, reason: Some(reason) };
    let store = match scope { settings::TrackingScope::Target => &state.tracking_phases,
        settings::TrackingScope::Person => &state.person_tracking_phases,
        settings::TrackingScope::PickupAfter => &state.pickup_after_phases };
    let mut guard = store.lock().await;
    let mut pending = guard.clone();
    match tokio::task::spawn_blocking(move || pending.save(requested).map(|()| pending)).await {
        Ok(Ok(saved)) => { *guard = saved; ServerMessage::SettingsResult { request_id, accepted: true, reason: None } }
        Ok(Err(reason)) => error(format!("分阶段参数保存失败：{reason}")),
        Err(reason) => error(format!("分阶段参数保存任务失败：{reason}")),
    }
}

pub(super) async fn dispatch_save_mouth_sound(request_id: u64, sound: String, state: &AppState) -> ServerMessage {
    let error = |reason| ServerMessage::SettingsResult { request_id, accepted: false, reason: Some(reason) };
    let mut guard = state.mouth_settings.lock().await;
    let mut pending = guard.clone();
    let directory = state.mouth_sound_directory.clone();
    match tokio::task::spawn_blocking(move || pending.save(sound, &directory).map(|()| pending)).await {
        Ok(Ok(saved)) => {
            state.control.lock().await.set_mouth_sound(saved.value.clone());
            *guard = saved;
            ServerMessage::SettingsResult { request_id, accepted: true, reason: None }
        }
        Ok(Err(reason)) => error(format!("嘴部声音未保存：{reason}")),
        Err(reason) => error(format!("嘴部声音保存任务失败：{reason}")),
    }
}

pub(super) async fn dispatch_save_color(request_id: u64, name: String, preset: settings::ColorPreset, state: &AppState) -> ServerMessage {
    let error = |reason| ServerMessage::SettingsResult { request_id, accepted: false, reason: Some(reason) };
    let mut guard = state.color_presets.lock().await;
    let mut pending = guard.clone();
    match tokio::task::spawn_blocking(move || pending.save(name, preset).map(|()| pending)).await {
        Ok(Ok(saved)) => { *guard = saved; ServerMessage::SettingsResult { request_id, accepted: true, reason: None } }
        Ok(Err(reason)) => error(format!("颜色未保存：{reason}")),
        Err(reason) => error(format!("颜色保存任务失败：{reason}")),
    }
}

pub(super) async fn dispatch_delete_color(request_id: u64, name: String, state: &AppState) -> ServerMessage {
    let error = |reason| ServerMessage::SettingsResult { request_id, accepted: false, reason: Some(reason) };
    let mut guard = state.color_presets.lock().await;
    let mut pending = guard.clone();
    match tokio::task::spawn_blocking(move || pending.delete(name).map(|()| pending)).await {
        Ok(Ok(saved)) => { *guard = saved; ServerMessage::SettingsResult { request_id, accepted: true, reason: None } }
        Ok(Err(reason)) => error(format!("颜色未删除：{reason}")),
        Err(reason) => error(format!("颜色删除任务失败：{reason}")),
    }
}

pub(super) async fn dispatch_maze(session: u64, params: proto::MazeParams, state: &AppState) -> ServerMessage {
    let response = |accepted, reason| ServerMessage::MazeResult { action: params.action, accepted, reason };
    if !state.capabilities.tof_enabled {
        return response(false, Some("ToF 已停用，避障行走不可用".into()));
    }
    if !params.valid() { return response(false, Some("迷宫参数无效".into())); }
    if params.action == proto::MotionTrackingAction::Start
        && let Err(reason) = acquire_human(session, state).await
    { return response(false, Some(reason)); }
    let (reply, receiver) = oneshot::channel();
    let generation = {
        let mut control = state.control.lock().await;
        if control.owner != Some(session) || !control.human_held || !control.connected || control.owner_closing {
            return response(false, Some("控制连接不可用".into()));
        }
        if state.commands.try_send(RobotCommand::Request {
            calls: vec![proto::Call::RobotMaze(params)], sit_on_loss: false,
            generation: Some(control.human_generation), created: Instant::now(), reply,
        }).is_err() { return response(false, Some("迷宫指令发送失败".into())); }
        control.human_actions += 1;
        control.human_generation
    };
    let (accepted, reason) = match timeout(ACTION_TIMEOUT, receiver).await {
        Ok(Ok(Ok(result))) => (result.accepted, result.reason),
        Ok(Ok(Err(error))) => (false, Some(error)),
        _ => (false, Some("迷宫指令超时".into())),
    };
    let mut control = state.control.lock().await;
    control.human_actions -= 1;
    if control.owner == Some(session) && control.human_generation == generation {
        control.maze = (accepted && params.action != proto::MotionTrackingAction::Stop)
            .then_some(params);
        if control.maze.is_none() { control.owner_idle_since = Some(Instant::now()); }
    }
    response(accepted, reason)
}

pub(super) async fn dispatch_motion_tracking(session: u64, mut params: proto::MotionTrackingParams, state: &AppState) -> ServerMessage {
    if params.action == proto::MotionTrackingAction::Start
        && params.line_speed.is_some() && params.initial_pitch.is_none()
    {
        params.initial_pitch = Some(state.settings.lock().await.value.as_ref()
            .and_then(|settings| settings.vision.as_ref())
            .map_or_else(|| settings::VisionSettings::default().line_pitch, |vision| vision.line_pitch)
            .unwrap_or(duck_control::hx::PHYSICAL_HOME_ENCODER_TARGETS[6]));
    }
    let response = |accepted, reason| ServerMessage::MotionTrackingResult { action: params.action, accepted, reason };
    if !params.valid() {
        return response(false, Some("目标坐标或 PID 参数无效".into()));
    }
    if params.action == proto::MotionTrackingAction::Start
        && let Err(reason) = acquire_human(session, state).await
    { return response(false, Some(reason)); }
    let (reply, receiver) = oneshot::channel();
    let generation = {
        let mut control = state.control.lock().await;
        if control.owner != Some(session) || !control.human_held || !control.connected || control.owner_closing {
            return response(false, Some("控制连接不可用".into()));
        }
        if params.action != proto::MotionTrackingAction::Stop && params.line_speed.is_some()
            && control.peers.get(&session).and_then(|peer| peer.vision_binding)
                .is_some_and(|binding| binding.source == crate::vision_relay::Source::Color)
        {
            params.target = crate::vision_relay::current_line(&control).and_then(|frame| frame.line);
        }
        if params.action != proto::MotionTrackingAction::Update {
            control.vision_generation = control.vision_generation.wrapping_add(1);
            control.vision_pending = None;
        }
        if state.commands.try_send(RobotCommand::Request {
            calls: vec![proto::Call::RobotMotionTracking(params)], sit_on_loss: false,
            generation: Some(control.human_generation), created: Instant::now(), reply,
        }).is_err() {
            return response(false, Some("追踪指令发送失败".into()));
        }
        control.human_actions += 1;
        control.human_generation
    };
    let (accepted, reason) = match timeout(ACTION_TIMEOUT, receiver).await {
        Ok(Ok(Ok(result))) => (result.accepted, result.reason),
        Ok(Ok(Err(error))) => (false, Some(error)),
        _ => (false, Some("追踪指令超时".into())),
    };
    let mut control = state.control.lock().await;
    control.human_actions -= 1;
    if control.owner == Some(session) && control.human_generation == generation {
        control.motion_tracking = (accepted && params.action != proto::MotionTrackingAction::Stop)
            .then_some(params);
        if control.motion_tracking.is_none() { control.owner_idle_since = Some(Instant::now()); }
    }
    response(accepted, reason)
}

pub(super) async fn dispatch_head_tracking(session: u64, params: proto::HeadTrackingParams, state: &AppState) -> ServerMessage {
    let response = |accepted, reason| ServerMessage::HeadTrackingResult { action: params.action, accepted, reason };
    if !params.valid() { return response(false, Some("目标坐标或头部 PID 参数无效".into())); }
    if params.action == proto::MotionTrackingAction::Start
        && let Err(reason) = acquire_human(session, state).await
    { return response(false, Some(reason)); }
    let (reply, receiver) = oneshot::channel();
    let generation = {
        let mut control = state.control.lock().await;
        if control.owner != Some(session) || !control.human_held || !control.connected || control.owner_closing {
            return response(false, Some("控制连接不可用".into()));
        }
        if params.action == proto::MotionTrackingAction::Update && !control.head_tracking_started {
            return response(false, Some("本网页尚未启动头部追踪".into()));
        }
        if state.commands.try_send(RobotCommand::Request {
            calls: vec![proto::Call::RobotHeadTracking(params)], sit_on_loss: false,
            generation: Some(control.human_generation), created: Instant::now(), reply,
        }).is_err() { return response(false, Some("头部追踪指令发送失败".into())); }
        if params.action == proto::MotionTrackingAction::Stop {
            control.head_tracking_started = false;
            control.head_position = None;
        } else if params.pitch_position.is_some() && control.head_position.is_some() {
            control.head_position = params.pitch_position;
        }
        control.human_actions += 1;
        control.human_generation
    };
    let (accepted, reason) = match timeout(ACTION_TIMEOUT, receiver).await {
        Ok(Ok(Ok(result))) => (result.accepted, result.reason),
        Ok(Ok(Err(error))) => (false, Some(error)),
        _ => (false, Some("头部追踪指令超时".into())),
    };
    let mut control = state.control.lock().await;
    control.human_actions -= 1;
    if control.owner == Some(session) && control.human_generation == generation {
        match params.action {
            proto::MotionTrackingAction::Start => {
                control.head_tracking_started = accepted;
                control.head_position = if accepted { params.pitch_position } else { None };
            }
            proto::MotionTrackingAction::Update if !accepted => {
                control.head_tracking_started = false;
                control.head_position = None;
            }
            _ => {}
        }
    }
    response(accepted, reason)
}

pub(super) async fn dispatch_coordinated_tracking(session: u64, mut params: proto::CoordinatedTrackingParams, state: &AppState) -> ServerMessage {
    let action = params.action;
    let person_follow = params.stop_area_px.is_some();
    let response = |accepted, reason| ServerMessage::CoordinatedTrackingResult {
        action, accepted, reason, awaiting_input: false,
    };
    if !params.valid() { return response(false, Some("目标、相机或联合追踪参数无效".into())); }
    if params.action == proto::MotionTrackingAction::Start
        && let Err(error) = claim_human(session, state).await
    {
        let awaiting_input = error == ControlClaimError::AwaitingInput;
        return ServerMessage::CoordinatedTrackingResult {
            action, accepted: false, reason: Some(error.into()), awaiting_input,
        };
    }
    let (reply, receiver) = oneshot::channel();
    let (human_generation, tracking_generation, desired_params) = {
        let mut control = state.control.lock().await;
        if control.owner != Some(session) || !control.human_held || !control.connected || control.owner_closing {
            return response(false, Some("控制连接不可用".into()));
        }
        if action == proto::MotionTrackingAction::Update && !control.coordinated_tracking_started {
            return response(false, Some("本网页尚未启动联合追踪".into()));
        }
        let mut desired_params = params.clone();
        // Once a native recognition stream is bound, browser samples are never
        // allowed to overwrite a newer locally captured frame.
        if action != proto::MotionTrackingAction::Stop {
            desired_params.target = None;
            if let Some(frame) = crate::vision_relay::current_frame(&control, &params) {
                params.target = frame.target;
            } else {
                params.target = None;
                params.camera = None;
            }
        }
        if matches!(action, proto::MotionTrackingAction::Start | proto::MotionTrackingAction::Stop) {
            control.vision_generation = control.vision_generation.wrapping_add(1);
            control.vision_pending = None;
            if action == proto::MotionTrackingAction::Stop {
                control.coordinated_tracking_started = false;
                control.coordinated_params = None;
            }
            if let Some(recorder) = &control.person_vision_record { recorder.set_following(false); }
            if let Some(recorder) = &control.target_vision_record { recorder.set_following(false); }
        }
        let human_generation = control.human_generation;
        let tracking_generation = control.vision_generation;
        if state.commands.try_send(RobotCommand::Request {
            calls: vec![proto::Call::RobotCoordinatedTracking(params.clone())], sit_on_loss: false,
            generation: Some(control.human_generation), created: Instant::now(), reply,
        }).is_err() { return response(false, Some("联合追踪指令发送失败".into())); }
        if action == proto::MotionTrackingAction::Update {
            control.coordinated_params = Some(desired_params.clone());
        } else if action == proto::MotionTrackingAction::Stop {
            control.coordinated_tracking_started = false;
            control.coordinated_params = None;
        }
        control.human_actions += 1;
        (human_generation, tracking_generation, desired_params)
    };
    let (accepted, reason) = match timeout(ACTION_TIMEOUT, receiver).await {
        Ok(Ok(Ok(result))) => (result.accepted, result.reason),
        Ok(Ok(Err(error))) => (false, Some(error)),
        _ => (false, Some("联合追踪指令超时".into())),
    };
    let mut control = state.control.lock().await;
    control.human_actions -= 1;
    if control.owner == Some(session) && control.human_generation == human_generation
        && control.vision_generation == tracking_generation
    {
        match action {
            proto::MotionTrackingAction::Start => {
                control.coordinated_tracking_started = accepted;
                control.coordinated_params = accepted.then_some(desired_params);
                if let Some(recorder) = &control.person_vision_record {
                    recorder.set_following(accepted && person_follow);
                }
                if let Some(recorder) = &control.target_vision_record {
                    recorder.set_following(accepted && !person_follow);
                }
            },
            proto::MotionTrackingAction::Update if !accepted => {
                control.coordinated_tracking_started = false;
                if let Some(recorder) = &control.person_vision_record { recorder.set_following(false); }
                if let Some(recorder) = &control.target_vision_record { recorder.set_following(false); }
            },
            _ => {}
        }
    }
    response(accepted, reason)
}

pub(super) async fn dispatch_low_voltage(_session: u64, _params: proto::LowVoltageParams, _state: &AppState) -> ServerMessage {
    ServerMessage::Error { message: "低电压保护参数固定，不支持修改".into() }
}

pub(super) async fn dispatch_speed(
    session: u64,
    linear_speed: f64,
    turn_speed: f64,
    state: &AppState,
) -> ServerMessage {
    if !linear_speed.is_finite()
        || linear_speed < MIN_LINEAR_SPEED
        || !turn_speed.is_finite()
        || !(0.0..=MAX_ANGULAR).contains(&turn_speed)
    {
        return ServerMessage::Error {
            message: format!("线速度范围0～{MAX_LINEAR} m/s，转向范围0～{MAX_ANGULAR} rad/s"),
        };
    }
    let _update = state.manual_speed_lock.lock().await;
    if state.control.lock().await.owner.is_some_and(|owner| owner != session) {
        return ServerMessage::Error { message: "控制权已被其他设备占用".into() };
    }
    let limits = proto::ManualSpeed { linear: linear_speed, turn: turn_speed };
    update_manual_speed(session, state, proto::ManualSpeedParams { limits: Some(limits), debug: None }).await
}

pub(super) async fn dispatch_speed_debug(session: u64, enabled: bool, state: &AppState) -> ServerMessage {
    let _update = state.manual_speed_lock.lock().await;
    update_manual_speed(session, state, proto::ManualSpeedParams { limits: None, debug: Some(enabled) }).await
}

async fn update_manual_speed(session: u64, state: &AppState, params: proto::ManualSpeedParams) -> ServerMessage {
    let Ok(status) = robot_manual_speed(&state.socket, params).await else {
        return ServerMessage::Error { message: "共享速度上限设置失败".into() };
    };
    let mut control = state.control.lock().await;
    control.update_manual_speed(status);
    ServerMessage::Controls { controls: control.view_for(Some(session), Instant::now()) }
}

pub(super) async fn robot_manual_speed(socket: &Path, params: proto::ManualSpeedParams) -> Result<proto::ManualSpeedResult, String> {
    let deadline = Duration::from_millis(500);
    timeout(deadline, async {
        let (read, mut write) = UnixStream::connect(socket).await.map_err(|error| error.to_string())?.into_split();
        let mut reader = BufReader::new(read);
        send_request_timed(&mut reader, &mut write, 1,
            &proto::Call::RobotManualSpeed(params), deadline).await
    }).await.map_err(|_| "设置共享速度上限超时".to_owned())?
}

pub(super) async fn dispatch_obstacle(
    session: u64,
    params: proto::ObstacleParams,
    state: &AppState,
) -> ServerMessage {
    if !state.capabilities.tof_enabled {
        return ServerMessage::Error { message: "ToF 已停用，自动避障不可用".into() };
    }
    if !(proto::OBSTACLE_MIN_THRESHOLD_MM..=proto::OBSTACLE_MAX_THRESHOLD_MM)
        .contains(&params.threshold_mm)
        || params.clear_delay_ms > proto::OBSTACLE_MAX_CLEAR_DELAY_MS
    {
        return ServerMessage::Error {
            message: "避障距离或延时超出范围".into(),
        };
    }
    let _guard = state.obstacle_lock.lock().await;
    let (reply, receiver) = oneshot::channel();
    {
        let control = state.control.lock().await;
        if control.owner.is_some_and(|owner| owner != session) || !control.connected || control.obstacle.is_none() {
            return ServerMessage::Error {
                message: "控制连接不可用，避障设置未生效".into(),
            };
        }
        if state
            .commands
            .try_send(RobotCommand::Request {
                calls: vec![proto::Call::RobotSetObstacle(params)],
                sit_on_loss: false,
                generation: None,
                created: Instant::now(),
                reply,
            })
            .is_err()
        {
            return ServerMessage::Error {
                message: "避障设置发送失败".into(),
            };
        }
    }
    match timeout(ACTION_TIMEOUT * 3, receiver).await {
        Ok(Ok(Ok(result))) if result.accepted => {
            let mut control = state.control.lock().await;
            control.obstacle = Some(params);
            ServerMessage::ObstacleSettings { settings: params }
        }
        Ok(Ok(Ok(result))) => ServerMessage::Error {
            message: result.reason.unwrap_or_else(|| "机器人拒绝避障设置".into()),
        },
        Ok(Ok(Err(error))) => {
            state.control.lock().await.obstacle = None;
            ServerMessage::Error { message: format!("避障设置失败：{error}") }
        }
        _ => {
            state.control.lock().await.obstacle = None;
            ServerMessage::Error { message: "避障设置超时".into() }
        }
    }
}

pub(super) async fn dispatch_action(session: u64, action: Action, model_id: Option<&str>, state: &AppState) -> ServerMessage {
    if action == Action::CustomModel && !model_id.is_some_and(proto::is_custom_model_id) {
        return action_result(action, Err("自定义模型无效".into()));
    }
    if action == Action::Shutdown {
        if let Err(reason) = acquire_human(session, state).await {
            return action_result(action, Err(reason));
        }
        let result = timeout(Duration::from_millis(400), async {
            let stream = UnixStream::connect(&state.socket).await.map_err(|error| error.to_string())?;
            let (read, mut write) = stream.into_split();
            let mut reader = BufReader::new(read);
            send_request::<proto::IntentResult>(&mut reader, &mut write, 1, &proto::Call::RobotShutdown).await
        }).await.unwrap_or_else(|_| Err("关机请求超时".into()));
        return action_result(action, result);
    }
    if action == Action::Stop {
        state.control.lock().await.stops_pending += 1;
        let result = timeout(Duration::from_millis(400), async {
            let stream = UnixStream::connect(&state.socket).await.map_err(|error| error.to_string())?;
            let (read, mut write) = stream.into_split();
            let mut reader = BufReader::new(read);
            send_request::<proto::IntentResult>(&mut reader, &mut write, 1, &proto::Call::RobotStop).await
        }).await.unwrap_or_else(|_| Err("停止请求超时".into()));
        let mut control = state.control.lock().await;
        control.stops_pending -= 1;
        if result.as_ref().is_ok_and(|response| response.accepted) {
            control.lose_human_control();
            control.human_owner = None;
            for peer in control.peers.values_mut() {
                peer.require_neutral();
            }
        }
        return action_result(action, result);
    }
    if let Err(reason) = acquire_human(session, state).await {
        return action_result(action, Err(reason));
    }
    let generation = {
        let mut control = state.control.lock().await;
        if control.owner != Some(session) {
            return ServerMessage::Error {
                message: "control lease lost".into(),
            };
        }
        if !control.connected || !control.armed || control.owner_closing || control.stops_pending != 0 {
            return action_result(action, Err("请等待机器人连接并松开所有控制，再操作".into()));
        }
        if action == Action::CenterHead {
            let now = Instant::now();
            if !control.center_head(&state.status.borrow(), now) {
                return action_result(action, Err("当前无法回中，请松开头部摇杆并确认运动控制已就绪".into()));
            }
        }
        if let Some(mode) = action.mode() {
            let calls = control.set_mode(mode);
            enqueue_notifications(&state.commands, calls, Some(control.human_generation));
            return ServerMessage::Controls {
                controls: control.view_for(Some(session), Instant::now()),
            };
        }
        if matches!(action, Action::PrepareDrive | Action::ManualPrepareDrive) {
            let calls = control.set_mode(MotionMode::Drive);
            enqueue_notifications(&state.commands, calls, Some(control.human_generation));
        }
        if matches!(
            action,
            Action::Stop | Action::Relax | Action::Home | Action::Rest | Action::Shutdown
        ) {
            control.cancel();
            if control.human_held {
                let mut calls = control.set_mode(MotionMode::Drive);
                calls.push(proto::Call::RobotSound(proto::SoundParams {
                    tag: proto::SoundTag::Wheee,
                    hold: Some(false),
                }));
                enqueue_notifications(&state.commands, calls, Some(control.human_generation));
            }
        }
        control.human_actions += 1;
        control.human_generation
    };
    let result = if action == Action::CenterHead {
        let reply = lease_request(state, session, generation, proto::HumanControlAction::CenterHead)
            .await.map(|reply| proto::IntentResult { accepted: reply.accepted, reason: reply.reason });
        action_result(action, reply)
    } else {
        run_action(action, generation, state, model_id).await
    };
    let mut control = state.control.lock().await;
    control.human_actions -= 1;
    if control.owner == Some(session) && control.human_generation == generation && !control.input.requests_control() {
        control.owner_idle_since = Some(Instant::now());
    }
    result
}

pub(super) async fn acquire_human(session: u64, state: &AppState) -> Result<(), String> {
    claim_human(session, state).await.map_err(String::from)
}

async fn claim_human(session: u64, state: &AppState) -> Result<(), ControlClaimError> {
    let generation = {
        let mut control = state.control.lock().await;
        if !control.claim(session, Instant::now())? {
            return Ok(());
        }
        control.human_generation
    };
    let result = lease_request(state, session, generation, proto::HumanControlAction::AcquireIfFree).await;
    let mut control = state.control.lock().await;
    if control.owner != Some(session) || control.human_generation != generation {
        return Err(ControlClaimError::Rejected("操作已失效，请重新操作".into()));
    }
    control.human_acquiring = false;
    match result {
        Ok(result) if result.accepted && control.human_held => Ok(()),
        Ok(result) => {
            control.lose_human_control();
            Err(ControlClaimError::Rejected(match result.reason.as_deref() {
                Some("busy") => "控制权已被其他设备占用".into(),
                Some("robot_busy") => "机器人正在执行动作或尚未准备好".into(),
                Some("tracking_active") => "自主追踪或避障行走正在控制机器人。".into(),
                _ => result.reason.unwrap_or_else(|| "控制权繁忙，请松开所有控制后重新操作".into()),
            }))
        }
        Err(error) => {
            control.lose_human_control();
            Err(ControlClaimError::Rejected(error))
        }
    }
}

pub(super) async fn lease_request(
    state: &AppState,
    session: u64,
    generation: u64,
    action: proto::HumanControlAction,
) -> Result<HumanControlResult, String> {
    let (reply, receiver) = oneshot::channel();
    state
        .commands
        .send(RobotCommand::Lease {
            session,
            generation,
            action,
            reply,
        })
        .await
        .map_err(|_| "控制连接不可用".to_owned())?;
    timeout(ACTION_TIMEOUT, receiver)
        .await
        .map_err(|_| "控制权请求超时".to_owned())?
        .map_err(|_| "控制连接已关闭".to_owned())?
}

fn action_result(action: Action, result: Result<proto::IntentResult, String>) -> ServerMessage {
    match result {
        Ok(result) => ServerMessage::ActionResult {
            name: action,
            accepted: result.accepted,
            reason: result.reason,
        },
        Err(reason) => ServerMessage::ActionResult {
            name: action,
            accepted: false,
            reason: Some(reason),
        },
    }
}

async fn drive_prepare_calls(socket: &Path, deadline: Duration) -> Result<Vec<proto::Call>, String> {
    let policies: proto::PoliciesResult = timeout(deadline, async {
        let stream = UnixStream::connect(socket).await.map_err(|error| error.to_string())?;
        let (read, mut write) = stream.into_split();
        let mut reader = BufReader::new(read);
        send_request_timed(&mut reader, &mut write, 1, &proto::Call::RobotPolicies, deadline).await
    }).await.map_err(|_| "读取机器人启动状态超时".to_owned())??;
    let (Some(homed), Some(enabled), Some(phase)) =
        (policies.homed, policies.motion_enabled, policies.rest_phase) else {
            return Err("机器人启动状态不可用，请稍后重试".into());
        };
    if phase == proto::RestPhase::Resting {
        return Err("机器人正在休息，请等待休息完成".into());
    }
    let mut calls = Vec::new();
    if !homed || phase != proto::RestPhase::Idle {
        calls.push(proto::Call::RobotInit);
    }
    if !enabled || phase != proto::RestPhase::Idle {
        calls.push(proto::Call::RobotEnable(proto::EnableParams { on: true, toggle: false }));
    }
    Ok(calls)
}

pub(super) async fn perform_action(action: Action, generation: u64, state: &AppState) -> ServerMessage {
    run_action(action, generation, state, None).await
}

async fn run_action(action: Action, generation: u64, state: &AppState, model_id: Option<&str>) -> ServerMessage {
    let calls = if matches!(action, Action::PrepareDrive | Action::ManualPrepareDrive) {
        let deadline = if action == Action::ManualPrepareDrive { Duration::from_secs(2) } else { Duration::from_millis(400) };
        match drive_prepare_calls(&state.socket, deadline).await {
            Ok(calls) if calls.is_empty() && action == Action::PrepareDrive => {
                let mut control = state.control.lock().await;
                if control.human_generation != generation || !control.human_held {
                    return action_result(action, Err("控制权已失效，请重新操作".into()));
                }
                control.up = true;
                return action_result(action, Ok(proto::IntentResult::accepted()));
            }
            Ok(calls) => calls,
            Err(error) => return action_result(action, Err(error)),
        }
    } else {
        match (action, model_id) {
            (Action::CustomModel, Some(id)) => vec![proto::Call::RobotDo(proto::DoParams { skill: id.to_owned() })],
            _ => action.calls(),
        }
    };
    if calls.is_empty() && !matches!(action, Action::SitOnLoss | Action::ManualPrepareDrive) {
        return action_result(action, Err("该按键未绑定动作".into()));
    }
    let (reply, receiver) = oneshot::channel();
    let command = if action == Action::ManualPrepareDrive {
        let control = state.control.lock().await;
        let Some(session) = control.owner.filter(|_| control.human_generation == generation) else {
            return action_result(action, Err("控制权已失效，请重新操作".into()));
        };
        RobotCommand::ManualStart { session, generation, calls, created: Instant::now(), reply }
    } else {
        RobotCommand::Request {
            calls,
            sit_on_loss: action == Action::SitOnLoss,
            generation: if action == Action::Stop {
                None
            } else {
                Some(generation)
            },
            created: Instant::now(),
            reply,
        }
    };
    if state.commands.try_send(command).is_err()
    {
        return action_result(action, Err("robot command queue unavailable".into()));
    }
    let action_timeout = if action == Action::ManualPrepareDrive { REARM_TIMEOUT + ACTION_TIMEOUT * 3 } else { ACTION_TIMEOUT * 3 };
    let result = match timeout(action_timeout, receiver).await {
        Ok(Ok(result)) => result,
        Ok(Err(_)) => Err("robot command worker stopped".into()),
        Err(_) => Err("robotd action timed out".into()),
    };
    if result.as_ref().is_ok_and(|r| r.accepted) {
        let mut control = state.control.lock().await;
        if control.human_generation == generation
            && matches!(action, Action::Init | Action::PrepareDrive | Action::ManualPrepareDrive | Action::Home)
        {
            control.up = true;
        }
        if control.human_generation == generation
            && matches!(action, Action::Relax | Action::Rest | Action::Shutdown)
        {
            control.up = false;
        }
    }
    action_result(action, result)
}

pub(super) async fn release_session(session: u64, state: &AppState) {
    let generation = {
        let mut control = state.control.lock().await;
        control.peers.remove(&session);
        if control.owner != Some(session) { return; }
        control.owner_closing = true;
        control.active = false;
        control.last_input = None;
        control.head_position = None;
        control.vision_pending = None;
        control.human_generation
    };
    let result = lease_request(state, session, generation, proto::HumanControlAction::Abandon).await;
    let mut control = state.control.lock().await;
    if control.owner == Some(session) && control.human_generation == generation {
        control.lose_human_control();
    }
    if let Err(error) = result { tracing::warn!(session, %error, "control disconnect cleanup failed"); }
}
