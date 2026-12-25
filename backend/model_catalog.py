from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse

import httpx

from backend.config import (
    resolve_api_key,
    AppConfig,
    is_local_asr_url,
    validate_and_normalize_http_url,
    validate_and_normalize_openai_asr_base_url,
)
from backend.models import (
    ListModelsKind,
    ListModelsResponse,
    ModelOption,
)

logger = logging.getLogger("meetnote.model_catalog")

MAX_RECOMMENDED_MODELS = 300
MAX_OTHER_MODELS = 200

_SECRET_REDACT_RE = re.compile(
    r"(Bearer\s+[A-Za-z0-9_\-\.]{6,}"
    r"|(?:sk|gsk|pk|ak|hf|xai|dashscope)[\-_][A-Za-z0-9_\-\.]{8,}"
    r"|(?:api[_\-]?key|token|secret)\s*[=:]\s*['\"]?[A-Za-z0-9_\-\.]{8,}['\"]?)",
    re.IGNORECASE,
)

# ---------------- Curated & Fallback Model Catalogs ----------------

ALIYUN_ASR_CURATED_MODELS: tuple[dict[str, str], ...] = (
    {
        "id": "paraformer-v2",
        "label": "paraformer-v2",
        "description": "多语种 · 多人声纹分离 · 云端热词表",
        "badge": "推荐",
    },
    {
        "id": "fun-asr",
        "label": "fun-asr",
        "description": "通义新一代端到端语音识别模型",
        "badge": "新一代",
    },
    {
        "id": "paraformer-8k-v2",
        "label": "paraformer-8k-v2",
        "description": "8kHz 电话/低采样率音频优化",
        "badge": "",
    },
    {
        "id": "paraformer-mtl-v1",
        "label": "paraformer-mtl-v1",
        "description": "多语种混合识别模型",
        "badge": "",
    },
    {
        "id": "sensevoice-v1",
        "label": "sensevoice-v1",
        "description": "轻量高速多语种识别",
        "badge": "",
    },
)

_ASR_FALLBACK_PRESETS: dict[str, tuple[dict[str, str], ...]] = {
    "siliconflow": (
        {
            "id": "FunAudioLLM/SenseVoiceSmall",
            "label": "FunAudioLLM/SenseVoiceSmall",
            "description": "高性价比中英多语种识别",
            "badge": "推荐",
        },
        {
            "id": "TeleAI/TeleSpeechASR",
            "label": "TeleAI/TeleSpeechASR",
            "description": "中文普通话及方言高精度识别",
            "badge": "中文",
        },
    ),
    "groq": (
        {
            "id": "whisper-large-v3-turbo",
            "label": "whisper-large-v3-turbo",
            "description": "极速多语种 Whisper v3 Turbo",
            "badge": "推荐",
        },
        {
            "id": "whisper-large-v3",
            "label": "whisper-large-v3",
            "description": "高精度多语种 Whisper Large v3",
            "badge": "高精度",
        },
        {
            "id": "distil-whisper-large-v3-en",
            "label": "distil-whisper-large-v3-en",
            "description": "英文极速蒸馏版 Whisper",
            "badge": "英文",
        },
    ),
    "local": (
        {
            "id": "Systran/faster-whisper-large-v3",
            "label": "Systran/faster-whisper-large-v3",
            "description": "本机高精度多语种 Faster-Whisper",
            "badge": "推荐",
        },
        {
            "id": "whisper-large-v3-turbo",
            "label": "whisper-large-v3-turbo",
            "description": "本机高速多语种 Whisper Turbo",
            "badge": "高速",
        },
        {
            "id": "Systran/faster-whisper-medium",
            "label": "Systran/faster-whisper-medium",
            "description": "本机均衡速度与显存占用",
            "badge": "",
        },
        {
            "id": "whisper-1",
            "label": "whisper-1",
            "description": "通用兼容别名（部分本机服务默认）",
            "badge": "",
        },
    ),
    "openai": (
        {
            "id": "gpt-4o-transcribe",
            "label": "gpt-4o-transcribe",
            "description": "OpenAI 新一代高精度语音转写",
            "badge": "推荐",
        },
        {
            "id": "gpt-4o-mini-transcribe",
            "label": "gpt-4o-mini-transcribe",
            "description": "OpenAI 轻量高性价比语音转写",
            "badge": "高速",
        },
        {
            "id": "whisper-1",
            "label": "whisper-1",
            "description": "OpenAI 经典多语种语音转写",
            "badge": "经典",
        },
    ),
    "generic": (
        {
            "id": "whisper-1",
            "label": "whisper-1",
            "description": "OpenAI 经典多语种语音转写",
            "badge": "推荐",
        },
        {
            "id": "gpt-4o-transcribe",
            "label": "gpt-4o-transcribe",
            "description": "新一代高精度语音转写",
            "badge": "",
        },
        {
            "id": "FunAudioLLM/SenseVoiceSmall",
            "label": "FunAudioLLM/SenseVoiceSmall",
            "description": "高性价比中英多语种识别",
            "badge": "",
        },
        {
            "id": "whisper-large-v3-turbo",
            "label": "whisper-large-v3-turbo",
            "description": "极速多语种 Whisper v3 Turbo",
            "badge": "",
        },
    ),
}

