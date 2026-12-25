from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Optional

from backend.asr_dashscope import (
    test_aliyun_connection,
    transcribe_meeting as transcribe_meeting_dashscope,
)
from backend.asr_openai import (
    test_openai_asr_connection,
    transcribe_meeting_openai,
)
from backend.compressor import ProcCallback
from backend.config import (
    AppConfig,
    is_local_asr_url,
    validate_and_normalize_openai_asr_base_url,
)
from backend.models import SpeakerInfo, TestAsrRequest, TranscriptSegment

logger = logging.getLogger("meetnote.asr.router")

ASR_PROVIDER_ALIYUN = "aliyun_dashscope"
ASR_PROVIDER_OPENAI = "openai_compatible"


def get_asr_provider_label(provider: str) -> str:
    if provider == ASR_PROVIDER_OPENAI:
        return "OpenAI 兼容接口"
    return "阿里云百炼 DashScope"


def get_active_asr_summary(cfg: AppConfig) -> dict[str, str]:
    provider = cfg.asr_provider or ASR_PROVIDER_ALIYUN
    if provider == ASR_PROVIDER_OPENAI:
        model = (cfg.openai_asr_model or "").strip() or "whisper-1"
    else:
        provider = ASR_PROVIDER_ALIYUN
        model = (cfg.aliyun_asr_model or "").strip() or "paraformer-v2"
    return {
        "provider": provider,
        "provider_label": get_asr_provider_label(provider),
        "model": model,
    }


def validate_asr_config(cfg: AppConfig) -> None:
    """Validate active ASR provider credentials & endpoint with clear Chinese guidance."""
    provider = cfg.asr_provider or ASR_PROVIDER_ALIYUN
    if provider == ASR_PROVIDER_OPENAI:
        try:
            norm_base = validate_and_normalize_openai_asr_base_url(cfg.openai_asr_base_url)
        except ValueError as exc:
            raise RuntimeError(f"{exc}，请在「设置 → 语音识别 (ASR)」中修正后再试") from exc
        if not (cfg.openai_asr_model or "").strip():
            raise RuntimeError("未配置 OpenAI 兼容 ASR 模型名称，请在「设置 → 语音识别 (ASR)」中填入后再试")
        if not (cfg.openai_asr_api_key or "").strip() and not is_local_asr_url(norm_base):
            raise RuntimeError(
                "未配置 OpenAI 兼容 ASR API Key，请在「设置 → 语音识别 (ASR)」中填入后再试（本机 127.0.0.1/localhost 服务可留空）"
            )
        return

    if not (cfg.aliyun_api_key or "").strip():
        raise RuntimeError("未配置阿里云百炼 API Key，请在「设置 → 语音识别 (ASR)」中填入后再试")


async def transcribe_meeting(
    meeting_dir: Path,
    cfg: AppConfig,
    on_progress: Optional[Callable[[int, str], None]] = None,
    on_proc: Optional[ProcCallback] = None,
) -> tuple[list[TranscriptSegment], dict[str, str], list[SpeakerInfo]]:
    """
    Unified ASR entry point dispatching to Aliyun DashScope or OpenAI-compatible ASR engine.
    Returns identical (segments, speakers_map, speaker_stats) regardless of engine.
    """
    validate_asr_config(cfg)
    info = get_active_asr_summary(cfg)
    logger.info(
        "asr_router dispatch: meeting=%s provider=%s model=%s track_mode=%s",
        meeting_dir.name,
        info["provider"],
        info["model"],
        cfg.asr_track_mode,
    )
    if info["provider"] == ASR_PROVIDER_OPENAI:
        return await transcribe_meeting_openai(
            meeting_dir=meeting_dir,
            cfg=cfg,
            on_progress=on_progress,
            on_proc=on_proc,
        )
    return await transcribe_meeting_dashscope(
        meeting_dir=meeting_dir,
        cfg=cfg,
        on_progress=on_progress,
        on_proc=on_proc,
    )


async def test_asr_connection(
    cfg: AppConfig,
    req: Optional[TestAsrRequest] = None,
) -> dict[str, Any]:
    """
    Unified ASR connectivity test for `POST /api/settings/test-asr`.
    Accepts optional unsaved form overrides (provider-specific or generic keys) or tests saved config.
    """
    provider = (req.asr_provider if req and req.asr_provider else cfg.asr_provider) or ASR_PROVIDER_ALIYUN
    if provider == ASR_PROVIDER_OPENAI:
        base_url = None
        api_key = None
        model = None
        prompt = None
        if req is not None:
            base_url = (
                req.openai_asr_base_url
                if req.openai_asr_base_url is not None and req.openai_asr_base_url.strip()
                else req.base_url
            )
            api_key = req.openai_asr_api_key if req.openai_asr_api_key is not None else req.api_key
            model = (
                req.openai_asr_model
                if req.openai_asr_model is not None and req.openai_asr_model.strip()
                else req.model
            )
            prompt = req.openai_asr_prompt
        return await test_openai_asr_connection(
            cfg=cfg,
            base_url=base_url,
            api_key=api_key,
            model=model,
            prompt=prompt,
        )

    api_key = None
    base_url = None
    model = None
    if req is not None:
        api_key = req.aliyun_api_key if req.aliyun_api_key is not None else req.api_key
        base_url = (
            req.aliyun_base_url
            if req.aliyun_base_url is not None and req.aliyun_base_url.strip()
            else req.base_url
        )
        model = (
            req.aliyun_asr_model
            if req.aliyun_asr_model is not None and req.aliyun_asr_model.strip()
            else req.model
        )
    return await test_aliyun_connection(
        cfg=cfg,
        api_key=api_key,
        base_url=base_url,
        model=model,
    )
