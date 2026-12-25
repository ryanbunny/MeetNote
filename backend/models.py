from __future__ import annotations

from typing import Any, Literal, Optional
from pydantic import AliasChoices, BaseModel, Field, field_validator

PipelineStage = Literal[
    "recording",
    "waiting_rejoin",
    "queued",
    "compressing",
    "transcribing",
    "summarizing",
    "completed",
    "failed",
]

ArchiveStatus = Literal["idle", "archiving", "done", "failed"]


class SampleClip(BaseModel):
    begin_ms: int
    end_ms: int
    text: str = ""


class TranscriptSegment(BaseModel):
    id: str
    speaker_id: str          # e.g. "me", "remote_0", "remote_1"
    speaker_name: str        # user-editable display name e.g. "我", "发言人 A", "张总"
    source: Literal["mic", "remote", "mixed"] = "remote"
    begin_ms: int
    end_ms: int
    text: str


class SpeakerInfo(BaseModel):
    speaker_id: str
    display_name: str
    source: Literal["mic", "remote", "mixed"] = "remote"
    segment_count: int = 0
    duration_ms: int = 0
    sample_begin_ms: int = 0
    sample_end_ms: int = 0
    sample_clips: list[SampleClip] = Field(default_factory=list)


class SpeakerHint(BaseModel):
    speaker_id: str
    suggested_name: str
    confidence: float = 0.7
    evidence_segment_id: Optional[str] = None
    reason: str = ""


class ActionItem(BaseModel):
    id: str
    text: str
    assignee_speaker_id: Optional[str] = None
    assignee_name: str = "待明确"
    due_date: str = "待明确"
    timestamp_ms: int = 0
    segment_id: Optional[str] = None
    done: bool = False


class Bookmark(BaseModel):
    id: str
    timestamp_ms: int
    kind: Literal["highlight", "todo", "question"] = "highlight"
    note: str = ""
    created_at: str = ""


class CompressionStats(BaseModel):
    preset: str = ""
    codec: str = ""
    raw_bytes: int = 0
    final_bytes: int = 0
    saved_percent: float = 0.0
    encode_seconds: float = 0.0
    width: int = 0
    height: int = 0
    duration_seconds: float = 0.0


class MeetingMeta(BaseModel):
    id: str
    title: str
    created_at: str
    stopped_at: Optional[str] = None
    mode: str = "tencent_app"
    target_title: str = ""
    stage: PipelineStage = "recording"
    stage_message: str = ""
    progress: int = 0
    error: Optional[str] = None

    duration_seconds: float = 0.0
    has_video: bool = False
    video_ready: bool = False
    archive_status: ArchiveStatus = "idle"
    has_audio: bool = False
    has_transcript: bool = False
    has_summary: bool = False

    compression: CompressionStats = Field(default_factory=CompressionStats)
    speakers: dict[str, str] = Field(default_factory=dict)  # speaker_id -> display_name
    speaker_stats: list[SpeakerInfo] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    word_count: int = 0
    exported_path: Optional[str] = None
    auto_started: bool = False
    part_count: int = 1
    rejoin_deadline: Optional[str] = None
    pinned: bool = False
    archived: bool = False
    transcript_edited: bool = False
    disk_bytes: int = 0
    extra: dict[str, Any] = Field(default_factory=dict)


class StartRecordingRequest(BaseModel):
    title: Optional[str] = None
    mode: Optional[Literal["tencent_app", "display", "window"]] = None
    display_id: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("display_id", "displayId"),
    )
    window_id: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("window_id", "windowId"),
    )
    fps: Optional[int] = None
    auto_started: bool = False
    force_new: bool = False
    mic_device_uid: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("mic_device_uid", "micDeviceUid"),
    )
    capture_mic: Optional[bool] = Field(
        default=None,
        validation_alias=AliasChoices("capture_mic", "captureMic"),
    )
    capture_system_audio: Optional[bool] = Field(
        default=None,
        validation_alias=AliasChoices("capture_system_audio", "captureSystemAudio"),
    )
    video_source_mode: Optional[Literal["auto", "meeting_window", "display"]] = Field(
        default=None,
        validation_alias=AliasChoices("video_source_mode", "videoSourceMode"),
    )