_LLM_FALLBACK_PRESETS: dict[str, tuple[dict[str, str], ...]] = {
    "siliconflow": (
        {
            "id": "Qwen/Qwen3.5-27B",
            "label": "Qwen/Qwen3.5-27B",
            "description": "通义千问 3.5 · 高性价比纪要主力",
            "badge": "推荐",
        },
        {
            "id": "deepseek-ai/DeepSeek-V3",
            "label": "deepseek-ai/DeepSeek-V3",
            "description": "DeepSeek V3 · 长文本总结与待办提炼",
            "badge": "推荐",
        },
        {
            "id": "Qwen/Qwen2.5-72B-Instruct",
            "label": "Qwen/Qwen2.5-72B-Instruct",
            "description": "通义千问 72B · 中文纪要稳健",
            "badge": "",
        },
        {
            "id": "deepseek-ai/DeepSeek-R1",
            "label": "deepseek-ai/DeepSeek-R1",
            "description": "DeepSeek R1 · 复杂议题深度推理",
            "badge": "推理",
        },
    ),
    "openai": (
        {
            "id": "gpt-4o",
            "label": "gpt-4o",
            "description": "OpenAI 旗舰模型 · 结构化纪要准确",
            "badge": "推荐",
        },
        {
            "id": "gpt-4o-mini",
            "label": "gpt-4o-mini",
            "description": "OpenAI 轻量高性价比 · 响应迅速",
            "badge": "高速",
        },
        {
            "id": "gpt-4.1",
            "label": "gpt-4.1",
            "description": "超长上下文与精准指令遵循",
            "badge": "新一代",
        },
    ),
    "deepseek": (
        {
            "id": "deepseek-chat",
            "label": "deepseek-chat",
            "description": "DeepSeek V3 · 中文会议纪要主力",
            "badge": "推荐",
        },
        {
            "id": "deepseek-reasoner",
            "label": "deepseek-reasoner",
            "description": "DeepSeek R1 · 深度逻辑分析",
            "badge": "推理",
        },
    ),
    "dashscope": (
        {
            "id": "qwen-plus",
            "label": "qwen-plus",
            "description": "通义千问 Plus · 均衡速度与质量",
            "badge": "推荐",
        },
        {
            "id": "qwen-max",
            "label": "qwen-max",
            "description": "通义千问 Max · 复杂长会议首选",
            "badge": "旗舰",
        },
        {
            "id": "qwen-turbo",
            "label": "qwen-turbo",
            "description": "通义千问 Turbo · 极速经济",
            "badge": "高速",
        },
    ),
    "moonshot": (
        {
            "id": "kimi-k2-0711-preview",
            "label": "kimi-k2-0711-preview",
            "description": "Kimi K2 · 长文总结能力强",
            "badge": "推荐",
        },
        {
            "id": "moonshot-v1-128k",
            "label": "moonshot-v1-128k",
            "description": "128K 超长上下文会议纪要",
            "badge": "",
        },
    ),
    "local": (
        {
            "id": "qwen2.5:14b",
            "label": "qwen2.5:14b",
            "description": "本机 Ollama 常用中文纪要模型",
            "badge": "推荐",
        },
        {
            "id": "qwen3:14b",
            "label": "qwen3:14b",
            "description": "本机通义千问 3 对话模型",
            "badge": "新一代",
        },
        {
            "id": "deepseek-r1:14b",
            "label": "deepseek-r1:14b",
            "description": "本机 DeepSeek R1 推理模型",
            "badge": "推理",
        },
        {
            "id": "llama3.1:8b",
            "label": "llama3.1:8b",
            "description": "本机轻量通用对话模型",
            "badge": "",
        },
    ),
    "generic": (
        {
            "id": "Qwen/Qwen3.5-27B",
            "label": "Qwen/Qwen3.5-27B",
            "description": "高性价比中文会议纪要主力",
            "badge": "推荐",
        },
        {
            "id": "deepseek-ai/DeepSeek-V3",
            "label": "deepseek-ai/DeepSeek-V3",
            "description": "长文本总结与待办提炼",
            "badge": "推荐",
        },
        {
            "id": "gpt-4o",
            "label": "gpt-4o",
            "description": "OpenAI 旗舰对话模型",
            "badge": "",
        },
        {
            "id": "gpt-4o-mini",
            "label": "gpt-4o-mini",
            "description": "高速低成本对话模型",
            "badge": "",
        },
    ),
}

