//! Receive bounded browser recordings and stream decoded PCM to the configured audio adapter.
use std::fs::File;
use std::io::{Seek, SeekFrom, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::time::Duration;

use axum::{body::Body, extract::{Request, State}, http::{StatusCode, header}};
use futures_util::StreamExt;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::Mutex;
use tokio::time::timeout;

const MAX_UPLOAD_BYTES: usize = 16 * 1024 * 1024;
pub(super) const MAX_RECORDING_SECONDS: u64 = 120;
const UPLOAD_TIMEOUT: Duration = Duration::from_secs(30);

pub(super) struct VoicePlayer {
    device: String,
    player: PathBuf,
    decoder: PathBuf,
    playing: Mutex<()>,
}

#[derive(Debug)]
enum VoiceError {
    Input(String),
    Output(String),
}

impl VoicePlayer {
    pub(super) fn new(device: String, player: PathBuf) -> Self {
        Self {
            device,
            player,
            decoder: "ffmpeg".into(),
            playing: Mutex::new(()),
        }
    }

    /// Play audio captured on the robot through the same output and amplifier as other sounds.
    pub(super) fn play_robot_recording(&self, mut input: File) -> Result<(), String> {
        let _guard = self.playing.blocking_lock();
        input.seek(SeekFrom::Start(0)).map_err(|error| format!("无法读取录音：{error}"))?;
        let output = Command::new(&self.player)
            .args(["-q", "-D", &self.device, "-t", "raw", "-f", "S16_LE", "-c", "2", "-r", "48000"])
            .stdin(Stdio::from(input))
            .output()
            .map_err(|error| format!("无法启动实机音频播放：{error}"))?;
        if !output.status.success() {
            return Err(format!("实机播放失败：{}", diagnostic(&output.stderr, output.status)));
        }
        Ok(())
    }

    async fn play(&self, input: File) -> Result<(), VoiceError> {
        // The independent file descriptor lets ffmpeg seek to a trailing MP4 index.
        let path = format!("/proc/{}/fd/{}", std::process::id(), input.as_raw_fd());
        let mut decoder = tokio::process::Command::new(&self.decoder)
            .kill_on_drop(true)
            .args(["-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file,pipe",
                   "-i", &path, "-map", "0:a:0", "-vn", "-t", &MAX_RECORDING_SECONDS.to_string(),
                   "-acodec", "pcm_s16le", "-f", "s16le", "-ac", "1", "-ar", "48000", "pipe:1"])
            .stdin(Stdio::null()).stdout(Stdio::piped())
            .spawn().map_err(|error| VoiceError::Output(format!("无法启动录音解码器：{error}")))?;
        let mut pcm = decoder.stdout.take().expect("piped decoder output");
        let mut first = [0; 8192];
        let count = pcm.read(&mut first).await
            .map_err(|error| VoiceError::Output(format!("无法读取解码结果：{error}")))?;
        if count == 0 {
            return Err(VoiceError::Input("录音无法解码或没有可播放内容".into()));
        }
        let mut player = tokio::process::Command::new(&self.player)
            .kill_on_drop(true)
            .args(["-q", "-D", &self.device, "-t", "raw", "-f", "S16_LE", "-c", "1", "-r", "48000"])
            .stdin(Stdio::piped()).stdout(Stdio::null())
            .spawn().map_err(|error| VoiceError::Output(format!("无法启动实机音频播放：{error}")))?;
        let mut speaker = player.stdin.take().expect("piped player input");
        let pump = async move {
            speaker.write_all(&first[..count]).await?;
            tokio::io::copy(&mut pcm, &mut speaker).await
        };
        let (_, decoded, played) = tokio::try_join!(pump, decoder.wait(), player.wait())
            .map_err(|error| VoiceError::Output(format!("发送录音到实机扬声器失败：{error}")))?;
        if !decoded.success() {
            return Err(VoiceError::Input(format!("录音解码失败：{decoded}")));
        }
        if !played.success() {
            return Err(VoiceError::Output(format!("实机播放失败：{played}")));
        }
        Ok(())
    }
}

pub(super) fn memory_file(bytes: &[u8]) -> std::io::Result<File> {
    // SAFETY: memfd_create returns an owned descriptor, which File takes ownership of.
    let descriptor = unsafe { libc::memfd_create(c"voice-message".as_ptr(), libc::MFD_CLOEXEC) };
    if descriptor < 0 {
        return Err(std::io::Error::last_os_error());
    }
    let mut file = unsafe { File::from_raw_fd(descriptor) };
    file.write_all(bytes)?;
    Ok(file)
}

fn diagnostic(stderr: &[u8], status: std::process::ExitStatus) -> String {
    let detail = String::from_utf8_lossy(stderr);
    if detail.trim().is_empty() {
        status.to_string()
    } else {
        detail.trim().to_owned()
    }
}

type HttpError = (StatusCode, String);

async fn receive(body: Body) -> Result<File, HttpError> {
    let storage_error = |error| (StatusCode::INTERNAL_SERVER_ERROR, format!("无法准备录音：{error}"));
    let mut file = tokio::fs::File::from_std(memory_file(&[]).map_err(storage_error)?);
    let mut chunks = body.into_data_stream();
    let mut size = 0;
    while let Some(chunk) = chunks.next().await {
        let chunk = chunk.map_err(|e| (StatusCode::BAD_REQUEST, format!("读取录音失败：{e}")))?;
        if chunk.len() > MAX_UPLOAD_BYTES - size {
            return Err((StatusCode::PAYLOAD_TOO_LARGE, "录音超过 16 MiB".into()));
        }
        size += chunk.len();
        file.write_all(&chunk).await.map_err(storage_error)?;
    }
    if size == 0 {
        return Err((StatusCode::BAD_REQUEST, "录音为空，请重新录制".into()));
    }
    file.flush().await.map_err(storage_error)?;
    Ok(file.into_std().await)
}

pub(super) async fn post_message(
    State(player): State<Arc<VoicePlayer>>,
    request: Request,
) -> Result<StatusCode, HttpError> {
    if request.headers().get(header::CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok()).and_then(|value| value.parse::<u64>().ok())
        .is_some_and(|size| size > MAX_UPLOAD_BYTES as u64)
    {
        return Err((StatusCode::PAYLOAD_TOO_LARGE, "录音超过 16 MiB".into()));
    }
    // Reserve the speaker before reading the body so waiting uploads cannot fill RAM.
    let _playing = player.playing.try_lock()
        .map_err(|_| (StatusCode::CONFLICT, "音频播放忙，请稍后重试".into()))?;
    let input = timeout(UPLOAD_TIMEOUT, receive(request.into_body())).await
        .map_err(|_| (StatusCode::REQUEST_TIMEOUT, "录音上传超时".into()))??;
    timeout(Duration::from_secs(MAX_RECORDING_SECONDS + 15), player.play(input)).await
        .map_err(|_| (StatusCode::SERVICE_UNAVAILABLE, "录音播放超时".into()))?
        .map(|()| StatusCode::NO_CONTENT)
        .map_err(|error| match error {
            VoiceError::Input(message) => (StatusCode::BAD_REQUEST, message),
            VoiceError::Output(message) => (StatusCode::SERVICE_UNAVAILABLE, message),
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Bytes;

    #[tokio::test]
    async fn chunked_uploads_are_checked_before_decoding() {
        let chunk = Bytes::from(vec![0; 1024 * 1024]);
        let chunks = std::iter::repeat_n(Ok::<_, std::convert::Infallible>(chunk), 17);
        let oversized = Body::from_stream(futures_util::stream::iter(chunks));
        assert_eq!(receive(oversized).await.unwrap_err().0, StatusCode::PAYLOAD_TOO_LARGE);
        assert_eq!(receive(Body::empty()).await.unwrap_err().0, StatusCode::BAD_REQUEST);
    }

    #[tokio::test]
    async fn busy_speaker_rejects_upload_before_polling_its_body() {
        let player = Arc::new(VoicePlayer::new("null".into(), "aplay".into()));
        let guard = player.playing.lock().await;
        let unread = Body::from_stream(futures_util::stream::poll_fn::<Result<Bytes, std::io::Error>, _>(
            |_| panic!("a busy speaker must leave the body unread"),
        ));
        let result = post_message(State(player.clone()), Request::new(unread)).await;
        assert_eq!(result.unwrap_err().0, StatusCode::CONFLICT);
        drop(guard);
        let result = post_message(State(player), Request::new(Body::empty())).await;
        assert_eq!(result.unwrap_err().0, StatusCode::BAD_REQUEST);
    }
}