class MicTestStartRequest(BaseModel):
    device_uid: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("device_uid", "deviceUid"),
    )
    duration_sec: int = Field(
        default=15,
        ge=3,
        le=60,
        validation_alias=AliasChoices("duration_sec", "durationSec"),
    )


class StopRecordingRequest(BaseModel):
    skip_grace: bool = False


class SetVideoSourceRequest(BaseModel):
    source: Literal["auto", "meeting_window", "display"]
    display_id: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("display_id", "displayId"),
    )


class MergeMeetingsRequest(BaseModel):
    meeting_ids: list[str]
    title: Optional[str] = None
    retranscribe: bool = True
    delete_sources: bool = True


class RenameSpeakerRequest(BaseModel):
    speaker_id: str
    new_name: str


class MergeSpeakersRequest(BaseModel):
    source_speaker_id: str
    target_speaker_id: str


class UpdateSegmentRequest(BaseModel):
    text: Optional[str] = None
    speaker_id: Optional[str] = None


class CreateBookmarkRequest(BaseModel):
    timestamp_ms: int = Field(ge=0)
    kind: Literal["highlight", "todo", "question"] = "highlight"
    note: str = ""


class CreateActionItemRequest(BaseModel):
    text: str = Field(min_length=1)
    assignee_speaker_id: Optional[str] = None
    assignee_name: Optional[str] = None
    due_date: str = ""
    timestamp_ms: int = Field(default=0, ge=0)
    segment_id: Optional[str] = None


class UpdateActionItemRequest(BaseModel):
    done: Optional[bool] = None
    text: Optional[str] = None
    due_date: Optional[str] = None
    assignee_speaker_id: Optional[str] = None
    assignee_name: Optional[str] = None


class RegenerateSummaryRequest(BaseModel):
    template: Optional[Literal["standard", "tech_review", "weekly_sync", "custom"]] = None
    custom_prompt: Optional[str] = None
    model: Optional[str] = None
    sync: bool = False


class UpdateMeetingRequest(BaseModel):
    title: Optional[str] = None
    tags: Optional[list[str]] = None
    pinned: Optional[bool] = None
    archived: Optional[bool] = None


class CleanExportResponse(BaseModel):
    plain_text: str
    clean_markdown: str
    rich_html: str


class SlimMeetingResponse(BaseModel):
    ok: bool = True
    freed_bytes: int = 0
    meeting: MeetingMeta


class StorageMeetingItem(BaseModel):
    id: str
    title: str
    created_at: str
    pinned: bool = False
    archived: bool = False
    has_video: bool = False
    video_bytes: int = 0
    audio_bytes: int = 0
    other_bytes: int = 0
    total_bytes: int = 0


class StorageSummaryResponse(BaseModel):
    total_bytes: int = 0
    free_disk_bytes: int = 0
    meeting_count: int = 0
    items: list[StorageMeetingItem] = Field(default_factory=list)


class SystemHealthResponse(BaseModel):
    version: str
    platform: str = "darwin"
    control_channel: str = "uds"
    ffmpeg_ok: bool
    ffmpeg_version: str
    svtav1_ok: bool
    sqlite_ok: bool
    codesign_authority: str
    menubar_connected: bool
    permissions: dict[str, Any] = Field(default_factory=dict)
    log_size_bytes: int = 0
    asr_provider: str = "aliyun_dashscope"
    asr_model: str = "paraformer-v2"


class SystemLogsResponse(BaseModel):
    lines: list[str] = Field(default_factory=list)
    log_path: str
    size_bytes: int = 0