# Known model enrichment (lowercase model id or tail segment -> (description, badge))
_KNOWN_ASR_META: dict[str, tuple[str, str]] = {
    "funaudiollm/sensevoicesmall": ("高性价比中英多语种识别", "推荐"),
    "sensevoicesmall": ("高性价比中英多语种识别", "推荐"),
    "teleai/telespeechasr": ("中文普通话及方言高精度识别", "推荐"),
    "telespeechasr": ("中文普通话及方言高精度识别", "推荐"),
    "gpt-4o-transcribe": ("OpenAI 新一代高精度语音转写", "推荐"),
    "gpt-4o-mini-transcribe": ("OpenAI 轻量快速语音转写", "高速"),
    "whisper-1": ("OpenAI 经典多语种语音转写", "推荐"),
    "whisper-large-v3-turbo": ("极速多语种 Whisper v3 Turbo", "推荐"),
    "whisper-large-v3": ("高精度多语种 Whisper Large v3", "高精度"),
    "distil-whisper-large-v3-en": ("英文高速蒸馏版 Whisper", "英文"),
    "systran/faster-whisper-large-v3": ("本机高精度多语种 Faster-Whisper", "推荐"),
    "faster-whisper-large-v3": ("本机高精度多语种 Faster-Whisper", "推荐"),
    "systran/faster-whisper-medium": ("本机均衡速度与显存占用", ""),
    "systran/faster-whisper-small": ("本机轻量低显存识别", ""),
    "paraformer-v2": ("多语种 · 多人声纹分离 · 云端热词表", "推荐"),
    "fun-asr": ("通义新一代端到端语音识别模型", "新一代"),
}

_KNOWN_LLM_META: dict[str, tuple[str, str]] = {
    "qwen/qwen3.5-27b": ("通义千问 3.5 · 高性价比纪要主力", "推荐"),
    "deepseek-ai/deepseek-v3": ("DeepSeek V3 · 长文本总结能力强", "推荐"),
    "deepseek-chat": ("DeepSeek V3 · 中文会议纪要主力", "推荐"),
    "deepseek-ai/deepseek-r1": ("DeepSeek R1 · 深度推理模型", "推理"),
    "deepseek-reasoner": ("DeepSeek R1 · 深度推理模型", "推理"),
    "qwen/qwen2.5-72b-instruct": ("通义千问 72B · 中文纪要稳健", "推荐"),
    "qwen/qwen3-32b": ("通义千问 3 · 长上下文总结", "推荐"),
    "gpt-4o": ("OpenAI 旗舰对话模型", "推荐"),
    "gpt-4o-mini": ("OpenAI 高速低成本对话模型", "高速"),
    "gpt-4.1": ("OpenAI 超长上下文模型", "推荐"),
    "gpt-4.1-mini": ("OpenAI 轻量高速模型", "高速"),
    "gpt-5": ("OpenAI GPT-5 旗舰模型", "推荐"),
    "gpt-5-mini": ("OpenAI GPT-5 轻量模型", "高速"),
    "claude-sonnet-4-20250514": ("Claude Sonnet 4 · 结构化写作优秀", "推荐"),
    "claude-3-7-sonnet-latest": ("Claude 3.7 Sonnet · 结构化写作优秀", "推荐"),
    "claude-3-5-sonnet-latest": ("Claude 3.5 Sonnet · 结构化写作优秀", "推荐"),
    "gemini-2.5-pro": ("Gemini 2.5 Pro · 超长上下文支持", "推荐"),
    "gemini-2.5-flash": ("Gemini 2.5 Flash · 高速长上下文", "高速"),
    "moonshotai/kimi-k2-instruct": ("Kimi K2 · 超长会议文本理解", "推荐"),
    "moonshot-v1-128k": ("128K 超长上下文会议纪要", ""),
    "qwen-plus": ("通义千问 Plus · 均衡速度与质量", "推荐"),
    "qwen-max": ("通义千问 Max · 复杂长会议首选", "旗舰"),
}

# ---------------- Keyword Rules ----------------

_ASR_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "tts",
    "text-to-speech",
    "cosyvoice",
    "fish-speech",
    "kokoro",
    "bark",
    "embedding",
    "-embed",
    "embed-",
    "rerank",
    "bge-",
    "dall-e",
    "flux",
    "stable-diffusion",
    "kolors",
    "moderation",
    "wan2",
    "cogvideo",
)

_ASR_INCLUDE_KEYWORDS: tuple[str, ...] = (
    "whisper",
    "transcribe",
    "sensevoice",
    "asr",
    "paraformer",
    "fun-asr",
    "telespeech",
    "speech-to-text",
    "speech",
    "wav2vec",
    "conformer",
)

_ASR_STT_BOUNDARY_RE = re.compile(r"(?<![a-z0-9])stt(?![a-z0-9])", re.IGNORECASE)

