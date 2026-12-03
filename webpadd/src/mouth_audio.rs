use std::fs;
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};

use axum::{Json, body::Bytes, extract::State, http::StatusCode};
use duck_ipc_proto::mouth_audio::{CUSTOM, Playlist, SETTINGS, Settings};
use serde::Deserialize;

use super::{AppState, settings, voice};

pub const MAX_UPLOAD: usize = 16 * 1024 * 1024;
const MAX_WAV_SIZE: u64 = 8 * 1024 * 1024;
static NEXT_UPLOAD: AtomicU64 = AtomicU64::new(0);
type Response = Result<Json<Playlist>, (StatusCode, String)>;

pub async fn get(State(state): State<AppState>) -> Response {
    let _guard = state.mouth_playlist_lock.lock().await;
    read_playlist()
}

fn read_playlist() -> Response {
    Playlist::load().map(Json).map_err(|error| (StatusCode::INTERNAL_SERVER_ERROR,
        format!("读取嘴部音频失败：{error}")))
}

pub async fn set(State(state): State<AppState>, Json(value): Json<Settings>) -> Response {
    let _guard = state.mouth_playlist_lock.lock().await;
    let playlist = read_playlist()?.0;
    if !playlist.tracks.iter().any(|track| track.id == value.selected) {
        return Err((StatusCode::BAD_REQUEST, "所选嘴部音频不可用".into()));
    }
    settings::write_json(Path::new(SETTINGS), &value).map_err(|error|
        (StatusCode::INTERNAL_SERVER_ERROR, format!("保存嘴部音频失败：{error}")))?;
    read_playlist()
}

#[derive(Deserialize)]
struct AudioFile { name: String }

pub async fn import(State(state): State<AppState>, body: Bytes) -> Response {
    let split = body.iter().take(1024).position(|byte| *byte == b'\n')
        .ok_or((StatusCode::BAD_REQUEST, "音频文件名无效".into()))?;
    let file: AudioFile = serde_json::from_slice(&body[..split])
        .map_err(|_| (StatusCode::BAD_REQUEST, "音频文件名无效".into()))?;
    let name = Path::new(&file.name);
    let stem = name.file_stem().and_then(|stem| stem.to_str())
        .filter(|stem| !stem.is_empty() && !stem.starts_with('.') && stem.len() <= 200)
        .filter(|_| !file.name.chars().any(|c| c.is_control() || matches!(c, '/' | '\\')))
        .ok_or((StatusCode::BAD_REQUEST, "音频文件名无效".into()))?.to_owned();
    let _guard = state.mouth_playlist_lock.lock().await;
    let data = body.slice(split + 1..);
    tokio::task::spawn_blocking(move || save_clip(&stem, &data)).await
        .map_err(|error| (StatusCode::INTERNAL_SERVER_ERROR, error.to_string()))?
        .map_err(|error| (StatusCode::BAD_REQUEST, error))?;
    read_playlist()
}

fn save_clip(stem: &str, data: &[u8]) -> Result<(), String> {
    let directory = Path::new(CUSTOM);
    fs::create_dir_all(directory).map_err(|error| error.to_string())?;
    let upload = NEXT_UPLOAD.fetch_add(1, Ordering::Relaxed);
    let temporary = directory.join(format!(".upload-{}-{upload}", std::process::id()));
    let result = decode(data, &temporary).and_then(|()| {
        for attempt in 1_u64.. {
            let filename = if attempt == 1 {
                format!("{stem}.wav")
            } else {
                format!("{stem} ({attempt}).wav")
            };
            let target = directory.join(filename);
            match fs::hard_link(&temporary, target) {
                Ok(()) => return Ok(()),
                Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
                Err(error) => return Err(format!("保存自定义音频失败：{error}")),
            }
        }
        unreachable!()
    });
    let _ = fs::remove_file(&temporary);
    result
}

fn decode(data: &[u8], output: &PathBuf) -> Result<(), String> {
    let input = voice::memory_file(data).map_err(|error| error.to_string())?;
    let input = format!("/proc/{}/fd/{}", std::process::id(), input.as_raw_fd());
    let status = Command::new("ffmpeg")
        .args(["-nostdin", "-hide_banner", "-loglevel", "error", "-n",
            "-format_whitelist", "wav,mp3,aac,mov,ogg,flac,matroska,webm",
            "-protocol_whitelist", "file,pipe", "-i", &input,
            "-map", "0:a:0", "-vn", "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
            "-fs", &MAX_WAV_SIZE.to_string(), "-f", "wav"])
        .arg(output).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null())
        .status().map_err(|error| format!("无法启动音频解码器：{error}"))?;
    let size = fs::metadata(output).map_or(0, |metadata| metadata.len());
    if !status.success() || size <= 78 {
        return Err("音频无法解码或没有可播放内容".into());
    }
    if size >= MAX_WAV_SIZE {
        return Err("解码后的音频超过 8 MB".into());
    }
    Ok(())
}