class UpdateSettingsRequest(BaseModel):
    asr_provider: Optional[Literal["aliyun_dashscope", "openai_compatible"]] = None
    aliyun_api_key: Optional[str] = None
    aliyun_base_url: Optional[str] = None
    aliyun_asr_model: Optional[str] = None
    openai_asr_base_url: Optional[str] = None
    openai_asr_api_key: Optional[str] = None
    clear_openai_asr_api_key: Optional[bool] = None
    openai_asr_model: Optional[str] = None
    openai_asr_prompt: Optional[str] = None
    asr_track_mode: Optional[Literal["dual_track", "mixed_single"]] = None
    asr_language_hints: Optional[list[str]] = None
    asr_speaker_count_hint: Optional[int] = Field(default=None, ge=2, le=100)
    asr_hotwords: Optional[list[str]] = None

    llm_api_key: Optional[str] = None
    llm_base_url: Optional[str] = None
    llm_model: Optional[str] = None
    llm_enable_thinking: Optional[bool] = None
    llm_temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    llm_max_tokens: Optional[int] = Field(default=None, ge=256, le=32768)
    minutes_template: Optional[Literal["standard", "tech_review", "weekly_sync", "custom"]] = None
    custom_minutes_prompt: Optional[str] = None

    capture_mode: Optional[Literal["tencent_app", "display", "window"]] = None
    tencent_video_source_mode: Optional[Literal["auto", "meeting_window"]] = None
    capture_fps: Optional[int] = Field(default=None, ge=1, le=30)
    capture_max_width: Optional[int] = Field(default=None, ge=640, le=3840)
    capture_max_height: Optional[int] = Field(default=None, ge=480, le=2160)
    capture_mic: Optional[bool] = None
    capture_system_audio: Optional[bool] = None
    mic_device_uid: Optional[str] = None
    compression_preset: Optional[Literal["av1_ultra", "hevc_balanced", "hevc_fast"]] = None
    delete_raw_after_compress: Optional[bool] = None

    auto_record_tencent: Optional[bool] = None
    auto_stop_on_leave: Optional[bool] = None
    auto_record_delay_sec: Optional[int] = Field(default=None, ge=1, le=60)
    auto_stop_delay_sec: Optional[int] = Field(default=None, ge=3, le=300)

    rejoin_grace_enabled: Optional[bool] = None
    rejoin_grace_seconds: Optional[int] = Field(default=None, ge=30, le=900)
    rejoin_auto_merge_window_minutes: Optional[int] = Field(default=None, ge=1, le=60)

    theme: Optional[Literal["system", "light", "dark"]] = None

    export_dir: Optional[str] = None
    auto_export_markdown: Optional[bool] = None
    my_display_name: Optional[str] = None

    @field_validator("asr_speaker_count_hint", mode="before")
    @classmethod
    def _coerce_empty_speaker_hint(cls, v: Any) -> Any:
        if v in ("", None, 0, "0"):
            return None
        return v

    @field_validator("asr_hotwords", mode="before")
    @classmethod
    def _coerce_hotwords(cls, v: Any) -> Any:
        if isinstance(v, str):
            import re
            return [w.strip() for w in re.split(r"[,，\n]+", v) if w.strip()]
        return v

    @field_validator("asr_language_hints", mode="before")
    @classmethod
    def _coerce_language_hints(cls, v: Any) -> Any:
        if isinstance(v, str):
            import re
            items = [w.strip() for w in re.split(r"[,，\s]+", v) if w.strip()]
            return items or ["zh", "en"]
        if isinstance(v, list):
            items = [str(w).strip() for w in v if str(w).strip()]
            return list(dict.fromkeys(items)) or ["zh", "en"]
        return v

    @field_validator("mic_device_uid", mode="before")
    @classmethod
    def _coerce_mic_device_uid(cls, v: Any) -> Any:
        if v is None:
            return None
        s = str(v).strip()
        return s or None


class TestAliyunRequest(BaseModel):
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None


class TestAsrRequest(BaseModel):
    asr_provider: Optional[Literal["aliyun_dashscope", "openai_compatible"]] = None
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    aliyun_api_key: Optional[str] = None
    aliyun_base_url: Optional[str] = None
    aliyun_asr_model: Optional[str] = None
    openai_asr_api_key: Optional[str] = None
    openai_asr_base_url: Optional[str] = None
    openai_asr_model: Optional[str] = None
    openai_asr_prompt: Optional[str] = None


class TestLlmRequest(BaseModel):
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    enable_thinking: Optional[bool] = None


ListModelsKind = Literal["asr_aliyun", "asr_openai", "llm"]
ListModelsSource = Literal["remote", "curated", "fallback"]


class ListModelsRequest(BaseModel):
    kind: ListModelsKind
    base_url: Optional[str] = None
    api_key: Optional[str] = None


class ModelOption(BaseModel):
    id: str
    label: str
    description: str = ""
    badge: str = ""


class ListModelsResponse(BaseModel):
    ok: bool
    kind: ListModelsKind
    source: ListModelsSource
    latency_ms: int = 0
    recommended: list[ModelOption] = Field(default_factory=list)
    others: list[ModelOption] = Field(default_factory=list)
    total: int = 0
    message: str = ""