_ASR_RANK_KEYWORDS: tuple[tuple[str, int], ...] = (
    ("sensevoice", 10),
    ("gpt-4o-transcribe", 12),
    ("whisper-large-v3-turbo", 14),
    ("faster-whisper-large-v3", 15),
    ("telespeech", 16),
    ("paraformer", 18),
    ("fun-asr", 19),
    ("whisper-1", 20),
    ("gpt-4o-mini-transcribe", 22),
    ("whisper-large-v3", 24),
    ("whisper", 30),
    ("transcribe", 35),
    ("asr", 40),
    ("stt", 45),
    ("conformer", 50),
    ("wav2vec", 55),
    ("speech", 60),
)

_LLM_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "embedding",
    "-embed",
    "embed-",
    "bge-",
    "rerank",
    "whisper",
    "tts",
    "text-to-speech",
    "speech-to-text",
    "cosyvoice",
    "fish-speech",
    "kokoro",
    "bark",
    "sensevoice",
    "paraformer",
    "fun-asr",
    "telespeech",
    "transcribe",
    "realtime",
    "flux",
    "stable-diffusion",
    "kolors",
    "dall-e",
    "moderation",
    "wan2",
    "cogvideo",
    "janus",
    "ocr",
    "image",
    "video",
)

_LLM_EXCLUDE_TYPES: frozenset[str] = frozenset(
    {
        "embedding",
        "embeddings",
        "rerank",
        "reranker",
        "audio",
        "speech",
        "speech-to-text",
        "text-to-speech",
        "tts",
        "asr",
        "image",
        "image-generation",
        "text-to-image",
        "image-to-image",
        "video",
        "text-to-video",
        "moderation",
        "ocr",
    }
)

_LLM_PRIORITY_FAMILIES: tuple[tuple[str, int], ...] = (
    ("qwen3.5", 10),
    ("qwen3", 12),
    ("qwen2.5", 15),
    ("qwen", 18),
    ("deepseek-v3", 20),
    ("deepseek-chat", 21),
    ("deepseek-r1", 23),
    ("deepseek", 25),
    ("gpt-5", 28),
    ("gpt-4.1", 30),
    ("gpt-4o", 31),
    ("gpt-4", 33),
    ("claude", 36),
    ("gemini", 40),
    ("kimi", 44),
    ("moonshot", 46),
    ("glm", 50),
    ("llama", 55),
    ("mistral", 60),
)


# ---------------- Helper Utilities ----------------

def _to_options(items: tuple[dict[str, str], ...]) -> list[ModelOption]:
    return [
        ModelOption(
            id=it["id"],
            label=it.get("label") or it["id"],
            description=it.get("description", ""),
            badge=it.get("badge", ""),
        )
        for it in items
    ]


def _sanitize_text(text: str, secret: str = "", max_len: int = 240) -> str:
    s = (text or "").strip()
    if not s:
        return ""
    if secret and len(secret) >= 4:
        s = s.replace(secret, "***")
    s = _SECRET_REDACT_RE.sub("***", s)
    s = re.sub(r"[\r\n\t]+", " ", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s[:max_len]


def _is_siliconflow_host(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").strip().lower()
    return (
        host == "siliconflow.cn"
        or host.endswith(".siliconflow.cn")
        or host == "siliconflow.com"
        or host.endswith(".siliconflow.com")
    )


def _detect_provider_family(base_url: str) -> str:
    if is_local_asr_url(base_url):
        return "local"
    host = (urlparse(base_url).hostname or "").strip().lower()
    if _is_siliconflow_host(base_url):
        return "siliconflow"
    if host == "groq.com" or host.endswith(".groq.com"):
        return "groq"
    if host == "openai.com" or host.endswith(".openai.com"):
        return "openai"
    if host == "deepseek.com" or host.endswith(".deepseek.com"):
        return "deepseek"
    if host == "aliyuncs.com" or host.endswith(".aliyuncs.com"):
        return "dashscope"
    if host in ("moonshot.cn", "moonshot.ai") or host.endswith(".moonshot.cn") or host.endswith(".moonshot.ai"):
        return "moonshot"
    return "generic"


def _normalize_models_base_url(kind: ListModelsKind, raw_url: str) -> str:
    if kind == "asr_openai":
        norm = validate_and_normalize_openai_asr_base_url(raw_url)
        strip_suffixes = ("/models",)
    elif kind == "llm":
        norm = validate_and_normalize_http_url(raw_url, label="大模型接口地址")
        strip_suffixes = ("/chat/completions", "/completions", "/responses", "/models")
    else:
        return validate_and_normalize_http_url(raw_url, label="阿里云百炼接口地址")

    parsed = urlparse(norm)
    clean_path = parsed.path.rstrip("/")
    if not parsed.query:
        low = clean_path.lower()
        for suf in strip_suffixes:
            if low.endswith(suf):
                clean_path = clean_path[: -len(suf)].rstrip("/")
                break
    return urlunparse((parsed.scheme, parsed.netloc, clean_path, "", parsed.query, ""))


def _build_models_endpoint_url(norm_base: str, force_v1: bool = False) -> str:
    parsed = urlparse(norm_base)
    clean_path = parsed.path.rstrip("/")
    if force_v1:
        if not clean_path:
            final_path = "/v1/models"
        elif clean_path.lower().endswith("/v1"):
            final_path = f"{clean_path}/models"
        else:
            final_path = f"{clean_path}/v1/models"
    else:
        final_path = f"{clean_path}/models"
    return urlunparse((parsed.scheme, parsed.netloc, final_path, "", parsed.query, ""))


def _extract_error_detail(resp: httpx.Response, secret: str = "") -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("code") or ""
                if msg:
                    return _sanitize_text(str(msg), secret=secret)
            elif isinstance(err, str) and err.strip():
                return _sanitize_text(err, secret=secret)
            for key in ("message", "detail", "msg"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return _sanitize_text(val, secret=secret)
                if isinstance(val, list) and val:
                    return _sanitize_text(str(val[0]), secret=secret)
    except Exception:
        pass
    return _sanitize_text(resp.text or "", secret=secret)


def _extract_raw_model_entries(payload: Any) -> tuple[Optional[list[dict[str, Any]]], Optional[str]]:
    """
    Parse diverse OpenAI-compatible /models payloads into normalized entry dicts.
    Returns (entries, error_message).
    """
    raw_list: Optional[list[Any]] = None
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            raw_list = payload["data"]
        elif isinstance(payload.get("models"), list):
            raw_list = payload["models"]
        elif payload.get("error"):
            err = payload["error"]
            if isinstance(err, dict):
                return None, str(err.get("message") or err.get("code") or err)
            return None, str(err)
        else:
            return None, "接口返回的 JSON 不包含模型列表字段（data / models）"
    elif isinstance(payload, list):
        raw_list = payload
    else:
        return None, "接口返回的模型列表格式无法解析"

    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    for item in raw_list:
        if isinstance(item, str):
            mid = item.strip()
            meta_dict: dict[str, Any] = {}
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
            meta_dict = item
        else:
            continue
        if not mid or mid in seen:
            continue
        seen.add(mid)
        entries.append({"id": mid, "meta": meta_dict})
    return entries, None


def _collect_structured_meta_tokens(meta: dict[str, Any]) -> list[str]:
    tokens: list[str] = []
    for key in ("type", "sub_type", "subtype", "category", "task", "pipeline_tag", "mode"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            tokens.append(val.strip().lower())
        elif isinstance(val, list):
            for x in val:
                if isinstance(x, str) and x.strip():
                    tokens.append(x.strip().lower())
    caps = meta.get("capabilities")
    if isinstance(caps, dict):
        for k, v in caps.items():
            if v:
                tokens.append(str(k).strip().lower())
    elif isinstance(caps, list):
        for x in caps:
            if isinstance(x, str) and x.strip():
                tokens.append(x.strip().lower())
    tags = meta.get("tags")
    if isinstance(tags, list):
        for x in tags:
            if isinstance(x, str) and x.strip():
                tokens.append(x.strip().lower())
    return tokens


def _lookup_known_meta(model_id: str, table: dict[str, tuple[str, str]]) -> tuple[str, str]:
    low = model_id.strip().lower()
    if low in table:
        return table[low]
    if "/" in low:
        tail = low.rsplit("/", 1)[-1]
        if tail in table:
            return table[tail]
    return "", ""


def _build_option(model_id: str, kind: ListModelsKind, is_recommended: bool) -> ModelOption:
    table = _KNOWN_ASR_META if kind == "asr_openai" else _KNOWN_LLM_META
    desc, badge = _lookup_known_meta(model_id, table)
    if not is_recommended:
        badge = ""
    return ModelOption(
        id=model_id,
        label=model_id,
        description=desc,
        badge=badge,
    )


def _classify_asr_openai_models(
    entries: list[dict[str, Any]],
    from_specialized_query: bool = False,
) -> tuple[list[ModelOption], list[ModelOption]]:
    rec_scored: list[tuple[int, str, ModelOption]] = []
    other_items: list[tuple[str, ModelOption]] = []

    for entry in entries:
        mid = entry["id"]
        low_id = mid.lower()
        meta_tokens = _collect_structured_meta_tokens(entry.get("meta") or {})
        meta_joined = " ".join(meta_tokens)
        combined = f"{low_id} {meta_joined}".strip()

        excluded = any(kw in low_id for kw in _ASR_EXCLUDE_KEYWORDS) or any(
            tok in ("tts", "text-to-speech", "embedding", "embeddings", "rerank", "reranker", "image", "video")
            for tok in meta_tokens
        )
        if excluded:
            other_items.append((low_id, _build_option(mid, "asr_openai", is_recommended=False)))
            continue

        matched_asr = (
            from_specialized_query
            or any(kw in combined for kw in _ASR_INCLUDE_KEYWORDS)
            or bool(_ASR_STT_BOUNDARY_RE.search(combined))
        )
        if matched_asr:
            score = 80
            for kw, rank in _ASR_RANK_KEYWORDS:
                if kw == "stt":
                    if _ASR_STT_BOUNDARY_RE.search(combined):
                        score = min(score, rank)
                elif kw in combined:
                    score = min(score, rank)
            rec_scored.append((score, low_id, _build_option(mid, "asr_openai", is_recommended=True)))
        else:
            other_items.append((low_id, _build_option(mid, "asr_openai", is_recommended=False)))

    rec_scored.sort(key=lambda x: (x[0], x[1]))
    other_items.sort(key=lambda x: x[0])

    recommended = [x[2] for x in rec_scored[:MAX_RECOMMENDED_MODELS]]
    others = [x[1] for x in other_items[:MAX_OTHER_MODELS]]
    return recommended, others


def _classify_llm_models(
    entries: list[dict[str, Any]],
    from_specialized_query: bool = False,
) -> tuple[list[ModelOption], list[ModelOption]]:
    rec_scored: list[tuple[int, int, str, ModelOption]] = []
    other_items: list[tuple[str, ModelOption]] = []

    for entry in entries:
        mid = entry["id"]
        low_id = mid.lower()
        meta_tokens = _collect_structured_meta_tokens(entry.get("meta") or {})

        excluded = any(kw in low_id for kw in _LLM_EXCLUDE_KEYWORDS) or any(
            tok in _LLM_EXCLUDE_TYPES for tok in meta_tokens
        )
        if excluded:
            other_items.append((low_id, _build_option(mid, "llm", is_recommended=False)))
            continue

        # Score mainstream meeting-minutes models first, while keeping valid chat models in recommended
        family_score = 90
        for kw, rank in _LLM_PRIORITY_FAMILIES:
            if kw in low_id:
                family_score = min(family_score, rank)
                break

        # Slight preference for instruct/chat/known flagship models over raw base checkpoints
        variant_rank = 1
        if low_id in _KNOWN_LLM_META or (("/" in low_id) and low_id.rsplit("/", 1)[-1] in _KNOWN_LLM_META):
            variant_rank = 0
        elif any(tok in low_id for tok in ("instruct", "chat", "turbo", "plus", "max", "pro", "sonnet", "flash")):
            variant_rank = 1
        elif from_specialized_query:
            variant_rank = 1
        else:
            variant_rank = 2

        rec_scored.append((family_score, variant_rank, low_id, _build_option(mid, "llm", is_recommended=True)))

    rec_scored.sort(key=lambda x: (x[0], x[1], x[2]))
    other_items.sort(key=lambda x: x[0])

    recommended = [x[3] for x in rec_scored[:MAX_RECOMMENDED_MODELS]]
    others = [x[1] for x in other_items[:MAX_OTHER_MODELS]]
    return recommended, others


def _fallback_presets_for(kind: ListModelsKind, norm_base: str) -> list[ModelOption]:
    family = _detect_provider_family(norm_base)
    if kind == "asr_openai":
        presets = _ASR_FALLBACK_PRESETS.get(family, _ASR_FALLBACK_PRESETS["generic"])
    else:
        presets = _LLM_FALLBACK_PRESETS.get(family, _LLM_FALLBACK_PRESETS["generic"])
    return _to_options(presets)


# ---------------- Main Public Entry Point ----------------

async def list_available_models(
    cfg: AppConfig,
    kind: ListModelsKind,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> ListModelsResponse:
    """
    Unified model listing for Settings ComboBoxes:
    - `asr_aliyun`: curated official DashScope recorded-ASR models
    - `asr_openai`: dynamic GET {base_url}/models with SiliconFlow STT filter & smart ASR grouping
    - `llm`: dynamic GET {base_url}/models with SiliconFlow chat filter & non-chat noise filtering
    Never raises 500 or leaks plaintext API keys.
    """
    t0 = time.monotonic()

    if kind == "asr_aliyun":
        raw_base = (base_url or "").strip() or (cfg.aliyun_base_url or "").strip()
        try:
            _normalize_models_base_url("asr_aliyun", raw_base)
        except ValueError as exc:
            return ListModelsResponse(
                ok=False,
                kind="asr_aliyun",
                source="curated",
                latency_ms=0,
                recommended=[],
                others=[],
                total=0,
                message=str(exc),
            )
        curated = _to_options(ALIYUN_ASR_CURATED_MODELS)
        return ListModelsResponse(
            ok=True,
            kind="asr_aliyun",
            source="curated",
            latency_ms=0,
            recommended=curated,
            others=[],
            total=len(curated),
            message=f"已加载 {len(curated)} 个阿里云百炼官方精选语音识别模型",
        )

    # Dynamic OpenAI-compatible path (asr_openai | llm)
    saved_base = cfg.openai_asr_base_url if kind == "asr_openai" else cfg.llm_base_url
    saved_key = cfg.openai_asr_api_key if kind == "asr_openai" else cfg.llm_api_key
    raw_base = (base_url or "").strip() or (saved_base or "").strip()

    try:
        norm_base = _normalize_models_base_url(kind, raw_base)
    except ValueError as exc:
        return ListModelsResponse(
            ok=False,
            kind=kind,
            source="remote",
            latency_ms=0,
            recommended=[],
            others=[],
            total=0,
            message=str(exc),
        )

    local_srv = is_local_asr_url(norm_base)
    use_key = resolve_api_key(api_key, saved_key, raw_base, saved_base)

    if not use_key and not local_srv:
        presets = _fallback_presets_for(kind, norm_base)
        return ListModelsResponse(
            ok=True,
            kind=kind,
            source="fallback",
            latency_ms=0,
            recommended=presets,
            others=[],
            total=len(presets),
            message="填入 API Key 后可自动拉取账号全部可用模型（当前已提供常用预设）",
        )

    models_url = _build_models_endpoint_url(norm_base, force_v1=False)
    is_sf = _is_siliconflow_host(norm_base)
    headers: dict[str, str] = {"Accept": "application/json"}
    if use_key:
        headers["Authorization"] = f"Bearer {use_key}"

    parsed_base = urlparse(norm_base)
    host_display = parsed_base.netloc or norm_base
    timeout = httpx.Timeout(connect=8.0, read=15.0, write=8.0, pool=8.0)

    def _elapsed_ms() -> int:
        return max(0, int(round((time.monotonic() - t0) * 1000)))

    try:
        # Local loopback bypasses system proxy; public hosts preserve system proxy
        async with httpx.AsyncClient(timeout=timeout, trust_env=not local_srv) as client:
            resp: Optional[httpx.Response] = None
            entries: Optional[list[dict[str, Any]]] = None
            parse_err: Optional[str] = None
            from_specialized_query = False

            # SiliconFlow specialized query first, then clean fallback to full /models
            if is_sf:
                sf_params = (
                    {"type": "audio", "sub_type": "speech-to-text"}
                    if kind == "asr_openai"
                    else {"type": "text", "sub_type": "chat"}
                )
                sf_resp = await client.get(models_url, headers=headers, params=sf_params)
                if sf_resp.status_code == 200:
                    try:
                        sf_payload = sf_resp.json()
                        sf_entries, sf_err = _extract_raw_model_entries(sf_payload)
                        if sf_entries:
                            resp = sf_resp
                            entries = sf_entries
                            parse_err = sf_err
                            from_specialized_query = True
                    except Exception:
                        pass
                elif sf_resp.status_code in (401, 403, 429):
                    resp = sf_resp

            if resp is None:
                resp = await client.get(models_url, headers=headers)
                # Bare host (e.g. http://127.0.0.1:11434) returning 404/405 -> try /v1/models once
                if resp.status_code in (404, 405) and not parsed_base.path.strip("/"):
                    alt_url = _build_models_endpoint_url(norm_base, force_v1=True)
                    alt_resp = await client.get(alt_url, headers=headers)
                    if alt_resp.status_code != 404 and alt_resp.status_code != 405:
                        resp = alt_resp

            latency_ms = _elapsed_ms()

            if resp.status_code in (401, 403):
                detail = _extract_error_detail(resp, secret=use_key)
                suffix = f"：{detail}" if detail else ""
                logger.info(
                    "list_models auth failed: kind=%s host=%s status=%d latency_ms=%d",
                    kind,
                    host_display,
                    resp.status_code,
                    latency_ms,
                )
                return ListModelsResponse(
                    ok=False,
                    kind=kind,
                    source="remote",
                    latency_ms=latency_ms,
                    recommended=[],
                    others=[],
                    total=0,
                    message=f"API Key 鉴权失败（HTTP {resp.status_code}），请检查密钥是否正确或已过期{suffix}",
                )

            if resp.status_code in (404, 405):
                presets = _fallback_presets_for(kind, norm_base)
                logger.info(
                    "list_models endpoint unsupported (HTTP %d), returning fallback presets: kind=%s host=%s latency_ms=%d",
                    resp.status_code,
                    kind,
                    host_display,
                    latency_ms,
                )
                return ListModelsResponse(
                    ok=True,
                    kind=kind,
                    source="fallback",
                    latency_ms=latency_ms,
                    recommended=presets,
                    others=[],
                    total=len(presets),
                    message="当前接口未开放模型列表，已提供常用预设，也可直接手动输入模型名",
                )

            if resp.status_code == 429:
                detail = _extract_error_detail(resp, secret=use_key)
                suffix = f"：{detail}" if detail else ""
                return ListModelsResponse(
                    ok=False,
                    kind=kind,
                    source="remote",
                    latency_ms=latency_ms,
                    recommended=[],
                    others=[],
                    total=0,
                    message=f"请求频率受限或配额不足（HTTP 429），请稍后重试{suffix}",
                )

            if resp.status_code != 200:
                detail = _extract_error_detail(resp, secret=use_key)
                suffix = f"：{detail}" if detail else ""
                return ListModelsResponse(
                    ok=False,
                    kind=kind,
                    source="remote",
                    latency_ms=latency_ms,
                    recommended=[],
                    others=[],
                    total=0,
                    message=f"拉取模型列表失败（HTTP {resp.status_code}）{suffix}",
                )

            if entries is None:
                try:
                    payload = resp.json()
                except Exception:
                    return ListModelsResponse(
                        ok=False,
                        kind=kind,
                        source="remote",
                        latency_ms=latency_ms,
                        recommended=[],
                        others=[],
                        total=0,
                        message="模型接口返回了非 JSON 响应，请检查接口地址是否正确",
                    )
                entries, parse_err = _extract_raw_model_entries(payload)

            if entries is None:
                safe_err = _sanitize_text(parse_err or "模型列表解析失败", secret=use_key)
                return ListModelsResponse(
                    ok=False,
                    kind=kind,
                    source="remote",
                    latency_ms=latency_ms,
                    recommended=[],
                    others=[],
                    total=0,
                    message=safe_err,
                )

            raw_total = len(entries)
            if kind == "asr_openai":
                recommended, others = _classify_asr_openai_models(
                    entries,
                    from_specialized_query=from_specialized_query,
                )
            else:
                recommended, others = _classify_llm_models(
                    entries,
                    from_specialized_query=from_specialized_query,
                )

            total = len(recommended) + len(others)
            if total == 0:
                msg = "接口连通正常，但当前账号/服务下暂无可用模型（可直接手动输入模型名）"
            elif kind == "asr_openai":
                if recommended:
                    if raw_total > total:
                        msg = f"已拉取 {raw_total} 个可用模型（匹配 {len(recommended)} 个语音识别模型，展示前 {total} 项）"
                    else:
                        msg = f"已拉取 {total} 个可用模型（匹配 {len(recommended)} 个语音识别模型）"
                else:
                    msg = f"已拉取 {total} 个可用模型，未匹配到常见语音识别命名（可在其他模型中查找或手动输入）"
            else:
                if recommended:
                    if raw_total > total:
                        msg = f"已拉取 {raw_total} 个可用模型（筛选出 {len(recommended)} 个对话模型，展示前 {total} 项）"
                    else:
                        msg = f"已拉取 {total} 个可用模型（筛选出 {len(recommended)} 个对话模型）"
                else:
                    msg = f"已拉取 {total} 个可用模型，未匹配到常见对话模型（可在其他模型中查看或手动输入）"

            logger.info(
                "list_models ok: kind=%s host=%s local=%s sf_query=%s raw_total=%d rec=%d others=%d latency_ms=%d",
                kind,
                host_display,
                local_srv,
                from_specialized_query,
                raw_total,
                len(recommended),
                len(others),
                latency_ms,
            )
            return ListModelsResponse(
                ok=True,
                kind=kind,
                source="remote",
                latency_ms=latency_ms,
                recommended=recommended,
                others=others,
                total=total,
                message=msg,
            )

    except httpx.TimeoutException:
        latency_ms = _elapsed_ms()
        logger.info("list_models timeout: kind=%s host=%s latency_ms=%d", kind, host_display, latency_ms)
        return ListModelsResponse(
            ok=False,
            kind=kind,
            source="remote",
            latency_ms=latency_ms,
            recommended=[],
            others=[],
            total=0,
            message="拉取模型列表超时，请检查网络连接、代理设置或接口地址是否正确",
        )
    except httpx.ConnectError:
        latency_ms = _elapsed_ms()
        logger.info("list_models connect error: kind=%s host=%s local=%s", kind, host_display, local_srv)
        if local_srv:
            msg = f"无法连接本机模型服务（{host_display}），请确认本机服务已启动"
        else:
            msg = f"无法连接模型服务（{host_display}），请检查接口地址或网络/代理设置"
        return ListModelsResponse(
            ok=False,
            kind=kind,
            source="remote",
            latency_ms=latency_ms,
            recommended=[],
            others=[],
            total=0,
            message=msg,
        )
    except httpx.HTTPError as exc:
        latency_ms = _elapsed_ms()
        safe_exc = _sanitize_text(str(exc), secret=use_key)
        logger.info("list_models http error: kind=%s host=%s type=%s", kind, host_display, type(exc).__name__)
        return ListModelsResponse(
            ok=False,
            kind=kind,
            source="remote",
            latency_ms=latency_ms,
            recommended=[],
            others=[],
            total=0,
            message=f"拉取模型列表失败：{safe_exc or type(exc).__name__}",
        )
    except Exception as exc:
        latency_ms = _elapsed_ms()
        safe_exc = _sanitize_text(str(exc), secret=use_key)
        logger.warning("list_models unexpected error: kind=%s host=%s type=%s", kind, host_display, type(exc).__name__)
        return ListModelsResponse(
            ok=False,
            kind=kind,
            source="remote",
            latency_ms=latency_ms,
            recommended=[],
            others=[],
            total=0,
            message=f"拉取模型列表异常：{safe_exc or type(exc).__name__}",
        )
