"""
llm_parser.py
=============
Разбор текста Legal Description (Title Survey, США) в строгую Pydantic-модель.

Источники текста:
  * обычная строка (вставка из буфера / OCR);
  * PDF-файл (PyMuPDF, только текстовый слой — без OCR).

Основной путь — LLM через OpenAI-совместимый API и Structured Outputs
(`client.beta.chat.completions.parse`). Если провайдер/модель не поддерживает
`parse`, автоматически пробуются:
  1) `response_format={"type": "json_schema", ...}`;
  2) `response_format={"type": "json_object"}` + валидация Pydantic.

Дополнительно есть полностью локальный детерминированный regex-парсер
(`parse_with_regex`) для работы без сети: он разбирает типовые формулировки
deed'ов (румбы DMS/десятичные, длины в футах, фасадная и пересекаемая улицы,
расстояние до угла). GUI включает его осознанно (выключатель «Использовать LLM»),
а не подставляет молча вместо ответа модели: ошибка LLM должна быть видна.

Автор: Senior Python / AutoCAD Automation
Python: 3.11+
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import getpass
import hashlib
import hmac
import io
import itertools
import json
import math
import os
import platform
import re
import sys
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Sequence

import concurrent.futures
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator
import drawing_warnings

try:
    import openai as _openai_mod
except Exception:  # noqa: BLE001 - пакет может отсутствовать в минимальном окружении
    _openai_mod = None  # type: ignore[assignment]

CLIENT_INIT_LOCK = threading.RLock()
_MACHINE_FINGERPRINT_CACHE: bytes | None = None

import ocr_numbers
import street_names
from legal_street_policy import NYC_STREET_INSTRUCTION
from description_check import CLOSURE_OK_FT, accepted_without_ai

__all__ = [
    "ASPENWALL_SAMPLES",
    "BoundarySegment",
    "ConfigError",
    "ConsensusResult",
    "DiscrepancyItem",
    "IMAGE_EXTENSIONS",
    "KeyProtectionError",
    "LegalDescription",
    "LegalDescriptionData",
    "LegalDescriptionError",
    "LLMParseError",
    "PDFError",
    "PassTarget",
    "CONFIG_PATH",
    "DEFAULT_CONFIG",
    "ENV_PATH",
    "LOCAL_CONFIG_PATH",
    "NYC_SAMPLES",
    "PROTECTED_KEY_PREFIX",
    "PROVIDER_ORDER",
    "PROVIDERS_CATALOG",
    "ParseOutcome",
    "Segment",
    "ask_llm_json",
    "TokenUsage",
    "TypoSuspicion",
    "bearing_label",
    "build_discrepancy_focus_prompt",
    "build_pass_targets",
    "build_typo_suspicion_focus_prompt",
    "clean_provider_key",
    "compare_legal_descriptions",
    "EXPENSIVE_OUT_RUB_PER_M",
    "HYDRA_MODEL_REASONING",
    "model_output_price_rub",
    "reasoning_spec",
    "resolve_reasoning_effort",
    "detect_typo_suspicions",
    "detect_visual_orientations_llm",
    "dms_to_degrees",
    "enhance_archival_scan",
    "infer_corner_to_pob_bearing",
    "inspect_pdf",
    "is_image_file",
    "is_protected_key",
    "load_config",
    "load_dotenv_dict",
    "make_strict_schema",
    "parse_legal_description",
    "parse_legal_description_full",
    "parse_page_range",
    "parse_with_regex",
    "prepare_survey_image_bytes",
    "protect_api_key",
    "read_pdf_text",
    "recheck_consensus_discrepancies",
    "recheck_typo_suspicion",
    "render_image_files_base64",
    "render_pdf_pages_base64",
    "resolve_api_target",
    "run_multipass_consensus",
    "save_config",
    "save_protected_env",
    "unprotect_api_key",
]


# ---------------------------------------------------------------------------
# Ошибки
# ---------------------------------------------------------------------------


class LegalDescriptionError(RuntimeError):
    """Базовая ошибка разбора Legal Description."""


class LLMParseError(LegalDescriptionError):
    """LLM недоступна или вернула некорректный ответ."""


class PDFError(LegalDescriptionError):
    """PDF не читается / в нём нет текстового слоя."""


class ConfigError(LegalDescriptionError):
    """config.json повреждён."""


class KeyProtectionError(LegalDescriptionError):
    """Защищённый API-ключ не удалось пересчитать (чужой ПК или неверный PIN)."""


# ---------------------------------------------------------------------------
# Конфигурация и каталог провайдеров (Hydra AI / OpenRouter / RouterAI)
# ---------------------------------------------------------------------------

CONFIG_PATH = Path(__file__).resolve().with_name("config.json")
LOCAL_CONFIG_PATH = Path(__file__).resolve().with_name("config.local.json")
ENV_PATH = Path(__file__).resolve().with_name(".env")
PROTECTED_KEY_PREFIX = "tsai1:"

PROVIDER_ORDER: tuple[str, ...] = ("hydra", "openrouter", "routerai")

PROVIDERS_CATALOG: dict[str, dict[str, Any]] = {
    "hydra": {
        "label": "Hydra AI",
        "base_url": "https://api.hydraai.ru/v1",
        "api_key": "",
        "env_key": "HYDRA_API_KEY",
        "default_model": "grok-4.7",
        "selected_model": "grok-4.7",
        # Только модели с визуальным входом (text+image) и настраиваемым
        # уровнем рассуждений — по публичному каталогу Hydra (GET /v1/models,
        # проверка 2026-11-23; 2026-11-24 добавлены «новые» с dashboard:
        # cheap/gpt-6.1-sol, cheap/gpt-6.1-terra, claude-haiku-5.5,
        # claude-opus-5.5; gpt-6.2-sol/astra там же «новые», но уже были).
        # Текстовые glm-5.2 / hydra-gemini* удалены:
        # сканы и фото чертежей они не видят. Уровни каждой модели —
        # HYDRA_MODEL_REASONING ниже; выбор пользователя хранится в
        # ``reasoning_by_model`` рядом с выбранной моделью.
        "models": [
            "grok-4.7",
            "gpt-6-luna",
            "claude-haiku-5.5",
            "minimax-m3.1-flash",
            "pro/glm-5.3-flash",
            "gpt-5.6-luna",
            "pro/deepseek-v4.1-flash-1017",
            "gpt-5.4-nano",
            "cheap/gpt-6.1-terra",
            "gemini-3.1-flash-lite",
            "gpt-5-mini",
            "gemini-3.5-flash-lite",
            "cheap/gpt-6.1-sol",
            "gemini-3-flash",
            "gemini-3.8-flash",
            "gpt-5.4-mini",
            "gpt-6.1-terra",
            "gpt-5.1",
            "gpt-6-sol",
            "gpt-6.1-sol",
            "gpt-6.2-sol",
            "claude-sonnet-5",
            "claude-sonnet-5.5",
            "gemini-3.1-pro",
            "gpt-5.6-terra",
            "gpt-5.2",
            "gpt-5.3-codex",
            "gpt-5.4",
            "claude-opus-5.5",
            "gpt-5.5",
            "gpt-5.6-sol",
            "gpt-6.2-astra",
            "gpt-6-astra",
        ],
        "reasoning_by_model": {},
    },
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key": "",
        "env_key": "OPENROUTER_API_KEY",
        "default_model": "nvidia/nemotron-3.5-super-vl:free",
        "selected_model": "nvidia/nemotron-3.5-super-vl:free",
        "models": [
            "nvidia/nemotron-3.5-super-vl:free",
            "nvidia/nemotron-3-super-120b-a12b:free",
            "nvidia/nemotron-3-nano-30b-a3b:free",
            "stepfun/step-3.5-flash:free",
            "z-ai/glm-4.5-air:free",
            "arcee-ai/trinity-large-preview:free",
            "mistralai/devstral-2512:free",
        ],
    },
    "routerai": {
        "label": "RouterAI",
        "base_url": "https://routerai.ru/api/v1",
        "api_key": "",
        "env_key": "ROUTERAI_API_KEY",
        "default_model": "x-ai/grok-4.7",
        "selected_model": "x-ai/grok-4.7",
        # Список сознательно короткий (указание пользователя, 5.18): Grok 4.7
        # и 4.6 для разбора (4.7 — ещё и страховочная копия Hydra grok-4.7),
        # jev и microsoft — модели поиска релевантных страниц.
        "models": [
            "x-ai/grok-4.7",
            "x-ai/grok-4.6",
            "typesafe/jev-1.14",
            "microsoft/microsoft-decision-1.1",
        ],
    },
}

#: Уровни рассуждений (``reasoning_effort``) моделей Hydra из каталога выше:
#: значение по умолчанию у провайдера и допустимые значения переключателя.
#: Данные — публичный каталог Hydra (GET https://api.hydraai.ru/v1/models,
#: проверка 2026-11-23, дополнено 2026-11-24): у каждой модели вход text+image и есть
#: ``reasoning_effort`` с выбором. Моделей без этих данных здесь нет, и
#: параметр им не отправляется (часть провайдеров отвечает на него HTTP 400).
HYDRA_MODEL_REASONING: dict[str, dict[str, Any]] = {
    # out_rub_per_m — цена миллиона ВЫХОДНЫХ токенов в рублях из каталога Hydra
    # (проверка 2026-11-23; у grok-4.7 базовая, при входе >200k токенов — 480).
    "grok-4.7": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 240},
    "gpt-6.2-sol": {"default": "low", "choices": ["low", "medium", "high", "xhigh"], "out_rub_per_m": 400},
    "gpt-6.2-astra": {"default": "low", "choices": ["low", "medium", "high", "xhigh"], "out_rub_per_m": 1600},
    "gpt-6.1-sol": {"default": "low", "choices": ["low", "medium", "high", "xhigh"], "out_rub_per_m": 400},
    "gpt-6.1-terra": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 200},
    # Дешёвая ветка GPT-6.1 (фильтр «новые» на dashboard, 2026-11-24): те же
    # рассуждения, что у обычных, но выход заметно дешевле (100 и 50 ₽/1M).
    "cheap/gpt-6.1-sol": {"default": "low", "choices": ["low", "medium", "high", "xhigh"], "out_rub_per_m": 100},
    "cheap/gpt-6.1-terra": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 50},
    "gpt-6-sol": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 400},
    "gpt-6-luna": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 20},
    "gpt-6-astra": {"default": "low", "choices": ["low", "medium", "high", "xhigh"], "out_rub_per_m": 2000},
    "gpt-5.6-sol": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 1200},
    "gpt-5.6-terra": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 480},
    "gpt-5.6-luna": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 48},
    "gpt-5.5": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 1200},
    "gpt-5.4": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 600},
    "gpt-5.4-mini": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 180},
    "gpt-5.4-nano": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 50},
    "gpt-5.3-codex": {"default": "none", "choices": ["none", "low", "medium", "high"], "out_rub_per_m": 560},
    "gpt-5.2": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 520},
    "gpt-5.1": {"default": "none", "choices": ["none", "low", "medium", "high"], "out_rub_per_m": 400},
    "gpt-5-mini": {"default": "minimal", "choices": ["minimal", "low", "medium", "high"], "out_rub_per_m": 80},
    "gemini-3.1-pro": {"default": "low", "choices": ["low", "medium", "high"], "out_rub_per_m": 480},
    "gemini-3.8-flash": {"default": "low", "choices": ["low", "medium", "high"], "out_rub_per_m": 150},
    "gemini-3-flash": {"default": "minimal", "choices": ["minimal", "low", "medium", "high"], "out_rub_per_m": 120},
    "gemini-3.5-flash-lite": {"default": "minimal", "choices": ["minimal", "low", "medium", "high"], "out_rub_per_m": 100},
    "gemini-3.1-flash-lite": {"default": "minimal", "choices": ["minimal", "low", "medium", "high"], "out_rub_per_m": 60},
    # Claude 5.5 (фильтр «новые», 2026-11-24). У haiku цена базовая: при входе
    # >100k токенов выход дорожает до 117.5 ₽/1M (overrides каталога).
    "claude-haiku-5.5": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 23.5},
    "claude-opus-5.5": {"default": "low", "choices": ["low", "medium", "high", "xhigh"], "out_rub_per_m": 940},
    "claude-sonnet-5": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 470},
    # В карточке claude-sonnet-5.5 у Hydra противоречие: поле reasoning_effort
    # есть, а в описании сказано «Управлять уровнем рассуждений нельзя!».
    # Оставлена по формальному полю каталога; при отказе провайдера параметр
    # снимется автоматически (см. _call_with_temperature).
    "claude-sonnet-5.5": {"default": "none", "choices": ["none", "low", "medium", "high", "xhigh"], "out_rub_per_m": 470},
    "minimax-m3.1-flash": {"default": "low", "choices": ["low", "medium", "high", "xhigh", "max"], "out_rub_per_m": 24},
    "pro/deepseek-v4.1-flash-1017": {"default": "none", "choices": ["none", "low", "high", "max"], "out_rub_per_m": 48},
    "pro/glm-5.3-flash": {"default": "low", "choices": ["low", "high", "max"], "out_rub_per_m": 36},
}

#: Модели Hydra прежнего списка без визуального входа: удаляются миграцией
#: ``load_config`` из пользовательских списков (см. там же).
LEGACY_HYDRA_TEXT_MODELS: tuple[str, ...] = (
    "glm-5.2",
    "hydra-gemini-pro",
    "hydra-gemini-3-pro",
    "hydra-gemini",
)

#: Прежний список моделей RouterAI: удаляются миграцией ``load_config`` из
#: пользовательских списков (5.18 — в выборе остаются только Grok 4.7/4.6,
#: jev и microsoft).
LEGACY_ROUTERAI_MODELS: tuple[str, ...] = (
    "openai/gpt-4.1",
    "openai/gpt-4.1-mini",
    "openai/gpt-4o",
    "openai/gpt-4o-mini",
    "google/gemini-2.5-pro",
    "google/gemini-2.5-flash",
    "anthropic/claude-sonnet-4.5",
    "deepseek/deepseek-chat",
)


def reasoning_spec(provider: str | None, model: str | None) -> tuple[str, list[str]] | None:
    """(дефолт провайдера, допустимые уровни) для модели или None.

    Настраиваемые рассуждения пока описаны только для каталога Hydra;
    для остальных провайдеров и ручных имён моделей возвращается None, и
    параметр ``reasoning_effort`` в запрос не добавляется.
    """
    if str(provider or "").strip().lower() != "hydra":
        return None
    spec = HYDRA_MODEL_REASONING.get(str(model or "").strip())
    if not isinstance(spec, dict):
        return None
    choices = [str(v) for v in (spec.get("choices") or []) if str(v).strip()]
    default = str(spec.get("default") or "").strip()
    if not choices or default not in choices:
        return None
    return default, choices


def resolve_reasoning_effort(
    cfg: dict[str, Any] | None,
    *,
    provider: str | None,
    model: str | None,
) -> str | None:
    """Итоговый ``reasoning_effort`` запроса: выбор пользователя или дефолт Hydra.

    Выбор хранится в ``api.providers.hydra.reasoning_by_model[модель]``;
    невалидное или отсутствующее значение заменяется дефолтом провайдера
    из каталога. None — параметр не отправлять.
    """
    spec = reasoning_spec(provider, model)
    if spec is None:
        return None
    default, choices = spec
    providers = ((cfg or {}).get("api") or {}).get("providers") or {}
    hydra_cfg = providers.get("hydra") if isinstance(providers, dict) else None
    stored_map = (hydra_cfg or {}).get("reasoning_by_model") if isinstance(hydra_cfg, dict) else None
    stored = stored_map.get(str(model or "").strip()) if isinstance(stored_map, dict) else None
    stored = str(stored or "").strip()
    return stored if stored in choices else default


#: Порог цены миллиона выходных токенов (₽), выше которого программа
#: предупреждает «это будет дорого» перед использованием модели.
EXPENSIVE_OUT_RUB_PER_M = 1000


def model_output_price_rub(provider: str | None, model: str | None) -> float | None:
    """Цена 1 млн выходных токенов модели Hydra в рублях или None, если неизвестна."""
    if str(provider or "").strip().lower() != "hydra":
        return None
    spec = HYDRA_MODEL_REASONING.get(str(model or "").strip())
    if not isinstance(spec, dict):
        return None
    price = spec.get("out_rub_per_m")
    return float(price) if isinstance(price, (int, float)) else None


DEFAULT_CONFIG: dict[str, Any] = {
    "multiple_description_search": {
        "enabled": False,
        "threshold": 0.30,
        "vision_fallback": {"provider": "hydra", "model": "grok-4.7", "image_limit": 10},
    },
    "api": {
        "provider": "hydra",
        "api_key": "",
        "base_url": "https://api.hydraai.ru/v1",
        "model": "grok-4.7",
        "temperature": 0.0,
        # 500 с: Vision-модели через агрегаторов (grok-4.7 у Hydra) реально
        # отвечают 300–450 с; прежние 180 с обрывали уже готовящийся ответ,
        # а повторы SDK заново списывали входные токены у провайдера.
        "timeout_sec": 500,
        "max_retries": 2,
        "max_input_chars": 60000,
        "vision_dpi": 220,
        "vision_max_pages": 8,
        "vision_enhance_scans": True,
        "vision_output_format": "auto",
        "vision_auto_orient": False,
        "ask_on_doubt": True,
        "providers": copy.deepcopy(PROVIDERS_CATALOG),
        "consensus": {
            "passes": 1,
            "pass2_provider": "openrouter",
            "pass2_model": "nvidia/nemotron-3.5-super-vl:free",
            "pass3_provider": "routerai",
            "pass3_model": "x-ai/grok-4.7",
        },
        # ИИ-советник по конфликтам между участками набора PDF (Шаг 1).
        # ``enabled`` — выключатель, ``auto`` — спрашивать без кнопки (по умолчанию
        # выключено: платный вопрос только с разрешения пользователя),
        # ``attempts`` — сколько раз переспрашивать, если ответ оборвался.
        "conflict_advisor": {
            "enabled": True,
            "auto": False,
            "attempts": 3,
            "max_tokens": None,
            "max_images": 16,
        },
    },
    "drawing": {
        "base_scale": 16.0,
        "base_text_height": 0.9,
        "available_scales": [10.0, 16.0, 20.0, 30.0, 40.0, 50.0, 60.0],
        "text_offset_factor": 1.8,
        "street_offset_factor": 6.5,
        "street_height_factor": 1.9,
        "corner_label_gap_factor": 2.4,
        "corner_distance_offset_factor": 1.9,
        "long_side_threshold_ft": 40.0,
        "stack_short_side_ft": 30.0,
        "stacked_line_gap_factor": 1.9,
        "char_width_factor": 0.70,
        "space_width_factor": 0.75,
        "max_label_fill_ratio": 0.72,
        "max_stretch_spaces": 65,
        "front_side_index": 0,
        "degrees_as_control_code": True,
        "text_style": "BOUNDARY",
        "draw_street_extensions": True,
        "property_as_lines": True,
        "leave_gap_open": True,
        "rounding_gap_tolerance_ft": 0.015,
        "zoom_extents": True,
        "zoom_margin_scale": 0.84,
    },
    "layers": {
        "property_line": "PL",
        "boundary_text": "M-TAX-DIM",
        "street_row": "M-ROW-LINE",
        "neighbor_lot": "NEIGHBOR_LOT",
    },
    "layer_colors": {
        "property_line": 3,
        "boundary_text": 7,
        "street_row": 4,
        "neighbor_lot": 4,
    },
    # Полный путь GitHub (репозиторий/ветка/.zip), откуда кнопка «Обновить версию»
    # скачивает актуальный архив и принудительно разворачивает его поверх папки
    # программы. Источник сохраняется, чтобы не вводить его заново при каждом запуске.
    "update": {
        "source_url": "",
    },
    "deed_intake": {
        "preferred_browser": "auto",
        "ai_doctor_enabled": True,
    },
}


def _deep_update(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Рекурсивно накладывает extra на base (base меняется на месте)."""
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_update(base[key], value)
        else:
            base[key] = value
    return base


def is_protected_key(value: str | None) -> bool:
    """Проверяет, хранится ли ключ в защищённом (пересчитываемом) виде tsai1:…."""
    return str(value or "").strip().startswith(PROTECTED_KEY_PREFIX)


def clean_provider_key(provider: str, raw_key: str | None) -> str:
    """
    Очищает API-ключ провайдера.

    В contextual-chatbot ключ Hydra AI может храниться с суффиксом ``$$``
    (маркер Full Hydra Mode) — срезаем его, чтобы такой ключ работал без правок.
    Защищённые токены ``tsai1:…`` возвращаются без модификации до момента пересчёта.
    """
    key = str(raw_key or "").strip()
    if is_protected_key(key):
        return key
    if provider.strip().lower() == "hydra" and key.endswith("$$"):
        key = key[:-2].strip()
    return key


def _machine_fingerprint() -> bytes:
    """
    Аппаратно-системный отпечаток текущего ПК и учётной записи ОС (32 байта SHA-256).

    Никогда не сохраняется в .json/.env и не попадает в git: украденные файлы
    на компьютере злоумышленника имеют другой MachineGuid/machine-id и не
    проходят проверку целостности HMAC / Windows DPAPI.
    Кэшируется один раз на процесс, чтобы параллельные потоки не дёргали
    одновременно реестр Windows и iphlpapi (uuid.getnode).
    """
    global _MACHINE_FINGERPRINT_CACHE
    if _MACHINE_FINGERPRINT_CACHE is not None:
        return _MACHINE_FINGERPRINT_CACHE
    with CLIENT_INIT_LOCK:
        if _MACHINE_FINGERPRINT_CACHE is not None:
            return _MACHINE_FINGERPRINT_CACHE
        parts: list[str] = []
        if sys.platform == "win32":  # pragma: no cover - Windows registry
            try:
                import winreg

                access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\Microsoft\Cryptography",
                    0,
                    access,
                ) as reg_key:
                    guid, _ = winreg.QueryValueEx(reg_key, "MachineGuid")
                    if guid:
                        parts.append(str(guid).strip())
            except Exception:  # noqa: BLE001
                parts.append(os.environ.get("COMPUTERNAME", ""))
            parts.append(os.environ.get("USERNAME", ""))
        else:
            for mid_path in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
                if mid_path.exists():
                    try:
                        mid = mid_path.read_text(encoding="utf-8").strip()
                    except OSError:
                        mid = ""
                    if mid:
                        parts.append(mid)
                        break
            if not parts:
                parts.append(platform.node())
            try:
                parts.append(getpass.getuser())
            except Exception:  # noqa: BLE001
                parts.append(str(os.getuid()) if hasattr(os, "getuid") else "user")

        parts.append(str(uuid.getnode()))
        raw = "tsai-hw-v1|" + "|".join(parts)
        _MACHINE_FINGERPRINT_CACHE = hashlib.sha256(raw.encode("utf-8")).digest()
        return _MACHINE_FINGERPRINT_CACHE


def _dpapi_protect(data: bytes, entropy: bytes) -> bytes | None:
    """Дополнительная обёртка Windows DPAPI (привязка к учётной записи Windows)."""
    if sys.platform != "win32":
        return None
    with CLIENT_INIT_LOCK:
        try:  # pragma: no cover - Windows Crypt32
            import ctypes
            import ctypes.wintypes

            class _DataBlob(ctypes.Structure):
                _fields_ = [
                    ("cbData", ctypes.wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char)),
                ]

            crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            crypt32.CryptProtectData.argtypes = [
                ctypes.POINTER(_DataBlob),
                ctypes.c_wchar_p,
                ctypes.POINTER(_DataBlob),
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.wintypes.DWORD,
                ctypes.POINTER(_DataBlob),
            ]
            crypt32.CryptProtectData.restype = ctypes.wintypes.BOOL
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p

            in_buf = ctypes.create_string_buffer(data, len(data))
            ent_buf = ctypes.create_string_buffer(entropy, len(entropy))
            in_blob = _DataBlob(len(data), in_buf)
            ent_blob = _DataBlob(len(entropy), ent_buf)
            out_blob = _DataBlob()

            ok = crypt32.CryptProtectData(
                ctypes.byref(in_blob),
                "TitleSurveyAI",
                ctypes.byref(ent_blob),
                None,
                None,
                0x01,  # CRYPTPROTECT_UI_FORBIDDEN
                ctypes.byref(out_blob),
            )
            if not ok:
                return None
            try:
                return ctypes.string_at(out_blob.pbData, out_blob.cbData)
            finally:
                kernel32.LocalFree(out_blob.pbData)
        except Exception:  # noqa: BLE001
            return None


def _dpapi_unprotect(data: bytes, entropy: bytes) -> bytes:
    """Распаковка Windows DPAPI (сериализована, без гонки ctypes.windll.crypt32)."""
    if sys.platform != "win32":
        raise KeyProtectionError(
            "ключ защищён через Windows DPAPI и может быть пересчитан только на том же ПК Windows"
        )
    with CLIENT_INIT_LOCK:
        try:  # pragma: no cover - Windows Crypt32
            import ctypes
            import ctypes.wintypes

            class _DataBlob(ctypes.Structure):
                _fields_ = [
                    ("cbData", ctypes.wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char)),
                ]

            crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            crypt32.CryptUnprotectData.argtypes = [
                ctypes.POINTER(_DataBlob),
                ctypes.c_void_p,
                ctypes.POINTER(_DataBlob),
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.wintypes.DWORD,
                ctypes.POINTER(_DataBlob),
            ]
            crypt32.CryptUnprotectData.restype = ctypes.wintypes.BOOL
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p

            in_buf = ctypes.create_string_buffer(data, len(data))
            ent_buf = ctypes.create_string_buffer(entropy, len(entropy))
            in_blob = _DataBlob(len(data), in_buf)
            ent_blob = _DataBlob(len(entropy), ent_buf)
            out_blob = _DataBlob()

            ok = crypt32.CryptUnprotectData(
                ctypes.byref(in_blob),
                None,
                ctypes.byref(ent_blob),
                None,
                None,
                0x01,  # CRYPTPROTECT_UI_FORBIDDEN
                ctypes.byref(out_blob),
            )
            if not ok:
                raise KeyProtectionError("Windows DPAPI отклонил расшифровку (чужой ПК/профиль или неверный PIN)")
            try:
                return ctypes.string_at(out_blob.pbData, out_blob.cbData)
            finally:
                kernel32.LocalFree(out_blob.pbData)
        except KeyProtectionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise KeyProtectionError(f"ошибка Windows DPAPI при пересчёте ключа: {exc}") from exc


def _derive_protection_keys(provider: str, salt: bytes, secret: str) -> tuple[bytes, bytes]:
    master = (
        _machine_fingerprint()
        + b"|"
        + provider.strip().lower().encode("utf-8")
        + b"|"
        + str(secret or "").strip().encode("utf-8")
    )
    derived = hashlib.pbkdf2_hmac("sha256", master, salt, 200_000, dklen=64)
    return derived[:32], derived[32:]


def _xor_keystream(data: bytes, enc_key: bytes, salt: bytes) -> bytes:
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = hmac.new(
            enc_key, salt + counter.to_bytes(4, "big"), hashlib.sha256
        ).digest()
        chunk_len = min(len(block), len(data) - offset)
        for idx in range(chunk_len):
            out[offset + idx] = data[offset + idx] ^ block[idx]
        offset += chunk_len
        counter += 1
    return bytes(out)


def protect_api_key(
    provider: str,
    raw_key: str | None,
    *,
    secret: str = "",
    unlock_secret: str | None = None,
) -> str:
    """
    Преобразует реальный API-ключ в защищённый хранимый токен ``tsai1:…``.

    В файлах (.json / .env) сохраняется только этот токен: он привязан к
    аппаратному отпечатку ПК, Windows DPAPI (в Windows) и опциональному PIN-коду
    в памяти, поэтому украденные конфиги бесполезны для злоумышленника.
    """
    cleaned = clean_provider_key(provider, raw_key)
    if not cleaned:
        return ""
    if is_protected_key(cleaned):
        # Уже защищённый токен: сначала раскрываем реальный ключ, чтобы не шифровать дважды.
        prev_secret = secret if unlock_secret is None else unlock_secret
        try:
            cleaned = unprotect_api_key(provider, cleaned, secret=secret)
        except KeyProtectionError:
            if prev_secret != secret:
                cleaned = unprotect_api_key(provider, cleaned, secret=prev_secret)
            else:
                raise

    salt = os.urandom(16)
    enc_key, mac_key = _derive_protection_keys(provider, salt, secret)
    ciphertext = _xor_keystream(cleaned.encode("utf-8"), enc_key, salt)
    tag = hmac.new(mac_key, b"tsai1:v1|" + salt + ciphertext, hashlib.sha256).digest()[:16]
    payload = salt + tag + ciphertext

    entropy = hashlib.sha256(
        f"dpapi|{provider.strip().lower()}|{str(secret or '').strip()}".encode("utf-8")
    ).digest()
    dpapi_blob = _dpapi_protect(payload, entropy)
    if dpapi_blob is not None:
        b64 = base64.urlsafe_b64encode(dpapi_blob).decode("ascii").rstrip("=")
        return f"{PROTECTED_KEY_PREFIX}dpapi:{b64}"

    b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{PROTECTED_KEY_PREFIX}v1:{b64}"


def unprotect_api_key(provider: str, stored_key: str | None, *, secret: str = "") -> str:
    """
    Пересчитывает реальный API-ключ в оперативной памяти из хранимого ``tsai1:…``.
    Обычные (незащищённые) строки возвращает после стандартной очистки.
    """
    token = str(stored_key or "").strip()
    if not token:
        return ""
    if not is_protected_key(token):
        return clean_provider_key(provider, token)

    parts = token.split(":", 2)
    if len(parts) != 3 or parts[1] not in {"v1", "dpapi"} or not parts[2]:
        raise KeyProtectionError(f"повреждён формат защищённого ключа ({provider})")

    scheme, b64_data = parts[1], parts[2]
    padded = b64_data + "=" * (-len(b64_data) % 4)
    try:
        raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:  # noqa: BLE001
        raise KeyProtectionError(f"повреждён защищённый ключ ({provider}): {exc}") from exc

    if scheme == "dpapi":
        entropy = hashlib.sha256(
            f"dpapi|{provider.strip().lower()}|{str(secret or '').strip()}".encode("utf-8")
        ).digest()
        payload = _dpapi_unprotect(raw_bytes, entropy)
    else:
        payload = raw_bytes

    if len(payload) <= 32:
        raise KeyProtectionError(f"повреждён защищённый ключ ({provider}): слишком короткий блок")

    salt, tag, ciphertext = payload[:16], payload[16:32], payload[32:]
    enc_key, mac_key = _derive_protection_keys(provider, salt, secret)
    expected_tag = hmac.new(
        mac_key, b"tsai1:v1|" + salt + ciphertext, hashlib.sha256
    ).digest()[:16]
    if not hmac.compare_digest(tag, expected_tag):
        raise KeyProtectionError(
            f"не удалось пересчитать защищённый API-ключ ({provider}): "
            "введите верный «Код пересчёта (PIN)» или вставьте ключ заново "
            "(ключ привязан к конкретному ПК и PIN-коду)"
        )
    try:
        real_key = _xor_keystream(ciphertext, enc_key, salt).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KeyProtectionError(f"ошибка декодирования ключа ({provider})") from exc
    return clean_provider_key(provider, real_key)


def load_dotenv_dict(path: str | Path | None = None) -> dict[str, str]:
    """Читает пары KEY=VALUE из .env (без записи открытых ключей в os.environ)."""
    env_path = Path(path) if path is not None else ENV_PATH
    if not env_path.exists():
        return {}
    result: dict[str, str] = {}
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            result[key] = value
    return result


def save_protected_env(
    keys_by_provider: dict[str, str],
    *,
    secret: str = "",
    unlock_secret: str | None = None,
    path: str | Path | None = None,
) -> Path:
    """
    Сохраняет API-ключи провайдеров в .env ТОЛЬКО в защищённом виде ``tsai1:…``,
    сохраняя прочие строки и комментарии существующего .env.
    """
    env_path = Path(path) if path is not None else ENV_PATH
    env_updates: dict[str, str] = {}
    for pid, raw_val in keys_by_provider.items():
        p_cfg = PROVIDERS_CATALOG.get(pid, {})
        env_name = str(p_cfg.get("env_key") or f"{pid.upper()}_API_KEY").strip()
        val = str(raw_val or "").strip()
        if val:
            env_updates[env_name] = protect_api_key(
                pid, val, secret=secret, unlock_secret=unlock_secret
            )

    existing_lines: list[str] = []
    if env_path.exists():
        existing_lines = env_path.read_text(encoding="utf-8").splitlines()

    written: set[str] = set()
    output_lines: list[str] = []
    if not existing_lines:
        output_lines.append(
            "# Защищённые API-ключи Title Survey AI (реальный ключ пересчитывается в RAM)"
        )
    for raw_line in existing_lines:
        stripped = raw_line.strip()
        check = stripped[7:].strip() if stripped.lower().startswith("export ") else stripped
        if check and not check.startswith("#") and "=" in check:
            k_name = check.split("=", 1)[0].strip()
            if k_name in env_updates:
                output_lines.append(f"{k_name}={env_updates[k_name]}")
                written.add(k_name)
                continue
        output_lines.append(raw_line)

    for k_name, protected_val in env_updates.items():
        if k_name not in written:
            output_lines.append(f"{k_name}={protected_val}")

    env_path.write_text("\n".join(output_lines).rstrip() + "\n", encoding="utf-8")
    return env_path


def _read_json_dict(cfg_path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{cfg_path.name} повреждён ({exc}); путь: {cfg_path}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{cfg_path.name} должен содержать JSON-объект; путь: {cfg_path}")
    return raw


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """
    Читает config.json (а при вызове по умолчанию также config.local.json и .env)
    и дополняет значениями по умолчанию.

    Защищённые токены ``tsai1:…`` остаются в зашифрованном виде до вызова
    ``resolve_api_target()``, где пересчитываются в реальный ключ в памяти.
    """
    cfg_path = Path(path) if path is not None else CONFIG_PATH
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if cfg_path.exists():
        _deep_update(cfg, _read_json_dict(cfg_path))
    if path is None and LOCAL_CONFIG_PATH.exists():
        _deep_update(cfg, _read_json_dict(LOCAL_CONFIG_PATH))

    # Миграция 4.81.10: значение 180 — прежний поставляемый таймаут ожидания
    # ответа LLM. Обновление не перезаписывает пользовательский config.json
    # (защищён в app_updater), поэтому старый дефолт поднимаем здесь до 500 с:
    # ответы Vision-моделей дольше 180 с клиент просто не дожидался и платил
    # за повторы. Явно заданные другие значения не трогаем.
    if cfg.get("api", {}).get("timeout_sec") == 180:
        cfg["api"]["timeout_sec"] = 500

    # Миграция 4.81.11: список моделей Hydra пересмотрен — прежние модели не
    # имеют визуального входа, поэтому из списка удаляются, а Vision-модели
    # из каталога добавляются. Пользовательский config.json обновлением не
    # перезаписывается, поэтому вычищаем прямо здесь; пользовательские
    # ручные имена моделей (если были добавлены) не трогаем.
    hydra_cfg = (cfg.get("api", {}).get("providers") or {}).get("hydra")
    if isinstance(hydra_cfg, dict):
        removed_hydra = set(LEGACY_HYDRA_TEXT_MODELS)
        old_models = [str(m) for m in (hydra_cfg.get("models") or []) if str(m).strip()]
        catalog_models = [str(m) for m in PROVIDERS_CATALOG["hydra"]["models"]]
        # Порядок списка задаёт каталог (новые модели видны сразу, а не в хвосте);
        # ручные имена пользователя, которых нет в каталоге, сохраняются после.
        kept = list(catalog_models) + [
            m for m in old_models if m not in removed_hydra and m not in catalog_models
        ]
        hydra_cfg["models"] = kept
        fallback_model = str(
            PROVIDERS_CATALOG["hydra"].get("default_model") or "grok-4.7"
        )
        if str(hydra_cfg.get("selected_model") or "").strip() in removed_hydra:
            hydra_cfg["selected_model"] = fallback_model
        if str(hydra_cfg.get("default_model") or "").strip() in removed_hydra:
            hydra_cfg["default_model"] = fallback_model
        if not isinstance(hydra_cfg.get("reasoning_by_model"), dict):
            hydra_cfg["reasoning_by_model"] = {}
        # Выброшенный топ-левел api.model и цели консенсуса на удалённых моделях
        if str((cfg.get("api") or {}).get("provider") or "").strip().lower() == "hydra":
            if str((cfg.get("api") or {}).get("model") or "").strip() in removed_hydra:
                cfg["api"]["model"] = fallback_model
        cons_cfg = (cfg.get("api") or {}).get("consensus")
        if isinstance(cons_cfg, dict):
            for key in ("pass2_model", "pass3_model"):
                section_pid = str(cons_cfg.get(key.replace("model", "provider")) or "").strip().lower()
                if section_pid == "hydra" and str(cons_cfg.get(key) or "").strip() in removed_hydra:
                    cons_cfg[key] = fallback_model

    # Миграция 5.18: список моделей RouterAI сокращён до Grok 4.7/4.6, jev и
    # microsoft. Пользовательский config.json обновлением не перезаписывается,
    # поэтому прежние модели вычищаем здесь (иначе Grok в выборе не виден:
    # сохранённый список перекрывает каталог), а цели на удалённых моделях
    # переводим на Grok 4.7. Ручные имена вне прежнего списка не трогаем.
    routerai_cfg = (cfg.get("api", {}).get("providers") or {}).get("routerai")
    if isinstance(routerai_cfg, dict):
        removed_routerai = set(LEGACY_ROUTERAI_MODELS)
        old_models = [str(m) for m in (routerai_cfg.get("models") or []) if str(m).strip()]
        catalog_models = [str(m) for m in PROVIDERS_CATALOG["routerai"]["models"]]
        routerai_cfg["models"] = list(catalog_models) + [
            m for m in old_models if m not in removed_routerai and m not in catalog_models
        ]
        routerai_fallback = str(
            PROVIDERS_CATALOG["routerai"].get("default_model") or "x-ai/grok-4.7"
        )
        for field in ("selected_model", "default_model"):
            if str(routerai_cfg.get(field) or "").strip() in removed_routerai:
                routerai_cfg[field] = routerai_fallback
        if str((cfg.get("api") or {}).get("provider") or "").strip().lower() == "routerai":
            if str((cfg.get("api") or {}).get("model") or "").strip() in removed_routerai:
                cfg["api"]["model"] = routerai_fallback
        cons_cfg = (cfg.get("api") or {}).get("consensus")
        if isinstance(cons_cfg, dict):
            for key in ("pass2_model", "pass3_model"):
                section_pid = str(cons_cfg.get(key.replace("model", "provider")) or "").strip().lower()
                if section_pid == "routerai" and str(cons_cfg.get(key) or "").strip() in removed_routerai:
                    cons_cfg[key] = routerai_fallback

    dotenv_vars = load_dotenv_dict() if path is None else {}
    api = cfg["api"]
    providers = api.setdefault("providers", copy.deepcopy(PROVIDERS_CATALOG))
    for pid, p_cfg in providers.items():
        if not isinstance(p_cfg, dict):
            continue
        raw_key = clean_provider_key(pid, p_cfg.get("api_key"))
        env_name = str(p_cfg.get("env_key") or "").strip()
        if not raw_key and env_name:
            raw_key = clean_provider_key(
                pid, os.environ.get(env_name, "") or dotenv_vars.get(env_name, "")
            )
        p_cfg["api_key"] = raw_key

    active_pid = str(api.get("provider") or "hydra").strip().lower()
    active_key = ""
    if isinstance(providers.get(active_pid), dict):
        active_key = str(providers[active_pid].get("api_key") or "").strip()

    if not str(api.get("api_key") or "").strip():
        api["api_key"] = (
            active_key
            or os.environ.get("OPENAI_API_KEY", "").strip()
            or dotenv_vars.get("OPENAI_API_KEY", "").strip()
            or os.environ.get("CAD_LLM_API_KEY", "").strip()
            or dotenv_vars.get("CAD_LLM_API_KEY", "").strip()
        )
    return cfg


def resolve_api_target(
    cfg: dict[str, Any],
    *,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    key_secret: str = "",
) -> dict[str, str]:
    """
    Определяет итоговые параметры вызова LLM и пересчитывает защищённый ключ в RAM.
    """
    api_cfg = cfg.get("api", {})
    providers = api_cfg.get("providers") or {}
    cfg_provider = str(api_cfg.get("provider") or "hydra").strip().lower()
    provider_id = str(provider or cfg_provider or "hydra").strip().lower()
    p_cfg = providers.get(provider_id) if isinstance(providers, dict) else None
    if not isinstance(p_cfg, dict):
        p_cfg = {}

    provider_label = str(p_cfg.get("label") or provider_id or "LLM")
    env_key = str(p_cfg.get("env_key") or "").strip()
    dotenv_vars = load_dotenv_dict()

    if provider is not None and provider_id != cfg_provider:
        base_url = str(p_cfg.get("base_url") or api_cfg.get("base_url") or "").strip()
        chosen_model = str(
            model
            or p_cfg.get("selected_model")
            or p_cfg.get("default_model")
            or api_cfg.get("model")
            or "grok-4.7"
        ).strip()
    else:
        base_url = str(p_cfg.get("base_url") or api_cfg.get("base_url") or "").strip()
        chosen_model = str(
            model
            or api_cfg.get("model")
            or p_cfg.get("selected_model")
            or p_cfg.get("default_model")
            or "grok-4.7"
        ).strip()

    raw_key = (
        api_key
        or p_cfg.get("api_key")
        or (os.environ.get(env_key, "") if env_key else "")
        or (dotenv_vars.get(env_key, "") if env_key else "")
        or api_cfg.get("api_key")
        or os.environ.get("OPENAI_API_KEY", "")
        or dotenv_vars.get("OPENAI_API_KEY", "")
        or os.environ.get("CAD_LLM_API_KEY", "")
        or dotenv_vars.get("CAD_LLM_API_KEY", "")
    )
    real_key = unprotect_api_key(provider_id, raw_key, secret=key_secret)
    return {
        "provider": provider_id,
        "provider_label": provider_label,
        "base_url": base_url,
        "model": chosen_model,
        "api_key": real_key,
        "env_key": env_key,
    }


def save_config(cfg: dict[str, Any], path: str | Path | None = None) -> Path:
    """Сохраняет конфигурацию (используется кнопкой «Сохранить» в GUI)."""
    cfg_path = Path(path) if path is not None else CONFIG_PATH
    cfg_path.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return cfg_path


# ---------------------------------------------------------------------------
# Геодезические румбы: DMS <-> десятичные градусы, каноничная подпись
# ---------------------------------------------------------------------------


def dms_to_degrees(degrees: float, minutes: float, seconds: float) -> float:
    """75°20'20" -> 75.338888..."""
    return float(degrees) + float(minutes) / 60.0 + float(seconds) / 3600.0


def _carry_dms(degrees: int, minutes: int, seconds: float) -> tuple[int, int, float]:
    """Нормализует DMS: 75°59'59.999" -> 75°59'60" -> 76°00'00"."""
    d, m, s = int(degrees), int(minutes), round(float(seconds), 2)
    if s >= 60.0:
        s -= 60.0
        m += 1
    if m >= 60:
        m -= 60
        d += 1
    if s < 0:  # защита от мусорного ввода
        s = 0.0
    return d, m, s


def _fmt_seconds(seconds: float) -> str:
    text = f"{seconds:.2f}".rstrip("0").rstrip(".")
    return text if text else "0"


def bearing_label(ns: str, degrees: int, minutes: int, seconds: float, ew: str) -> str:
    """
    Каноничная подпись румба: ``N 75°20'20" E``.

    Для ровных минут секунды не печатаются: ``N 45°00' E``.
    """
    degrees = int(degrees)
    minutes = int(minutes)
    if round(float(seconds), 2) == 0.0:
        return f"{ns} {degrees}°{minutes:02d}' {ew}"
    return f"{ns} {degrees}°{minutes:02d}'{_fmt_seconds(seconds)}\" {ew}"


# ---------------------------------------------------------------------------
# Pydantic-модели (Structured Outputs)
# ---------------------------------------------------------------------------


_VULGAR_FRACTIONS: dict[str, str] = {
    "½": " 1/2",
    "¼": " 1/4",
    "¾": " 3/4",
    "⅛": " 1/8",
    "⅜": " 3/8",
    "⅝": " 5/8",
    "⅞": " 7/8",
}

_FEET_INCHES_STR_RE = re.compile(
    r"(?P<ft>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?:feet|foot|ft\.?|')\s*(?:-\s*|and\s+)?"
    r"(?:"
    r"(?P<in>\d+(?:\.\d+)?)(?:[\s-]+(?P<fnum>\d+)\s*/\s*(?P<fden>\d+))?"
    r"|(?P<pnum>\d+)\s*/\s*(?P<pden>\d+)"
    r")\s*(?:inches|inch|in\.?|\")",
    re.IGNORECASE,
)


def _replace_vulgar_fractions(text: str) -> str:
    for glyph, ascii_frac in _VULGAR_FRACTIONS.items():
        if glyph in text:
            text = text.replace(glyph, ascii_frac)
    return text


def _feet_inches_match_to_ft(fi: re.Match[str]) -> float:
    feet = float(fi.group("ft").replace(",", ""))
    inches = float(fi.group("in")) if fi.group("in") is not None else 0.0
    if fi.group("fnum") and fi.group("fden") and float(fi.group("fden")) > 0:
        inches += float(fi.group("fnum")) / float(fi.group("fden"))
    elif fi.group("pnum") and fi.group("pden") and float(fi.group("pden")) > 0:
        inches += float(fi.group("pnum")) / float(fi.group("pden"))
    return feet + inches / 12.0


def _coerce_float(value: Any) -> float | None:
    """'1,250.50 ft' -> 1250.5; '25\\'-6 1/2\"' -> 25.5417; '' / None -> None."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("ожидалось число, получено bool")
    if isinstance(value, (int, float)):
        return float(value)
    text = _replace_vulgar_fractions(
        str(value).strip().replace(",", "").replace("\u00a0", " ")
    )
    if not text or text in {"-", "—", "n/a", "N/A", "none", "null"}:
        return None
    fi = _FEET_INCHES_STR_RE.search(text)
    if fi:
        return _feet_inches_match_to_ft(fi)
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        raise ValueError(f"не удалось прочитать число из {value!r}")
    return float(match.group(0))


def _clean_name(value: Any) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    text = text.strip(" ,;:")
    return text or None


class Segment(BaseModel):
    """
    Одна сторона участка («call» в legal description), по порядку обхода.

    Румб задаётся компонентами (ns/degrees/minutes/seconds/ew) и подписью
    `bearing_label`, которая всегда пересчитывается в каноничный вид —
    так подпись гарантированно совпадает с геометрией.

    Для участков Нью-Йорка (Queens/Brooklyn/Bronx/Manhattan), где стороны
    описаны через «PARALLEL WITH …» / «AT RIGHT ANGLES TO …» / «INTERIOR ANGLE»
    без компасного румба, геометрия всё равно хранится через вычисленный румб,
    а `has_bearing=False` убирает искусственный DMS-румб с чертежа, оставляя
    длину и `course_note` / `interior_angle`.
    """

    model_config = ConfigDict(extra="forbid")
    _auto_corrections: list[drawing_warnings.AutoCorrection] = PrivateAttr(default_factory=list)

    ns: Literal["N", "S"] = Field(description="Первая буква румба: N или S")
    degrees: int = Field(ge=0, le=90, description="Градусы румба, 0..90")
    minutes: int = Field(ge=0, le=59, description="Минуты, 0..59")
    seconds: float = Field(ge=0, le=60, description="Секунды, 0..60")
    ew: Literal["E", "W"] = Field(description="Вторая буква румба: E или W")
    distance_ft: float = Field(gt=0, description="Длина стороны в футах")
    distance_source: str | None = Field(
        default=None,
        description="Исходный размер этой стороны в футах и дюймах, только если так напечатано; например 13 feet 8 inches",
    )
    bearing_label: str | None = Field(
        default=None,
        description='Готовая подпись румба, например N 75°20\'20" E',
    )
    has_bearing: bool = Field(
        default=True,
        description=(
            "True, если в документе/на чертеже явно указан компасный румб (N/S deg E/W); "
            "False, если направление задано относительно улиц (PARALLEL WITH / AT RIGHT ANGLES / вдоль улицы)"
        ),
    )
    course_note: str | None = Field(
        default=None,
        description=(
            "Текстовая пометка вдоль стороны без румба, например "
            "'PARALLEL WITH QUEENS MIDTOWN EXPY' или 'AT RIGHT ANGLES TO QUEENS MIDTOWN EXPRESSWAY'"
        ),
    )
    interior_angle: str | None = Field(
        default=None,
        description='Внутренний угол в начальной вершине этой стороны, например 93°33\'29.5"',
    )
    party_wall: bool = Field(
        default=False,
        description="True только если именно эта сторона описана как проходящая через party wall",
    )

    bearing_solved: bool = Field(
        default=False,
        description=(
            "True, если румб не прочитан в тексте, а вычислен по замыканию контура "
            "(одна сторона без румба, длина известна). Такой румб нужно сверить с документом."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _preprocess_segment_raw(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        item = dict(data)
        raw_distance = item.get("distance_ft")
        if isinstance(raw_distance, str) and not item.get("distance_source"):
            raw_normalized = _replace_vulgar_fractions(raw_distance.strip())
            if _FEET_INCHES_STR_RE.fullmatch(raw_normalized):
                item["distance_source"] = raw_normalized

        # Нормализация кардинальных сокращений от LLM (напр. ns="E", degrees=0 -> N 90° E)
        raw_ns = str(item.get("ns") or "").strip().upper()[:1]
        raw_ew = str(item.get("ew") or "").strip().upper()[:1]
        deg_f = _coerce_float(item.get("degrees"))
        min_f = _coerce_float(item.get("minutes"))
        sec_f = _coerce_float(item.get("seconds"))
        if raw_ns in {"E", "W"} and (deg_f is None or abs(deg_f) < 1e-9):
            item["ns"] = "N"
            item["ew"] = raw_ns
            deg_f = 90.0
            item["degrees"] = 90
        elif raw_ns in {"N", "S"} and raw_ew in {"N", "S"} and (deg_f is None or abs(deg_f) < 1e-9):
            item["ew"] = "E"
        else:
            raw_has = item.get("has_bearing")
            has_b_false = (
                raw_has is False
                or (isinstance(raw_has, str) and raw_has.strip().lower() in {"false", "0", "no"})
            )
            c_note = str(item.get("course_note") or "").strip()
            if (
                has_b_false
                and c_note
                and (deg_f is None or abs(deg_f) < 1e-9)
                and (min_f is None or abs(min_f) < 1e-9)
                and (sec_f is None or abs(sec_f) < 1e-9)
            ):
                m_inter = re.match(
                    r"^\s*(?:thence\s+|running\s+)?(?:due\s+)?"
                    r"(north|south)[-\s]*(east|west)(?:erly|ward|wardly)?\b",
                    c_note,
                    re.IGNORECASE,
                )
                m_ew = re.match(
                    r"^\s*(?:thence\s+|running\s+)?(?:due\s+)?(east(?:erly|ward)?|west(?:erly|ward)?)\b"
                    r"(?!\s*-?\s*(?:north|south))",
                    c_note,
                    re.IGNORECASE,
                )
                if m_inter:
                    item["ns"] = "N" if m_inter.group(1).lower() == "north" else "S"
                    item["ew"] = "E" if m_inter.group(2).lower() == "east" else "W"
                    deg_f = 45.0
                    item["degrees"] = 45
                elif m_ew:
                    item["ns"] = "N"
                    item["ew"] = "E" if m_ew.group(1).lower().startswith("east") else "W"
                    deg_f = 90.0
                    item["degrees"] = 90

        # Раскладываем дробные градусы/минуты (напр. degrees=75.5 -> 75°30'00")
        if deg_f is not None:
            m_val = min_f if min_f is not None else 0.0
            s_val = sec_f if sec_f is not None else 0.0
            deg_frac = abs(deg_f) - int(abs(deg_f))
            if deg_frac > 1e-7 and abs(m_val) < 1e-9 and abs(s_val) < 1e-9:
                sign_d = -1 if deg_f < 0 else 1
                whole_d = int(abs(deg_f))
                rem_m = (abs(deg_f) - whole_d) * 60.0
                whole_m = int(rem_m + 1e-9)
                rem_s = max(0.0, (rem_m - whole_m) * 60.0)
                deg_f = float(sign_d * whole_d)
                m_val = float(whole_m)
                s_val = round(rem_s, 2)
            else:
                min_frac = abs(m_val) - int(abs(m_val))
                if min_frac > 1e-7 and abs(s_val) < 1e-9:
                    whole_m = int(abs(m_val))
                    rem_s = (abs(m_val) - whole_m) * 60.0
                    m_val = float(-whole_m if m_val < 0 else whole_m)
                    s_val = round(rem_s, 2)

            if deg_f >= 0 and m_val >= 0 and s_val >= 0:
                c_deg, c_min, c_sec = _carry_dms(int(round(deg_f)), int(round(m_val)), s_val)
                item["degrees"] = c_deg
                item["minutes"] = c_min
                item["seconds"] = c_sec
        return item

    @field_validator("ns", "ew", mode="before")
    @classmethod
    def _normalize_quadrant(cls, value: Any) -> str:
        if isinstance(value, str):
            letter = value.strip().upper()[:1]
            if letter in {"N", "S", "E", "W"}:
                return letter
        raise ValueError(f"некорректная буква румба: {value!r}")

    @field_validator("degrees", "minutes", mode="before")
    @classmethod
    def _normalize_int(cls, value: Any) -> int:
        number = _coerce_float(value)
        if number is None:
            raise ValueError("пустое значение в румбе")  # pragma: no cover
        return int(round(number))

    @field_validator("seconds", mode="before")
    @classmethod
    def _normalize_seconds(cls, value: Any) -> float:
        number = _coerce_float(value)
        if number is None:
            return 0.0
        return round(number, 2)

    @field_validator("distance_ft", mode="before")
    @classmethod
    def _normalize_distance(cls, value: Any) -> float:
        number = _coerce_float(value)
        if number is None:
            raise ValueError("не указана длина стороны")
        if number <= 0:
            raise ValueError(f"длина стороны должна быть > 0, получено {number}")
        return number

    @field_validator("bearing_label", "course_note", "interior_angle", "distance_source", mode="before")
    @classmethod
    def _normalize_label(cls, value: Any) -> str | None:
        return _clean_name(value)

    @field_validator("has_bearing", mode="before")
    @classmethod
    def _normalize_has_bearing(cls, value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() not in {"false", "0", "no", "none"}
        return bool(value)

    @model_validator(mode="after")
    def _finalize(self) -> "Segment":
        d, m, s = _carry_dms(self.degrees, self.minutes, self.seconds)
        if d > 90 or (d == 90 and (m > 0 or s > 0)):
            raise ValueError("угол румба не может превышать 90°00'00\"")
        self.degrees, self.minutes, self.seconds = d, m, s
        self.bearing_label = bearing_label(self.ns, d, m, s, self.ew)
        return self

    # Удобные производные величины -----------------------------------------
    @property
    def azimuth_deg(self) -> float:
        """Азимут от севера по часовой стрелке, градусы."""
        angle = dms_to_degrees(self.degrees, self.minutes, self.seconds)
        if self.ns == "N":
            az = angle if self.ew == "E" else 360.0 - angle
        else:
            az = 180.0 - angle if self.ew == "E" else 180.0 + angle
        return az % 360.0

    @property
    def vector(self) -> tuple[float, float]:
        """(dX, dY) в футах: 0° = +Y (север), 90° = +X (восток)."""
        rad = math.radians(self.azimuth_deg)
        return self.distance_ft * math.sin(rad), self.distance_ft * math.cos(rad)


BoundarySegment = Segment


_CARDINAL_TO_AZIMUTH_DEG: dict[str, float] = {
    "N": 0.0,
    "NORTH": 0.0,
    "NORTHERLY": 0.0,
    "NORTHWARD": 0.0,
    "NE": 45.0,
    "NORTHEAST": 45.0,
    "NORTHEASTERLY": 45.0,
    "E": 90.0,
    "EAST": 90.0,
    "EASTERLY": 90.0,
    "EASTWARD": 90.0,
    "SE": 135.0,
    "SOUTHEAST": 135.0,
    "SOUTHEASTERLY": 135.0,
    "S": 180.0,
    "SOUTH": 180.0,
    "SOUTHERLY": 180.0,
    "SOUTHWARD": 180.0,
    "SW": 225.0,
    "SOUTHWEST": 225.0,
    "SOUTHWESTERLY": 225.0,
    "W": 270.0,
    "WEST": 270.0,
    "WESTERLY": 270.0,
    "WESTWARD": 270.0,
    "NW": 315.0,
    "NORTHWEST": 315.0,
    "NORTHWESTERLY": 315.0,
}


def _angle_diff_deg(a: float, b: float) -> float:
    """Кратчайшая угловая разница в градусах [0, 180]."""
    diff = (a - b) % 360.0
    return 360.0 - diff if diff > 180.0 else diff


def _make_tie_segment_like(
    seg: Segment,
    *,
    distance_ft: float,
    flip_180: bool = False,
) -> Segment:
    ns_val: Literal["N", "S"] = (
        ("S" if seg.ns == "N" else "N") if flip_180 else seg.ns
    )
    ew_val: Literal["E", "W"] = (
        ("W" if seg.ew == "E" else "E") if flip_180 else seg.ew
    )
    return Segment(
        ns=ns_val,
        degrees=seg.degrees,
        minutes=seg.minutes,
        seconds=seg.seconds,
        ew=ew_val,
        distance_ft=max(float(distance_ft), 1e-6),
        has_bearing=seg.has_bearing,
        course_note=None,
        interior_angle=None,
    )


def _select_front_segment_index_for_tie(
    segments: Sequence[Segment],
    *,
    front_segment_index: int | None = None,
    front_side: str | None = None,
    pob_direction_az: float | None = None,
) -> int:
    """Определяет индекс фасадного сегмента вдоль main_street для привязки POB."""
    n = len(segments)
    if front_segment_index is not None and 0 <= front_segment_index < n:
        return front_segment_index

    if front_side and front_side.upper() in _CARDINAL_TO_AZIMUTH_DEG and n >= 3:
        target_az = _CARDINAL_TO_AZIMUTH_DEG[front_side.upper()]
        tx = math.sin(math.radians(target_az))
        ty = math.cos(math.radians(target_az))
        pts: list[tuple[float, float]] = [(0.0, 0.0)]
        x, y = 0.0, 0.0
        for s in segments:
            dx, dy = s.vector
            x += dx
            y += dy
            pts.append((x, y))
        verts = pts[:-1]
        area2 = sum(
            verts[i][0] * verts[(i + 1) % n][1] - verts[(i + 1) % n][0] * verts[i][1]
            for i in range(n)
        )
        ccw = area2 >= 0.0
        best_idx = 0
        best_dot = -2.0
        for idx, s in enumerate(segments):
            c_note = (s.course_note or "").upper()
            if "PARALLEL WITH" in c_note or "AT RIGHT ANGLES" in c_note:
                continue
            dx, dy = s.vector
            length = math.hypot(dx, dy)
            if length < 1e-9:
                continue
            nx, ny = (dy / length, -dx / length) if ccw else (-dy / length, dx / length)
            dot = nx * tx + ny * ty
            if dot > best_dot:
                best_dot = dot
                best_idx = idx
        if best_dot > -1.5:
            return best_idx

    if pob_direction_az is not None:
        best_idx = 0
        best_collinear = 181.0
        for idx, s in enumerate(segments):
            c_note = (s.course_note or "").upper()
            if "PARALLEL WITH" in c_note or "AT RIGHT ANGLES" in c_note:
                continue
            d_same = _angle_diff_deg(s.azimuth_deg, pob_direction_az)
            d_opp = _angle_diff_deg((s.azimuth_deg + 180.0) % 360.0, pob_direction_az)
            collinear_err = min(d_same, d_opp)
            if collinear_err < best_collinear - 1e-6 or (
                abs(collinear_err - best_collinear) <= 1e-6 and idx == n - 1
            ):
                best_collinear = collinear_err
                best_idx = idx
        return best_idx

    return 0


def infer_corner_to_pob_bearing(
    segments: Sequence[Segment],
    *,
    distance_to_corner_ft: float | None,
    front_segment_index: int | None = None,
    front_side: str | None = None,
    pob_direction: str | float | None = None,
    explicit_tie_segment: Segment | None = None,
) -> Segment | None:
    """
    Вычисляет вектор привязки от перекрёстка улиц (0.0, 0.0) к точке начала участка (POB):
      * Для углового участка (`distance_to_corner_ft <= 0`) возвращает `None`.
      * Если в первом абзаце (COMMENCING AT) явно указан румб подхода к POB — берёт его.
      * Если указано кардинальное направление («distant 420.00 feet easterly from the corner…») —
        выбирает из `(front_seg, flip_180(front_seg))` румб вдоль `main_street`, сонаправленный ему.
      * Иначе определяет знак геометрически по положению POB относительно середины фасада:
        для замыкающего сегмента вдоль `main_street` (NYC: `S 75°20'20" W ... to POB`) разворачивает
        румб строго на 180° (`N 75°20'20" E`), а для стартового сегмента от POB дальше от угла —
        сохраняет направление фасадного сегмента.
    """
    if distance_to_corner_ft is None or distance_to_corner_ft <= 1e-6 or not segments:
        return None
    dist = float(distance_to_corner_ft)

    if explicit_tie_segment is not None:
        return _make_tie_segment_like(
            explicit_tie_segment, distance_ft=dist, flip_180=False
        )

    pob_az: float | None = None
    if isinstance(pob_direction, (int, float)):
        pob_az = float(pob_direction) % 360.0
    elif isinstance(pob_direction, str) and pob_direction.strip():
        token = pob_direction.strip().upper()
        pob_az = _CARDINAL_TO_AZIMUTH_DEG.get(token)
        if pob_az is None:
            for word in re.findall(r"[A-Z]+", token):
                if word in _CARDINAL_TO_AZIMUTH_DEG:
                    pob_az = _CARDINAL_TO_AZIMUTH_DEG[word]
                    break

    front_idx = _select_front_segment_index_for_tie(
        segments,
        front_segment_index=front_segment_index,
        front_side=front_side,
        pob_direction_az=pob_az,
    )
    front_seg = segments[front_idx]

    if pob_az is not None:
        diff_same = _angle_diff_deg(front_seg.azimuth_deg, pob_az)
        diff_flip = _angle_diff_deg((front_seg.azimuth_deg + 180.0) % 360.0, pob_az)
        return _make_tie_segment_like(
            front_seg,
            distance_ft=dist,
            flip_180=(diff_flip + 1e-6 < diff_same),
        )

    x, y = 0.0, 0.0
    start_x, start_y = 0.0, 0.0
    for idx, seg in enumerate(segments):
        if idx == front_idx:
            start_x, start_y = x, y
            break
        dx, dy = seg.vector
        x += dx
        y += dy
    fdx, fdy = front_seg.vector
    mid_x = start_x + 0.5 * fdx
    mid_y = start_y + 0.5 * fdy
    dot_along_front = mid_x * fdx + mid_y * fdy
    return _make_tie_segment_like(
        front_seg,
        distance_ft=dist,
        flip_180=(dot_along_front < -1e-9),
    )


class LegalDescription(BaseModel):
    """Результат разбора документа целиком (Schedule A / Deed / Survey PDF)."""

    model_config = ConfigDict(extra="forbid")
    # Метаинформация об источнике, не поле LLM-схемы и не часть deed.
    _source_lot_number: str | None = PrivateAttr(default=None)
    _source_lot_filename: str | None = PrivateAttr(default=None)
    _source_identity: dict[str, list[dict[str, str]]] = PrivateAttr(default_factory=dict)
    _source_file_sha256: str = PrivateAttr(default="")
    _extraction_sources: tuple[tuple[str, str], ...] = PrivateAttr(default_factory=tuple)
    _extraction_method: str = PrivateAttr(default="")

    main_street: str = Field(
        description="Улица, на которую выходит фасад участка (fronting ...)"
    )
    main_street_corrected: str | None = Field(
        default=None,
        description=("Исправленное название фасадной улицы только если меняется написание; "
                     "исходное прочитанное название обязательно остаётся в main_street, иначе null."),
    )
    main_street_note: str | None = Field(
        default=None,
        description=(
            "Пояснение под названием фасадной улицы, например "
            "'(38\\' WIDE ROADWAY EASEMENT)' или '(NOT MAPPED ON FINAL CITY PLAN)'"
        ),
    )
    main_street_former: str | None = Field(
        default=None,
        description=(
            "Старое название фасадной улицы, если в описании оно указано через "
            "'formerly', 'previously known as', 'formerly known as' или 'also known as' "
            "(в скобках или без), например 'CARLTON STREET'. В main_street остаётся "
            "только текущее название."
        ),
    )
    cross_street: str | None = Field(
        default=None,
        description="Пересекаемая улица, от которой отмеряется расстояние до угла",
    )
    cross_street_corrected: str | None = Field(
        default=None,
        description=("Исправленное название пересекаемой улицы только при исправлении; "
                     "исходное название обязательно остаётся в cross_street, иначе null."),
    )
    cross_street_former: str | None = Field(
        default=None,
        description="Старое название пересекаемой улицы, если прямо указано в источнике",
    )
    street_aliases: list[str] = Field(
        default_factory=list,
        description=(
            "Синонимы названий улиц, которые описание само связывает: «текущее = старое» "
            "(например «Father Capodanno Boulevard = Seaside Boulevard»). Пусто, если описание "
            "их не связывает."
        ),
    )
    distance_to_corner_ft: float = Field(
        default=0.0,
        ge=0.0,
        description=(
            "Расстояние вдоль фасадной улицы до угла/пересечения (0.0, 0.0), футы "
            "(0.0 для углового участка или если привязка к углу отсутствует)"
        ),
    )
    distance_to_corner_source: str | None = Field(
        default=None,
        description="Исходное расстояние привязки в футах и дюймах, только если прямо указано",
    )
    corner_to_pob_bearing: Segment | None = Field(
        default=None,
        description=(
            "Румб и длина шага ОТ перекрёстка улиц (0.0, 0.0) К точке начала (POB) "
            "вдоль main_street (null для углового участка distance_to_corner_ft == 0). "
            "Если в преамбуле указано только направление ('distant 420 feet easterly from the corner'), "
            "вычисляется по румбу main_street как противоположный на 180° замыкающему сегменту вдоль улицы."
        ),
    )
    pob_direction: str | None = Field(
        default=None,
        description=(
            "Буквальное словесное направление от перекрёстка до точки начала (POB), "
            "если прямо напечатано во фразе привязки (напр. 'northerly', 'easterly', 'southwesterly'); "
            "иначе null."
        ),
    )
    tie_note: str | None = Field(
        default=None,
        description=(
            "Дополнительная подпись привязки к углу квартала (например, "
            "'208.02\\' (DEED)' при многозвенной привязке COMMENCING AT)"
        ),
    )
    front_side: Literal["N", "S", "E", "W", "NE", "NW", "SE", "SW"] | None = Field(
        default=None,
        description=(
            "Направление света (N/S/E/W/NE/NW/SE/SW), куда смотрит фасадная граница "
            "(наружу от участка к улице). Если участок на South side улицы -> N; "
            "если на Northwesterly side улицы -> SE"
        ),
    )
    front_segment_index: int | None = Field(
        default=None,
        description=(
            "0-based индекс элемента в segments, являющегося фасадной границей "
            "вдоль main_street (null если неизвестно)"
        ),
    )
    cross_street_side_index: int | None = Field(
        default=None,
        description=(
            "Для углового участка: 0-based индекс элемента в segments, "
            "выходящего на cross_street (null для рядового участка)"
        ),
    )
    block_number: str | None = Field(
        default=None,
        description="Номер квартала (Block), например '3960' или '2366'",
    )
    lot_number: str | None = Field(
        default=None,
        description=(
            "Номер налогового лота (Tax Lot), например '129' или '59' — ТОЛЬКО если явно "
            "указан в документе как Lot / Tax Lot (напр. 'Block 2901, Lot 53'); НИКОГДА не "
            "берите номер дома из почтового адреса (напр. '15' из '15 MOSEL LOOP'), иначе null"
        ),
    )
    borough_or_city: str | None = Field(
        default=None,
        description="Район/город/округ, например 'Staten Island, NY' или 'Queens, NY'",
    )
    anomaly_note: str | None = Field(
        default=None,
        description=(
            "ЗАПРЕЩЕНО самовольно подменять напечатанные в документе цифры и румбы в `segments` "
            "ради замыкания контура! Если в документе есть открытая невязка, подозрение на "
            "опечатку источника или плохо читаемый символ на скане — запиши в `segments` "
            "буквально то, что прочитано в документе, а сюда на русском языке запиши своё "
            "подозрение/наблюдение (какая сторона, какое значение напечатано и в чём сомнение); "
            "если сомнений нет — null"
        ),
    )
    segments: list[Segment] = Field(
        min_length=1,
        description="Стороны участка по порядку обхода (каждый call = один элемент)",
    )

    @model_validator(mode="before")
    @classmethod
    def _require_original_for_correction(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for name in ("main_street", "cross_street"):
                corrected = data.get(name + "_corrected")
                if corrected and not _clean_name(data.get(name)):
                    raise ValueError(f"{name}_corrected requires the original {name}")
        return data

    @model_validator(mode="before")
    @classmethod
    def _preprocess_corner_tie(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        raw_dist = _coerce_float(data.get("distance_to_corner_ft"))
        dist = raw_dist if raw_dist is not None and raw_dist > 0.0 else 0.0
        tie = data.get("corner_to_pob_bearing")
        if dist <= 1e-6:
            if tie is not None:
                return {**data, "corner_to_pob_bearing": None}
            return data
        if isinstance(tie, dict):
            if not any(v not in (None, "", 0, 0.0, False) for v in tie.values()):
                return {**data, "corner_to_pob_bearing": None}
            tie_dist = _coerce_float(tie.get("distance_ft"))
            if tie_dist is None or tie_dist <= 0.0:
                return {
                    **data,
                    "corner_to_pob_bearing": {**tie, "distance_ft": dist},
                }
        return data

    @model_validator(mode="before")
    @classmethod
    def _split_former_street_names(cls, data: Any) -> Any:
        """Старое название улицы уходит в main_street_former, из названий улиц его нет."""
        if not isinstance(data, dict):
            return data
        main_raw = data.get("main_street")
        cross_raw = data.get("cross_street")
        if not isinstance(main_raw, str) and not isinstance(cross_raw, str):
            return data
        out = dict(data)
        former = data.get("main_street_former") or None
        if isinstance(main_raw, str):
            clean, found = street_names.split_former_name(main_raw)
            out["main_street"] = clean
            former = former or found
        if isinstance(cross_raw, str):
            clean_cross, cross_former = street_names.split_former_name(cross_raw)
            out["cross_street"] = clean_cross
            if cross_former and not out.get("cross_street_former"):
                out["cross_street_former"] = cross_former
        if former:
            out["main_street_former"] = former
        return out

    @field_validator("main_street", mode="before")
    @classmethod
    def _normalize_main_street(cls, value: Any) -> str:
        return _clean_name(value) or ""

    @field_validator(
        "main_street_note",
        "main_street_corrected",
        "cross_street",
        "cross_street_corrected",
        "cross_street_former",
        "distance_to_corner_source",
        "pob_direction",
        "tie_note",
        "block_number",
        "lot_number",
        "borough_or_city",
        "anomaly_note",
        mode="before",
    )
    @classmethod
    def _normalize_optional_text(cls, value: Any) -> str | None:
        return _clean_name(value)

    @field_validator("distance_to_corner_ft", mode="before")
    @classmethod
    def _normalize_corner_distance(cls, value: Any) -> float:
        num = _coerce_float(value)
        if num is None or num < 0.0:
            return 0.0
        return float(num)

    @field_validator("front_segment_index", "cross_street_side_index", mode="before")
    @classmethod
    def _normalize_optional_index(cls, value: Any) -> int | None:
        num = _coerce_float(value)
        if num is None:
            return None
        idx = int(round(num))
        return idx if idx >= 0 else None

    @field_validator("front_side", mode="before")
    @classmethod
    def _normalize_front_side(cls, value: Any) -> str | None:
        if value is None:
            return None
        token = str(value).strip().upper()
        if token in {"N", "S", "E", "W", "NE", "NW", "SE", "SW"}:
            return token
        mapping = {
            "NORTH": "N",
            "SOUTH": "S",
            "EAST": "E",
            "WEST": "W",
            "NORTHEAST": "NE",
            "NORTHWEST": "NW",
            "SOUTHEAST": "SE",
            "SOUTHWEST": "SW",
        }
        if token in mapping:
            return mapping[token]
        letter = token[:1]
        return letter if letter in {"N", "S", "E", "W"} else None

    @field_validator("segments", mode="before")
    @classmethod
    def _drop_empty_segments(cls, value: Any) -> Any:
        if value is None:
            return []
        if not isinstance(value, Iterable) or isinstance(value, (str, bytes)):
            return value
        cleaned = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, dict) and not any(
                v not in (None, "", 0, 0.0, False) for v in item.values()
            ):
                continue
            cleaned.append(item)
        return cleaned

    @model_validator(mode="after")
    def _check_geometry(self) -> "LegalDescription":
        if not self.segments:
            raise ValueError("в описании не найдено ни одной стороны участка")
        if len(self.segments) < 3:
            raise ValueError(
                f"для замкнутого участка нужно минимум 3 стороны, найдено {len(self.segments)}"
            )
        if self.front_segment_index is not None and self.front_segment_index >= len(self.segments):
            self.front_segment_index = None
        if (
            self.cross_street_side_index is not None
            and self.cross_street_side_index >= len(self.segments)
        ):
            self.cross_street_side_index = None

        if self.distance_to_corner_ft <= 1e-6:
            self.corner_to_pob_bearing = None
        elif self.corner_to_pob_bearing is None:
            self.corner_to_pob_bearing = infer_corner_to_pob_bearing(
                self.segments,
                distance_to_corner_ft=self.distance_to_corner_ft,
                front_segment_index=self.front_segment_index,
                front_side=self.front_side,
                pob_direction=self.pob_direction,
            )
        elif abs(self.corner_to_pob_bearing.distance_ft - self.distance_to_corner_ft) > 1e-6:
            self.corner_to_pob_bearing = _make_tie_segment_like(
                self.corner_to_pob_bearing,
                distance_ft=self.distance_to_corner_ft,
            )
        return self

    @property
    def perimeter_ft(self) -> float:
        return sum(seg.distance_ft for seg in self.segments)

    def to_json(self, indent: int = 2) -> str:
        return self.model_dump_json(indent=indent)


LegalDescriptionData = LegalDescription


# ---------------------------------------------------------------------------
# Румб привязки POB и линия улицы
# ---------------------------------------------------------------------------

#: Румб привязки идёт ВДОЛЬ улицы: с этого расхождения он уже не параллелен ей.
TIE_STREET_AXIS_TOLERANCE_DEG = 0.5
#: Дальше этого расхождения «своя» улица у привязки не угадывается — привязка не трогается.
TIE_STREET_AXIS_MAX_FIX_DEG = 60.0


def tie_street_axes(description: "LegalDescription") -> list[tuple[str, Segment, str]]:
    """
    Линии улиц самого описания, вдоль которых может лежать привязка к углу:
    ``(улица, сторона с напечатанным румбом, откуда взято)``.

    Привязка от перекрёстка откладывается по линии фасадной улицы, поэтому её
    румб обязан быть параллелен одной из напечатанных линий улицы этого же
    описания (фасад, сторона по пересекаемой улице, курс «along <улица>»).
    """
    items: list[tuple[str, Segment, str]] = []
    seen: set[int] = set()

    def add(index: int | None, street: str, where: str) -> None:
        if index is None or not 0 <= index < len(description.segments) or index in seen:
            return
        seg = description.segments[index]
        if not seg.has_bearing:
            return
        seen.add(index)
        items.append((street, seg, where))

    add(description.front_segment_index, description.main_street or "", "фасад")
    add(description.cross_street_side_index, description.cross_street or "", "сторона по пересекаемой улице")
    main_key = _canonical_street_key(description.main_street)
    cross_key = _canonical_street_key(description.cross_street)
    for index, seg in enumerate(description.segments):
        note_key = _canonical_street_key(seg.course_note)
        if not note_key:
            continue
        for key, street in ((main_key, description.main_street), (cross_key, description.cross_street)):
            if key and f" {key} " in f" {note_key} ":
                add(index, street or "", f"курс вдоль «{street}»")
    return items


def _tie_bearing_is_nominal(tie: Segment | None) -> bool:
    """
    Румб привязки «пустой»: либо румба в документе нет (``has_bearing=False``),
    либо модель вернула нули вместо ``null`` (``N 0°00' E``).
    """
    if tie is None:
        return False
    if not tie.has_bearing:
        return True
    return (
        int(tie.degrees) == 0
        and int(tie.minutes) == 0
        and round(float(tie.seconds), 2) == 0.0
    )


def align_corner_tie_to_street(
    description: "LegalDescription",
) -> tuple["LegalDescription", str | None]:
    """
    Ставит «пустой» румб привязки POB на линию улицы из этого же описания.

    Привязка отмеряется от перекрёстка ВДОЛЬ улицы, поэтому нулевой румб
    (``N 0°00' E``, который модель отдаёт вместо ``null``) уводит точку начала
    с улицы: участок встаёт со сдвигом в десятки футов и не стыкуется стенка к
    стенке с соседом. В этом случае румб привязки берётся с напечатанной линии
    улицы (те же градусы/минуты/секунды) и направляется к POB.

    Напечатанный румб привязки не меняется: точка начала может быть привязана
    курсом от дальнего перекрёстка («COMMENCING AT … 1,542.23 feet to the POB»),
    и такой румб вовсе не обязан идти вдоль улицы.

    Возвращает ``(описание, пояснение)``; пояснение — ``None``, если правки нет.
    """
    if description.distance_to_corner_ft <= 1e-6 or not description.segments:
        return description, None
    tie = description.corner_to_pob_bearing
    if tie is None or not _tie_bearing_is_nominal(tie):
        return description, None

    axes = tie_street_axes(description)
    if not axes:
        return description, None

    def axis_diff(a: float, b: float) -> float:
        return min(_angle_diff_deg(a, b), 180.0 - _angle_diff_deg(a, b))

    inferred = infer_corner_to_pob_bearing(
        description.segments,
        distance_to_corner_ft=description.distance_to_corner_ft,
        front_segment_index=description.front_segment_index,
        front_side=description.front_side,
        pob_direction=getattr(description, "pob_direction", None),
    )
    if inferred is None or not inferred.has_bearing:
        return description, None
    street, seg, where = min(
        axes, key=lambda item: axis_diff(inferred.azimuth_deg, item[1].azimuth_deg)
    )
    if axis_diff(inferred.azimuth_deg, seg.azimuth_deg) > TIE_STREET_AXIS_TOLERANCE_DEG:
        return description, None

    new_tie = _make_tie_segment_like(
        seg,
        distance_ft=description.distance_to_corner_ft,
        flip_180=_angle_diff_deg(seg.azimuth_deg, inferred.azimuth_deg) > 90.0,
    )
    note = (
        "румб привязки к углу в описании не напечатан — взята линия улицы"
        f"{f' «{street}»' if street else ''} из этого же описания ({where} — "
        f"{seg.bearing_label}): привязка POB — {new_tie.bearing_label}. Иначе точка начала "
        "уходит с линии улицы, и участок не стыкуется с соседями стенка к стенке"
    )
    return description.model_copy(update={"corner_to_pob_bearing": new_tie}), note


# ---------------------------------------------------------------------------
# Чтение и рендер PDF и фотоархивов чертежей (JPG/PNG/TIFF/WEBP + 1980s scans)
# ---------------------------------------------------------------------------

IMAGE_EXTENSIONS: tuple[str, ...] = (
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
)


def is_image_file(path: str | Path) -> bool:
    """True, если путь указывает на растровый файл чертежа/фотографии."""
    return Path(path).suffix.lower() in IMAGE_EXTENSIONS


def parse_page_range(
    spec: str | Sequence[int] | None,
    total_pages: int,
    *,
    max_pages: int = 8,
) -> list[int]:
    """
    Разбирает выбор страниц PDF (1-based строка вроде ``'1'``, ``'2-5'``,
    ``'1, 3, 6-7'``, ``'все'`` / ``'all'``) в список 0-based индексов страниц.
    """
    if total_pages <= 0:
        raise PDFError("PDF не содержит страниц")
    if spec is None:
        cap = total_pages if max_pages <= 0 else min(total_pages, int(max_pages))
        return list(range(cap))

    if isinstance(spec, str):
        cleaned = spec.strip().lower()
        if cleaned in ("", "auto", "авто"):
            cap = total_pages if max_pages <= 0 else min(total_pages, int(max_pages))
            return list(range(cap))
        if cleaned in ("all", "все", "всё", "*"):
            return list(range(total_pages))

        indices: list[int] = []
        seen: set[int] = set()
        for raw_part in re.split(r"[,;]+", cleaned):
            part = raw_part.strip()
            if not part:
                continue
            range_m = re.fullmatch(r"(\d+)\s*(?:-|\.\.|–|—)\s*(\d+)", part)
            if range_m:
                start_p = int(range_m.group(1))
                end_p = int(range_m.group(2))
                if start_p > end_p:
                    start_p, end_p = end_p, start_p
                if start_p < 1 or end_p > total_pages:
                    raise PDFError(
                        f"диапазон страниц «{part}» выходит за пределы PDF (всего страниц: {total_pages})"
                    )
                for p1 in range(start_p, end_p + 1):
                    idx0 = p1 - 1
                    if idx0 not in seen:
                        seen.add(idx0)
                        indices.append(idx0)
                continue
            if part.isdigit():
                p1 = int(part)
                if not (1 <= p1 <= total_pages):
                    raise PDFError(
                        f"страница {p1} вне диапазона документа (всего страниц: {total_pages})"
                    )
                idx0 = p1 - 1
                if idx0 not in seen:
                    seen.add(idx0)
                    indices.append(idx0)
                continue
            raise PDFError(
                f"некорректный выбор страниц PDF: «{spec}» (пример: «1», «2-4» или «все»)"
            )
        if not indices:
            raise PDFError("не выбрана ни одна страница PDF")
        return indices

    indices_seq: list[int] = []
    seen_seq: set[int] = set()
    for p_raw in spec:
        p1 = int(p_raw)
        if not (1 <= p1 <= total_pages):
            raise PDFError(
                f"страница {p1} вне диапазона документа (всего страниц: {total_pages})"
            )
        idx0 = p1 - 1
        if idx0 not in seen_seq:
            seen_seq.add(idx0)
            indices_seq.append(idx0)
    if not indices_seq:
        raise PDFError("не выбрана ни одна страница PDF")
    return indices_seq


def _adaptive_max_side_px(item_count: int, requested_max_px: int | None = None) -> int:
    """Адаптивно выбирает макс. сторону кадра, чтобы пачка фото не вызвала HTTP 413."""
    if requested_max_px is not None and requested_max_px > 0:
        return max(768, int(requested_max_px))
    if item_count <= 2:
        return 2800
    if item_count <= 4:
        return 2200
    return 1800


def _normalize_rotation_list(
    rotation_deg: int | Sequence[int], count: int
) -> list[int]:
    if isinstance(rotation_deg, (int, float)):
        val = int(round(float(rotation_deg))) % 360
        return [val] * count
    rots = [int(round(float(r))) % 360 for r in rotation_deg]
    if len(rots) < count:
        fill = rots[-1] if rots else 0
        rots.extend([fill] * (count - len(rots)))
    return rots[:count]


def enhance_archival_scan(pil_img: Any) -> Any:
    """
    Мягкое геодезическое улучшение фотографий старых чертежей (синьки 1980-х,
    выцветшая калька, карандаш/трафарет Leroy, цветные штампы):
      * переводит в чистый RGB на белой подложке;
      * растягивает уровни по общей яркости (единая LUT для R/G/B без искажения цветов!);
      * умеренно повышает контраст и микрорезкость штрихов/цифр (UnsharpMask),
        не съедая десятичные точки и штрихи минут/секунд.
    """
    from PIL import Image, ImageEnhance, ImageFilter

    if pil_img.mode in ("RGBA", "LA") or (
        pil_img.mode == "P" and "transparency" in pil_img.info
    ):
        rgba = pil_img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        rgb = bg
    elif pil_img.mode != "RGB":
        rgb = pil_img.convert("RGB")
    else:
        rgb = pil_img

    gray_hist = rgb.convert("L").histogram()
    total_px = sum(gray_hist) or 1
    cut = int(total_px * 0.004)
    lo = 0
    acc = 0
    for val, cnt in enumerate(gray_hist):
        acc += cnt
        if acc > cut:
            lo = val
            break
    hi = 255
    acc = 0
    for val in range(255, -1, -1):
        acc += gray_hist[val]
        if acc > cut:
            hi = val
            break

    if hi - lo >= 25 and (lo > 12 or hi < 245):
        span = float(hi - lo)
        lut = [
            max(0, min(255, int(round(6.0 + (i - lo) * 246.0 / span))))
            for i in range(256)
        ]
        leveled = rgb.point(lut * 3)
    else:
        leveled = rgb

    contrasted = ImageEnhance.Contrast(leveled).enhance(1.15)
    sharpened = contrasted.filter(
        ImageFilter.UnsharpMask(radius=1.2, percent=135, threshold=2)
    )
    return sharpened


def _rotate_pil_clockwise(pil_img: Any, clockwise_deg: int) -> Any:
    from PIL import Image

    deg = int(clockwise_deg) % 360
    if deg == 0:
        return pil_img
    if deg == 90:
        return pil_img.transpose(Image.Transpose.ROTATE_270)
    if deg == 180:
        return pil_img.transpose(Image.Transpose.ROTATE_180)
    if deg == 270:
        return pil_img.transpose(Image.Transpose.ROTATE_90)
    return pil_img.rotate(
        -deg,
        resample=Image.Resampling.BICUBIC,
        expand=True,
        fillcolor=(255, 255, 255),
    )


def prepare_survey_image_bytes(
    source: str | Path | bytes,
    *,
    rotation_deg: int = 0,
    max_side_px: int = 2800,
    enhance_scan: bool = True,
    output_format: Literal["jpeg", "png"] = "jpeg",
    jpeg_quality: int = 88,
) -> tuple[bytes, str, dict[str, Any]]:
    """
    Открывает фото/скан чертежа (JPG/PNG/TIFF/WEBP/BMP или сырые байты),
    исправляет EXIF-ориентацию со смартфона, поворачивает по часовой стрелке на
    ``rotation_deg``, масштабирует до ``max_side_px``, опционально повышает
    читаемость старых чертежей 80-х и кодирует в JPEG 4:4:4 (или PNG).

    Возвращает ``(image_bytes, mime_type, metadata_dict)``.
    """
    if isinstance(source, (str, Path)):
        src_path = Path(source)
        if not src_path.exists():
            raise PDFError(f"файл изображения не найден: {src_path}")
        raw_bytes = src_path.read_bytes()
        src_name = src_path.name
    else:
        raw_bytes = bytes(source)
        src_name = "memory"

    try:
        from PIL import Image, ImageOps
    except ImportError:  # pragma: no cover - резервный путь через PyMuPDF без Pillow
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz  # type: ignore[no-redef]
        pix = fitz.Pixmap(raw_bytes)
        if pix.alpha:
            pix = fitz.Pixmap(fitz.csRGB, pix)
        png_b = pix.tobytes("png")
        return png_b, "image/png", {
            "name": src_name,
            "width": pix.width,
            "height": pix.height,
            "exif_transposed": False,
            "exif_orientation": 1,
            "rotation_deg": int(rotation_deg) % 360,
        }

    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img.load()
    except Exception as exc:  # noqa: BLE001
        raise PDFError(f"не удалось прочитать изображение «{src_name}»: {exc}") from exc

    exif_orient = 1
    try:
        exif_data = img.getexif()
        if exif_data:
            exif_orient = int(exif_data.get(0x0112, 1) or 1)
    except Exception:  # noqa: BLE001
        exif_orient = 1

    exif_transposed = False
    if exif_orient not in (0, 1):
        try:
            img = ImageOps.exif_transpose(img)
            exif_transposed = True
        except Exception:  # noqa: BLE001
            exif_transposed = False

    rot_cw = int(rotation_deg) % 360
    if rot_cw != 0:
        img = _rotate_pil_clockwise(img, rot_cw)

    safe_max = max(512, int(max_side_px or 2800))
    w0, h0 = img.size
    if max(w0, h0) > safe_max:
        ratio = safe_max / float(max(w0, h0))
        new_size = (max(1, int(round(w0 * ratio))), max(1, int(round(h0 * ratio))))
        img = img.resize(new_size, Image.Resampling.LANCZOS)

    if enhance_scan:
        img = enhance_archival_scan(img)
    elif img.mode != "RGB":
        if img.mode in ("RGBA", "LA") or (
            img.mode == "P" and "transparency" in img.info
        ):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            img = bg
        else:
            img = img.convert("RGB")

    out_buf = io.BytesIO()
    if output_format == "png":
        img.save(out_buf, format="PNG", optimize=True)
        mime = "image/png"
    else:
        img.save(
            out_buf,
            format="JPEG",
            quality=max(60, min(96, int(jpeg_quality))),
            subsampling=0,
            optimize=True,
        )
        mime = "image/jpeg"

    w_fin, h_fin = img.size
    return out_buf.getvalue(), mime, {
        "name": src_name,
        "width": w_fin,
        "height": h_fin,
        "exif_transposed": exif_transposed,
        "exif_orientation": exif_orient,
        "rotation_deg": rot_cw,
    }


def render_image_files_base64(
    image_paths: Sequence[str | Path],
    *,
    rotation_deg: int | Sequence[int] = 0,
    max_side_px: int | None = None,
    enhance_scan: bool = True,
    output_format: Literal["jpeg", "png"] = "jpeg",
) -> tuple[list[str], list[str]]:
    """
    Готовит список фотографий/сканов чертежей (``.jpg/.png/.tif/.webp/.bmp``)
    к отправке в Vision LLM: EXIF-автоповорот, пользовательский поворот,
    улучшение контраста старых чертежей 80-х и компактное кодирование base64.

    Возвращает ``(data_urls, info_notes)``.
    """
    paths = [Path(p) for p in image_paths]
    if not paths:
        raise PDFError("не передано ни одного файла изображения")

    target_max_px = _adaptive_max_side_px(len(paths), max_side_px)
    rots = _normalize_rotation_list(rotation_deg, len(paths))
    urls: list[str] = []
    notes: list[str] = []

    for idx, img_path in enumerate(paths):
        rot_i = rots[idx]
        img_bytes, mime, meta = prepare_survey_image_bytes(
            img_path,
            rotation_deg=rot_i,
            max_side_px=target_max_px,
            enhance_scan=enhance_scan,
            output_format=output_format,
        )
        encoded = base64.b64encode(img_bytes).decode("ascii")
        urls.append(f"data:{mime};base64,{encoded}")
        applied_tags: list[str] = []
        if meta.get("exif_transposed"):
            applied_tags.append(f"EXIF-ориентация #{meta['exif_orientation']} → прямо")
        if rot_i:
            applied_tags.append(f"поворот +{rot_i}°")
        if applied_tags:
            notes.append(f"Фото «{img_path.name}»: {', '.join(applied_tags)}")
    return urls, notes


# Соглашение с заказчиком об именах PDF: в конце имени «_p» и страница
# («deed_p17.pdf») либо диапазон через ещё одно подчёркивание
# («bruklin250_p2_5.pdf» — страницы со 2-й по 5-ю).
#: Страницы в конце имени файла: ``…_p17``, ``…_p2_5`` и ``…_p4-6`` (Шаг 0 пишет
#: диапазон через дефис, Шаг 1 исторически — через подчёркивание; читаем оба).
_PDF_NAME_PAGES_RE = re.compile(r"_p(\d{1,4})(?:[-_](\d{1,4}))?$", re.IGNORECASE)


def pages_from_pdf_name(name: str | Path) -> tuple[int, int] | None:
    """
    Читает страницы с границами участка из имени PDF: ``…_p17`` → ``(17, 17)``,
    ``…_p2_5`` → ``(2, 5)``. Без такого окончания возвращает ``None``.
    Номера 1-based; перепутанный порядок («_p5_2») исправляется.
    """
    stem = Path(str(name)).stem.strip()
    match = _PDF_NAME_PAGES_RE.search(stem)
    if match is None:
        return None
    first = int(match.group(1))
    last = int(match.group(2)) if match.group(2) is not None else first
    if first < 1 or last < 1:
        return None
    if first > last:
        first, last = last, first
    return first, last


def has_legal_courses(text: str | None) -> bool:
    """Есть ли в тексте обход границ (не меньше трёх курсов), пригодный для разбора."""
    body = str(text or "")
    if len(body.strip()) < 20:
        return False
    return _has_min_courses(_normalize_legal_text(body))


def read_pdf_page_texts(pdf_path: str | Path) -> list[str]:
    """
    Текстовый слой PDF отдельно по каждой странице (пустая строка для скана
    или векторного чертежа). Длина списка равна числу страниц документа.
    """
    doc, _ = _open_fitz_doc(pdf_path)
    try:
        texts = [doc.load_page(index).get_text("text") or "" for index in range(len(doc))]
    finally:
        doc.close()
    if not texts:
        raise PDFError("PDF не содержит страниц")
    return texts


def _open_fitz_doc(pdf_path: str | Path) -> tuple[Any, Path]:
    path = Path(pdf_path)
    if not path.exists():
        raise PDFError(f"файл не найден: {path}")
    if path.suffix.lower() != ".pdf":
        raise PDFError(f"ожидался PDF, получено: {path.name}")

    try:  # PyMuPDF >= 1.24 : современное имя модуля
        import pymupdf as fitz
    except ImportError:  # pragma: no cover - старые версии PyMuPDF
        try:
            import fitz  # type: ignore[no-redef]
        except ImportError as exc:
            raise PDFError(
                "PyMuPDF не установлен. В Windows выполните: pip install pymupdf"
            ) from exc

    try:
        doc = fitz.open(path)
    except Exception as exc:  # noqa: BLE001 - библиотека кидает разные типы
        raise PDFError(f"не удалось открыть PDF: {exc}") from exc
    return doc, path


def inspect_pdf(pdf_path: str | Path, max_pages: int = 0) -> dict[str, Any]:
    """
    Проверяет PDF без падения на векторных CAD-чертежах и сканах без текста.

    Возвращает ``{"pages": int, "has_text": bool, "has_legal_text": bool,
    "has_raster_images": bool, "text": str}``.
    """
    doc, _ = _open_fitz_doc(pdf_path)
    has_raster_images = False
    try:
        total_pages = len(doc)
        pages = range(total_pages) if not max_pages else range(min(max_pages, total_pages))
        chunks: list[str] = []
        for index in pages:
            page = doc.load_page(index)
            text = page.get_text("text") or ""
            if text.strip():
                chunks.append(text)
            try:
                if page.get_images(full=False):
                    has_raster_images = True
            except Exception:  # noqa: BLE001
                pass
    finally:
        doc.close()

    joined = "\n".join(chunks)
    has_text = len(joined.strip()) >= 20
    has_legal_text = bool(has_text and _has_min_courses(_normalize_legal_text(joined)))
    return {
        "pages": total_pages,
        "has_text": has_text,
        "has_legal_text": has_legal_text,
        "has_raster_images": has_raster_images,
        "text": joined,
    }


def read_pdf_text(pdf_path: str | Path, max_pages: int = 0) -> str:
    """
    Извлекает текстовый слой PDF через PyMuPDF (fitz).

    max_pages = 0 — читать все страницы. Векторные CAD-чертежи (SHX-шрифты в
    кривых) и сканы без OCR не имеют текстового слоя — в этом случае
    поднимается PDFError; для их разбора используйте ``render_pdf_pages_base64``
    или ``parse_legal_description_full(..., use_llm=True)`` (режим Vision).
    """
    info = inspect_pdf(pdf_path, max_pages=max_pages)
    if not info["has_text"]:
        raise PDFError(
            "в PDF нет текстового слоя (векторный CAD-чертёж или скан). "
            "Включите режим LLM с Vision-моделью или вставьте текст вручную."
        )
    return str(info["text"])


def render_pdf_pages_base64(
    pdf_path: str | Path,
    *,
    dpi: int = 220,
    max_pages: int = 8,
    max_side_px: int = 3200,
    pages: str | Sequence[int] | None = None,
    rotation_deg: int | Sequence[int] = 0,
    enhance_scan: bool = False,
    output_format: Literal["png", "jpeg", "auto"] = "png",
) -> list[str]:
    """
    Рендерит выбранные страницы PDF в base64 data-URL для Vision LLM.

    * Для чисто векторных CAD-PDF в режиме ``output_format='png'`` или ``'auto'``
      отдаёт чёткий lossless PNG (``data:image/png;base64,...``).
    * Для PDF-альбомов с вшитыми растровыми фото старых чертежей (``page.get_images()``)
      в режиме ``output_format='auto'`` включает фильтр контраста/резкости 80-х
      и компактное сжатие ``JPEG 4:4:4``, исключая ошибку HTTP 413 на пачке фото.
    """
    doc, _ = _open_fitz_doc(pdf_path)
    safe_dpi = max(96, min(int(dpi or 220), 350))
    urls: list[str] = []
    try:
        total_pages = len(doc)
        page_indices = parse_page_range(pages, total_pages, max_pages=max_pages)
        rots = _normalize_rotation_list(rotation_deg, len(page_indices))
        eff_max_px = (
            max(1200, int(max_side_px))
            if len(page_indices) <= 2
            else min(max(1200, int(max_side_px)), _adaptive_max_side_px(len(page_indices)))
        )

        for pos, index in enumerate(page_indices):
            page = doc.load_page(index)
            rect = page.rect
            max_inches = max(float(rect.width), float(rect.height)) / 72.0
            effective_dpi = safe_dpi
            if max_inches > 0:
                effective_dpi = min(safe_dpi, max(72, int(eff_max_px / max_inches)))
            pix = page.get_pixmap(dpi=effective_dpi, alpha=False)
            raw_png = pix.tobytes("png")

            rot_i = rots[pos]
            has_raster = False
            if output_format == "auto":
                try:
                    has_raster = bool(page.get_images(full=False))
                except Exception:  # noqa: BLE001
                    has_raster = False

            use_photo_pipeline = (
                output_format == "jpeg"
                or (output_format == "auto" and has_raster)
                or rot_i != 0
                or (enhance_scan and has_raster)
            )
            if not use_photo_pipeline:
                encoded = base64.b64encode(raw_png).decode("ascii")
                urls.append(f"data:image/png;base64,{encoded}")
            else:
                target_fmt: Literal["jpeg", "png"] = (
                    "jpeg"
                    if (output_format == "jpeg" or (output_format == "auto" and has_raster))
                    else "png"
                )
                processed_bytes, mime, _ = prepare_survey_image_bytes(
                    raw_png,
                    rotation_deg=rot_i,
                    max_side_px=eff_max_px,
                    enhance_scan=bool(enhance_scan and (has_raster or output_format == "jpeg")),
                    output_format=target_fmt,
                )
                encoded = base64.b64encode(processed_bytes).decode("ascii")
                urls.append(f"data:{mime};base64,{encoded}")
    finally:
        doc.close()
    if not urls:
        raise PDFError("PDF не содержит страниц для рендера")
    return urls


# ---------------------------------------------------------------------------
# Промпт для LLM (текст Schedule A / Deed + Vision-чертежи + архивные фото 80-х)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a senior licensed New York / USA land-survey technician.
You extract closed lot boundary geometry from a metes-and-bounds legal description (Schedule A / Deed) OR from one or more images/photos of an existing Title / Architectural Survey plat (including faded 1970s–1980s diazo blueprints, sepia/linen copies, Leroy-stenciled or hand-drafted plats, and randomly rotated camera photos) into strict JSON.

CRITICAL SURVEY RULES
0. ROTATED / UPSIDE-DOWN PHOTOS & NORTH ARROW ORIENTATION (MANDATORY FOR IMAGES):
   - Attached photos of old surveys may be tilted, sideways (90° / 270°), or completely upside-down (180°)!
   - STEP A: First determine which way the drawing is oriented by reading the Title Block, surveyor seal, and street names right-side up.
   - STEP B: Locate the drawn NORTH ARROW ("N", star, or half-barb arrow) on the plat! NEVER assume the top edge of the camera photo is North. Determine `front_side` and any relative NYC street directions strictly with respect to the drawn North Arrow (and printed quadrant bearings if present).
   - STEP C: When multiple photos of the SAME survey are attached (e.g., an overview photo + close-ups of boundary calls or North arrow), synthesize them: use the overview for global topology/streets/North arrow and the sharpest close-up for exact digits!
   - STEP D: On rotated or upside-down 1980s lettering, double-check inverted digits (`6` <-> `9`, e.g., `60.00'` vs `90.00'`, `16'` vs `19'`, `68°` vs `89°`) and faded blueprint/handwritten glyphs (`3` <-> `8`, `5` <-> `6`, `1` <-> `7`, `0` <-> `8`). Verify against opposite lot sides and polygon closure!
1. LOT BOUNDARY vs. TIE LINES ("COMMENCING AT") & CORNER-TO-POB VECTOR:
   - NEVER include tie/commencing calls from a distant street corner to the Point of Beginning (POB) in `segments`!
   - Example: if a deed or survey shows 1–3 tie calls from an intersection (e.g. 510.52', 433.78', 208.02' from Mill Rd & New Dorp Ln, or 101.42', 17.49', 1542.23' from Arthur Kill Rd) leading TO the lot corner (POB), EXCLUDE those tie calls from `segments`.
   - Put the immediate distance along `main_street` from the street intersection `(0.0, 0.0)` to POB into `distance_to_corner_ft` (use `0.0` for a corner lot), and put any compound tie or dual Deed/Tax-Map note (e.g. "208.02' (DEED) / 208.22' (T.M.)") into `tie_note`.
   - `corner_to_pob_bearing`: when `distance_to_corner_ft > 0`, provide the exact quadrant bearing (`ns`, `degrees`, `minutes`, `seconds`, `ew`) and `distance_ft = distance_to_corner_ft` pointing FROM the street corner `(0.0, 0.0)` TO `POB` along `main_street` (use `null` when `distance_to_corner_ft == 0`). If the opening paragraph only gives a word direction (e.g. "distant 420.00 feet easterly from the corner..."), record that verbatim word in `pob_direction` (else `null`) AND take the exact DMS bearing of `main_street` and orient it toward POB — i.e., if the closing segment along `main_street` returning to POB is `S 75°20'20" W`, flip it by 180° to `N 75°20'20" E`!
   - Also recognize POB ties where older deeds omit the word "feet" (e.g. "located a distance of 317.74 from the intersection formed by...") — record `317.74` in `distance_to_corner_ft`, NEVER as a segment in `segments`!
2. IGNORE BUILDING & FENCE OFFSETS:
   - Never confuse building wall dimensions (e.g. 13.8', 24.3', 50.7' inside 2-sty frame/masonry house) or fence/setback offsets ("FE. 0.1'W", "1.5'E", "25.4'", "GARAGE", "SHED") with lot boundary lines.
   - When both "(DEED)" / "(REC.)" and "(T.M.)" / "(TAX MAP)" / "(MEAS.)" values appear, prefer the measured survey boundary or "(DEED)" record dimension consistently around the closed loop.
3. QUADRANT BEARINGS, RELATIVE NYC COURSES & STRICT VERBATIM RULE (NO SILENT AUTO-CORRECTION):
   - Every element of `segments` represents one lot boundary side in continuous loop order around the parcel. On survey plats, orient each bearing's N/S and E/W letters along your chosen CW/CCW loop direction.
   - STRICT VERBATIM NUMBERS & LETTERS: ALWAYS output the EXACT lengths, degrees, minutes, seconds, and quadrant letters printed in the source PDF/photo/deed in `segments` — EVEN IF the polygon does NOT close!
   - NEVER substitute a printed number (for example, NEVER replace a printed `54` with `56` just to make opposite sides match or force `0.00` closure!). Our CAD survey engine has dedicated human-in-the-loop verification and open-gap rules; silent "corrections" corrupt legal survey data!
   - If a closure gap (> 0.1 ft) appears OR a glyph on an old scan looks genuinely ambiguous/blurred (`6` vs `9`, `3` vs `8`, `5` vs `6`, `1` vs `7`, `0` vs `8`), put your best literal reading of the printed glyph in `segments` and describe the suspicion in Russian in `anomaly_note` (which side, what value is printed in the document, and why it looks doubtful — WITHOUT altering clear printed digits!). If everything is clearly legible, set `anomaly_note` to `null`.
   - When explicit quadrant bearings are given, split into `ns` ("N"/"S"), `degrees` (0..90), `minutes` (0..59), `seconds` (decimal), `ew` ("E"/"W"), `bearing_label` ("N 75°20'20\" E"), and set `has_bearing = true`.
   - When NO compass bearings are printed (common in NYC & 1980s surveys using "PARALLEL WITH ...", "AT RIGHT ANGLES TO ...", cardinal directions along streets, and/or an `interior_angle` like `93°33'29.5"`):
     * Align the primary East-West street to N 90°00' E / N 90°00' W (or North-South street to N 0°00' E / S 0°00' E) according to the North Arrow, and apply exact printed interior/right angles without inventing compass labels;
     * Set `has_bearing = false` on every course without an explicit compass bearing;
     * Put exact directional notes printed on that side verbatim (e.g. "PARALLEL WITH QUEENS MIDTOWN EXPY", "AT RIGHT ANGLES TO QUEENS MIDTOWN EXPRESSWAY") into `course_note`;
     * ALWAYS look inside the parcel corners for any printed vertex angle (e.g. `93°33'29.5"`) and record it in `interior_angle` of the segment starting at that corner!
   - If a boundary course explicitly uses feet and inches, put its printed value (e.g. "13 feet 8 inches" or "25'-6 1/2\"") in `distance_source`; otherwise null. Keep `distance_ft` as decimal feet.
   - Set `party_wall=true` only on each boundary course explicitly described as through/along a party wall; otherwise false. Never infer it merely from a building or a neighbouring course.
4. DISTANCES (INCLUDING 1980s FRACTIONAL INCHES):
   - `distance_ft` is in decimal feet. Convert all feet-and-inches and fractional inches accurately:
     * "13 feet 8 inches" -> 13.6667
     * "25' 10\"" -> 25.8333, "55'-6\"" -> 55.5
     * "25'-6 1/2\"" -> 25 + 6.5/12 = 25.5417
     * "100' 3-1/4\"" -> 100 + 3.25/12 = 100.2708
     * "50'-0 3/4\"" -> 50 + 0.75/12 = 50.0625
     * varas (×2.77778) or chains (×66) -> decimal feet.
5. STREETS, FRONTAGE & NYC METADATA:
   - `main_street`: the exact name as read for the primary street the lot fronts on; keep it unchanged even when spelling is corrected. `main_street_corrected`: corrected spelling if changed, otherwise null.
   - `main_street_note`: parenthetical subtitle of the front street if shown, e.g. "(38' WIDE ROADWAY EASEMENT)", "(NOT MAPPED ON FINAL CITY PLAN)", "(QUEENS MIDTOWN EXPRESSWAY)", else null. Keep the street width in it when the document gives one ("60 feet wide" -> "(60' WIDE)"). Do NOT put an old street name there.
   - `main_street_former`: the OLD name of the front street when the document gives it with "formerly", "previously known as", "formerly known as", "also known as", "a/k/a" or "f/k/a", in parentheses or without them (e.g. "Stafford Avenue (formerly Carlton Street)" -> main_street "Stafford Avenue", main_street_former "Carlton Street"). `main_street` must contain only the current name. Else null.
   - `front_segment_index`: 0-based index (0 = first segment) in `segments` of the lot boundary that fronts `main_street` (never pick a rear/side wall labeled PARALLEL WITH or AT RIGHT ANGLES!).
   - `front_side`: compass direction ("N", "S", "E", "W", "NE", "NW", "SE", "SW") pointing OUTWARD from the lot toward `main_street` relative to the North Arrow. If the lot is on the North/Northerly side of Main Street -> "S"; if on the Northwesterly side -> "SE".
   - `distance_to_corner_source`: the original feet-and-inches notation for the tie distance, if explicitly printed (else null).
   - `cross_street_former`: former name of the intersecting street only when explicitly associated with it in the document, otherwise null.
   - `cross_street`: exact name as read for the intersecting street, else null. `cross_street_corrected`: corrected spelling if changed, otherwise null; never replace the original in `cross_street`.
   - `cross_street_side_index`: 0-based index in `segments` of the side abutting `cross_street` ONLY if this is a corner lot (`distance_to_corner_ft == 0`), else null.
   - `block_number`, `lot_number`, `borough_or_city`: extract NYC/county Block, Lot, and Borough/City ONLY when explicitly stated as Tax Block / Tax Lot / Lot No. / 'Lot ...'. NEVER use a street/building house number (e.g. '15' from '15 MOSEL LOOP' or 'PREMISES: 15 ...') as `lot_number`; if no explicit Lot number is present, return null.
7. COURSE_NOTE FOR FRONTAGE SEGMENT (street side of the lot):
   - For the segment at `front_segment_index` (the lot side fronting `main_street`), `course_note` must contain ONLY the exact street name as printed — e.g. "Hylan Boulevard", "East 64th Street", "Fort Hamilton Parkway".
   - NEVER include explanatory phrases like "along the northerly side of", "PARALLEL WITH ...", "AT RIGHT ANGLES TO ...", "side of", "the", or any direction words in `course_note` for the frontage segment. The CAD engine prints only the street name there; bearing and distance are printed separately.
   - For all OTHER segments (non-frontage), keep `course_note` verbatim as printed (e.g. "PARALLEL WITH 1st ST", "AT RIGHT ANGLES TO QUEENS MIDTOWN EXPRESSWAY").
6. Curves: use chord bearing + chord distance as one straight segment. Never invent calls; return strict JSON only.""" + "\n\n" + NYC_STREET_INSTRUCTION

USER_PROMPT_TEMPLATE = """LEGAL DESCRIPTION:
\"\"\"
{text}
\"\"\"

Extract the lot geometry and survey metadata into JSON."""

VISION_USER_PROMPT = """Examine the attached survey / title document image(s) carefully (note: photos may be 1980s blueprints/hand-drafted plats at an arbitrary rotation or tilt, or multiple close-up shots of the same survey).
1. ORIENTATION & NORTH ARROW FIRST: Check if any image is rotated (90°/180°/270° or tilted), locate the Title Block and the drawn NORTH ARROW ("N"), and establish true North before reading directions. Never assume the top of the photo is North!
2. EXACT BOUNDARY CALLS & 1980s GLYPHS: Read lot boundary dimensions (including fractional inches like `25'-6 1/2"` -> `25.5417`) and bearings (or NYC relative notes like `PARALLEL WITH ...` / `AT RIGHT ANGLES TO ...`). Watch carefully for upside-down `6` vs `9` and faded/handwritten `3` vs `8`, `5` vs `6`, `1` vs `7`, `0` vs `8`.
3. INTERIOR ANGLES & STREETS: Check inside every parcel corner for printed interior angles (such as `93°33'29.5"`) -> `interior_angle`. Read street names, subtitles in parentheses, corner tie distances (`distance_to_corner_ft`), and Block/Lot/Borough (NEVER put a building house/street number such as `15` from `15 MOSEL LOOP` into `lot_number` — extract `lot_number` only when explicitly labeled `Lot` / `Tax Lot`, otherwise `null`).
4. CLOSED LOOP & MULTI-PHOTO CHECK (VERBATIM DIGITS ONLY): If multiple photos of the same lot are attached, cross-reference overview and close-ups. Walk the parcel boundary in continuous loop order, excluding COMMENCING / corner tie lines and building/fence offsets from `segments`. NEVER silently change a printed number (e.g. `54` -> `56`) just to force closure: keep exact printed numbers in `segments` and report any suspected typo or blurred glyph in Russian in `anomaly_note`."""


def _messages(
    text: str,
    image_data_urls: Sequence[str] | None = None,
    *,
    system_override: str | None = None,
    focus_instruction: str | None = None,
) -> list[dict[str, Any]]:
    sys_content = system_override if system_override is not None else SYSTEM_PROMPT
    if not image_data_urls:
        user_text = USER_PROMPT_TEMPLATE.format(text=text)
        if focus_instruction and focus_instruction.strip():
            user_text += f"\n\n{focus_instruction.strip()}"
        return [
            {"role": "system", "content": sys_content},
            {"role": "user", "content": user_text},
        ]

    prompt_parts = [VISION_USER_PROMPT]
    if text and text.strip():
        prompt_parts.append(f"ADDITIONAL NOTES / TEXT:\n\"\"\"\n{text.strip()}\n\"\"\"")
    if focus_instruction and focus_instruction.strip():
        prompt_parts.append(focus_instruction.strip())
    user_blocks: list[dict[str, Any]] = [
        {"type": "text", "text": "\n\n".join(prompt_parts)}
    ]
    for url in image_data_urls:
        user_blocks.append({"type": "image_url", "image_url": {"url": url}})
    return [
        {"role": "system", "content": sys_content},
        {"role": "user", "content": user_blocks},
    ]


# ---------------------------------------------------------------------------
# Работа с LLM и учёт токенов
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenUsage:
    """Статистика отправленных и полученных токенов за вызов LLM."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    provider: str = ""
    provider_label: str = ""
    model: str = ""
    available: bool = True

    def short_report(self) -> str:
        target = " / ".join(
            part for part in (self.provider_label or self.provider, self.model) if part
        )
        badge = f"  [{target}]" if target else ""
        if not self.available:
            return f"Токены за вызов: провайдер не вернул usage{badge}"
        return (
            f"Токены за вызов: ↑ ушло {self.prompt_tokens:,}  |  "
            f"↓ пришло {self.completion_tokens:,}  |  "
            f"всего {self.total_tokens:,}{badge}"
        )


def _extract_usage_counts(completion: Any) -> tuple[int, int, int] | None:
    """Достаёт (prompt_tokens, completion_tokens, total_tokens) из ответа SDK."""
    raw = (
        completion.get("usage")
        if isinstance(completion, dict)
        else getattr(completion, "usage", None)
    )
    if raw is None:
        return None

    def _get(obj: Any, *names: str) -> int | None:
        for name in names:
            val = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return int(val)
        return None

    prompt = _get(raw, "prompt_tokens", "input_tokens")
    completion_tok = _get(raw, "completion_tokens", "output_tokens")
    total = _get(raw, "total_tokens")
    if prompt is None and completion_tok is None and total is None:
        return None
    p_val = int(prompt or 0)
    c_val = int(completion_tok or 0)
    t_val = int(total) if total is not None and total > 0 else (p_val + c_val)
    return p_val, c_val, t_val


def _make_client(
    api_cfg: dict[str, Any],
    *,
    target: dict[str, str],
) -> Any:
    with CLIENT_INIT_LOCK:
        try:
            import openai as openai_mod
        except ImportError as exc:  # pragma: no cover
            raise LLMParseError(
                "пакет openai не установлен. Выполните: pip install openai"
            ) from exc
        openai_cls = openai_mod.OpenAI

    key = target["api_key"]
    provider_label = target["provider_label"]
    env_hint = f" (или переменную {target['env_key']})" if target.get("env_key") else ""
    if not key:
        raise LLMParseError(
            f"не задан API-ключ для провайдера {provider_label}: "
            f"впишите его в поле «{provider_label}» в окне программы, "
            f"в config.json{env_hint}"
        )
    base_url = target["base_url"] or None
    with CLIENT_INIT_LOCK:
        return openai_cls(
            api_key=key,
            base_url=base_url,
            timeout=float(api_cfg.get("timeout_sec") or 500),
            max_retries=int(api_cfg.get("max_retries") or 0),
            default_headers={
                "HTTP-Referer": "https://github.com/Berber86/CAD",
                "X-Title": "Title Survey AI",
            },
        )


def _is_auth_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return True
    msg = str(exc).lower()
    return "401" in msg and ("unauthorized" in msg or "invalid api key" in msg or "auth" in msg)


def _call_with_temperature(func: Callable[..., Any], **kwargs: Any) -> Any:
    """Вызов провайдера с автоснятием неподдерживаемых параметров.

    Некоторые модели (o-series, gpt-5, reasoning) не принимают
    temperature; часть провайдеров отвергает ``reasoning_effort`` —
    в обоих случаях повторяем без спорного параметра (модель ответит
    на своём дефолте). Для beta.parse ``extra_body`` не поддерживается
    самим SDK, поэтому уровень уходит именованным параметром.
    """
    try:
        return func(**kwargs)
    except TypeError as exc:  # SDK не принял extra_body (beta.parse)
        if "extra_body" in kwargs and "extra_body" in str(exc):
            kwargs.pop("extra_body")
            if "reasoning_effort" not in kwargs and "_reasoning_effort" in kwargs:
                kwargs["reasoning_effort"] = kwargs.pop("_reasoning_effort")
            kwargs.pop("_reasoning_effort", None)
            return func(**kwargs)
        raise
    except Exception as exc:  # noqa: BLE001
        message = str(exc).lower()
        kwargs.pop("_reasoning_effort", None)
        if "temperature" in message and "temperature" in kwargs:
            kwargs.pop("temperature")
            return func(**kwargs)
        if "reasoning" in message or "reasoning_effort" in message:
            kwargs.pop("reasoning_effort", None)
            kwargs.pop("extra_body", None)
            return func(**kwargs)
        raise


def _reasoning_kwargs(cfg: dict[str, Any], provider: str | None, model: str | None) -> dict[str, Any]:
    """Ключи запроса с уровнем рассуждений: {} — модель без настройки reasoning.

    ``reasoning_effort`` уходит в ``extra_body``: OpenAI SDK не объявляет его
    параметром chat.completions для произвольных провайдеров, а Hydra ждёт
    его верхним уровнем JSON-запроса (по документации провайдера).
    """
    effort = resolve_reasoning_effort(cfg, provider=provider, model=model)
    if not effort:
        return {}
    return {"extra_body": {"reasoning_effort": effort}}


def _unwrap_llm_payload(obj: Any) -> Any:
    """Снимает лишнюю обёртку вроде ``[{"main_street": ...}]`` или ``{"result": {...}}``."""
    if isinstance(obj, list) and len(obj) == 1 and isinstance(obj[0], dict):
        obj = obj[0]
    if isinstance(obj, dict) and "segments" not in obj:
        for val in obj.values():
            if isinstance(val, dict) and "segments" in val:
                return val
    return obj


def _json_from_text(raw: str) -> Any:
    """Достаёт JSON-объект из ответа модели (снимает <think>, ```json и фигурные скобки в прозе)."""
    text = raw.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if "</think>" in text.lower():
        idx = text.lower().rfind("</think>")
        text = text[idx + len("</think>") :].strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    try:
        return _unwrap_llm_payload(json.loads(text))
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(text):
            if ch not in "{[":
                continue
            try:
                parsed, _ = decoder.raw_decode(text, idx)
                unwrapped = _unwrap_llm_payload(parsed)
                if isinstance(unwrapped, dict):
                    return unwrapped
            except json.JSONDecodeError:
                continue
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return _unwrap_llm_payload(json.loads(text[start : end + 1]))
        raise


def make_strict_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """
    JSON-схема в формате strict Structured Outputs: additionalProperties=false
    и все свойства в required. Использует нормализатор из openai SDK, если он
    доступен, иначе применяет эквивалентное преобразование вручную.
    """
    try:
        from openai.lib._pydantic import to_strict_json_schema

        return to_strict_json_schema(model_cls)
    except Exception:  # noqa: BLE001 - старые версии SDK
        raw_schema = copy.deepcopy(model_cls.model_json_schema())

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            for key in ("$defs", "definitions"):
                if isinstance(node.get(key), dict):
                    node[key] = {name: walk(value) for name, value in node[key].items()}
            if node.get("type") == "object":
                node.setdefault("additionalProperties", False)
                properties = node.get("properties")
                if isinstance(properties, dict):
                    node["required"] = list(properties)
                    node["properties"] = {
                        name: walk(value) for name, value in properties.items()
                    }
            if isinstance(node.get("items"), dict):
                node["items"] = walk(node["items"])
            if isinstance(node.get("anyOf"), list):
                node["anyOf"] = [walk(value) for value in node["anyOf"]]
            if isinstance(node.get("allOf"), list):
                node["allOf"] = [walk(value) for value in node["allOf"]]
            if node.get("default", "keep") is None:
                node.pop("default", None)
        return node

    return walk(raw_schema)


def _extract_with_llm(
    text: str,
    cfg: dict[str, Any],
    api_key: str | None = None,
    progress: Callable[[str], None] | None = None,
    *,
    provider: str | None = None,
    model: str | None = None,
    key_secret: str = "",
    image_data_urls: Sequence[str] | None = None,
    focus_instruction: str | None = None,
    reasoning_effort: str | None = None,
) -> tuple[LegalDescription, str, TokenUsage]:
    """
    Возвращает (Pydantic-модель, режим Structured Outputs, TokenUsage).
    Поддерживает как текстовый разбор Schedule A/Deed, так и мультимодальный
    Vision-разбор отрендеренных страниц PDF (image_data_urls), а также инъекцию
    фокусного задания (focus_instruction) для повторной проверки спорных мест.
    """
    api_cfg = cfg["api"]
    target = resolve_api_target(
        cfg, provider=provider, model=model, api_key=api_key, key_secret=key_secret
    )
    model_name = target["model"]
    provider_id = target["provider"]
    provider_label = target["provider_label"]
    temperature = api_cfg.get("temperature", 0.0)
    reasoning_kw = _reasoning_kwargs(cfg, provider_id, model_name)
    if reasoning_effort:
        reasoning_kw = {"extra_body": {"reasoning_effort": str(reasoning_effort)}}
    client = _make_client(api_cfg, target=target)
    messages = _messages(
        text,
        image_data_urls=image_data_urls,
        focus_instruction=focus_instruction,
    )

    if progress:
        mode_tag = f" (Vision, {len(image_data_urls)} стр.)" if image_data_urls else ""
        progress(f"Запрос к {provider_label}: {model_name}{mode_tag} …")

    errors: list[str] = []
    prompt_acc = 0
    completion_acc = 0
    total_acc = 0
    saw_usage = False

    def record_usage(completion_obj: Any) -> None:
        nonlocal prompt_acc, completion_acc, total_acc, saw_usage
        counts = _extract_usage_counts(completion_obj)
        if counts is not None:
            saw_usage = True
            prompt_acc += counts[0]
            completion_acc += counts[1]
            total_acc += counts[2]

    def build_usage() -> TokenUsage:
        return TokenUsage(
            prompt_tokens=prompt_acc,
            completion_tokens=completion_acc,
            total_tokens=total_acc,
            provider=provider_id,
            provider_label=provider_label,
            model=model_name,
            available=saw_usage,
        )

    # 1) Самый надёжный путь: SDK сам строит strict-схему и валидирует ответ.
    try:
        beta_parse = getattr(getattr(client, "beta", None), "chat", None)
        if beta_parse is not None:
            completion = _call_with_temperature(
                client.beta.chat.completions.parse,
                model=model_name,
                messages=messages,
                response_format=LegalDescription,
                temperature=temperature,
                **reasoning_kw,
            )
            record_usage(completion)
            message = completion.choices[0].message
            refusal = getattr(message, "refusal", None)
            if refusal:
                raise LLMParseError(f"модель отказалась отвечать: {refusal}")
            parsed = getattr(message, "parsed", None)
            if parsed is not None:
                return parsed, "structured-outputs", build_usage()
            raise LLMParseError("модель вернула пустой structured-ответ")
    except LLMParseError:
        raise
    except Exception as exc:  # noqa: BLE001
        if _is_auth_error(exc):
            raise LLMParseError(
                f"{provider_label}: ошибка авторизации (проверьте API-ключ): {exc}"
            ) from exc
        errors.append(f"parse(): {exc}")

    # 2) Ручная JSON-схема (совместимые провайдеры: Hydra, OpenRouter, RouterAI…)
    schema = make_strict_schema(LegalDescription)
    try:
        completion = _call_with_temperature(
            client.chat.completions.create,
            model=model_name,
            messages=messages,
            temperature=temperature,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "legal_description",
                    "strict": True,
                    "schema": schema,
                },
            },
            **reasoning_kw,
        )
        record_usage(completion)
        content = completion.choices[0].message.content or ""
        return (
            LegalDescription.model_validate(_json_from_text(content)),
            "json_schema",
            build_usage(),
        )
    except Exception as exc:  # noqa: BLE001
        if _is_auth_error(exc):
            raise LLMParseError(
                f"{provider_label}: ошибка авторизации (проверьте API-ключ): {exc}"
            ) from exc
        errors.append(f"json_schema: {exc}")

    schema_hint = json.dumps(schema, ensure_ascii=False)
    guide = (
        "Return ONLY a JSON object that validates against this JSON Schema:\n"
        f"{schema_hint}"
    )
    guided_messages = _messages(
        text,
        image_data_urls=image_data_urls,
        system_override=SYSTEM_PROMPT + "\n\n" + guide,
    )

    # 3) Обычный JSON-mode + инструкция со схемой.
    try:
        completion = _call_with_temperature(
            client.chat.completions.create,
            model=model_name,
            messages=guided_messages,
            temperature=temperature,
            response_format={"type": "json_object"},
            **reasoning_kw,
        )
        record_usage(completion)
        content = completion.choices[0].message.content or ""
        return (
            LegalDescription.model_validate(_json_from_text(content)),
            "json_object",
            build_usage(),
        )
    except Exception as exc:  # noqa: BLE001
        if _is_auth_error(exc):
            raise LLMParseError(
                f"{provider_label}: ошибка авторизации (проверьте API-ключ): {exc}"
            ) from exc
        errors.append(f"json_object: {exc}")

    # 4) Запрос без response_format — для бесплатных/reasoning-моделей OpenRouter/Hydra,
    #    которые отклоняют параметр response_format целиком.
    try:
        completion = _call_with_temperature(
            client.chat.completions.create,
            model=model_name,
            messages=guided_messages,
            temperature=temperature,
            **reasoning_kw,
        )
        record_usage(completion)
        content = completion.choices[0].message.content or ""
        return (
            LegalDescription.model_validate(_json_from_text(content)),
            "prompt-json",
            build_usage(),
        )
    except Exception as exc:  # noqa: BLE001
        if _is_auth_error(exc):
            raise LLMParseError(
                f"{provider_label}: ошибка авторизации (проверьте API-ключ): {exc}"
            ) from exc
        errors.append(f"prompt-json: {exc}")

    detail = " | ".join(errors[-3:])
    vision_hint = (
        " (для PDF без текстового слоя убедитесь, что выбрана Vision-модель: "
        "например grok-4.7, nvidia/nemotron-3.5-super-vl:free или openai/gpt-4.1)"
        if image_data_urls
        else ""
    )
    raise LLMParseError(
        f"не удалось получить корректный JSON от {provider_label} ({model_name}){vision_hint}: {detail}"
    )


def _extract_with_step1_reserve(text: str, cfg: dict[str, Any], *, api_key: str | None = None,
                                provider: str | None = None, model: str | None = None,
                                progress: Callable[[str], None] | None = None, **kwargs: Any
                                ) -> tuple[LegalDescription, str, TokenUsage]:
    """Run a separately validated primary/reserve race for one logical pass."""
    reserve = (cfg.get("api", {}).get("reserves") or {}).get("step1") or {}
    if not reserve.get("enabled"):
        return _extract_with_llm(text, cfg, api_key=api_key, provider=provider,
                                 model=model, progress=progress, **kwargs)
    r_provider, r_model = str(reserve.get("provider") or ""), str(reserve.get("model") or "")
    from llm_reserve_schedule import run_reserve_schedule
    from description_check import check_description, STATUS_FAILED

    def attempt(pid: str | None, name: str | None, key: str | None):
        value = _extract_with_llm(text, cfg, api_key=key, provider=pid, model=name,
                                  progress=progress, **kwargs)
        # The same geometric repair/check as a pass; a failed check cannot win.
        checked, _ = _repair_llm_geometry(value[0], from_vision=bool(kwargs.get("image_data_urls")),
                                           source_text=text, auto_apply_typos=False)
        if check_description(checked, text).status == STATUS_FAILED:
            raise LLMParseError("Ответ не прошёл проверку описания")
        return value

    if progress:
        progress("Резерв включён: ожидание каждого этапа до 500 с; отправленные запросы могут быть платными.")
    def reserve_attempt():
        if r_provider not in PROVIDERS_CATALOG or not r_model:
            raise LLMParseError("Не настроены провайдер и модель резерва Шага 1")
        primary_provider = provider or cfg.get("api", {}).get("provider")
        return attempt(r_provider, r_model, api_key if r_provider == primary_provider else None)

    return run_reserve_schedule(lambda: attempt(provider, model, api_key), reserve_attempt)


def _json_object_from_reply(raw: str) -> dict[str, Any]:
    """JSON-объект из свободного ответа модели: без <think>, без ```json и без текста вокруг."""
    text = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL | re.IGNORECASE).strip()
    if "</think>" in text.lower():
        text = text[text.lower().rfind("</think>") + len("</think>") :].strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(text):
            if ch != "{":
                continue
            try:
                parsed, _ = decoder.raw_decode(text, idx)
                break
            except json.JSONDecodeError:
                continue
    if isinstance(parsed, list) and len(parsed) == 1:
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        raise ValueError("в ответе модели нет JSON-объекта")
    return parsed


#: Сколько раз переспрашивать модель, если ответ обрывается на полуслове.
JSON_ATTEMPTS = 3
#: Сколько токенов просить на ответ во второй и третьей попытке (если провайдер молчит).
JSON_RETRY_MAX_TOKENS = 8000

#: Просьба к модели отвечать короче — добавляется к вопросу при повторе.
_JSON_BRIEF_NOTE = (
    "\n\nIMPORTANT: the previous answer was cut off in the middle. Reply with ONE compact "
    "JSON object and nothing else. Keep every string under 200 characters. If the answer "
    "does not fit, leave out `explanations` and keep `analysis` and `proposals`."
)
_JSON_SHORTEST_NOTE = (
    "\n\nIMPORTANT: the previous answers were cut off. Reply with the SHORTEST possible "
    "JSON object: `analysis` (one sentence) and at most ONE item in `proposals`. "
    "No `explanations`, no prose before or after the JSON."
)


def _reply_looks_cut(raw: str) -> bool:
    """
    Оборван ли ответ на полуслове: целый JSON-объект кончается на ``}``.

    Модель могла обернуть ответ в ```json … ``` — тогда смотрим на последний
    значимый символ после снятия обёртки и ``<think>``.
    """
    text = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.DOTALL | re.IGNORECASE).strip()
    if "</think>" in text.lower():
        text = text[text.lower().rfind("</think>") + len("</think>") :].strip()
    fence = re.search(r"```(?:json)?\s*(.+?)(?:```|$)", text, re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    if not text:
        return True
    return text.rstrip().rstrip("`").strip()[-1:] not in {"}", "]"} or text.count("{") > text.count("}")


def ask_llm_json(
    system_prompt: str,
    user_text: str,
    cfg: dict[str, Any],
    *,
    image_data_urls: Sequence[str] | None = None,
    api_key: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    key_secret: str = "",
    progress: Callable[[str], None] | None = None,
    task_label: str = "вопрос",
    attempts: int = JSON_ATTEMPTS,
    max_tokens: int | None = None,
    single_request: bool = False,
    on_usage: Callable[[TokenUsage], None] | None = None,
) -> tuple[dict[str, Any], TokenUsage]:
    """
    Свободный вопрос к модели (не разбор описания) с ответом в виде JSON-объекта.

    Нужен там, где модель рассуждает и советует, а проверяет совет Python:
    так работает ИИ-советник по конфликтам между участками. Возвращает
    ``(объект, TokenUsage)``; при невозможности получить JSON — ``LLMParseError``.

    Оборванный ответ — не ответ: если модель не договорила (``finish_reason ==
    "length"`` или JSON без закрывающей скобки), вопрос повторяется — до
    ``attempts`` раз, с просьбой отвечать короче и с запасом по длине ответа.
    Каждая попытка отдаётся в ``on_usage``, чтобы потраченные токены попали в
    журнал, даже если ответа так и не получилось.
    """
    api_cfg = cfg["api"]
    target = resolve_api_target(
        cfg, provider=provider, model=model, api_key=api_key, key_secret=key_secret
    )
    model_name = target["model"]
    provider_label = target["provider_label"]
    reasoning_kw = _reasoning_kwargs(cfg, target["provider"], model_name)
    client = _make_client(api_cfg, target=target)
    images = list(image_data_urls or [])
    if images:
        user_content: Any = [{"type": "text", "text": user_text}] + [
            {"type": "image_url", "image_url": {"url": url}} for url in images
        ]
    else:
        user_content = user_text

    def messages_for(text: str) -> list[dict[str, Any]]:
        content: Any = text if not images else (
            [{"type": "text", "text": text}]
            + [{"type": "image_url", "image_url": {"url": url}} for url in images]
        )
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content},
        ]

    if progress:
        tag = f", изображений: {len(images)}" if images else ""
        progress(f"{task_label}: запрос к {provider_label}: {model_name}{tag} …")

    rounds = 1 if single_request else max(1, min(int(attempts or 1), 5))
    prompt_acc = completion_acc = total_acc = 0
    saw_usage = False
    errors: list[str] = []
    for round_no in range(1, rounds + 1):
        text_round = user_text
        if round_no == 2:
            text_round = user_text + _JSON_BRIEF_NOTE
        elif round_no > 2:
            text_round = user_text + _JSON_SHORTEST_NOTE
        limit = None
        if max_tokens:
            limit = int(max_tokens)
        if round_no > 1:
            limit = max(limit or 0, JSON_RETRY_MAX_TOKENS)
        variants: list[dict[str, Any]] = [{"response_format": {"type": "json_object"}}]
        if limit:
            variants[0]["max_tokens"] = limit
            variants.append({"max_tokens": limit})
        variants.append({})
        if single_request:
            # Explicitly consented one-shot calls must not fan out to fallback variants.
            # The prompt already requires JSON, so omit provider-specific response_format.
            variants = [{}]
        cut = False
        for extra in variants:
            try:
                completion = _call_with_temperature(
                    client.chat.completions.create,
                    model=model_name,
                    messages=messages_for(text_round),
                    temperature=api_cfg.get("temperature", 0.0),
                    **reasoning_kw,
                    **extra,
                )
            except Exception as exc:  # noqa: BLE001
                if _is_auth_error(exc):
                    raise LLMParseError(
                        f"{provider_label}: ошибка авторизации (проверьте API-ключ): {exc}"
                    ) from exc
                label = "json_object" if "response_format" in extra else "plain"
                if "max_tokens" in extra:
                    label += "+max_tokens"
                errors.append(f"{label}: {exc}")
                continue
            counts = _extract_usage_counts(completion)
            if counts is not None:
                saw_usage = True
                prompt_acc += counts[0]
                completion_acc += counts[1]
                total_acc += counts[2]
                if on_usage is not None:
                    on_usage(TokenUsage(
                        prompt_tokens=counts[0], completion_tokens=counts[1], total_tokens=counts[2],
                        provider=target["provider"], provider_label=provider_label,
                        model=model_name, available=True,
                    ))
            choice = completion.choices[0]
            content = getattr(choice.message, "content", "") or ""
            finish = getattr(choice, "finish_reason", None)
            label = "json_object" if "response_format" in extra else "plain"
            if finish == "length" or _reply_looks_cut(content):
                errors.append(
                    f"{label}: ответ оборвался (finish_reason={finish or '—'}, "
                    f"{len(content)} символов)"
                )
                cut = True
                break  # повторять тот же вопрос бессмысленно: следующий круг — короче
            try:
                data = _json_object_from_reply(content)
            except ValueError as exc:
                errors.append(f"{label}: {exc}")
                continue
            usage = TokenUsage(
                prompt_tokens=prompt_acc,
                completion_tokens=completion_acc,
                total_tokens=total_acc,
                provider=target["provider"],
                provider_label=provider_label,
                model=model_name,
                available=saw_usage,
            )
            return data, usage
        if cut and progress and round_no < rounds:
            progress(
                f"{task_label}: ответ оборвался на попытке {round_no} из {rounds} — "
                "прошу ответить короче и повторяю запрос …"
            )
    detail = " | ".join(errors[-2:])
    raise LLMParseError(
        f"ИИ отвечает криво: за {rounds} попытки целого JSON не пришло ({detail}). "
        "Ответы обрываются на полуслове — проверьте модель и провайдера в настройках "
        "и повторите запрос."
    )


# ---------------------------------------------------------------------------
# Локальный regex-парсер (аварийный путь без LLM)
# ---------------------------------------------------------------------------

_NS = r"N(?:orth)?\.?"
_EW = r"E(?:ast)?\.?"

_DMS_BEARING_RE = re.compile(
    rf"(?P<ns>(?:{_NS})|(?:S(?:outh)?\.?))\s*,?\s*"
    # «degrecs» и подобные искажения слова degrees (частые ошибки OCR)
    r"(?P<deg>\d{1,3})\s*(?:°|º|deg(?:rees?|recs?|rces?|reos?)?\.?)\s*"
    r"(?P<min>\d{1,2})\s*(?:'|′|’|min(?:utes?)?\.?)\s*"
    r"(?P<sec>\d{1,2}(?:\.\d+)?)\s*(?:\"|″|”|''|sec(?:onds?)?\.?)\s*"
    rf"(?P<ew>East\.?|West\.?|(?:E|W)\.?(?![A-Za-z]))",
    re.IGNORECASE,
)

# Румб словами, как в старых описаниях: «North 84 degrees, 09 minutes 22 seconds West» (запятые
# после degrees/minutes допускаются). Без цифр-символов; слова degrees/minutes/seconds обязательны.
_WORDY_DMS_BEARING_RE = re.compile(
    rf"(?<![A-Za-z])(?P<ns>{_NS}|S(?:outh)?\.?)\s*,?\s*"
    r"(?P<deg>\d{1,3})\s*(?:°|º|degrees?|deg\.?)\s*,?\s*"
    r"(?P<min>\d{1,2})\s*(?:'|′|’|minutes?|min\.?)\s*,?\s*"
    r"(?P<sec>\d{1,2}(?:\.\d+)?)\s*(?:\"|″|”|''|seconds?|sec\.?)\s*,?\s*"
    rf"(?P<ew>{_EW}|W(?:est)?\.?)(?![A-Za-z])",
    re.IGNORECASE,
)

_DECIMAL_BEARING_RE = re.compile(
    rf"(?P<ns>{_NS}|S(?:outh)?\.?)\s*,?\s*(?P<ddeg>\d{{1,3}}\.\d+)\s*°?\s*"
    rf"(?P<ew>{_EW}|W(?:est)?\.?)(?![A-Za-z])",
    re.IGNORECASE,
)

# Румб без символов: «N 45 03 12 E» (частая ошибка OCR) — только как последняя
# попытка, иначе «N 45 E …» в посторонних фразах даёт ложные срабатывания.
_SPACED_BEARING_RE = re.compile(
    rf"(?P<ns>{_NS}|S(?:outh)?\.?)\s*,?\s*(?P<deg>\d{{1,3}})\s+"
    rf"(?P<min>\d{{1,2}})\s+(?P<sec>\d{{1,2}}(?:\.\d+)?)\s*"
    rf"(?P<ew>{_EW}|W(?:est)?\.?)(?![A-Za-z])",
    re.IGNORECASE,
)

_DISTANCE_RE = re.compile(
    r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?:'|′|ft\.?|feet|foot|f\.)",
    re.IGNORECASE,
)

#: Запасной вариант расстояния до угла, когда строка «from the corner …» потеряна при OCR:
#: «distant 74.96 feet U.S. Standard (75.00) feet Deed) of Doty Avenue». Требует улицу с заглавной.
_DISTANT_OF_STREET_RE = re.compile(
    r"(?i:\bdistant)\s+(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?:feet|ft|')[^;]{0,90}?"
    r"\b(?:of|from)\s+(?:the\s+)?(?=[A-Z])",
)

# Числа прописью перед «feet»/«foot» («one hundred forty-one feet», «hundred feet»).
# Сами по себе не разбираются _DISTANCE_RE, поэтому переводятся в цифры до разбора.
_WORD_UNITS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
               "eight": 8, "nine": 9}
_WORD_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
               "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_WORD_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
              "seventy": 70, "eighty": 80, "ninety": 90}
_WORD_TWO_DIGIT = (
    r"(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[\s-]+(?:one|two|three|four|five|six|seven|eight|nine))?"
    r"|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen"
    r"|one|two|three|four|five|six|seven|eight|nine)"
)
_WORD_NUMBER_FEET_RE = re.compile(
    r"\b(?P<number>(?:(?:(?:one|two|three|four|five|six|seven|eight|nine|on)\s+)?hundred"
    r"(?:\s+(?:and\s+)?" + _WORD_TWO_DIGIT + r")?)|" + _WORD_TWO_DIGIT + r")"
    r"\s+(?P<unit>feet|foot)\b",
    re.IGNORECASE,
)


def _spelled_number_value(phrase: str) -> int | None:
    """«one hundred forty-one» → 141; «hundred» → 100 (OCR часто теряет «one»)."""
    tokens = [t for t in re.split(r"[\s-]+", phrase.lower()) if t and t != "and"]
    if not tokens:
        return None

    def tail_value(words: list[str]) -> int | None:
        total = 0
        for word in words:
            if word in _WORD_UNITS:
                total += _WORD_UNITS[word]
            elif word in _WORD_TEENS:
                total += _WORD_TEENS[word]
            elif word in _WORD_TENS:
                total += _WORD_TENS[word]
            else:
                return None
        return total

    if "hundred" in tokens:
        idx = tokens.index("hundred")
        head = tokens[:idx]
        if head and head[0] not in _WORD_UNITS and head[0] != "on":
            return None
        multiplier = _WORD_UNITS.get(head[0], 1) if head else 1
        rest = tail_value(tokens[idx + 1:]) if tokens[idx + 1:] else 0
        if rest is None:
            return None
        return multiplier * 100 + rest
    return tail_value(tokens)


def _spell_numbers_before_feet(text: str) -> tuple[str, list[str]]:
    """Переводит числа прописью перед «feet» в цифры; каждая замена — замечание для проверки."""
    notes: list[str] = []

    def repl(match: re.Match[str]) -> str:
        phrase = match.group("number")
        value = _spelled_number_value(phrase)
        if value is None:
            return match.group(0)
        notes.append(
            f"число прописью «{' '.join(phrase.split())} {match.group('unit')}» прочитано как "
            f"{value} ft — сверьте с документом"
        )
        return f"{value} {match.group('unit')}"

    return _WORD_NUMBER_FEET_RE.sub(repl, text), notes


_STEP0_NS = {"N": "North", "S": "South"}
_STEP0_EW = {"E": "East", "W": "West"}
_STEP0_SIDE = {
    "N": "northerly", "S": "southerly", "E": "easterly", "W": "westerly",
    "NE": "northeasterly", "NW": "northwesterly", "SE": "southeasterly", "SW": "southwesterly",
}


def legal_to_step0_text(data: "LegalDescription") -> str | None:
    """
    Пересобирает структурированный результат (в т.ч. ответ ИИ) в текст описания для кеша Шага 0.

    Текст пишется в стиле документа, чтобы локальный разбор читал его так же, как OCR.
    Если какая-то сторона без компасного румба, пересборка не даст того же контура,
    поэтому возвращаем ``None``: в кеш такой ответ не пишем.
    """
    segments = list(getattr(data, "segments", None) or ())
    main = (getattr(data, "main_street", "") or "").strip()
    if not segments or not main:
        return None
    if any(not seg.has_bearing for seg in segments):
        return None

    def bearing(seg: Any) -> str:
        sec = float(seg.seconds)
        sec_text = str(int(sec)) if sec.is_integer() else f"{sec:.2f}"
        return (
            f"{_STEP0_NS[seg.ns]} {seg.degrees} degrees {seg.minutes} minutes "
            f"{sec_text} seconds {_STEP0_EW[seg.ew]}"
        )

    front = _STEP0_SIDE.get(str(getattr(data, "front_side", "") or ""), "")
    display_main = main + (f" (formerly {data.main_street_former})" if data.main_street_former else "")
    side_part = f"the {front} side of {display_main}" if front else display_main
    head = f"ALL THAT CERTAIN plot, piece or parcel of land. BEGINNING at a point on {side_part}"
    tie = float(getattr(data, "distance_to_corner_ft", 0.0) or 0.0)
    cross = (getattr(data, "cross_street", "") or "").strip()
    if tie > 0 and cross:
        if getattr(data, "cross_street_former", None):
            cross += f" (formerly {data.cross_street_former})"
        head += (
            f", distant {format_feet_inches_source(data.distance_to_corner_source, tie) or f'{tie:.2f} feet'} from the corner formed by the intersection of "
            f"{main} and {cross}"
        )
    parts = [head + ";"]
    last = len(segments) - 1
    for index, seg in enumerate(segments):
        lead = "RUNNING THENCE" if index == 0 else "THENCE"
        ending = " to the point or place of BEGINNING." if index == last else " to a point;"
        source = format_feet_inches_source(seg.distance_source, seg.distance_ft)
        dimension = source if source else f"{float(seg.distance_ft):.2f} feet"
        wall = " through a party wall" if seg.party_wall else ""
        note = (f" {seg.course_note}," if re.match(r"^PARALLEL WITH\b", seg.course_note or "", re.IGNORECASE) else "")
        parts.append(f"{lead} {bearing(seg)}{note}{wall} {dimension}{ending}")
    return " ".join(parts)


_STREET_SUFFIX = (
    r"(?:Street|St|Avenue|Ave|Road|Rd|Drive|Dr|Boulevard|Blvd|Lane|Ln|Way|Court|Ct|"
    r"Place|Pl|Parkway|Pkwy|Highway|Hwy|Circle|Cir|Trail|Trl|Terrace|Ter|Loop|Pike|"
    r"Expressway|Freeway|Alley|Row|Square|Sq|Crossing|Xing|Belt|Turnpike|Tpke|Bend|"
    r"Pass|Path|Run|Cove|Point|Ridge|Route|Rte|Farm[- ]to[- ]Market|Fm|County Road|"
    r"Cr|Street)\.?"
)

_STREET_RE = re.compile(
    rf"(?P<name>(?:[A-Za-z0-9][\w.'’-]*\s+){{0,3}}(?<![A-Za-z]){_STREET_SUFFIX})(?![A-Za-z])",
    re.IGNORECASE,
)

_STOP_WORDS = {
    "the", "of", "and", "to", "from", "line", "lines", "side", "sides", "being",
    "feet", "foot", "ft", "a", "an", "at", "on", "in", "with", "along", "same",
    "right", "way", "thereof", "said", "east", "west", "north", "south",
    "easterly", "westerly", "northerly", "southerly", "beginning", "point",
    "corner", "intersection", "centerline", "center", "property", "lot", "block",
    "tract", "addition", "survey", "abstract", "county", "state", "city",
}


# Частые искажения слов юридического текста при локальном OCR (только целые слова).
_OCR_WORD_FIXES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(rf"\b{pattern}\b", re.IGNORECASE), repl)
    for pattern, repl in (
        (r"eide", "side"),
        (r"laat", "last"),
        (r"Iand", "land"),
        (r"degrecs", "degrees"),
        (r"degrces", "degrees"),
        (r"degreos", "degrees"),
        (r"nortlensterly", "northeasterly"),
        (r"northweaterly", "northwesterly"),
        (r"thcreof", "thereof"),
        (r"Descrlbed", "Described"),
        # Из реальных сканов (3.55): направления, единицы, союзы и названия улиц.
        (r"wcat|wcst", "west"),
        (r"ainutes|minutcs|minotes", "minutes"),
        (r"trence|trenco", "thence"),
        (r"scconds|secouds", "seconds"),
        (r"degreca|degrccs|degrces", "degrees"),
        (r"snid", "said"),
        (r"Bouth", "South"),
        (r"Avcnue|Avenuc", "Avenue"),
        (r"Statea", "Staten"),
        (r"thcrcof", "thereof"),
        (r"northwcsterly|northweaterly", "northwesterly"),
        (r"northeaterly|northcasterly", "northeasterly"),
        (r"fect|fcet|feot", "feet"),
    )
)


#: Словарь юридических слов для поиска опечаток: слово из 6+ букв в нижнем регистре,
#: отличающееся на одну букву от слова словаря, заменяется на него. Короче — не трогаем.
_LEGAL_VOCAB: frozenset[str] = frozenset(
    "degrees minutes seconds feet thence northerly southerly easterly westerly "
    "northeasterly northwesterly southeasterly southwesterly beginning distant formerly "
    "intersection continuation thereof premises described running standard deed corner "
    "centerline abutting adjoining mentioned northeast northwest southeast southwest "
    "between avenue street boulevard "
    .split()
)
_LOWER_WORD_RE = re.compile(r"\b[a-z]{6,}\b")


def _within_one_edit(a: str, b: str) -> bool:
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    i = j = edits = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
            continue
        edits += 1
        if edits > 1:
            return False
        if len(a) == len(b):
            i += 1
            j += 1
        elif len(a) > len(b):
            i += 1
        else:
            j += 1
    return edits + (len(a) - i) + (len(b) - j) <= 1


def _fix_vocab_typos(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        word = match.group(0)
        if word in _LEGAL_VOCAB:
            return word
        hits = [v for v in _LEGAL_VOCAB if abs(len(v) - len(word)) <= 1 and _within_one_edit(word, v)]
        return hits[0] if len(hits) == 1 else word

    return _LOWER_WORD_RE.sub(repl, text)


def _fix_ocr_words(text: str) -> str:
    for pattern, repl in _OCR_WORD_FIXES:
        text = pattern.sub(repl, text)
    return _fix_vocab_typos(text)


# Номера строк и помехи на полях скана: отдельные строки «7331», «0», «o».
_MARGIN_NOISE_LINE_RE = re.compile(r"(?m)^[ \t]*(?:[0-9|]{1,6}|[oO])[ \t]*(?:\n|\Z)")
# Штамп на полях (REEL / PAGE с номерами, «3 1 8 2», «0 0 7») может попасть в середину строки.
_STAMP_WORD_RE = re.compile(r"\b(?:REEL|PAGE)\b", re.IGNORECASE)
_STAMP_DIGITS_LINE_RE = re.compile(r"(?m)^[ \t]*(?:\d[ \t]+){2,}\d[ \t]*(?:\n|\Z)")


def _drop_margin_noise(text: str) -> str:
    text = _MARGIN_NOISE_LINE_RE.sub("", text)
    text = _STAMP_DIGITS_LINE_RE.sub("", text)
    return _STAMP_WORD_RE.sub("", text)


def _fix_ocr_number_tokens(text: str) -> str:
    """Буквы вместо цифр внутри чисел (1l5.15, 3l degrees, 2l4.0O feet) — см. ocr_numbers."""
    return ocr_numbers.fix_text(text)


def _normalize_legal_text(text: str) -> str:
    """Приводит типографику к единому виду (градусы, минуты, секунды, дроби дюймов)."""
    text = _replace_vulgar_fractions(text)
    text = _drop_margin_noise(text)
    text = _fix_ocr_words(_fix_ocr_number_tokens(text))
    text = re.sub(r"(?<=\d)\?(?=\s*\d)", "°", text)
    replacements = {
        "\uff08": "(", "\uff09": ")", "\uff0c": ",", "\uff1a": ":", "\uff1b": ";",
        "\u00ba": "°", "\u02da": "°", "\u00b0": "°",
        "\u2032": "'", "\u2019": "'", "\u2018": "'", "\u02b9": "'",
        "\u2033": '"', "\u201d": '"', "\u201c": '"', "\u02ba": '"',
        "\u2013": "-", "\u2014": "-", "\u00a0": " ",
        "\r\n": "\n", "\r": "\n",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def _parse_quadrant(ns: str, ew: str) -> tuple[str, str]:
    return ns.strip().upper()[:1], ew.strip().upper()[:1]


def _distance_after(chunk: str) -> float | None:
    """
    Читает длину стороны: сначала проверяет связку «13 feet 8 inches» / «25'-6 1/2"»,
    затем явную пометку ``(DEED)``, затем обычное число в футах.
    """
    chunk = re.sub(r"(?<=\d)[Oo](?=[\d.])|(?<=[\d.])[Oo]", "0", chunk)
    fi = _FEET_INCHES_STR_RE.search(chunk)
    deed_match = re.search(
        r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?:'|′|ft\b\.?|feet\b|foot\b)\s*\(\s*DEED\s*\)",
        chunk,
        re.IGNORECASE,
    )
    plain = _DISTANCE_RE.search(chunk)
    if fi and (not plain or fi.start() <= plain.start()):
        return _feet_inches_match_to_ft(fi)
    if deed_match and plain and deed_match.start() <= plain.start() + 30:
        return float(deed_match.group("num").replace(",", ""))
    if plain:
        return float(plain.group("num").replace(",", ""))
    return None


def _feet_inches_source(chunk: str, distance: float | None) -> str | None:
    """Сохраняем написание только для выбранной длины, а не иного числа курса."""
    if distance is None:
        return None
    fi = _FEET_INCHES_STR_RE.search(chunk)
    plain = _DISTANCE_RE.search(chunk)
    if not fi or (plain and fi.start() > plain.start()):
        return None
    if abs(_feet_inches_match_to_ft(fi) - float(distance)) > 0.0001:
        return None
    return fi.group(0).strip()


_PLAIN_FEET_SOURCE_RE = re.compile(
    r"^\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:feet|foot|ft\.?|')?\s*$",
    re.IGNORECASE,
)


def is_plain_feet_source(source: str | None) -> bool:
    """True для записи длины только в футах (без дюймов), напр. ``'100.00 feet'``."""
    if not source:
        return False
    return bool(_PLAIN_FEET_SOURCE_RE.fullmatch(str(source).strip().replace("′", "'")))


def format_feet_inches_source(source: str | None, distance: float) -> str | None:
    """Формат feet + inches, только при соответствии текущей длине стороны."""
    if not source:
        return None
    raw = _replace_vulgar_fractions(source.strip().replace("′", "'").replace("″", '"'))
    fi = _FEET_INCHES_STR_RE.fullmatch(raw)
    if not fi or abs(_feet_inches_match_to_ft(fi) - float(distance)) > 0.0001:
        return None
    if ((fi.group("fden") and int(fi.group("fden")) == 0)
            or (fi.group("pden") and int(fi.group("pden")) == 0)):
        return None
    feet = fi.group("ft")
    inches = fi.group("in") or ""
    if fi.group("fnum"):
        inches += f" {fi.group('fnum')}/{fi.group('fden')}"
    elif fi.group("pnum"):
        inches = f"{fi.group('pnum')}/{fi.group('pden')}"
    return f"{feet}'-{inches.strip()}\""


def _corner_feet_inches_source(preamble: str, lot_body: str, distance: float | None) -> str | None:
    if not distance:
        return None
    intro = re.split(r"\b(?:RUNNING\s+)?THENCE\b", lot_body, maxsplit=1, flags=re.IGNORECASE)[0]
    for mark in re.finditer(r"\b(?:distant|distance\s+of)\s+", intro, re.IGNORECASE):
        match = _FEET_INCHES_STR_RE.match(intro, mark.end())
        if match and abs(_feet_inches_match_to_ft(match) - distance) <= 0.0001:
            return match.group(0).strip()
    # При COMMENCING источником может быть последнее звено привязки.
    if preamble:
        bearings = _bearing_matches(preamble)
        if bearings:
            source = _feet_inches_source(preamble[bearings[-1].end():], distance)
            if source:
                return source
    return None


def _has_min_courses(body: str, minimum: int = 3) -> bool:
    if len(_bearing_matches(body)) >= minimum:
        return True
    return len(re.findall(r"\bTHENCE\b", body, flags=re.IGNORECASE)) >= minimum


def _split_preamble_and_body(text: str) -> tuple[str, str]:
    """
    Отделяет многозвенную привязку ``COMMENCING AT … TO THE POINT OR PLACE OF BEGINNING``
    (или ``distant the following … courses and distances … RUNNING THENCE``) от
    собственно обхода границ участка, чтобы курсы привязки к углу квартала не
    попадали в ``segments``.

    Важно: в некоторых техасских deed'ах сам обход участка начинается со слова
    ``COMMENCING at a point …`` и заканчивается единственным ``to the POINT OF BEGINNING``
    в самом конце документа — поэтому отрезаем преамбулу ТОЛЬКО если после первого
    ``BEGINNING`` действительно остаётся минимум 3 курса обхода участка.
    """
    commencing = re.search(
        r"\bCOMMENCING\b.*?\bto\s+(?:the\s+)?(?:true\s+)?"
        r"(?:point(?:\s+or\s+place)?\s+of\s+|place\s+of\s+)?BEGINNING\b[;,.:\s]*",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if commencing and _has_min_courses(text[commencing.end() :]):
        return text[: commencing.end()], text[commencing.end() :]

    multi_tie = re.search(
        r"\b(?:distant|measured)\s+(?:the\s+)?following\s+(?:\w+\s+)?courses?\s+"
        r"and\s+distances?\b.*?(?=\bRUNNING\s+THENCE\b)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if multi_tie and _has_min_courses(text[multi_tie.end() :]):
        return text[: multi_tie.end()], text[multi_tie.end() :]

    pob = re.search(r"\bBEGINNING\b", text, re.IGNORECASE)
    if pob:
        head = text[: pob.start()]
        tail = text[pob.start() :]
        if _bearing_matches(head) and _has_min_courses(tail):
            return head, tail
    return "", text


def _bearing_matches(text: str) -> list[re.Match[str]]:
    """Сначала румбы с символами °/', затем десятичные, затем «N 45 03 12 E»."""
    for pattern in (_DMS_BEARING_RE, _WORDY_DMS_BEARING_RE, _DECIMAL_BEARING_RE, _SPACED_BEARING_RE):
        matches = list(pattern.finditer(text))
        if matches:
            return matches
    return []


def _azimuth_to_quadrant_dict(azimuth_deg: float) -> dict[str, Any]:
    """Переводит азимут 0..360° от севера по часовой стрелке в поля Segment."""
    az = azimuth_deg % 360.0
    if az <= 90.0:
        ns, ew, angle = "N", "E", az
    elif az <= 180.0:
        ns, ew, angle = "S", "E", 180.0 - az
    elif az < 270.0:
        ns, ew, angle = "S", "W", az - 180.0
    else:
        ns, ew, angle = "N", "W", 360.0 - az
    deg = int(angle + 1e-9)
    rem_min = max(0.0, (angle - deg) * 60.0)
    minutes = int(rem_min + 1e-9)
    seconds = round(max(0.0, (rem_min - minutes) * 60.0), 2)
    deg, minutes, seconds = _carry_dms(deg, minutes, seconds)
    return {
        "ns": ns,
        "degrees": deg,
        "minutes": minutes,
        "seconds": seconds,
        "ew": ew,
    }


_CARDINAL_AZIMUTH: dict[str, float] = {
    "north": 0.0,
    "northerly": 0.0,
    "northeast": 45.0,
    "northeasterly": 45.0,
    "east": 90.0,
    "easterly": 90.0,
    "southeast": 135.0,
    "southeasterly": 135.0,
    "south": 180.0,
    "southerly": 180.0,
    "southwest": 225.0,
    "southwesterly": 225.0,
    "west": 270.0,
    "westerly": 270.0,
    "northwest": 315.0,
    "northwesterly": 315.0,
}

_INTERIOR_ANGLE_RE = re.compile(
    r"interior\s+angle\s+of\s+"
    r"(?P<deg>\d{1,3})\s*(?:°|deg(?:rees?)?\.?)\s*"
    r"(?:(?P<min>\d{1,2})\s*(?:'|min(?:utes?)?\.?)\s*)?"
    r"(?:(?P<sec>\d{1,2}(?:\.\d+)?)\s*(?:\"|''|sec(?:onds?)?\.?))?",
    re.IGNORECASE,
)


def _extract_course_note(clause: str) -> str | None:
    parallel = re.search(
        r"\bparallel\s+with\s+(?:the\s+(?:[A-Za-z]+\s+){0,2}?side\s+of\s+)?"
        r"(?P<target>[A-Za-z0-9 .'-]+?)(?:\s*\((?P<paren>[^)]+)\))?(?=\s*(?:,|;|\b\d|\bfeet\b|\bft\b))",
        clause,
        re.IGNORECASE,
    )
    if parallel:
        label = (parallel.group("paren") or parallel.group("target") or "").strip(" ,;.")
        if label:
            return f"PARALLEL WITH {label.upper()}"
    right_ang = re.search(
        r"\b(?:at\s+right\s+angles\s+to|perpendicular\s+to)\s+"
        r"(?:the\s+(?:[A-Za-z]+\s+){0,2}?side\s+of\s+)?"
        r"(?P<target>[A-Za-z0-9 .'-]+?)(?:\s*\((?P<paren>[^)]+)\))?(?=\s*(?:,|;|\b\d|\bfeet\b|\bft\b))",
        clause,
        re.IGNORECASE,
    )
    if right_ang:
        label = (right_ang.group("paren") or right_ang.group("target") or "").strip(" ,;.")
        if label:
            return f"AT RIGHT ANGLES TO {label.upper()}"
    return None


def _segments_from_relative_nyc(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Разбирает описания участков Нью-Йорка (Queens / Brooklyn / Bronx / Manhattan)
    без компасных румбов — на кардинальных направлениях вдоль улиц, ``PARALLEL WITH``,
    ``AT RIGHT ANGLES TO`` и внутренних углах (``interior angle of 93°33'29.5"``).
    """
    parts = re.split(r"\b(?:RUNNING\s+)?THENCE\b", text, flags=re.IGNORECASE)
    if len(parts) < 4:
        return [], []
    clauses = parts[1:]

    parsed_clauses: list[dict[str, Any]] = []
    for clause in clauses:
        dist = _distance_after(clause)
        if dist is None:
            continue
        dir_match = re.search(
            r"\b(north(?:east|west)?(?:erly)?|south(?:east|west)?(?:erly)?|"
            r"east(?:erly)?|west(?:erly)?)\b",
            clause,
            re.IGNORECASE,
        )
        if not dir_match:
            continue
        nominal_az = _CARDINAL_AZIMUTH[dir_match.group(1).lower()]
        ia_match = _INTERIOR_ANGLE_RE.search(clause)
        ia_deg: float | None = None
        ia_label: str | None = None
        if ia_match:
            d = int(ia_match.group("deg"))
            m = int(ia_match.group("min") or 0)
            s = float(ia_match.group("sec") or 0.0)
            ia_deg = dms_to_degrees(d, m, s)
            sec_str = _fmt_seconds(s)
            ia_label = f'{d}°{m:02d}\'{sec_str}"' if s > 0 else f"{d}°{m:02d}'"
        parsed_clauses.append(
            {
                "clause": clause,
                "nominal_az": nominal_az,
                "distance_ft": dist,
                "distance_source": _feet_inches_source(clause, dist),
                "ia_deg": ia_deg,
                "ia_label": ia_label,
                "right_angle": bool(
                    re.search(r"\b(?:at\s+right\s+angles|perpendicular)\b", clause, re.IGNORECASE)
                ),
                "course_note": _extract_course_note(clause),
                "party_wall": bool(re.search(r"\bparty[\s-]+wall\b", clause, re.IGNORECASE)),
            }
        )

    if len(parsed_clauses) < 3:
        return [], []

    # Замыкающий курс возвращается в POB вдоль базовой улицы; луч из POB внутрь
    # участка направлен противоположно замыкающему курсу (+180°).
    closing_az = parsed_clauses[-1]["nominal_az"]
    baseline_ray = (closing_az + 180.0) % 360.0
    street_azimuths: dict[str, float] = {}
    closing_along = re.search(
        r"\balong\s+(?:the\s+(?:[A-Za-z]+\s+){0,2}?side\s+of\s+)?(?P<st>[^,;:(]+)",
        parsed_clauses[-1]["clause"],
        re.IGNORECASE,
    )
    if closing_along:
        st_name = (_street_from_block(closing_along.group("st")) or "").lower()
        if st_name:
            street_azimuths[st_name] = baseline_ray

    segments: list[dict[str, Any]] = []
    prev_az: float | None = None
    for idx, item in enumerate(parsed_clauses):
        nom = item["nominal_az"]
        clause_str = item["clause"]
        ref_street_az: float | None = None
        rel_target = re.search(
            r"\b(?:parallel\s+with|at\s+right\s+angles\s+to|perpendicular\s+to)\s+"
            r"(?:the\s+(?:[A-Za-z]+\s+){0,2}?side\s+of\s+)?(?P<st>[^,;:(]+)",
            clause_str,
            re.IGNORECASE,
        )
        if rel_target:
            target_name = (_street_from_block(rel_target.group("st")) or "").lower()
            if target_name and target_name in street_azimuths:
                ref_street_az = street_azimuths[target_name]

        if item["ia_deg"] is not None:
            ref_ray = baseline_ray if idx == 0 or prev_az is None else (prev_az + 180.0) % 360.0
            cand_a = (ref_ray + item["ia_deg"]) % 360.0
            cand_b = (ref_ray - item["ia_deg"]) % 360.0
            az = cand_a if _angle_diff_deg(cand_a, nom) <= _angle_diff_deg(cand_b, nom) else cand_b
        elif item["right_angle"]:
            base_ref = ref_street_az if ref_street_az is not None else baseline_ray
            candidates_ra = [(base_ref + 90.0) % 360.0, (base_ref - 90.0) % 360.0]
            if ref_street_az is None and prev_az is not None:
                candidates_ra.extend([(prev_az + 90.0) % 360.0, (prev_az - 90.0) % 360.0])
            az = min(candidates_ra, key=lambda c: _angle_diff_deg(c, nom))
        elif ref_street_az is not None:
            cand_a = ref_street_az % 360.0
            cand_b = (ref_street_az + 180.0) % 360.0
            az = cand_a if _angle_diff_deg(cand_a, nom) <= _angle_diff_deg(cand_b, nom) else cand_b
        else:
            az = nom

        along_match = re.search(
            r"\balong\s+(?:the\s+(?:[A-Za-z]+\s+){0,2}?side\s+of\s+)?(?P<st>[^,;:(]+)",
            clause_str,
            re.IGNORECASE,
        )
        if along_match:
            along_name = (_street_from_block(along_match.group("st")) or "").lower()
            if along_name:
                street_azimuths[along_name] = az

        prev_az = az
        seg = _azimuth_to_quadrant_dict(az)
        seg["distance_ft"] = item["distance_ft"]
        seg["distance_source"] = item["distance_source"]
        seg["has_bearing"] = False
        seg["course_note"] = item["course_note"]
        seg["party_wall"] = item["party_wall"]
        seg["interior_angle"] = item["ia_label"]
        segments.append(seg)

    return segments, []


_WORDY_COURSE_DIRECTION_RE = re.compile(
    r"\b(?P<dir>north(?:east|west)?(?:erly|ward)?|south(?:east|west)?(?:erly|ward)?|"
    r"east(?:erly|ward)?|west(?:erly|ward)?)\b(?!\s+(?:side|line|corner|boundary)\b)",
    re.IGNORECASE,
)


def _wordy_street_courses(
    text: str, matches: Sequence[re.Match[str]],
) -> list[tuple[int, dict[str, Any]]]:
    """
    Курсы обхода без румба среди курсов с румбами: «THENCE southerly along the
    easterly line of Alvine Avenue 40 feet to the point of BEGINNING».

    Направление такого курса задано только словом, поэтому сторона получает
    номинальный азимут (southerly = S 0° E) и ``has_bearing=False`` — точный
    румб линии улицы можно взять из описания соседа или из замыкания контура.
    Возвращает ``[(позиция в тексте, сторона), …]``.
    """
    found: list[tuple[int, dict[str, Any]]] = []
    marks = list(re.finditer(r"\b(?:RUNNING\s+)?THENCE\b", text, flags=re.IGNORECASE))
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        clause = text[mark.end() : end]
        if any(mark.end() <= match.start() < end for match in matches):
            continue
        if not re.search(r"\balong\b", clause, re.IGNORECASE):
            continue
        if re.search(r"\b(?:curve|arc|radius|chord)\b", clause, re.IGNORECASE):
            continue
        distance = _distance_after(clause)
        direction = _WORDY_COURSE_DIRECTION_RE.search(clause)
        if distance is None or direction is None:
            continue
        word = direction.group("dir").lower().replace("ward", "erly")
        nominal = _CARDINAL_AZIMUTH.get(word)
        if nominal is None:
            continue
        number = _FEET_INCHES_STR_RE.search(clause) or _DISTANCE_RE.search(clause)
        note = clause[: number.start()] if number else clause
        note = re.sub(r"\s+", " ", note).strip(" ,;:.")
        note = re.sub(r"[\s,]*\b(?:a\s+)?distance\s+of$", "", note, flags=re.IGNORECASE).strip(" ,;:.")
        seg = _azimuth_to_quadrant_dict(nominal)
        seg["distance_ft"] = distance
        seg["distance_source"] = _feet_inches_source(clause, distance)
        seg["has_bearing"] = False
        seg["course_note"] = note or None
        found.append((mark.start(), seg))
    return found


#: Фрагмент курса без румба внутри куска между двумя румбами: «…running\neast 25.41 feet …».
#: Начало курса («THENCE along said … south 42°…») потеряно, длина и одно направление остались.
_ORPHAN_COURSE_RE = re.compile(
    r"(?:^|[;\n])[ \t]*(?P<dir>(?:north|south|east|west)(?:erly|ward)?"
    r"(?:\s+(?:north|south|east|west)(?:erly|ward)?)?)\s+(?P<num>\d+(?:\.\d+)?)\s*(?:feet|ft|')",
    re.IGNORECASE | re.MULTILINE,
)


def _orphan_courses(
    text: str, matches: Sequence[re.Match[str]], wordy_starts: Sequence[int],
) -> list[tuple[int, dict[str, Any], str | None, str | None]]:
    """
    Находит курсы без румба, которые стоят между курсами с румбами: вторая длина в куске
    после первой длины стороны. Возвращает ``[(позиция, сторона, N/S-подсказка, E/W-подсказка)]``.
    Сторона получает номинальный азимут и ``has_bearing=False``; румб решает замыкание.
    """
    found: list[tuple[int, dict[str, Any], str | None, str | None]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        end = min([end] + [start for start in wordy_starts if start > match.end()])
        chunk = text[match.end() : end]
        first = _DISTANCE_RE.search(chunk)
        if first is None:
            continue
        for frag in _ORPHAN_COURSE_RE.finditer(chunk):
            if frag.start("dir") <= first.start():
                continue
            distance = _distance_after(chunk[frag.start("dir") :])
            if distance is None:
                continue
            word = re.sub(r"\s+", "", frag.group("dir").lower()).replace("ward", "erly")
            ns_hint = "N" if "north" in word else ("S" if "south" in word else None)
            ew_hint = "E" if "east" in word else ("W" if "west" in word else None)
            nominal = _CARDINAL_AZIMUTH.get(word)
            if nominal is None:
                nominal = _CARDINAL_AZIMUTH.get(word.replace("erly", ""), None)
            if nominal is None:
                continue
            seg = _azimuth_to_quadrant_dict(nominal)
            seg["distance_ft"] = distance
            seg["distance_source"] = _feet_inches_source(chunk[frag.start("dir"):], distance)
            seg["has_bearing"] = False
            seg["course_note"] = None
            found.append((match.end() + frag.start("dir"), seg, ns_hint, ew_hint))
    return found


def _bearing_vector(seg: dict[str, Any]) -> tuple[float, float]:
    """Вектор стороны с румбом: x — восток, y — север."""
    theta = math.radians(seg["degrees"] + seg["minutes"] / 60.0 + float(seg["seconds"]) / 3600.0)
    length = float(seg["distance_ft"])
    dx = length * math.sin(theta) * (1.0 if seg["ew"] == "E" else -1.0)
    dy = length * math.cos(theta) * (1.0 if seg["ns"] == "N" else -1.0)
    return dx, dy


def _solve_orphan_bearing(
    segs: list[dict[str, Any]], hints: dict[int, tuple[str | None, str | None]],
) -> None:
    """
    Если ровно одна сторона без румба, у остальных румбы есть, а её длина и направление
    из текста известны, румб вычисляется по замыканию: сумма остальных сторон должна быть
    по длине равна стороне без румба (допуск CLOSURE_OK_FT), направление — совпасть с текстом.
    Иначе ничего не меняется: сторона остаётся без румба и проверка скажет «не прочитан».
    """
    unsolved = [i for i, seg in enumerate(segs) if not seg.get("has_bearing", True)]
    if len(unsolved) != 1 or unsolved[0] not in hints:
        return
    k = unsolved[0]
    others = [seg for i, seg in enumerate(segs) if i != k]
    if len(others) < 2 or any(not seg.get("has_bearing", True) for seg in others):
        return
    sx = sy = 0.0
    for seg in others:
        dx, dy = _bearing_vector(seg)
        sx += dx
        sy += dy
    length = math.hypot(sx, sy)
    if abs(length - float(segs[k]["distance_ft"])) > CLOSURE_OK_FT:
        return
    vx, vy = -sx, -sy
    ew = "E" if vx > 0 else "W"
    ns = "N" if vy > 0 else "S"
    ns_hint, ew_hint = hints[k]
    if (ns_hint and ns_hint != ns) or (ew_hint and ew_hint != ew):
        return
    angle = math.degrees(math.atan2(abs(vx), abs(vy)))
    degrees = int(angle)
    minutes_f = (angle - degrees) * 60.0
    minutes = int(minutes_f)
    seconds = round((minutes_f - minutes) * 60.0, 2)
    if seconds >= 60.0:
        seconds, minutes = 0.0, minutes + 1
    if minutes >= 60:
        minutes, degrees = 0, degrees + 1
    segs[k].update(
        ns=ns, degrees=degrees, minutes=minutes, seconds=seconds, ew=ew,
        has_bearing=True, bearing_solved=True,
    )


def _segments_from_regex(
    text: str, *, recover_orphans: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Стороны из текста по румбам. ``recover_orphans`` — собирать фрагменты без начала курса
    (только для тела описания; в привязке COMMENCING такие фрагменты не трогаем).
    """
    warnings: list[str] = []
    matches = _bearing_matches(text)
    if not matches:
        rel_segments, rel_warnings = _segments_from_relative_nyc(text)
        if rel_segments:
            return rel_segments, rel_warnings
        return [], ["в тексте не найдено ни одного румба (N 45°00'00\" E) — формат не распознан"]

    wordy = _wordy_street_courses(text, matches)
    wordy_starts = [position for position, _ in wordy]
    orphans = _orphan_courses(text, matches, wordy_starts) if recover_orphans else []
    placed: list[tuple[int, dict[str, Any]]] = list(wordy) + [(pos, seg) for pos, seg, _, _ in orphans]
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        # Длина этой стороны не ищется в следующем курсе без румба.
        end = min([end] + [start for start in wordy_starts if start > match.end()])
        chunk = text[match.end() : end]
        distance = _distance_after(chunk)
        if distance is None:
            warnings.append(
                f"сторона #{index + 1} ({match.group(0).strip()}): не найдена длина — пропущена"
            )
            continue
        groups = match.groupdict()
        if groups.get("ddeg") is not None:
            deg_float = float(groups["ddeg"])
            degrees = int(deg_float)
            minutes_f = (deg_float - degrees) * 60
            minutes = int(minutes_f)
            seconds = round((minutes_f - minutes) * 60, 2)
        else:
            degrees = int(groups["deg"])
            minutes = int(groups["min"])
            seconds = float(groups["sec"])

        ns, ew = _parse_quadrant(groups["ns"], groups["ew"])
        if ns not in {"N", "S"} or ew not in {"E", "W"}:
            warnings.append(f"сторона #{index + 1}: некорректный румб — пропущена")
            continue
        placed.append(
            (
                match.start(),
                {
                    "ns": ns,
                    "degrees": degrees,
                    "minutes": minutes,
                    "seconds": seconds,
                    "ew": ew,
                    "distance_ft": distance,
                    "distance_source": _feet_inches_source(chunk, distance),
                    "has_bearing": True,
                },
            )
        )

    placed.sort(key=lambda entry: entry[0])
    # Привязываем party wall только к однозначному курсу внутри THENCE;
    # отметка до румба и после румба принадлежит одному и тому же курсу.
    clauses = list(re.finditer(r"\b(?:RUNNING\s+)?THENCE\b", text, re.IGNORECASE))
    for idx, clause in enumerate(clauses):
        end = clauses[idx + 1].start() if idx + 1 < len(clauses) else len(text)
        content = text[clause.end():end]
        candidates = [seg for pos, seg in placed if clause.end() <= pos < end]
        relative_note = _extract_course_note(content)
        if len(candidates) == 1 and relative_note and relative_note.startswith("PARALLEL WITH "):
            candidates[0]["course_note"] = relative_note
        if re.search(r"\bparty[\s-]+wall\b", content, re.IGNORECASE):
            if len(candidates) == 1:
                candidates[0]["party_wall"] = True
            else:
                warnings.append("PARTY WALL: не удалось однозначно определить сторону — сверьте legal description")
    if re.search(r"\bparty[\s-]+wall\b", text, re.IGNORECASE) and not any(
        seg.get("party_wall") for _, seg in placed
    ) and not any("PARTY WALL" in warning for warning in warnings):
        warnings.append("PARTY WALL: не удалось однозначно определить сторону — сверьте legal description")
    segs = [seg for _, seg in placed]
    if orphans:
        hints = {}
        for pos, seg, ns_hint, ew_hint in orphans:
            position = next(i for i, (_, s) in enumerate(placed) if s is seg)
            hints[position] = (ns_hint, ew_hint)
        _solve_orphan_bearing(segs, hints)
        for pos, seg, _, _ in orphans:
            if not seg.get("has_bearing", True):
                continue
            warnings.append("сторона без начала курса: румб вычислен по замыканию — сверьте с документом")
    return segs, warnings


def _street_mentions(text: str) -> list[tuple[int, str]]:
    """Все упоминания улиц в тексте: [(позиция, «Main Street»), …]."""
    mentions: list[tuple[int, str]] = []
    for match in _STREET_RE.finditer(text):
        name = _clean_street_candidate(match.group("name"))
        if name:
            mentions.append((match.start(), name))
    return mentions


def _title_case_if_lower(text: str) -> str:
    return text.title() if text.islower() else text


_SIZE_WORDS = {
    "north", "south", "east", "west", "old", "new", "big", "little", "upper",
    "lower", "great", "grand",
}
_NUMBER_WORDS = {
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
    "eighty", "ninety", "hundred", "first", "second", "third", "fourth", "fifth",
    "sixth", "seventh", "eighth", "ninth", "tenth",
}


def _clean_street_candidate(candidate: str) -> str | None:
    """
    Приводит фразу вроде «the South side of Ranch Road 620» к «Ranch Road 620»:
    срезает служебные слова/направление, сохраняет номер в конце.
    """
    text = re.sub(r"\s+", " ", candidate).strip(" ,;:-.")
    if not text:
        return None
    words = text.split()
    # Срезаем «the North side of», «East line of», «Southerly line of» с начала.
    while words:
        head = words[0].lower()
        if head in {"the", "of", "a", "an", "with", "by", "intersection", "corner", "formed"} or head in _DIRECTION_WORDS or head in {
            "side", "line", "lines", "property", "said", "fronting", "along",
        }:
            words.pop(0)
        else:
            break
    # Срезаем хвост из служебных слов («... Street, and being»).
    while words and words[-1].lower().strip(".,") in {
        "and", "being", "thereof", "of", "the", "same", "more", "less",
    }:
        words.pop()

    keep: list[str] = []
    for index, word in enumerate(words):
        cleaned = word.strip(".,;:")
        if not cleaned:
            continue
        keep.append(cleaned)
        if index == len(words) - 1:
            break
        # После названия улицы идёт номер («Ranch Road 620») — забираем его.
        if re.fullmatch(_STREET_SUFFIX, cleaned, re.IGNORECASE):
            rest = [w.strip(".,;:") for w in words[index + 1 :]]
            if rest and re.fullmatch(r"\d{1,4}[A-Za-z]?", rest[0]):
                keep.append(rest[0])
            elif rest and rest[0].lower() in _NUMBER_WORDS:
                keep.append(rest[0])
            break
    if not keep:
        return None
    return _title_case_if_lower(" ".join(keep))


_DIRECTION_WORDS = {
    "north", "south", "east", "west", "northeast", "northwest", "southeast",
    "southwest", "n", "s", "e", "w", "ne", "nw", "se", "sw",
    "northerly", "southerly", "easterly", "westerly",
    "northeasterly", "northwesterly", "southeasterly", "southwesterly",
}

#: «fronting the South side of …», «along the North line of …», «fronts on …»
_FRONT_RE = re.compile(
    r"(?:fronting|fronts?|facing|faces|abuts?|abutting)\s+"
    r"(?:(?:the|a|an)\s+)?(?:(?:[A-Za-z]+ly|[A-Za-z]+)\s+)?"
    r"(?:side|line|lines|right[- ]of[- ]way)?\s*"
    r"(?:of|on|to)?\s*"
    r"(?P<block>[^.;:]{0,80}?(?:%s|%s)[^.;:]{0,20})"
    % (r"(?<![A-Za-z])" + _STREET_SUFFIX, r"\b\d{1,4}\b"),
    re.IGNORECASE,
)


def _street_from_block(block: str) -> str | None:
    """
    Достаёт название улицы из фразы. Номер маршрута, стоящий сразу после
    типа улицы («Ranch Road 620», «Highway 71»), приклеивается к названию.
    """
    mention = _STREET_RE.search(block)
    if not mention:
        return _clean_street_candidate(block)
    name = _clean_street_candidate(mention.group("name"))
    if not name:
        return None
    tail = re.match(r"\s*#?\s*(\d{1,4}[A-Za-z]?)\b", block[mention.end() :])
    if tail:
        return f"{name} {tail.group(1)}"
    return name


def _front_direction(prefix: str) -> str | None:
    """«fronts on the South side of» -> 'N' (направление наружу к улице)."""
    match = re.search(
        r"\b(?:the\s+)?([A-Za-z]+)\s+(?:side|line|lines|right[- ]of[- ]way)\b",
        prefix,
        re.IGNORECASE,
    )
    if not match:
        return None
    word = match.group(1).lower()
    mapping = {
        "north": "S",
        "northerly": "S",
        "south": "N",
        "southerly": "N",
        "east": "W",
        "easterly": "W",
        "west": "E",
        "westerly": "E",
        "northwest": "SE",
        "northwesterly": "SE",
        "northeast": "SW",
        "northeasterly": "SW",
        "southwest": "NE",
        "southwesterly": "NE",
        "southeast": "NW",
        "southeasterly": "NW",
    }
    return mapping.get(word)


def _extract_nyc_metadata(
    full_text: str,
    lot_body: str,
    main_street: str,
    cross_street: str | None,
    distance_to_corner: float | None,
    raw_segments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Извлекает Block/Lot/Borough, примечания к улице и индексы примыкающих сторон."""
    meta: dict[str, Any] = {
        "main_street_note": None,
        "tie_note": None,
        "front_segment_index": None,
        "cross_street_side_index": None,
        "block_number": None,
        "lot_number": None,
        "borough_or_city": None,
    }
    blk = re.search(r"\bBlock\s*[#:]?\s*(\d+[A-Za-z-]*)\b", full_text, re.IGNORECASE)
    if blk:
        meta["block_number"] = blk.group(1)
    lot = re.search(r"\bLot\s*[#:]?\s*(\d+[A-Za-z-]*)\b", full_text, re.IGNORECASE)
    if lot:
        meta["lot_number"] = lot.group(1)
    boro = re.search(
        r"\bBorough\s+(?:and\s+County\s+)?of\s+"
        r"(Staten\s+Island|Queens|Brooklyn|Manhattan|Bronx|The\s+Bronx)\b",
        full_text,
        re.IGNORECASE,
    )
    if boro:
        meta["borough_or_city"] = f"{boro.group(1).strip()}, NY"

    if main_street:
        # Одна вложенная пара скобок допускается: «(SIXTY (60) FEET WIDE)».
        note_re = re.compile(
            re.escape(main_street) + r"\s*(\((?:[^()]|\([^()]*\)){3,80}\))",
            re.IGNORECASE,
        )
        nm = note_re.search(full_text)
        if nm:
            meta["main_street_note"] = nm.group(1).strip().upper()

    is_corner = distance_to_corner is not None and distance_to_corner <= 1e-6
    clauses = re.split(r"\b(?:RUNNING\s+)?THENCE\b", lot_body, flags=re.IGNORECASE)[1:]
    if len(clauses) == len(raw_segments):
        for idx, clause in enumerate(clauses):
            if (
                main_street
                and re.search(
                    r"\balong\b[^.;]{0,50}?" + re.escape(main_street),
                    clause,
                    re.IGNORECASE,
                )
                and meta["front_segment_index"] is None
            ):
                meta["front_segment_index"] = idx
            if (
                is_corner
                and cross_street
                and re.search(
                    r"\balong\b[^.;]{0,50}?" + re.escape(cross_street),
                    clause,
                    re.IGNORECASE,
                )
                and meta["cross_street_side_index"] is None
            ):
                meta["cross_street_side_index"] = idx

    return meta


def _extract_streets(
    text: str,
    *,
    preamble: str = "",
) -> tuple[
    str,
    str | None,
    float | None,
    "Literal['N','S','E','W'] | None",
    str | None,
    list[str],
]:
    """Возвращает (main_street, cross_street, distance_to_corner, front_side, tie_note, warnings)."""
    warnings: list[str] = []
    main_street = ""
    cross_street: str | None = None
    distance_to_corner: float | None = None
    front_side: str | None = None
    tie_note: str | None = None
    body = text[len(preamble) :] if preamble and text.startswith(preamble) else text

    # 0. Угловой участок NYC: «BEGINNING at the corner formed by the intersection of
    #    the northerly side of Borden Avenue ... with the easterly side of 63rd Street».
    corner_pob = re.search(
        r"\bBEGINNING\s+at\s+(?:a\s+point\s+at\s+|the\s+)?corner\s+formed\s+by\s+"
        r"the\s+intersection\s+of\s+(?P<first>[^;]+?)\s+(?:with|and)\s+(?P<second>[^;:]+)",
        body,
        re.IGNORECASE,
    )
    if corner_pob:
        s1 = _street_from_block(corner_pob.group("first"))
        s2 = _street_from_block(corner_pob.group("second"))
        if s1:
            main_street = s1
            front_side = _front_direction(corner_pob.group("first"))
        if s2 and s2.lower() != main_street.lower():
            cross_street = s2
        distance_to_corner = 0.0

    # 1. Явная фраза «fronting / fronts on …» (сначала в теле участка, затем во всём тексте).
    if not main_street:
        fronting = _FRONT_RE.search(body) or _FRONT_RE.search(text)
        if fronting:
            src = body if fronting.string is body else text
            block = fronting.group("block")
            prefix = src[fronting.start() : fronting.start("block")] + block
            front_side = _front_direction(prefix)
            main_street = _street_from_block(block) or ""

    # 2. Конец привязки COMMENCING: «... to (a point on) the northwesterly side of Dartmouth Loop ...,
    #    the POINT OR PLACE OF BEGINNING».
    if not main_street and preamble:
        to_pob_street = re.search(
            r"\bto\s+(?:a\s+point\s+on\s+)?(?P<prefix>(?:the\s+)?[A-Za-z]+\s+"
            r"(?:side|line|right[- ]of[- ]way)\s+of\s+)(?P<block>[^,;:]{0,80})",
            preamble,
            re.IGNORECASE,
        )
        if to_pob_street:
            front_side = _front_direction(to_pob_street.group("prefix"))
            main_street = _street_from_block(to_pob_street.group("block")) or ""

    # 3. «BEGINNING at a point on the northwesterly side of Dartmouth Loop …»
    if not main_street:
        pob_on = re.search(
            r"\bBEGINNING\s+at\s+a\s+point\s+on\s+(?P<prefix>(?:the\s+)?[A-Za-z]+\s+"
            r"(?:side|line|right[- ]of[- ]way)\s+of\s+)(?P<block>[^,;:]{0,80})",
            text,
            re.IGNORECASE,
        )
        if pob_on:
            front_side = _front_direction(pob_on.group("prefix"))
            main_street = _street_from_block(pob_on.group("block")) or ""

    # 4. В теле участка: «along (the ... side of) <Street>».
    if not main_street:
        along_body = re.search(
            r"\balong\s+(?P<prefix>(?:(?:the\s+)?(?:[A-Za-z]+\s+)?(?:side|line|right[- ]of[- ]way)\s+of\s+)?)"
            r"(?P<block>[^,;:]{0,80})",
            body,
            re.IGNORECASE,
        )
        if along_body:
            cand = _street_from_block(along_body.group("block"))
            if cand:
                front_side = front_side or _front_direction(along_body.group("prefix"))
                main_street = cand

    # 5. Общий случай: «... North line of Main Street» / первое упоминание улицы (сначала в body).
    if not main_street:
        side_of = re.search(
            r"(?:side|line|lines|right[- ]of[- ]way)\s+(?:of|at)\s+(?:the\s+)?(?P<block>[^.;:]{0,80})",
            body,
            re.IGNORECASE,
        ) or re.search(
            r"(?:side|line|lines|right[- ]of[- ]way)\s+(?:of|at)\s+(?:the\s+)?(?P<block>[^.;:]{0,80})",
            text,
            re.IGNORECASE,
        )
        if side_of:
            main_street = _street_from_block(side_of.group("block")) or ""
    if not main_street:
        mentions = _street_mentions(body) or _street_mentions(text)
        if mentions:
            main_street = mentions[0][1]

    # 6. Пересекаемая улица: «... feet East of the East line of Oak Avenue» или угол из COMMENCING.
    _DIR_WORDS = (
        r"(?:Northeasterly|Northwesterly|Southeasterly|Southwesterly|"
        r"Northeast|Northwest|Southeast|Southwest|"
        r"Northerly|Southerly|Easterly|Westerly|"
        r"Northward|Southward|Eastward|Westward|"
        r"East|West|North|South)"
    )
    if not cross_street:
        cross_patterns = [
            r"(?:feet|ft|')\s*" + _DIR_WORDS + r"?\s*"
            r"(?:of|from)\s+the\s+(?:[A-Za-z]+\s+){0,2}?"
            r"(?:line|side|right[- ]of[- ]way|centerline|corner)\s+of\s+(?P<block>[^.;:]{0,80})",
            r"\bintersection\s+(?:of|formed\s+by)\s+(?:the\s+(?:[A-Za-z]+\s+){0,2}?(?:side|line|right[- ]of[- ]way)\s+of\s+)?(?P<block>[^.;:]{0,80})",
            r"\bintersection\s+(?:of|formed\s+by)\s+[^.;:]{1,95}?\b(?:with|and)\s+"
            r"(?:the\s+(?:[A-Za-z]+\s+){0,2}?(?:side|line|right[- ]of[- ]way)\s+of\s+)?(?P<block>[^.;:,]{1,80})",
            r"(?:line|side|right[- ]of[- ]way)\s+of\s+(?P<block>[^.;:]{0,80})",
        ]
        for pattern in cross_patterns:
            for match in re.finditer(pattern, text, re.IGNORECASE):
                candidate = _street_from_block(match.group("block"))
                if candidate and candidate.lower() != main_street.lower():
                    cross_street = candidate
                    break
            if cross_street:
                break

    # 7. Расстояние до угла: обычное («150.00 feet East of ...»), без «feet» («a distance of 317.74 from ...») или COMMENCING.
    if distance_to_corner is None:
        distance_match = re.search(
            r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?:feet|ft|')"
            r"(?:\s*(?:-\s*|and\s+)?(?P<inch>(?:\d+(?:\.\d+)?(?:[\s-]+\d+\s*/\s*\d+)?|\d+\s*/\s*\d+))\s*(?:inches|inch|in|\"))?\s*"
            # «U.S. Standard (75.00 feet Deed)» между числом и направлением
            r"(?:\s*U\.?\s*S\.?\s*(?:Standard|Survey)\.?)?"
            r"(?:\s*\([^()]{0,40}\))?"
            r"(?:\s*(?:feet|ft|')\s*(?:Deed\)?)?)?\s*"
            + _DIR_WORDS
            + r"?\s*(?:of|from)\s+the\s+",
            text,
            re.IGNORECASE,
        )
        if distance_match is None:
            distance_match = _DISTANT_OF_STREET_RE.search(text)
        if distance_match is None:
            intro_part = re.split(
                r"\b(?:RUNNING\s+)?THENCE\b", body, maxsplit=1, flags=re.IGNORECASE
            )[0]
            distance_match = re.search(
                r"\bdistance\s+of\s+(?P<num>\d[\d,]*(?:\.\d+)?)"
                r"(?:\s*(?:feet|ft|'))?\s*(?:" + _DIR_WORDS + r"\s+)?(?:from|of)\s+(?:the\s+)?(?:intersection|corner)\b",
                f"{preamble} {intro_part}".strip(),
                re.IGNORECASE,
            )
        if distance_match:
            feet_val = float(distance_match.group("num").replace(",", ""))
            inch_raw = distance_match.groupdict().get("inch")
            feet_inches = _FEET_INCHES_STR_RE.match(text, distance_match.start()) if inch_raw else None
            if feet_inches and not any(feet_inches.group(name) and int(feet_inches.group(name)) == 0
                                       for name in ("fden", "pden")):
                distance_to_corner = _feet_inches_match_to_ft(feet_inches)
            else:
                distance_to_corner = feet_val
        elif preamble:
            tie_dists = list(_DISTANCE_RE.finditer(preamble))
            if tie_dists:
                # Берём длину последнего курса, а не ширину улицы после него.
                tie_bearings = _bearing_matches(preamble)
                last_tie = (_distance_after(preamble[tie_bearings[-1].end():])
                            if tie_bearings else None)
                if last_tie is None:
                    last_tie = _distance_after(preamble[tie_dists[-1].start():])
                distance_to_corner = last_tie
                deed_vs_tm = re.search(
                    r"(\d[\d,]*(?:\.\d+)?)\s*(?:feet|ft|')\s*\(\s*DEED\s*\)"
                    r"[^.;]{0,30}?(\d[\d,]*(?:\.\d+)?)\s*(?:feet|ft|')?\s*\(\s*T\.?M\.?\s*\)",
                    preamble,
                    re.IGNORECASE,
                )
                if deed_vs_tm:
                    distance_to_corner = float(deed_vs_tm.group(1).replace(",", ""))
                    tie_note = f"{distance_to_corner:.2f}' (DEED) / {float(deed_vs_tm.group(2).replace(',', '')):.2f}' (T.M.)"

    if not main_street:
        warnings.append("фасадная улица не распознана — подпись улицы не будет нанесена")
    if cross_street and distance_to_corner is None:
        warnings.append("пересекаемая улица найдена, но расстояние до угла не распознано")
    if main_street and distance_to_corner is None and not re.search(
        r"corner\s+formed|intersection\s+of", body, re.IGNORECASE
    ):
        # Без расстояния точка начала молча ставится к углу улицы — это надо сказать вслух.
        warnings.append(
            "расстояние от угла до точки начала не найдено — участок построен от угла улицы; "
            "сверьте с документом"
        )
    return main_street, cross_street, distance_to_corner, front_side, tie_note, warnings


def _extract_pob_tie_hint(
    *,
    preamble: str,
    lot_body: str,
    distance_to_corner: float | None,
) -> tuple[str | None, Segment | None]:
    """
    Извлекает из преамбулы / первого абзаца до первого THENCE:
      * словесное направление от перекрёстка к POB ('easterly', 'West', 'northeasterly', ...);
      * явный румб последнего звена COMMENCING к POB (если указан в градусах).
    """
    if distance_to_corner is None or distance_to_corner <= 1e-6:
        return None, None

    explicit_seg: Segment | None = None
    if preamble:
        prem_segs, _ = _segments_from_regex(preamble)
        if prem_segs:
            last_raw = prem_segs[-1]
            if last_raw.get("has_bearing", True) and abs(
                float(last_raw.get("distance_ft", 0.0)) - float(distance_to_corner)
            ) <= max(1.0, 0.02 * float(distance_to_corner)):
                try:
                    explicit_seg = Segment.model_validate(last_raw)
                except Exception:  # noqa: BLE001
                    explicit_seg = None

    lot_intro = re.split(
        r"\b(?:RUNNING\s+)?THENCE\b", lot_body, maxsplit=1, flags=re.IGNORECASE
    )[0]
    header_text = f"{preamble} {lot_intro}".strip()

    dir_re_after_dist = re.compile(
        r"(?:\d[\d,]*(?:\.\d+)?\s*(?:feet|ft|')"
        r"(?:\s*\d+(?:\.\d+)?\s*(?:inches|inch|in|\"))?\s*"
        r"(?:\([^)]*\)\s*)?"
        r"(?P<dir>northeasterly|northwesterly|southeasterly|southwesterly|"
        r"northeast|northwest|southeast|southwest|"
        r"northerly|southerly|easterly|westerly|"
        r"northward|southward|eastward|westward|"
        r"north|south|east|west)\s+"
        r"(?:along\s+[^,;]{1,60}?\s+)?(?:of|from)\b"
        r"|\d[\d,]*(?:\.\d+)?\s*(?:\([^)]*\)\s*)?"
        r"(?P<dir2>northeasterly|northwesterly|southeasterly|southwesterly|"
        r"northeast|northwest|southeast|southwest|"
        r"northerly|southerly|easterly|westerly|"
        r"northward|southward|eastward|westward|"
        r"north|south|east|west)\s+"
        r"(?:along\s+[^,;]{1,60}?\s+)?(?:of|from)\s+the\b)",
        re.IGNORECASE,
    )
    dir_re_before_dist = re.compile(
        r"\b(?P<dir>northeasterly|northwesterly|southeasterly|southwesterly|"
        r"northerly|southerly|easterly|westerly)\s+"
        r"(?:along\s+[^,;]{1,60}?\s+)?"
        r"(?:a\s+distance\s+of\s+|distant\s+)?"
        r"\d[\d,]*(?:\.\d+)?\s*(?:feet|ft|')\s+(?:of|from)\b",
        re.IGNORECASE,
    )
    m = dir_re_after_dist.search(header_text) or dir_re_before_dist.search(header_text)
    pob_dir = (m.group("dir") or m.groupdict().get("dir2") or "").upper() or None if m else None
    return pob_dir, explicit_seg


def parse_with_regex(
    text: str,
    *,
    auto_repair_typos: bool = True,
) -> tuple[LegalDescription, list[str]]:
    """
    Локальный разбор без LLM. Возвращает (модель, список предупреждений).
    Поддерживает:
      * классические румбы DMS / десятичные градусы;
      * футы с дюймами («13 feet 8 inches»);
      * отсечение многозвенной привязки «COMMENCING AT … TO POB»;
      * относительные курсы Нью-Йорка («PARALLEL WITH …», «AT RIGHT ANGLES TO …»,
        «interior angle of 93°33'29.5"») без компасных румбов.
    """
    normalized = _normalize_legal_text(text)
    normalized, spelled_notes = _spell_numbers_before_feet(normalized)
    # OCR пишет составные румбы через пробел («north westerly»): иначе не находится угол улицы.
    normalized = re.sub(r"\b(north|south)\s+(east|west)erly\b", r"\1\2erly", normalized, flags=re.IGNORECASE)
    preamble, lot_body = _split_preamble_and_body(normalized)
    raw_segments, warnings = _segments_from_regex(lot_body, recover_orphans=True)
    warnings.extend(spelled_notes)
    if not raw_segments:
        raise LegalDescriptionError(
            "локальный парсер не нашёл сторон участка: "
            + ("; ".join(warnings) or "текст не распознан")
        )
    (
        main_street,
        cross_street,
        distance_to_corner,
        front_side,
        tie_note,
        street_warnings,
    ) = _extract_streets(normalized, preamble=preamble)
    warnings.extend(street_warnings)

    meta = _extract_nyc_metadata(
        normalized,
        lot_body,
        main_street,
        cross_street,
        distance_to_corner,
        raw_segments,
    )
    if tie_note and not meta.get("tie_note"):
        meta["tie_note"] = tie_note

    pob_dir, explicit_tie = _extract_pob_tie_hint(
        preamble=preamble,
        lot_body=lot_body,
        distance_to_corner=distance_to_corner,
    )
    validated_segs = [Segment.model_validate(s) for s in raw_segments]
    validated_segs, _, typo_notes = _detect_and_repair_obvious_typos(
        validated_segs,
        front_segment_index=meta["front_segment_index"],
        cross_street_side_index=meta["cross_street_side_index"],
        from_vision=False,
        auto_apply=auto_repair_typos,
    )
    warnings.extend(typo_notes)
    corner_tie = infer_corner_to_pob_bearing(
        validated_segs,
        distance_to_corner_ft=distance_to_corner,
        front_segment_index=meta["front_segment_index"],
        front_side=front_side,
        pob_direction=pob_dir,
        explicit_tie_segment=explicit_tie,
    )

    note_now = meta.get("main_street_note")
    width_text = street_names.find_width_text(normalized, main_street, stop=cross_street)
    if width_text and not street_names.has_width(note_now):
        meta["main_street_note"] = f"{width_text} {note_now}" if note_now else width_text
    former_name = (
        meta.get("main_street_former")
        or street_names.find_former_name(normalized, main_street)
        or street_names.split_former_name(meta.get("main_street_note") or "")[1]
    )

    try:
        model = LegalDescription.model_validate(
            {
                "main_street": main_street,
                "main_street_note": meta["main_street_note"],
                "main_street_former": former_name,
                "cross_street": cross_street,
                "cross_street_former": street_names.find_former_name(normalized, cross_street),
                "street_aliases": [f"{cur} = {old}" for cur, old in street_names.street_aliases(normalized)],
                "distance_to_corner_ft": distance_to_corner,
                "distance_to_corner_source": _corner_feet_inches_source(preamble, lot_body, distance_to_corner),
                "corner_to_pob_bearing": corner_tie,
                "pob_direction": pob_dir,
                "tie_note": meta["tie_note"],
                "front_side": front_side,
                "front_segment_index": meta["front_segment_index"],
                "cross_street_side_index": meta["cross_street_side_index"],
                "block_number": meta["block_number"],
                "lot_number": meta["lot_number"],
                "borough_or_city": meta["borough_or_city"],
                "segments": validated_segs,
            }
        )
    except Exception as exc:  # noqa: BLE001
        raise LegalDescriptionError(
            f"локальный парсер вернул некорректные данные: {exc}"
        ) from exc
    model, tie_note = align_corner_tie_to_street(model)
    if tie_note:
        warnings.append(tie_note)
    return model, warnings


# ---------------------------------------------------------------------------
# Эталонные реальные примеры NYC Title Survey (для кнопки «Пример» и тестов)
# ---------------------------------------------------------------------------

ASPENWALL_SAMPLES: dict[str, str] = {
    "Aspenwall St — 420' (Основной участок)": (
        "ALL that certain plot, piece or parcel of land, situate, lying and being "
        "in the Borough and County of Queens, City and State of New York, "
        "known as Block 5012 Lot 28:\n"
        "BEGINNING at a point on the southerly side of Aspenwall Street, distant 420.00 feet "
        "easterly from the corner formed by the intersection of the southerly side of "
        "Aspenwall Street with the easterly side of 149th Street;\n"
        "RUNNING THENCE S 14°39'40\" E, 100.00 feet;\n"
        "THENCE N 75°20'20\" E, 55.00 feet;\n"
        "THENCE N 14°39'40\" W, 100.00 feet to the southerly side of Aspenwall Street;\n"
        "THENCE S 75°20'20\" W along the southerly side of Aspenwall Street, 55.00 feet "
        "to the point or place of BEGINNING."
    ),
    "Aspenwall St — 365' (Сосед слева)": (
        "ALL that certain plot, piece or parcel of land, situate, lying and being "
        "in the Borough and County of Queens, City and State of New York, "
        "known as Block 5012 Lot 26:\n"
        "BEGINNING at a point on the southerly side of Aspenwall Street, distant 365.00 feet "
        "easterly from the corner formed by the intersection of the southerly side of "
        "Aspenwall Street with the easterly side of 149th Street;\n"
        "RUNNING THENCE S 14°39'40\" E, 100.00 feet;\n"
        "THENCE N 75°20'20\" E, 55.00 feet;\n"
        "THENCE N 14°39'40\" W, 100.00 feet to the southerly side of Aspenwall Street;\n"
        "THENCE S 75°20'20\" W along the southerly side of Aspenwall Street, 55.00 feet "
        "to the point or place of BEGINNING."
    ),
    "Aspenwall St — 475' (Сосед справа)": (
        "ALL that certain plot, piece or parcel of land, situate, lying and being "
        "in the Borough and County of Queens, City and State of New York, "
        "known as Block 5012 Lot 30:\n"
        "BEGINNING at a point on the southerly side of Aspenwall Street, distant 475.00 feet "
        "easterly from the corner formed by the intersection of the southerly side of "
        "Aspenwall Street with the easterly side of 149th Street;\n"
        "RUNNING THENCE S 14°39'40\" E, 100.00 feet;\n"
        "THENCE N 75°20'20\" E, 55.00 feet;\n"
        "THENCE N 14°39'40\" W, 100.00 feet to the southerly side of Aspenwall Street;\n"
        "THENCE S 75°20'20\" W along the southerly side of Aspenwall Street, 55.00 feet "
        "to the point or place of BEGINNING."
    ),
}

NYC_SAMPLES: dict[str, str] = {
    "147 Dartmouth Loop (Staten Island)": (
        "ALL that certain plot, piece or parcel of land, situate, lying and being "
        "in the Borough of Staten Island, County of Richmond, City and State of New York, "
        "known as Block 3960 Lot 129:\n"
        "COMMENCING at the corner formed by the intersection of the northeasterly side of "
        "Mill Road (80' adopted) with the northwesterly side of New Dorp Lane; "
        "THENCE N 34°55'50\" E along Mill Road 510.52 feet; "
        "THENCE N 55°04'10\" W 433.78 feet; "
        "THENCE S 33°58'44\" W 208.02 feet (DEED) / 208.22 feet (T.M.) to a point on the "
        "northwesterly side of Dartmouth Loop (38' wide roadway easement), the POINT OR PLACE OF BEGINNING;\n"
        "RUNNING THENCE S 33°58'44\" W along Dartmouth Loop, 14.00 feet;\n"
        "THENCE N 56°01'16\" W part of the distance through a party wall, 125.00 feet;\n"
        "THENCE N 33°58'44\" E, 14.00 feet;\n"
        "THENCE S 56°01'16\" E part of the distance through a party wall, 125.00 feet "
        "to the northwesterly side of Dartmouth Loop, the POINT OR PLACE OF BEGINNING."
    ),
    "283 Jamie Lane (Staten Island)": (
        "ALL that certain plot, piece or parcel of land, situate, lying and being "
        "in the Borough of Staten Island, County of Richmond, City and State of New York, "
        "known as Block 5744 Lot 112:\n"
        "COMMENCING at the monumented intersection of Kenilworth Avenue and Arthur Kill Road (80' adopted); "
        "THENCE S 73°57'40\" W 101.42 feet; "
        "THENCE S 09°22'42\" E 17.49 feet; "
        "THENCE S 04°43'12\" W 1,542.23 feet to the westerly side of Jamie Lane "
        "(Not Mapped on Final City Plan), the POINT OR PLACE OF BEGINNING;\n"
        "RUNNING THENCE S 07°13'39\" E along Jamie Lane, 13 feet 8 inches;\n"
        "THENCE S 82°46'21\" W, 25 feet 10 inches;\n"
        "THENCE N 07°13'39\" W, 13 feet 8 inches;\n"
        "THENCE N 82°46'21\" E, 25 feet 10 inches to the POINT OR PLACE OF BEGINNING."
    ),
    "63-01 Borden Ave (Queens — без румбов)": (
        "ALL that certain plot, piece or parcel of land, situate, lying and being "
        "in the Borough and County of Queens, City and State of New York, "
        "known as Block 2366 Lot 59:\n"
        "BEGINNING at the corner formed by the intersection of the northerly side of "
        "Borden Avenue (Queens Midtown Expressway) with the easterly side of 63rd Street (60' wide);\n"
        "RUNNING THENCE northerly along the easterly side of 63rd Street, 90.17 feet, "
        "forming an interior angle of 93°33'29.5\" with the northerly side of Borden Avenue;\n"
        "THENCE easterly parallel with Borden Avenue (Queens Midtown Expressway), 26.32 feet;\n"
        "THENCE southerly at right angles to Borden Avenue (Queens Midtown Expressway), 90.00 feet;\n"
        "THENCE westerly along the northerly side of Borden Avenue, 20.72 feet "
        "to the corner, the point or place of BEGINNING."
    ),
}


# ---------------------------------------------------------------------------
# Публичный API
# ---------------------------------------------------------------------------


@dataclass
class TypoSuspicion:
    """Кандидат на опечатку или сомнительное место контура, требующее проверки ИИ с фокусом или решения человека."""

    segment_index: int  # 1-based (#1..#N), либо 0 для замечания по всему участку
    kind: str  # "quadrant_flip" | "angle_digit" | "length_digit" | "llm_anomaly"
    original_value: str
    suggested_value: str
    digit_pair: str
    is_lookalike: bool
    closure_before_ft: float
    closure_after_ft: float
    reason_ru: str
    repaired_segments: list[Segment] | None = None
    repaired_data: LegalDescription | None = None
    unanimous_llm_passes: int = 0

    def can_auto_apply(self, *, ask_on_doubt: bool) -> bool:
        """
        Разрешена ли самостоятельная правка:
          * НИКОГДА, если включено «Спрашивать при сомнении» (ask_on_doubt=True);
          * НИКОГДА, если 2+ независимых прохода LLM единогласно прочитали original_value;
          * НИКОГДА для визуально непохожих цифр (например 54 -> 56, пара 4->6: is_lookalike=False).
        """
        return (
            (not ask_on_doubt)
            and self.is_lookalike
            and self.unanimous_llm_passes < 2
            and (self.repaired_data is not None or self.repaired_segments is not None)
        )

    def short_summary(self) -> str:
        seg_lbl = f"Сторона #{self.segment_index}" if self.segment_index > 0 else "Контур участка"
        if self.suggested_value and self.suggested_value != self.original_value:
            consensus_tag = (
                f" [подтверждено {self.unanimous_llm_passes}/{self.unanimous_llm_passes} проходами ИИ]"
                if self.unanimous_llm_passes >= 2
                else ""
            )
            return (
                f"{seg_lbl}: в документе прочитано «{self.original_value}»{consensus_tag}, "
                f"а для замыкания контура требовалось бы «{self.suggested_value}» "
                f"(невязка {self.closure_before_ft:.3f}' → {self.closure_after_ft:.3f}')"
            )
        return f"{seg_lbl}: {self.reason_ru}"


@dataclass
class ParseOutcome:
    """Результат разбора + метаданные для GUI/логов."""

    data: LegalDescription
    source: str
    warnings: list[str] = field(default_factory=list)
    usage: TokenUsage | None = None
    provider: str = ""
    provider_label: str = ""
    model: str = ""
    llm_mode: str = ""
    typo_suspicions: list[TypoSuspicion] = field(default_factory=list)
    prepared_text: str = ""
    prepared_images: list[str] = field(default_factory=list)
    base_warnings: list[str] = field(default_factory=list)
    #: Итог проверки описания (description_check.DescriptionCheck) для выбранного результата.
    check: Any = None


@dataclass
class _LocalAttempt:
    """Локальный разбор текста с его проверкой (бесплатно, без ИИ)."""

    model: LegalDescription
    warnings: list[str]
    check: Any


def _try_local_parse(text: str, auto_repair_typos: bool) -> _LocalAttempt | None:
    from description_check import check_description  # noqa: PLC0415

    try:
        model, warns = parse_with_regex(text, auto_repair_typos=auto_repair_typos)
    except Exception:  # noqa: BLE001 — локальный разбор не должен ронять путь ИИ
        return None
    return _LocalAttempt(model=model, warnings=list(warns), check=check_description(model, text))


def _flip_segment_direction(seg: Segment) -> Segment:
    ns_flipped: Literal["N", "S"] = "S" if seg.ns == "N" else "N"
    ew_flipped: Literal["E", "W"] = "W" if seg.ew == "E" else "E"
    return Segment(
        ns=ns_flipped,
        degrees=seg.degrees,
        minutes=seg.minutes,
        seconds=seg.seconds,
        ew=ew_flipped,
        distance_ft=seg.distance_ft,
        distance_source=seg.distance_source,
        has_bearing=seg.has_bearing,
        course_note=seg.course_note,
        interior_angle=seg.interior_angle,
        party_wall=seg.party_wall,
    )


def _proper_edge_intersect(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> bool:
    def ccw_turn(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float]) -> float:
        return (p2[0] - p1[0]) * (p3[1] - p1[1]) - (p2[1] - p1[1]) * (p3[0] - p1[0])

    d1 = ccw_turn(a1, a2, b1)
    d2 = ccw_turn(a1, a2, b2)
    d3 = ccw_turn(b1, b2, a1)
    d4 = ccw_turn(b1, b2, a2)
    return (d1 * d2 < -1e-6) and (d3 * d4 < -1e-6)


def _trace_closure_and_validity(segments: Sequence[Segment]) -> tuple[float, bool]:
    x, y = 0.0, 0.0
    pts: list[tuple[float, float]] = [(0.0, 0.0)]
    for seg in segments:
        dx, dy = seg.vector
        x += dx
        y += dy
        pts.append((x, y))
    err = math.hypot(x, y)
    verts = pts[:-1]
    n = len(verts)
    area2 = 0.0
    for i in range(n):
        x1, y1 = verts[i]
        x2, y2 = verts[(i + 1) % n]
        area2 += x1 * y2 - x2 * y1
    if abs(area2) < 2.0:
        return err, False
    for i in range(n):
        a1, a2 = verts[i], verts[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            b1, b2 = verts[j], verts[(j + 1) % n]
            if _proper_edge_intersect(a1, a2, b1, b2):
                return err, False
    return err, True


_LOOKALIKE_DIGIT_PAIRS: set[frozenset[str]] = {
    frozenset(("3", "8")),
    frozenset(("8", "0")),
    frozenset(("1", "7")),
    frozenset(("5", "6")),
    frozenset(("5", "8")),
    frozenset(("0", "6")),
    frozenset(("0", "9")),
    frozenset(("6", "9")),
    frozenset(("1", "4")),
    frozenset(("2", "7")),
    frozenset(("2", "5")),
    frozenset(("3", "5")),
    frozenset(("5", "9")),
    frozenset(("6", "8")),
    frozenset(("8", "9")),
}


def _single_digit_diff(a_str: str, b_str: str) -> tuple[str, str] | None:
    """Возвращает пару отличающихся цифр (old_d, new_d), если строки отличаются ровно в 1 цифре."""
    if len(a_str) != len(b_str):
        return None
    diffs: list[tuple[str, str]] = []
    for ca, cb in zip(a_str, b_str):
        if ca != cb:
            if not (ca.isdigit() and cb.isdigit()):
                return None
            diffs.append((ca, cb))
            if len(diffs) > 1:
                return None
    return diffs[0] if len(diffs) == 1 else None


def _is_lookalike_digit_pair(da: str, db: str) -> bool:
    return frozenset((da, db)) in _LOOKALIKE_DIGIT_PAIRS


def _mutate_segment_bearing(
    seg: Segment,
    *,
    ns: Literal["N", "S"] | None = None,
    degrees: int | None = None,
    minutes: int | None = None,
    seconds: float | None = None,
    ew: Literal["E", "W"] | None = None,
) -> Segment | None:
    d_val = seg.degrees if degrees is None else degrees
    m_val = seg.minutes if minutes is None else minutes
    s_val = seg.seconds if seconds is None else seconds
    if d_val == 90 and (m_val > 0 or s_val > 1e-6):
        return None
    if not (0 <= d_val <= 90 and 0 <= m_val <= 59 and 0.0 <= s_val < 60.0):
        return None
    return Segment(
        ns=seg.ns if ns is None else ns,
        degrees=d_val,
        minutes=m_val,
        seconds=s_val,
        ew=seg.ew if ew is None else ew,
        distance_ft=seg.distance_ft,
        distance_source=seg.distance_source,
        has_bearing=seg.has_bearing,
        course_note=seg.course_note,
        interior_angle=seg.interior_angle,
        party_wall=seg.party_wall,
    )


def _align_vision_loop_walk_order(
    segments: Sequence[Segment],
    *,
    from_vision: bool = False,
) -> tuple[list[Segment], dict[int, int] | None, list[str]]:
    """
    Чисто топологическая сборка замкнутого обхода на чертеже Survey (Vision):
    НЕ меняет ни одной напечатанной цифры длины/угла и ни одного наклона линии —
    только ориентирует стрелку обхода вдоль той же прямой (180°: N..E <-> S..W)
    и выстраивает стороны голова-к-хвосту.
    """
    segs = list(segments)
    n = len(segs)
    if not from_vision or not (3 <= n <= 8):
        return segs, None, []
    err0, _ = _trace_closure_and_validity(segs)
    if err0 <= 0.5:
        return segs, None, []

    best_err = err0
    best_order: tuple[int, ...] | None = None
    best_flips: tuple[bool, ...] | None = None
    orders: list[tuple[int, ...]] = [tuple(range(n))]
    if n <= 6:
        orders.extend((0, *perm) for perm in itertools.permutations(range(1, n)))

    for order in orders:
        ordered_base = [segs[i] for i in order]
        for flips in itertools.product((False, True), repeat=n):
            if order == tuple(range(n)) and not any(flips):
                continue
            candidate = [
                _flip_segment_direction(s) if fl else s
                for s, fl in zip(ordered_base, flips)
            ]
            err, valid = _trace_closure_and_validity(candidate)
            if valid and err <= 0.05 and err < best_err:
                best_err = err
                best_order = order
                best_flips = flips
        if best_order is not None and best_err <= 0.01:
            break

    if best_order is not None and best_flips is not None:
        repaired_segs = [
            _flip_segment_direction(segs[idx]) if fl else segs[idx]
            for idx, fl in zip(best_order, best_flips)
        ]
        old_to_new = {old_i: new_i for new_i, old_i in enumerate(best_order)}
        return (
            repaired_segs,
            old_to_new,
            [
                f"скорректирован порядок/направление обхода сторон по замыканию контура "
                f"(невязка {err0:.2f} ft → {best_err:.3f} ft)"
            ],
        )
    return segs, None, []


def _scan_single_typo_candidate(
    segments: Sequence[Segment],
    *,
    front_segment_index: int | None = None,
    cross_street_side_index: int | None = None,
    unanimous_llm_passes: int = 0,
) -> TypoSuspicion | None:
    """
    Ищет ровно одного однозначного кандидата на опечатку в квадранте, DMS-угле или длине стороны.
    НЕ мутирует входные сегменты — только возвращает структурированный ``TypoSuspicion``.
    Важно: различает визуально похожие цифры OCR (``is_lookalike=True``: 6↔9, 3↔8, 5↔6, 5↔8…)
    и визуально НЕ похожие замены (``is_lookalike=False``: например ``54 ↔ 56``, т.е. ``4↔6``),
    которые НИКОГДА не должны применяться автоматически!
    """
    segs = list(segments)
    n = len(segs)
    if not (3 <= n <= 10):
        return None

    err0, _ = _trace_closure_and_validity(segs)
    if err0 <= 0.08:
        return None

    protected_street = {
        idx for idx in (front_segment_index, cross_street_side_index) if idx is not None
    }

    def _corner_geometry_score(cand_segs: Sequence[Segment]) -> tuple[int, float]:
        ortho_cnt = 0
        min_sin = 1.0
        cnt = len(cand_segs)
        uvecs: list[tuple[float, float]] = []
        for cs in cand_segs:
            vx, vy = cs.vector
            vlen = math.hypot(vx, vy) or 1.0
            uvecs.append((vx / vlen, vy / vlen))
        for k_i in range(cnt):
            ax, ay = uvecs[k_i]
            bx, by = uvecs[(k_i + 1) % cnt]
            dot_ab = abs(ax * bx + ay * by)
            sin_ab = abs(ax * by - ay * bx)
            if dot_ab <= math.sin(math.radians(0.05)):
                ortho_cnt += 1
            if sin_ab < min_sin:
                min_sin = sin_ab
        return ortho_cnt, round(min_sin, 2)

    # --- 1. Одиночная опечатка квадранта N↔S, E↔W или 180° ---
    quad_candidates: list[tuple[int, float, int, float, int, Segment, str]] = []
    for idx, seg in enumerate(segs):
        ns_flip: Literal["N", "S"] = "S" if seg.ns == "N" else "N"
        ew_flip: Literal["E", "W"] = "W" if seg.ew == "E" else "E"
        variants = [
            (_mutate_segment_bearing(seg, ns=ns_flip), f"{seg.ns}→{ns_flip}"),
            (_mutate_segment_bearing(seg, ew=ew_flip), f"{seg.ew}→{ew_flip}"),
            (_mutate_segment_bearing(seg, ns=ns_flip, ew=ew_flip), f"{seg.ns}→{ns_flip}, {seg.ew}→{ew_flip}"),
        ]
        for mutated, kind_tag in variants:
            if mutated is None or mutated.bearing_label == seg.bearing_label:
                continue
            trial = list(segs)
            trial[idx] = mutated
            err, valid = _trace_closure_and_validity(trial)
            if valid and err <= min(0.08, 0.03 * err0):
                ortho_cnt, min_sin = _corner_geometry_score(trial)
                street_pen = 1 if idx in protected_street else 0
                quad_candidates.append(
                    (-ortho_cnt, -min_sin, street_pen, err, idx, mutated, kind_tag)
                )

    if quad_candidates:
        quad_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        _, _, _, best_err, best_idx, best_seg, kind_tag = quad_candidates[0]
        old_lbl = segs[best_idx].bearing_label
        repaired = list(segs)
        repaired[best_idx] = best_seg
        return TypoSuspicion(
            segment_index=best_idx + 1,
            kind="quadrant_flip",
            original_value=old_lbl,
            suggested_value=best_seg.bearing_label,
            digit_pair=kind_tag,
            is_lookalike=True,
            closure_before_ft=err0,
            closure_after_ft=best_err,
            reason_ru=(
                f"Обнаружена и исправлена очевидная опечатка направления в стороне №{best_idx + 1} "
                f"({kind_tag}): «{old_lbl}» → «{best_seg.bearing_label}» "
                f"(невязка {err0:.2f} ft → {best_err:.3f} ft)"
            ),
            repaired_segments=repaired,
            unanimous_llm_passes=unanimous_llm_passes,
        )

    # --- 2. Одноцифровая разница в угле (градусы / минуты / секунды) одной стороны ---
    dms_candidates: list[tuple[int, int, int, int, float, int, Segment, str, bool]] = []
    for idx, seg in enumerate(segs):
        if not seg.has_bearing:
            continue
        sec_is_int = abs(seg.seconds - round(seg.seconds)) < 1e-4
        orig_sec_int = int(round(seg.seconds))
        orig_code = f"{seg.degrees:02d}{seg.minutes:02d}{orig_sec_int:02d}"

        seen_dms: set[tuple[int, int, float]] = {(seg.degrees, seg.minutes, round(seg.seconds, 4))}
        trial_dms: list[tuple[int, int, float, bool, str]] = []

        # 2a) Сверка ТОЛЬКО по 1 цифре (никаких двухцифровых выдумок!) с параллельными/перпендикулярными сторонами
        for j, other in enumerate(segs):
            if j == idx or not other.has_bearing:
                continue
            ref_list = [(other.degrees, other.minutes, other.seconds)]
            comp_total_sec = 90.0 * 3600.0 - (
                other.degrees * 3600.0 + other.minutes * 60.0 + other.seconds
            )
            if 0.0 <= comp_total_sec <= 90.0 * 3600.0:
                cd = int(comp_total_sec // 3600)
                rem = comp_total_sec - cd * 3600
                cm = int(rem // 60)
                cs = round(rem - cm * 60, 4)
                if cs >= 60.0:
                    cs -= 60.0
                    cm += 1
                if cm >= 60:
                    cm -= 60
                    cd += 1
                ref_list.append((cd, cm, cs))

            for rd, rm, rs in ref_list:
                key = (rd, rm, round(rs, 4))
                if key in seen_dms:
                    continue
                ref_code = f"{rd:02d}{rm:02d}{int(round(rs)):02d}"
                d_one = _single_digit_diff(orig_code, ref_code)
                if d_one is not None:
                    seen_dms.add(key)
                    trial_dms.append((rd, rm, rs, True, f"{d_one[0]}→{d_one[1]}"))

        # 2b) Одиночные замены цифр в градусах, минутах и целых секундах
        deg_str = f"{seg.degrees:02d}"
        for pos in range(2):
            for d_ch in "0123456789":
                if d_ch == deg_str[pos]:
                    continue
                nd = int(deg_str[:pos] + d_ch + deg_str[pos + 1 :])
                if 0 <= nd <= 89:
                    key = (nd, seg.minutes, round(seg.seconds, 4))
                    if key not in seen_dms:
                        seen_dms.add(key)
                        trial_dms.append(
                            (nd, seg.minutes, seg.seconds, False, f"{deg_str[pos]}→{d_ch}")
                        )

        min_str = f"{seg.minutes:02d}"
        for pos in range(2):
            for d_ch in "0123456789":
                if d_ch == min_str[pos]:
                    continue
                nm = int(min_str[:pos] + d_ch + min_str[pos + 1 :])
                if 0 <= nm <= 59:
                    key = (seg.degrees, nm, round(seg.seconds, 4))
                    if key not in seen_dms:
                        seen_dms.add(key)
                        trial_dms.append(
                            (seg.degrees, nm, seg.seconds, False, f"{min_str[pos]}→{d_ch}")
                        )

        if sec_is_int:
            sec_str = f"{orig_sec_int:02d}"
            for pos in range(2):
                for d_ch in "0123456789":
                    if d_ch == sec_str[pos]:
                        continue
                    ns_int = int(sec_str[:pos] + d_ch + sec_str[pos + 1 :])
                    if 0 <= ns_int <= 59:
                        key = (seg.degrees, seg.minutes, float(ns_int))
                        if key not in seen_dms:
                            seen_dms.add(key)
                            trial_dms.append(
                                (
                                    seg.degrees,
                                    seg.minutes,
                                    float(ns_int),
                                    False,
                                    f"{sec_str[pos]}→{d_ch}",
                                )
                            )

        for nd, nm, ns_val, ref_match, pair_desc in trial_dms:
            mutated = _mutate_segment_bearing(seg, degrees=nd, minutes=nm, seconds=ns_val)
            if mutated is None:
                continue
            trial = list(segs)
            trial[idx] = mutated
            err, valid = _trace_closure_and_validity(trial)
            if not valid or err > min(0.06, 0.03 * err0):
                continue
            d_diff = _single_digit_diff(
                f"{seg.degrees:02d}{seg.minutes:02d}{orig_sec_int:02d}",
                f"{nd:02d}{nm:02d}{int(round(ns_val)):02d}",
            )
            if d_diff is None:
                continue
            is_look = _is_lookalike_digit_pair(*d_diff)
            if not (ref_match or is_look):
                continue
            ortho_cnt, _ = _corner_geometry_score(trial)
            street_pen = 1 if idx in protected_street else 0
            dms_candidates.append(
                (
                    -ortho_cnt,
                    0 if is_look else 1,
                    0 if ref_match else 1,
                    street_pen,
                    err,
                    idx,
                    mutated,
                    pair_desc,
                    is_look,
                )
            )

    if dms_candidates:
        dms_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))
        best = dms_candidates[0]
        rivals = [
            c
            for c in dms_candidates[1:]
            if c[5] != best[5]
            and c[:4] == best[:4]
            and abs(c[4] - best[4]) < 0.01
        ]
        if not rivals:
            _, _, _, _, best_err, best_idx, best_seg, pair_desc, is_look = best
            old_lbl = segs[best_idx].bearing_label
            repaired = list(segs)
            repaired[best_idx] = best_seg
            return TypoSuspicion(
                segment_index=best_idx + 1,
                kind="angle_digit",
                original_value=old_lbl,
                suggested_value=best_seg.bearing_label,
                digit_pair=pair_desc,
                is_lookalike=is_look,
                closure_before_ft=err0,
                closure_after_ft=best_err,
                reason_ru=(
                    f"Обнаружена и исправлена опечатка цифр в угле стороны №{best_idx + 1} "
                    f"(цифра {pair_desc}): «{old_lbl}» → «{best_seg.bearing_label}» "
                    f"(невязка {err0:.2f} ft → {best_err:.3f} ft)"
                ),
                repaired_segments=repaired,
                unanimous_llm_passes=unanimous_llm_passes,
            )

    # --- 3. Одноцифровая разница в длине стороны (включая непохожие цифры типа 54.00' vs 56.00'!) ---
    if err0 >= 0.25:
        ex = sum(s.vector[0] for s in segs)
        ey = sum(s.vector[1] for s in segs)
        dist_matches: list[tuple[int, Segment, str, str, tuple[str, str], float, bool]] = []
        for idx, seg in enumerate(segs):
            dx, dy = seg.vector
            length = math.hypot(dx, dy)
            if length < 1e-6:
                continue
            ux, uy = dx / length, dy / length
            perp_err = abs(ex * uy - ey * ux)
            if perp_err > 0.06:
                continue
            target_len = seg.distance_ft - (ex * ux + ey * uy)
            cand_len = round(target_len, 2)
            if cand_len <= 0.5 or abs(cand_len - target_len) > 0.06:
                continue
            s_old = f"{seg.distance_ft:.2f}"
            s_new = f"{cand_len:.2f}"
            diff_pair = _single_digit_diff(s_old, s_new)
            if diff_pair is None:
                continue
            is_look = _is_lookalike_digit_pair(*diff_pair)
            mutated = seg.model_copy(update={"distance_ft": cand_len})
            trial = list(segs)
            trial[idx] = mutated
            err_after, valid = _trace_closure_and_validity(trial)
            if valid and err_after <= 0.06:
                dist_matches.append((idx, mutated, s_old, s_new, diff_pair, err_after, is_look))

        chosen_dist: tuple[int, Segment, str, str, tuple[str, str], float, bool] | None = None
        if len(dist_matches) == 1:
            chosen_dist = dist_matches[0]
        elif len(dist_matches) > 1:
            non_street = [m for m in dist_matches if m[0] not in protected_street]
            if len(non_street) == 1:
                chosen_dist = non_street[0]

        if chosen_dist is not None:
            best_idx, best_seg, s_old, s_new, (d_old, d_new), best_err, is_look = chosen_dist
            repaired = list(segs)
            repaired[best_idx] = best_seg
            return TypoSuspicion(
                segment_index=best_idx + 1,
                kind="length_digit",
                original_value=f"{s_old}'",
                suggested_value=f"{s_new}'",
                digit_pair=f"{d_old}→{d_new}",
                is_lookalike=is_look,
                closure_before_ft=err0,
                closure_after_ft=best_err,
                reason_ru=(
                    f"Обнаружена и исправлена очевидная опечатка цифры в длине стороны №{best_idx + 1} "
                    f"(цифра {d_old}→{d_new}): {s_old}' → {s_new}' "
                    f"(невязка {err0:.2f} ft → {best_err:.3f} ft)"
                ),
                repaired_segments=repaired,
                unanimous_llm_passes=unanimous_llm_passes,
            )

    return None


def _scan_clear_lookalike_typo(
    segments: Sequence[Segment],
    *,
    unanimous_llm_passes: int = 0,
) -> TypoSuspicion | None:
    """
    Однозначная опечатка похожих цифр, которую программа исправляет сама, без решения человека.

    Условия (все обязательны):
      * контур до правки не замкнут (невязка > CLOSURE_OK_FT);
      * ровно одна одиночная замена цифры в румбе (градусы/минуты/целые секунды) или в длине стороны
        даёт замкнутый контур (невязка ≤ CLOSURE_OK_FT) и при этом не ухудшает валидность;
      * эта замена — похожих цифр (3↔8, 6↔9 и т.п.; ``is_lookalike=True``);
      * нет единогласного чтения ИИ (unanimous_llm_passes < 2).
    Не зависит от настройки «Спрашивать при сомнении».
    """
    segs = list(segments)
    n = len(segs)
    if not (3 <= n <= 10) or unanimous_llm_passes >= 2:
        return None
    err0, _ = _trace_closure_and_validity(segs)
    if err0 <= CLOSURE_OK_FT:
        return None

    def _digit_variants(text: str) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        for pos, ch in enumerate(text):
            if not ch.isdigit():
                continue
            for d in "0123456789":
                if d != ch:
                    out.append((text[:pos] + d + text[pos + 1 :], ch, d))
        return out

    # (idx, мутированная сторона, вид, старый текст, новый текст, пара цифр, невязка после)
    hits: list[tuple[int, Segment, str, str, str, tuple[str, str], float]] = []

    def _consider(idx: int, mutated: Segment, kind: str, old_s: str, new_s: str) -> None:
        trial = list(segs)
        trial[idx] = mutated
        err, valid = _trace_closure_and_validity(trial)
        if not valid or err > CLOSURE_OK_FT or err >= err0:
            return
        pair = _single_digit_diff(old_s, new_s)
        if pair is None:
            return
        hits.append((idx, mutated, kind, old_s, new_s, pair, err))

    for idx, seg in enumerate(segs):
        if seg.has_bearing:
            sec_is_int = abs(seg.seconds - round(seg.seconds)) < 1e-4
            base: list[int | None] = [
                seg.degrees,
                seg.minutes,
                int(round(seg.seconds)) if sec_is_int else None,
            ]
            for which in (0, 1, 2):
                cur = base[which]
                if cur is None:
                    continue
                old_text = f"{cur:02d}"
                for new_text, _od, _nd in _digit_variants(old_text):
                    vals = list(base)
                    vals[which] = int(new_text)
                    mutated = _mutate_segment_bearing(
                        seg,
                        degrees=vals[0],
                        minutes=vals[1],
                        seconds=float(vals[2]) if vals[2] is not None else None,
                    )
                    if mutated is None:
                        continue
                    _consider(idx, mutated, "angle_digit", old_text, new_text)
        if abs(seg.distance_ft - round(seg.distance_ft, 2)) < 1e-6:
            len_text = f"{seg.distance_ft:.2f}"
            for new_text, _od, _nd in _digit_variants(len_text):
                new_len = float(new_text)
                if new_len <= 0.0:
                    continue
                _consider(idx, seg.model_copy(update={"distance_ft": new_len}), "length_digit", len_text, new_text)

    if len(hits) != 1:
        return None
    idx, mutated, kind, old_s, new_s, (d_old, d_new), err_after = hits[0]
    if not _is_lookalike_digit_pair(d_old, d_new):
        return None

    repaired = list(segs)
    repaired[idx] = mutated
    if kind == "angle_digit":
        original_value = segs[idx].bearing_label
        suggested_value = mutated.bearing_label
        what = "в румбе"
    else:
        original_value = f"{old_s}'"
        suggested_value = f"{new_s}'"
        what = "в длине"
    return TypoSuspicion(
        segment_index=idx + 1,
        kind=kind,
        original_value=original_value,
        suggested_value=suggested_value,
        digit_pair=f"{d_old}→{d_new}",
        is_lookalike=True,
        closure_before_ft=err0,
        closure_after_ft=err_after,
        reason_ru=(
            f"Исправлена очевидная опечатка цифры {what} стороны №{idx + 1} "
            f"(цифра {d_old}→{d_new}): {original_value} → {suggested_value} "
            f"(невязка {err0:.2f} ft → {err_after:.2f} ft)"
        ),
        repaired_segments=repaired,
        unanimous_llm_passes=unanimous_llm_passes,
    )


def _detect_and_repair_obvious_typos(
    segments: Sequence[Segment],
    *,
    front_segment_index: int | None = None,
    cross_street_side_index: int | None = None,
    from_vision: bool = False,
    auto_apply: bool = True,
    unanimous_llm_passes: int = 0,
) -> tuple[list[Segment], dict[int, int] | None, list[str]]:
    """
    Геодезический поиск очевидных опечаток текста / OCR с защитой от «безумной самостоятельности»:
      * топологическая ориентация стрелок обхода (180° без смены цифр) на чертежах Vision выполняется безопасно;
      * любые замены цифр/квадрантов применяются ТОЛЬКО если ``auto_apply=True``,
        цифры действительно визуально похожи (``is_lookalike=True``, т.е. НЕ 54→56!)
        и НЕТ единогласного консенсуса 2+ независимых проходов LLM (``unanimous_llm_passes < 2``).
    """
    segs, old_to_new, align_notes = _align_vision_loop_walk_order(
        segments, from_vision=from_vision
    )
    eff_front = (
        old_to_new.get(front_segment_index, front_segment_index)
        if (old_to_new and front_segment_index is not None)
        else front_segment_index
    )
    eff_cross = (
        old_to_new.get(cross_street_side_index, cross_street_side_index)
        if (old_to_new and cross_street_side_index is not None)
        else cross_street_side_index
    )
    cand = _scan_single_typo_candidate(
        segs,
        front_segment_index=eff_front,
        cross_street_side_index=eff_cross,
        unanimous_llm_passes=unanimous_llm_passes,
    )
    if cand is not None and cand.can_auto_apply(ask_on_doubt=not auto_apply):
        assert cand.repaired_segments is not None
        repaired = list(cand.repaired_segments)
        idx = cand.segment_index - 1
        repaired[idx] = drawing_warnings.mark_auto_correction(segs[idx], repaired[idx])
        return repaired, old_to_new, [*align_notes, cand.reason_ru]
    clear = _scan_clear_lookalike_typo(segs, unanimous_llm_passes=unanimous_llm_passes)
    if clear is not None and clear.can_auto_apply(ask_on_doubt=False):
        assert clear.repaired_segments is not None
        repaired = list(clear.repaired_segments)
        idx = clear.segment_index - 1
        repaired[idx] = drawing_warnings.mark_auto_correction(segs[idx], repaired[idx])
        return repaired, old_to_new, [*align_notes, clear.reason_ru]
    return segs, old_to_new, align_notes


def _finalize_repaired_model_tie(
    base_model: LegalDescription,
    new_segments: list[Segment],
    *,
    source_text: str = "",
) -> LegalDescription:
    """Строит копию ``LegalDescription`` с заменёнными сегментами и согласованным ``corner_to_pob_bearing``."""
    upd: dict[str, Any] = {"segments": new_segments}
    if base_model.distance_to_corner_ft > 1e-6:
        pob_dir: str | None = None
        explicit_tie: Segment | None = None
        if source_text.strip():
            preamble, lot_body = _split_preamble_and_body(source_text)
            pob_dir, explicit_tie = _extract_pob_tie_hint(
                preamble=preamble,
                lot_body=lot_body,
                distance_to_corner=base_model.distance_to_corner_ft,
            )
        expected_tie = infer_corner_to_pob_bearing(
            new_segments,
            distance_to_corner_ft=base_model.distance_to_corner_ft,
            front_segment_index=base_model.front_segment_index,
            front_side=base_model.front_side,
            pob_direction=pob_dir or getattr(base_model, "pob_direction", None),
            explicit_tie_segment=explicit_tie,
        )
        if expected_tie is not None:
            upd["corner_to_pob_bearing"] = expected_tie
    return base_model.model_copy(update=upd)


def detect_typo_suspicions(
    model: LegalDescription,
    *,
    source_text: str = "",
    unanimous_llm_passes: int = 0,
) -> list[TypoSuspicion]:
    """
    Находит подозрения на опечатку или сомнительные места в ``model`` БЕЗ изменения ``model``.
    Для каждого найденного числового/буквенного кандидата прикладывает ``repaired_data``,
    чтобы пользователь в GUI мог по своей воле либо оставить документ как есть,
    либо запустить прицельный раунд LLM с инъекцией промпта на зону внимания,
    либо вручную подтвердить исправление.
    """
    suspicions: list[TypoSuspicion] = []
    cand = _scan_single_typo_candidate(
        model.segments,
        front_segment_index=model.front_segment_index,
        cross_street_side_index=model.cross_street_side_index,
        unanimous_llm_passes=unanimous_llm_passes,
    )
    if cand is not None:
        if cand.repaired_segments is not None:
            cand.repaired_data = _finalize_repaired_model_tie(
                model, cand.repaired_segments, source_text=source_text
            )
        # Человекочитаемое объяснение подозрения (без ложного утверждения «уже исправлено»!)
        consensus_note = (
            f" Все {unanimous_llm_passes} независимых прохода ИИ единогласно прочитали «{cand.original_value}» — "
            "самовольная подмена запрещена!"
            if unanimous_llm_passes >= 2
            else (
                f" Цифры ({cand.digit_pair}) визуально не похожи — автоматическая замена отключена."
                if not cand.is_lookalike
                else ""
            )
        )
        cand.reason_ru = (
            f"Подозрение на несовпадение в стороне №{cand.segment_index} ({cand.digit_pair}): "
            f"в документе прочитано «{cand.original_value}» (невязка {cand.closure_before_ft:.3f} ft), "
            f"тогда как при значении «{cand.suggested_value}» контур замкнулся бы в {cand.closure_after_ft:.3f} ft."
            f"{consensus_note}"
        )
        suspicions.append(cand)

    err0, _ = _trace_closure_and_validity(model.segments)
    if not suspicions and model.anomaly_note and err0 > 0.05:
        suspicions.append(
            TypoSuspicion(
                segment_index=0,
                kind="llm_anomaly",
                original_value="",
                suggested_value="",
                digit_pair="",
                is_lookalike=False,
                closure_before_ft=err0,
                closure_after_ft=err0,
                reason_ru=f"Замечание ИИ при невязке {err0:.3f} ft: {model.anomaly_note}",
                repaired_data=None,
                unanimous_llm_passes=unanimous_llm_passes,
            )
        )
    return suspicions


_LOT_EXPLICIT_CONTEXT_TEMPLATE = (
    r"\b(?:tax\s+)?lots?\s*(?:no\.?|#|number|:)?\s*"
    r"(?:(?:\d+[A-Za-z-]*\s*(?:,|and|&|/|-|through|to)\s*)*)0*{num}\b"
)
_ADDRESS_STREET_TYPE_RE = (
    r"(?:loop|street|st\.?|avenue|ave\.?|road|rd\.?|drive|dr\.?|boulevard|blvd\.?|"
    r"place|pl\.?|lane|ln\.?|court|ct\.?|way|terrace|ter\.?|parkway|pkwy\.?|"
    r"circle|cir\.?|plaza|highway|hwy\.?|turnpike|tpke\.?)"
)


def sanitize_lot_number_against_address(
    lot_number: str | None,
    source_text: str | None,
    main_street: str | None = None,
    cross_street: str | None = None,
) -> str | None:
    """Сбрасывает ложный lot_number, если он взят из номера дома в адресе без явного 'Lot <N>'."""
    cleaned = _clean_name(lot_number)
    if not cleaned or not source_text or not source_text.strip():
        return cleaned
    stripped = cleaned.lstrip("0") or cleaned
    # Явное упоминание именно как Lot / Tax Lot в тексте защищает истинный номер лота,
    # даже если совпадает с номером дома.
    explicit_pat = re.compile(
        _LOT_EXPLICIT_CONTEXT_TEMPLATE.format(num=re.escape(stripped)),
        re.IGNORECASE,
    )
    if explicit_pat.search(source_text):
        return cleaned

    street_candidates: list[str] = []
    for raw_street in (main_street, cross_street):
        s = " ".join(str(raw_street or "").strip().split())
        if s:
            street_candidates.append(re.escape(s))
            first_word = s.split()[0]
            if len(first_word) >= 3 and first_word.isalpha():
                street_candidates.append(
                    rf"{re.escape(first_word)}(?:\s+[A-Za-z0-9'.-]+){{0,2}}\s+{_ADDRESS_STREET_TYPE_RE}"
                )
    street_candidates.append(rf"[A-Za-z][A-Za-z0-9'.-]*(?:\s+[A-Za-z0-9'.-]+){{0,2}}\s+{_ADDRESS_STREET_TYPE_RE}")
    street_group = "(?:" + "|".join(dict.fromkeys(street_candidates)) + ")"

    house_pat = re.compile(
        rf"(?<![A-Za-z0-9-])0*{re.escape(stripped)}\s+{street_group}",
        re.IGNORECASE,
    )
    premises_pat = re.compile(
        rf"\b(?:premises|known\s+as|street\s+address|property\s+address|address)\s*[:#]?\s*0*{re.escape(stripped)}\b",
        re.IGNORECASE,
    )
    if house_pat.search(source_text) or premises_pat.search(source_text):
        return None
    return cleaned


def _repair_llm_geometry(
    model: LegalDescription,
    *,
    from_vision: bool = False,
    source_text: str = "",
    auto_apply_typos: bool = False,
    unanimous_llm_passes: int = 0,
) -> tuple[LegalDescription, list[str]]:
    """
    Санитарная проверка ответа LLM / Vision:
      1) не допускает привязки main_street к тыльной/боковой границе PARALLEL WITH / AT RIGHT ANGLES;
      2) не допускает углового cross_street_side_index на рядовом участке (distance_to_corner_ft > 0.5);
      3) выстраивает непрерывный обход на чертеже Survey (180° без изменения цифр!);
      4) НЕ меняет цифры и буквы румбов без разрешения (``auto_apply_typos=False`` по умолчанию,
         и НИКОГДА не меняет при ``unanimous_llm_passes >= 2`` или для непохожих цифр вроде 54→56);
      5) сверяет вектор привязки corner_to_pob_bearing с направлением к POB вдоль main_street.
    """
    notes: list[str] = []
    if model.anomaly_note:
        notes.append(f"[Пояснение LLM] {model.anomaly_note}")
    updates: dict[str, Any] = {}

    f_idx = model.front_segment_index
    if f_idx is not None and 0 <= f_idx < len(model.segments):
        c_note = (model.segments[f_idx].course_note or "").upper()
        if "PARALLEL WITH" in c_note or "AT RIGHT ANGLES" in c_note:
            updates["front_segment_index"] = None
            notes.append(
                "индекс фасада указывал на относительную тыльную/боковую границу — пересчитан по геометрии"
            )

    if (
        model.cross_street_side_index is not None
        and model.distance_to_corner_ft > 0.5
    ):
        updates["cross_street_side_index"] = None

    if model.lot_number and source_text.strip():
        checked_lot = sanitize_lot_number_against_address(
            model.lot_number, source_text, model.main_street, model.cross_street,
        )
        if checked_lot != model.lot_number:
            updates["lot_number"] = checked_lot
            notes.append(
                f"сброшен ошибочный lot_number={model.lot_number!r} (совпал с номером дома в адресе, а не с Tax Lot)"
            )

    eff_front = updates.get("front_segment_index", model.front_segment_index)
    eff_cross = updates.get("cross_street_side_index", model.cross_street_side_index)
    repaired_segs, old_to_new, typo_notes = _detect_and_repair_obvious_typos(
        model.segments,
        front_segment_index=eff_front,
        cross_street_side_index=eff_cross,
        from_vision=from_vision,
        auto_apply=auto_apply_typos,
        unanimous_llm_passes=unanimous_llm_passes,
    )
    if typo_notes:
        updates["segments"] = repaired_segs
        if old_to_new is not None:
            if eff_front is not None and eff_front in old_to_new:
                updates["front_segment_index"] = old_to_new[eff_front]
            if eff_cross is not None and eff_cross in old_to_new:
                updates["cross_street_side_index"] = old_to_new[eff_cross]
        notes.extend(typo_notes)

    if model.distance_to_corner_ft > 1e-6:
        eff_segs = updates.get("segments", model.segments)
        eff_f_idx = updates.get("front_segment_index", model.front_segment_index)
        pob_dir: str | None = None
        explicit_tie: Segment | None = None
        if source_text.strip():
            preamble, lot_body = _split_preamble_and_body(source_text)
            pob_dir, explicit_tie = _extract_pob_tie_hint(
                preamble=preamble,
                lot_body=lot_body,
                distance_to_corner=model.distance_to_corner_ft,
            )
        eff_pob_dir = pob_dir or getattr(model, "pob_direction", None)
        expected_tie = infer_corner_to_pob_bearing(
            eff_segs,
            distance_to_corner_ft=model.distance_to_corner_ft,
            front_segment_index=eff_f_idx,
            front_side=model.front_side,
            pob_direction=eff_pob_dir,
            explicit_tie_segment=explicit_tie,
        )
        cur_tie = model.corner_to_pob_bearing
        if expected_tie is not None:
            if cur_tie is None or "segments" in updates or "front_segment_index" in updates:
                updates["corner_to_pob_bearing"] = expected_tie
            elif (
                (eff_pob_dir is not None or explicit_tie is not None)
                and _angle_diff_deg(cur_tie.azimuth_deg, expected_tie.azimuth_deg) > 120.0
            ):
                updates["corner_to_pob_bearing"] = expected_tie
                notes.append(
                    "развёрнут румб привязки corner_to_pob_bearing по направлению от угла к POB"
                )

    if updates:
        model = model.model_copy(update=updates)
    model, tie_note = align_corner_tie_to_street(model)
    if tie_note:
        notes.append(tie_note)
    return model, notes


ORIENTATION_DETECT_PROMPT = """Examine the attached survey / blueprint image(s), numbered 1..N in the order attached.
Some archival 1980s survey photos or scans may be sideways (90° or 270°) or completely upside-down (180°).
For EACH image index 1..N, determine the CLOCKWISE rotation in degrees (ONLY 0, 90, 180, or 270) that MUST be applied so that the main Title Block, surveyor stamp, street names, and printed notes become upright and readable right-side up (0 = already upright).
Return STRICT JSON ONLY in this exact format:
{"rotations": [{"index": 1, "clockwise_deg": 0, "reason": "short note"}]}"""


def _shrink_data_url_thumbnail(data_url: str, *, max_side_px: int = 768) -> str:
    """Создаёт компактное превью (≤768 px) из data-URL для быстрого автоопределения поворота."""
    if "," not in data_url:
        return data_url
    _, b64 = data_url.split(",", 1)
    try:
        raw = base64.b64decode(b64)
        thumb_bytes, mime, _ = prepare_survey_image_bytes(
            raw,
            rotation_deg=0,
            max_side_px=max_side_px,
            enhance_scan=False,
            output_format="jpeg",
            jpeg_quality=78,
        )
        return f"data:{mime};base64,{base64.b64encode(thumb_bytes).decode('ascii')}"
    except Exception:  # noqa: BLE001
        return data_url


def _rotate_data_url_clockwise(data_url: str, clockwise_deg: int) -> str:
    """Поворачивает уже отрендеренный full-res data-URL на 90°/180°/270° без повторного фильтра."""
    deg = int(clockwise_deg) % 360
    if deg == 0 or "," not in data_url:
        return data_url
    header, b64 = data_url.split(",", 1)
    raw = base64.b64decode(b64)
    fmt: Literal["png", "jpeg"] = "png" if "image/png" in header.lower() else "jpeg"
    rot_bytes, mime, _ = prepare_survey_image_bytes(
        raw,
        rotation_deg=deg,
        max_side_px=4096,
        enhance_scan=False,
        output_format=fmt,
        jpeg_quality=90,
    )
    return f"data:{mime};base64,{base64.b64encode(rot_bytes).decode('ascii')}"


def detect_visual_orientations_llm(
    image_data_urls: Sequence[str],
    cfg: dict[str, Any],
    *,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    key_secret: str = "",
    progress: Callable[[str], None] | None = None,
) -> tuple[list[int], TokenUsage | None]:
    """
    Быстрый предпроход Vision LLM по компактным превью (768 px): определяет для
    каждого фото/страницы угол поворота по часовой стрелке ``0 / 90 / 180 / 270``,
    нужный чтобы поставить перевёрнутый чертёж прямо перед чтением мелких цифр.
    """
    n_imgs = len(image_data_urls)
    if n_imgs == 0:
        return [], None

    api_cfg = cfg.get("api", {})
    target = resolve_api_target(
        cfg,
        provider=provider,
        model=model,
        api_key=api_key,
        key_secret=key_secret,
    )
    client = _make_client(api_cfg, target=target)
    if progress:
        progress(
            f"Автоопределение поворота ({n_imgs} изобр.) через {target['provider_label']} / {target['model']}…"
        )

    thumbs = [_shrink_data_url_thumbnail(u, max_side_px=768) for u in image_data_urls]
    content_blocks: list[dict[str, Any]] = [
        {"type": "text", "text": ORIENTATION_DETECT_PROMPT}
    ]
    for th in thumbs:
        content_blocks.append({"type": "image_url", "image_url": {"url": th}})
    messages = [
        {
            "role": "system",
            "content": "You are a precise document orientation detector for land survey blueprints. Reply with JSON only.",
        },
        {"role": "user", "content": content_blocks},
    ]

    try:
        try:
            completion = _call_with_temperature(
                client.chat.completions.create,
                model=target["model"],
                messages=messages,
                temperature=0.0,
                response_format={"type": "json_object"},
                **_reasoning_kwargs(cfg, target["provider"], target["model"]),
            )
        except Exception as inner_exc:  # noqa: BLE001
            if _is_auth_error(inner_exc):
                raise
            completion = _call_with_temperature(
                client.chat.completions.create,
                model=target["model"],
                messages=messages,
                temperature=0.0,
                **_reasoning_kwargs(cfg, target["provider"], target["model"]),
            )
    except Exception as exc:  # noqa: BLE001
        if _is_auth_error(exc):
            raise LLMParseError(f"ошибка авторизации API при автоповороте: {exc}") from exc
        return [0] * n_imgs, None

    counts = _extract_usage_counts(completion)
    usage = (
        TokenUsage(
            prompt_tokens=counts[0],
            completion_tokens=counts[1],
            total_tokens=counts[2],
            provider=target["provider"],
            provider_label=target["provider_label"],
            model=target["model"],
            available=True,
        )
        if counts is not None
        else TokenUsage(
            provider=target["provider"],
            provider_label=target["provider_label"],
            model=target["model"],
            available=False,
        )
    )

    try:
        raw_content = completion.choices[0].message.content or ""
        parsed = _json_from_text(raw_content)
    except Exception:  # noqa: BLE001
        return [0] * n_imgs, usage

    result_rots = [0] * n_imgs
    items = None
    if isinstance(parsed, dict):
        items = parsed.get("rotations")
        if items is None and "clockwise_deg" in parsed:
            items = [parsed]
    elif isinstance(parsed, list):
        items = parsed

    if isinstance(items, list):
        for pos, entry in enumerate(items):
            if not isinstance(entry, dict):
                continue
            raw_idx = entry.get("index", pos + 1)
            try:
                idx0 = int(raw_idx) - 1
            except (TypeError, ValueError):
                idx0 = pos
            if not (0 <= idx0 < n_imgs):
                idx0 = pos if pos < n_imgs else -1
            if idx0 < 0:
                continue
            try:
                deg = int(round(float(entry.get("clockwise_deg", 0)))) % 360
            except (TypeError, ValueError):
                deg = 0
            # Привязываем к ближайшему кратному 90° (0, 90, 180, 270)
            snapped = min((0, 90, 180, 270), key=lambda c: min((deg - c) % 360, (c - deg) % 360))
            result_rots[idx0] = snapped

    return result_rots, usage


def _prepare_parse_input(
    text: str | None,
    pdf_path: str | Path | None,
    cfg: dict[str, Any],
    *,
    use_llm: bool,
    image_paths: Sequence[str | Path] | None = None,
    pdf_pages: str | Sequence[int] | None = None,
    rotation_deg: int | Sequence[int] = 0,
    enhance_scan: bool | None = None,
    auto_orient: bool = False,
    orient_provider: str | None = None,
    orient_model: str | None = None,
    orient_api_key: str | None = None,
    key_secret: str = "",
    progress: Callable[[str], None] | None = None,
) -> tuple[str, list[str], list[str], TokenUsage | None]:
    """
    Читает/рендерит PDF или пачку фотографий (``.jpg/.png/.tif/.webp/.bmp``) один раз
    и подготавливает ``(combined_text, image_data_urls, warnings, orient_usage)``.
    При многопроходном режиме избавляет от повторного рендера и автоповорота в каждом потоке.
    """
    from pathlib import Path as _Path

    warnings: list[str] = []
    image_data_urls: list[str] = []
    orient_usage: TokenUsage | None = None
    do_enhance = (
        bool(cfg.get("api", {}).get("vision_enhance_scans", True))
        if enhance_scan is None
        else bool(enhance_scan)
    )

    # Удобный ярлык: если в pdf_path передали одиночный .jpg/.png/.tif — перенаправляем в image_paths
    eff_image_paths: list[Path] = [Path(p) for p in (image_paths or [])]
    eff_pdf_path: Path | None = _Path(pdf_path) if pdf_path else None
    if eff_pdf_path is not None and is_image_file(eff_pdf_path):
        eff_image_paths.insert(0, eff_pdf_path)
        eff_pdf_path = None

    if eff_image_paths:
        if not use_llm:
            names = ", ".join(p.name for p in eff_image_paths[:3])
            raise PDFError(
                f"файлы изображений ({names}) не содержат текстового слоя. "
                "Включите «ИИ-разбор (LLM)» и выберите Vision-модель "
                "(например, hydra-gemini-pro, google/gemini-2.5-pro или openai/gpt-4.1)."
            )
        if progress:
            progress(
                f"Подготавливаю фото чертежей ({len(eff_image_paths)} файл., "
                f"{'улучшение контраста 80-х вкл.' if do_enhance else 'без фильтра'})…"
            )
        img_urls, img_notes = render_image_files_base64(
            eff_image_paths,
            rotation_deg=rotation_deg,
            enhance_scan=do_enhance,
            output_format="jpeg",
        )
        image_data_urls.extend(img_urls)
        warnings.extend(img_notes)
        warnings.append(
            f"Загружено фото/сканов чертежа для Vision LLM: {len(img_urls)} шт. "
            f"({', '.join(p.name for p in eff_image_paths[:4])}"
            f"{'…' if len(eff_image_paths) > 4 else ''})"
        )

    pdf_text = ""
    if eff_pdf_path is not None:
        p_name = eff_pdf_path.name
        if progress:
            progress(f"Читаю PDF: {p_name}")
        pdf_info = inspect_pdf(eff_pdf_path)
        # Если явно запрошен диапазон страниц или поворот на фото-PDF — идём через Vision
        explicit_pages = pdf_pages is not None and str(pdf_pages).strip() != ""
        has_rot = (
            (isinstance(rotation_deg, (int, float)) and int(rotation_deg) % 360 != 0)
            or (
                not isinstance(rotation_deg, (int, float))
                and any(int(r) % 360 != 0 for r in rotation_deg)
            )
        )
        if explicit_pages and not use_llm:
            # Локальный выбор страниц должен читать именно их текстовый слой,
            # а не игнорировать диапазон и не отправлять страницы в Vision.
            doc, _ = _open_fitz_doc(eff_pdf_path)
            try:
                indices = parse_page_range(pdf_pages, len(doc), max_pages=0)
                pdf_text = "\n".join(doc.load_page(i).get_text("text") or "" for i in indices)
            finally:
                doc.close()
            if len(pdf_text.strip()) < 20:
                raise PDFError(
                    f"на выбранных страницах PDF «{p_name}» нет читаемого текстового слоя. "
                    "Для скана выберите ИИ-разбор с Vision-моделью."
                )
        elif pdf_info["has_text"] and not explicit_pages:
            pdf_text = str(pdf_info["text"])
        if (
            not pdf_info.get("has_legal_text", pdf_info["has_text"])
            or explicit_pages
            or (has_rot and pdf_info.get("has_raster_images"))
        ):
            if use_llm:
                dpi = int(cfg["api"].get("vision_dpi") or 220)
                max_p = int(cfg["api"].get("vision_max_pages") or 8)
                reason = (
                    "нет текстового слоя"
                    if not pdf_info["has_text"]
                    else (
                        f"выбраны страницы ({pdf_pages})"
                        if explicit_pages
                        else "чертёж Survey без текстового обхода румбов"
                    )
                )
                if progress:
                    progress(
                        f"PDF «{p_name}» ({reason}) — рендерю страницы ({dpi} DPI) для Vision LLM…"
                    )
                eff_fmt = str(cfg["api"].get("vision_output_format") or "auto").strip().lower()
                if eff_fmt not in ("auto", "png", "jpeg"):
                    eff_fmt = "auto"
                pdf_urls = render_pdf_pages_base64(
                    eff_pdf_path,
                    dpi=dpi,
                    max_pages=max_p,
                    pages=pdf_pages,
                    rotation_deg=rotation_deg,
                    enhance_scan=do_enhance,
                    output_format=eff_fmt,
                )
                image_data_urls.extend(pdf_urls)
                warnings.append(
                    f"PDF «{p_name}» ({reason}) — "
                    f"распознан через Vision LLM ({len(pdf_urls)} стр.)"
                )
            elif not pdf_info["has_text"] and not (text and text.strip()):
                raise PDFError(
                    f"в PDF «{p_name}» нет текстового слоя (векторный чертёж AutoCAD или скан). "
                    "Включите «Использовать LLM» и выберите Vision-модель "
                    "(например, hydra-gemini-pro, nvidia/nemotron-3.5-super-vl:free или openai/gpt-4.1)."
                )

    # Разовый опциональный ИИ-автоповорот (только по явному запросу auto_orient=True;
    # по умолчанию ВЫКЛЮЧЕН из-за дополнительного расхода токенов Vision LLM)
    if use_llm and auto_orient and image_data_urls:
        detected_rots, orient_usage = detect_visual_orientations_llm(
            image_data_urls,
            cfg,
            provider=orient_provider,
            model=orient_model,
            api_key=orient_api_key,
            key_secret=key_secret,
            progress=progress,
        )
        tok_note = (
            f" (доп. вызов LLM: {orient_usage.total_tokens:,} ток.)"
            if (orient_usage is not None and orient_usage.available)
            else " (выполнен доп. вызов LLM)"
        )
        rotated_labels: list[str] = []
        for idx, deg_cw in enumerate(detected_rots):
            if deg_cw in (90, 180, 270):
                image_data_urls[idx] = _rotate_data_url_clockwise(
                    image_data_urls[idx], deg_cw
                )
                rotated_labels.append(f"#{idx + 1} → +{deg_cw}°")
        if rotated_labels:
            warnings.append(
                f"🧭 Автоповорот ИИ (разовый запуск){tok_note} выровнял изображения перед чтением размеров: "
                + ", ".join(rotated_labels)
            )
        else:
            warnings.append(
                f"🧭 Автоповорот ИИ (разовый запуск){tok_note}: все кадры уже в прямой ориентации (0°)"
            )

    combined = "\n\n".join(part for part in (pdf_text, text or "") if part and part.strip())
    combined = _normalize_legal_text(combined).strip()
    if not image_data_urls and len(combined) < 20:
        raise LegalDescriptionError("текст Legal Description пуст или слишком короткий")
    max_chars = int(cfg["api"].get("max_input_chars") or 60000)
    if len(combined) > max_chars:
        warnings.append(
            f"текст длиннее {max_chars} символов — обрезан до {max_chars} для запроса"
        )
        combined = combined[:max_chars]
    return combined, image_data_urls, warnings, orient_usage


def _ensure_street_width(model: LegalDescription, source_text: str) -> LegalDescription:
    """
    Если ИИ не вынес ширину фасадной улицы в примечание, берём её из текста описания.

    Ширина нужна для подписи «(XX' WIDE)» на чертеже, поэтому читается и в ответе ИИ.
    """
    street = getattr(model, "main_street", None)
    if not street or not source_text or street_names.has_width(model.main_street_note):
        return model
    width_text = street_names.find_width_text(
        source_text, street, stop=getattr(model, "cross_street", None)
    )
    if not width_text:
        return model
    note = model.main_street_note
    new_note = f"{width_text} {note}" if note else width_text
    return model.model_copy(update={"main_street_note": new_note})


def _parse_local_then_llm(
    *,
    progress: Callable[[str], None] | None = None,
    **kwargs: Any,
) -> ParseOutcome:
    """
    Режим «Эконом»: локальный разбор бесплатно; ИИ — только если локальный результат не прошёл
    проверку (статус не ok или остались сомнительные места) либо локально текст не прочитан
    (например, PDF без текстового слоя). Текст, уже подготовленный локальным проходом, передаётся
    ИИ без повторного чтения PDF и без повторного автоповорота.
    """
    local: ParseOutcome | None = None
    local_error: LegalDescriptionError | None = None
    try:
        local = parse_legal_description_full(
            **kwargs, use_llm=False, escalate_to_llm=False, progress=progress,
        )
    except LegalDescriptionError as exc:
        local_error = exc
    if local is not None and accepted_without_ai(local.check) and not local.typo_suspicions:
        return local

    if local is not None:
        reason = "локальный разбор не прошёл проверку"
    else:
        reason = f"локально не прочитано ({local_error})"
    if progress is not None:
        progress(f"Эконом: {reason} — вызываю ИИ…")

    ai_kwargs: dict[str, Any] = dict(kwargs)
    if local is not None:
        ai_kwargs["prepared_input"] = (
            local.prepared_text,
            list(local.prepared_images),
            list(local.base_warnings),
        )
        ai_kwargs["auto_orient"] = False
        ai_kwargs["prior_usage"] = local.usage
    try:
        ai = parse_legal_description_full(
            **ai_kwargs, use_llm=True, escalate_to_llm=False, progress=progress,
        )
    except Exception as exc:  # noqa: BLE001 — локальный результат не должен теряться из-за ИИ
        if local is None:
            raise
        return dataclasses.replace(
            local,
            warnings=[f"Эконом: ИИ не отработал ({exc}) — результат локального разбора, проверьте", *local.warnings],
        )
    return dataclasses.replace(
        ai,
        warnings=[f"Эконом: {reason} — ответ ИИ", *ai.warnings],
    )


def parse_legal_description_full(
    text: str | None = None,
    pdf_path: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
    *,
    image_paths: Sequence[str | Path] | None = None,
    pdf_pages: str | Sequence[int] | None = None,
    rotation_deg: int | Sequence[int] = 0,
    enhance_scan: bool | None = None,
    auto_orient: bool = False,
    ask_on_doubt: bool | None = None,
    use_llm: bool = True,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    key_secret: str = "",
    allow_regex_fallback: bool = False,
    progress: Callable[[str], None] | None = None,
    focus_instruction: str | None = None,
    prepared_input: tuple[str, list[str], list[str]] | None = None,
    prior_usage: TokenUsage | None = None,
    escalate_to_llm: bool = False,
) -> ParseOutcome:
    """
    Полный разбор: PDF / пачка фото чертежей (JPG/PNG/TIFF/WEBP) / текст ->
    LLM (или локальный парсер) -> LegalDescription.

    ``escalate_to_llm`` (режим «Эконом»): при ``use_llm=False`` сначала локальный разбор;
    если он не прошёл проверку или не читается — ответ ИИ (см. ``_parse_local_then_llm``).
    """
    if escalate_to_llm and not use_llm:
        return _parse_local_then_llm(
            text=text,
            pdf_path=pdf_path,
            cfg=cfg,
            image_paths=image_paths,
            pdf_pages=pdf_pages,
            rotation_deg=rotation_deg,
            enhance_scan=enhance_scan,
            auto_orient=auto_orient,
            ask_on_doubt=ask_on_doubt,
            provider=provider,
            model=model,
            api_key=api_key,
            key_secret=key_secret,
            allow_regex_fallback=allow_regex_fallback,
            progress=progress,
            focus_instruction=focus_instruction,
            prepared_input=prepared_input,
            prior_usage=prior_usage,
        )
    cfg = copy.deepcopy(cfg) if cfg is not None else load_config()
    eff_ask_on_doubt = (
        bool(cfg.get("api", {}).get("ask_on_doubt", True))
        if ask_on_doubt is None
        else bool(ask_on_doubt)
    )
    orient_usage: TokenUsage | None = None
    if prepared_input is not None:
        combined, image_data_urls, base_warnings = (
            prepared_input[0],
            list(prepared_input[1]),
            list(prepared_input[2]),
        )
        warnings = list(base_warnings)
    else:
        combined, image_data_urls, warnings, orient_usage = _prepare_parse_input(
            text,
            pdf_path,
            cfg,
            use_llm=use_llm,
            image_paths=image_paths,
            pdf_pages=pdf_pages,
            rotation_deg=rotation_deg,
            enhance_scan=enhance_scan,
            auto_orient=auto_orient,
            orient_provider=provider,
            orient_model=model,
            orient_api_key=api_key,
            key_secret=key_secret,
            progress=progress,
        )
        base_warnings = list(warnings)

    llm_error: Exception | None = None
    local_attempt: _LocalAttempt | None = None
    if use_llm and combined and not image_data_urls:
        local_attempt = _try_local_parse(combined, not eff_ask_on_doubt)
        if local_attempt is not None and accepted_without_ai(local_attempt.check):
            # Текст сошёлся сам с собой (замыкание, все румбы, числа на месте) — ИИ не нужен.
            local_attempt.model._extraction_method = "локальный разбор"
            return ParseOutcome(
                data=local_attempt.model,
                source="regex",
                warnings=list(warnings) + list(local_attempt.warnings),
                typo_suspicions=[],
                prepared_text=combined,
                prepared_images=list(image_data_urls),
                base_warnings=base_warnings,
                check=local_attempt.check,
            )
    if use_llm:
        try:
            parsed_model, mode, usage = _extract_with_step1_reserve(
                combined,
                cfg,
                api_key=api_key,
                progress=progress,
                provider=provider,
                model=model,
                key_secret=key_secret,
                image_data_urls=image_data_urls or None,
                focus_instruction=focus_instruction,
            )
            for extra_u in (orient_usage, prior_usage):
                if extra_u is not None and usage is not None:
                    usage = TokenUsage(
                        prompt_tokens=extra_u.prompt_tokens + usage.prompt_tokens,
                        completion_tokens=extra_u.completion_tokens + usage.completion_tokens,
                        total_tokens=extra_u.total_tokens + usage.total_tokens,
                        provider=usage.provider,
                        provider_label=usage.provider_label,
                        model=usage.model,
                        available=usage.available or extra_u.available,
                    )
            parsed_model, repair_notes = _repair_llm_geometry(
                parsed_model,
                from_vision=bool(image_data_urls),
                source_text=combined,
                auto_apply_typos=not eff_ask_on_doubt,
                unanimous_llm_passes=1,
            )
            warnings.extend(repair_notes)
            parsed_model = _ensure_street_width(parsed_model, combined)
            if local_attempt and len(local_attempt.model.segments) == len(parsed_model.segments):
                local_segments = local_attempt.model.segments
                ai_segments = parsed_model.segments
                if all(abs(a.distance_ft - b.distance_ft) < 0.0001
                       and _angle_diff_deg(a.azimuth_deg, b.azimuth_deg) < 0.02
                       for a, b in zip(ai_segments, local_segments)):
                    parsed_model = parsed_model.model_copy(update={"segments": [
                        a.model_copy(update={"distance_source": b.distance_source or a.distance_source})
                        for a, b in zip(ai_segments, local_segments)
                    ]})
            if local_attempt and not parsed_model.distance_to_corner_source:
                local = local_attempt.model
                if abs(parsed_model.distance_to_corner_ft - local.distance_to_corner_ft) < 0.0001:
                    parsed_model = parsed_model.model_copy(update={"distance_to_corner_source": local.distance_to_corner_source})
            if combined and parsed_model.cross_street and not parsed_model.cross_street_former:
                former = street_names.find_former_name(combined, parsed_model.cross_street)
                if former:
                    parsed_model = parsed_model.model_copy(update={"cross_street_former": former})
            if re.search(r"\bparty[\s-]+wall\b", combined, re.IGNORECASE):
                local_segments = local_attempt.model.segments if local_attempt else []
                ai_segments = parsed_model.segments
                same = len(local_segments) == len(ai_segments) and all(
                    abs(a.distance_ft - b.distance_ft) < 0.02
                    and _angle_diff_deg(a.azimuth_deg, b.azimuth_deg) < 0.02
                    for a, b in zip(local_segments, ai_segments)
                )
                if same:
                    parsed_model = parsed_model.model_copy(update={"segments": [
                        a.model_copy(update={"party_wall": a.party_wall or b.party_wall})
                        for a, b in zip(ai_segments, local_segments)
                    ]})
                else:
                    warnings.append("PARTY WALL найден в тексте; привязку к стороне не удалось независимо сверить — проверьте документ")
                if local_attempt:
                    warnings.extend(w for w in local_attempt.warnings if "PARTY WALL" in w and w not in warnings)
                if not any(s.party_wall for s in parsed_model.segments):
                    warnings.append("PARTY WALL найден, но сторона не определена — проверьте документ")
            suspicions = detect_typo_suspicions(
                parsed_model,
                source_text=combined,
                unanimous_llm_passes=1,
            )
            for susp in suspicions:
                if susp.reason_ru not in warnings:
                    warnings.append(f"⚠ {susp.reason_ru}")
            if mode != "structured-outputs":
                warnings.append(f"провайдер не поддержал Structured Outputs, режим: {mode}")
            from description_check import check_description, ranks_higher  # noqa: PLC0415

            llm_check = check_description(parsed_model, combined)
            chosen_model, chosen_check = parsed_model, llm_check
            chosen_source = "llm-vision" if image_data_urls else "llm"
            if local_attempt is not None and ranks_higher(local_attempt.check.status, llm_check.status):
                # ИИ при равных статусах авторитетен; но сошедшийся локальный текст лучше
                # ответа, который не замыкается.
                chosen_model, chosen_check = local_attempt.model, local_attempt.check
                chosen_source = "regex"
                warnings.append("ответ ИИ не сходится, взят локальный разбор текста — проверьте")
                suspicions = []
            chosen_model._extraction_sources = ((usage.provider, usage.model),) if chosen_source.startswith("llm") else ()
            chosen_model._extraction_method = "локальный разбор" if chosen_source == "regex" else ""
            warnings = list(chosen_check.warning_lines()) + warnings
            return ParseOutcome(
                data=chosen_model,
                source=chosen_source,
                warnings=warnings,
                usage=usage,
                provider=usage.provider,
                provider_label=usage.provider_label,
                model=usage.model,
                llm_mode=mode,
                typo_suspicions=suspicions,
                prepared_text=combined,
                prepared_images=list(image_data_urls),
                base_warnings=base_warnings,
                check=chosen_check,
            )
        except Exception as exc:  # noqa: BLE001
            llm_error = exc
            if not allow_regex_fallback or image_data_urls:
                raise
            warnings.append(f"LLM недоступна ({exc}); использую локальный парсер")

    if progress:
        progress("Локальный разбор текста (regex)…")
    parsed_model, regex_warnings = parse_with_regex(
        combined,
        auto_repair_typos=not eff_ask_on_doubt,
    )
    warnings.extend(regex_warnings)
    suspicions_rx = detect_typo_suspicions(
        parsed_model,
        source_text=combined,
        unanimous_llm_passes=0,
    )
    for susp in suspicions_rx:
        if susp.reason_ru not in warnings:
            warnings.append(f"⚠ {susp.reason_ru}")

    if llm_error is not None:
        warnings.insert(0, "геометрия получена локальным парсером — проверьте размеры вручную")
    from description_check import check_description  # noqa: PLC0415

    local_check = check_description(parsed_model, combined)
    parsed_model._extraction_method = "локальный разбор"
    return ParseOutcome(
        data=parsed_model,
        source="llm" if not llm_error and use_llm else "regex",
        warnings=list(local_check.warning_lines()) + warnings,
        typo_suspicions=suspicions_rx,
        prepared_text=combined,
        prepared_images=list(image_data_urls),
        base_warnings=base_warnings,
        check=local_check,
    )


def parse_legal_description(
    text: str | None = None,
    pdf_path: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
    **kwargs: Any,
) -> LegalDescription:
    """Упрощённый вход: возвращает только Pydantic-модель."""
    return parse_legal_description_full(
        text=text, pdf_path=pdf_path, cfg=cfg, **kwargs
    ).data


# ---------------------------------------------------------------------------
# Многопроходный независимый консенсус (2–3 прохода LLM) и разрешение конфликтов
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PassTarget:
    """Конфигурация одного независимого прохода LLM (провайдер + модель)."""

    pass_index: int
    provider: str
    model: str
    api_key: str | None = None


@dataclass(frozen=True)
class DiscrepancyItem:
    """Описание одного конкретного расхождения между ответами проходов LLM."""

    field_id: str
    title: str
    values_by_pass: dict[int, str]

    def summary(self, pass_labels: dict[int, str] | None = None) -> str:
        parts: list[str] = []
        for p_idx in sorted(self.values_by_pass):
            p_name = (
                pass_labels[p_idx]
                if pass_labels and p_idx in pass_labels
                else f"Проход #{p_idx}"
            )
            parts.append(f"{p_name}: «{self.values_by_pass[p_idx]}»")
        return f"{self.title}  →  " + "   vs   ".join(parts)


def _with_check(outcome: ParseOutcome, source_text: str) -> ParseOutcome:
    """Итог ИИ всегда несёт результат проверки описания.

    Без него статус итога считается «не ok» (ранг 0), и даже верный ответ ИИ отбрасывается
    как «не лучше кеша». Проверка считается по тем данным, которые выбраны в итоге.
    """
    if outcome.check is not None:
        return outcome
    from description_check import check_description  # noqa: PLC0415 — импорт здесь: цикл с llm_parser
    return dataclasses.replace(outcome, check=check_description(outcome.data, source_text))


@dataclass
class ConsensusResult:
    """Результат параллельного запуска 2–3 независимых проходов LLM."""

    agreed: bool
    pass_outcomes: list[ParseOutcome]
    pass_targets: list[PassTarget]
    discrepancies: list[DiscrepancyItem]
    selected_outcome: ParseOutcome
    total_usage: TokenUsage
    round_number: int = 1
    prepared_text: str = ""
    prepared_images: list[str] = field(default_factory=list)
    base_warnings: list[str] = field(default_factory=list)

    def pass_label(self, pass_index: int) -> str:
        """Короткое человекочитаемое имя прохода (1-based)."""
        idx0 = pass_index - 1
        if 0 <= idx0 < len(self.pass_outcomes):
            out = self.pass_outcomes[idx0]
            prov = out.provider_label or out.provider
            mdl = out.model
            badge = " / ".join(p for p in (prov, mdl) if p)
            return f"Проход #{pass_index} ({badge})" if badge else f"Проход #{pass_index}"
        return f"Проход #{pass_index}"

    def pass_labels_map(self) -> dict[int, str]:
        return {i + 1: self.pass_label(i + 1) for i in range(len(self.pass_outcomes))}

    def pass_closure_ft(self, pass_index: int) -> float:
        idx0 = pass_index - 1
        if 0 <= idx0 < len(self.pass_outcomes):
            err, _ = _trace_closure_and_validity(self.pass_outcomes[idx0].data.segments)
            return err
        return 0.0

    def discrepancy_report(self) -> str:
        """Подробная русскоязычная сводка расхождений между проходами."""
        n = len(self.pass_outcomes)
        if self.agreed:
            return f"✓ Консенсус {n}/{n} проходов (раунд #{self.round_number}): ответы полностью совпали."
        labels = self.pass_labels_map()
        lines = [
            f"⚠ Обнаружено расхождение между {n} независимыми проходами LLM "
            f"(раунд #{self.round_number}, спорных пунктов: {len(self.discrepancies)}):"
        ]
        for idx, item in enumerate(self.discrepancies, start=1):
            lines.append(f"  {idx}. {item.summary(labels)}")
        lines.append("")
        lines.append("Невязка контура по каждому проходу:")
        for p_i in range(1, n + 1):
            out = self.pass_outcomes[p_i - 1]
            err = self.pass_closure_ft(p_i)
            lines.append(
                f"  • {labels[p_i]}: сторон {len(out.data.segments)}, "
                f"периметр {out.data.perimeter_ft:.2f} ft, невязка {err:.4f} ft"
            )
        lines.append("")
        lines.append(
            "Взгляните на исходный документ и выберите правую модель, "
            "либо нажмите «Попробуй разобраться ещё раз» для прицельной перепроверки спорных мест."
        )
        return "\n".join(lines)

    def obvious_geometry_choice(self) -> ParseOutcome | None:
        """Выбирает один из двух проходов только при резком различии замыкания.

        Замыкание не подтверждает чтение документа. Поэтому остальные поля и
        метаданные сторон обязаны совпадать, а вычисленные румбы запрещены.
        При любом другом расхождении возвращается обычный конфликт.
        """
        if self.agreed or len(self.pass_outcomes) != 2 or not self.discrepancies:
            return None
        if any(not re.fullmatch(r"segments\[\d+\]\.(?:bearing|distance_ft)", d.field_id)
               for d in self.discrepancies):
            return None
        a, b = (o.data for o in self.pass_outcomes)
        if len(a.segments) != len(b.segments) or len(a.segments) < 3:
            return None
        if a.model_dump(exclude={"segments"}) != b.model_dump(exclude={"segments"}):
            return None
        geometry_fields = {"ns", "ew", "degrees", "minutes", "seconds", "distance_ft", "bearing_label"}
        for sa, sb in zip(a.segments, b.segments):
            if not sa.has_bearing or not sb.has_bearing or sa.bearing_solved or sb.bearing_solved:
                return None
            if sa.model_dump(exclude=geometry_fields) != sb.model_dump(exclude=geometry_fields):
                return None
        traces = [_trace_closure_and_validity(o.data.segments) for o in self.pass_outcomes]
        if any(not math.isfinite(err) for err, _ in traces):
            return None
        good = [i for i, (err, valid) in enumerate(traces) if valid and err <= 0.015]
        if len(good) != 1:
            return None
        index = good[0]
        if traces[1 - index][0] < 1.0:
            return None
        note = (
            f"⚠ Проходы ИИ разошлись: автоматически выбран {self.pass_label(index + 1)} "
            f"по замыканию {traces[index][0]:.4f} ft; другой проход: "
            f"{traces[1 - index][0]:.4f} ft. Это не консенсус и не доказательство "
            "правильного чтения — сверьте спорные значения с документом."
        )
        outcome = self.resolve_with_pass(index + 1, reason=note)
        details = "Расхождения проходов: " + "; ".join(
            d.summary(self.pass_labels_map()) for d in self.discrepancies
        )
        return dataclasses.replace(outcome, warnings=[*outcome.warnings, details])

    def resolve_with_pass(self, pass_index: int, *, reason: str = "") -> ParseOutcome:
        """Формирует итоговый ParseOutcome на базе выбранного человеком прохода."""
        idx0 = pass_index - 1
        if not (0 <= idx0 < len(self.pass_outcomes)):
            raise ValueError(f"некорректный номер прохода: {pass_index}")
        chosen = self.pass_outcomes[idx0]
        label = self.pass_label(pass_index)
        note = (
            reason.strip()
            if reason.strip()
            else f"Конфликт проходов разрешён человеком: выбран {label}"
        )
        merged_warnings = [note, *chosen.warnings]
        suspicions = detect_typo_suspicions(
            chosen.data, source_text=self.prepared_text, unanimous_llm_passes=1
        )
        return _with_check(ParseOutcome(
            data=chosen.data,
            source=chosen.source,
            warnings=merged_warnings,
            usage=self.total_usage,
            provider=chosen.provider,
            provider_label=chosen.provider_label,
            model=chosen.model,
            llm_mode=chosen.llm_mode,
            typo_suspicions=suspicions,
            prepared_text=self.prepared_text,
            prepared_images=list(self.prepared_images),
            base_warnings=list(self.base_warnings),
        ), self.prepared_text)


_STREET_SUFFIX_CANON: dict[str, str] = {
    "st": "street",
    "str": "street",
    "ave": "avenue",
    "av": "avenue",
    "blvd": "boulevard",
    "rd": "road",
    "dr": "drive",
    "ln": "lane",
    "pl": "place",
    "ct": "court",
    "pkwy": "parkway",
    "expy": "expressway",
    "expwy": "expressway",
    "hwy": "highway",
    "lp": "loop",
}


def _canonical_street_key(name: str | None) -> str:
    """Нормализует имя улицы для сравнения (Aspenwall St. == ASPENWALL STREET)."""
    if not name:
        return ""
    cleaned = re.sub(r"\([^)]*\)", " ", name.lower())
    tokens = re.findall(r"[a-z0-9]+", cleaned)
    norm = [_STREET_SUFFIX_CANON.get(tok, tok) for tok in tokens]
    return " ".join(norm)


def compare_legal_descriptions(
    outcomes: Sequence[ParseOutcome],
) -> tuple[bool, list[DiscrepancyItem]]:
    """
    Геодезическое сравнение 2–3 ответов LLM:
      * отсекает чисто косметическую разницу ('St.' vs 'Street', 'N 0°00' E' vs 'N 0°00' W');
      * фиксирует малейшее расхождение в числе сторон, румбе/угле (до 0.0002° ≈ 0.7"),
        длине стороны (> 0.005 ft), привязке POB (> 0.01 ft) и названиях улиц.
    """
    n = len(outcomes)
    if n <= 1:
        return True, []

    discrepancies: list[DiscrepancyItem] = []
    datas = [o.data for o in outcomes]

    # 1. Названия улиц (main_street / cross_street)
    main_keys = [_canonical_street_key(d.main_street) for d in datas]
    if len(set(main_keys)) > 1:
        discrepancies.append(
            DiscrepancyItem(
                field_id="main_street",
                title="Фасадная улица (main_street)",
                values_by_pass={i + 1: (datas[i].main_street or "—") for i in range(n)},
            )
        )

    cross_keys = [_canonical_street_key(d.cross_street) for d in datas]
    if len(set(cross_keys)) > 1:
        discrepancies.append(
            DiscrepancyItem(
                field_id="cross_street",
                title="Пересекаемая улица (cross_street)",
                values_by_pass={i + 1: (datas[i].cross_street or "—") for i in range(n)},
            )
        )

    # 2. Привязка POB от перекрёстка улиц
    dists_corner = [float(d.distance_to_corner_ft or 0.0) for d in datas]
    if max(dists_corner) - min(dists_corner) > 0.01:
        discrepancies.append(
            DiscrepancyItem(
                field_id="distance_to_corner_ft",
                title="Расстояние от перекрёстка улиц до POB",
                values_by_pass={i + 1: f"{dists_corner[i]:.2f}'" for i in range(n)},
            )
        )
    elif max(dists_corner) > 0.01:
        ties = [d.corner_to_pob_bearing for d in datas]
        present_ties = [t for t in ties if t is not None]
        if len(present_ties) >= 2:
            base_az = present_ties[0].azimuth_deg
            if any(_angle_diff_deg(base_az, t.azimuth_deg) > 1e-3 for t in present_ties[1:]):
                discrepancies.append(
                    DiscrepancyItem(
                        field_id="corner_to_pob_bearing",
                        title="Направление от перекрёстка к POB",
                        values_by_pass={
                            i + 1: (ties[i].bearing_label if ties[i] is not None else "—")
                            for i in range(n)
                        },
                    )
                )

    # 3. Число сторон участка
    seg_counts = [len(d.segments) for d in datas]
    if len(set(seg_counts)) > 1:
        discrepancies.append(
            DiscrepancyItem(
                field_id="segment_count",
                title="Число сторон участка",
                values_by_pass={i + 1: f"{seg_counts[i]} стор." for i in range(n)},
            )
        )
        return False, discrepancies

    # 4. Поэлементное сравнение каждой стороны (направление + длина + внутренний угол)
    seg_len = seg_counts[0]
    for s_idx in range(seg_len):
        segs_i = [d.segments[s_idx] for d in datas]
        base_az = segs_i[0].azimuth_deg
        if any(_angle_diff_deg(base_az, s.azimuth_deg) > 2e-4 for s in segs_i[1:]):
            discrepancies.append(
                DiscrepancyItem(
                    field_id=f"segments[{s_idx}].bearing",
                    title=f"Сторона №{s_idx + 1} — направление/румб",
                    values_by_pass={i + 1: segs_i[i].bearing_label for i in range(n)},
                )
            )

        s_dists = [s.distance_ft for s in segs_i]
        if max(s_dists) - min(s_dists) > 0.005:
            discrepancies.append(
                DiscrepancyItem(
                    field_id=f"segments[{s_idx}].distance_ft",
                    title=f"Сторона №{s_idx + 1} — длина",
                    values_by_pass={i + 1: f"{s_dists[i]:.2f}'" for i in range(n)},
                )
            )

        int_angles = [
            (s.interior_angle or "").strip() for s in segs_i if (s.interior_angle or "").strip()
        ]
        if len(int_angles) == n and len(set(int_angles)) > 1:
            discrepancies.append(
                DiscrepancyItem(
                    field_id=f"segments[{s_idx}].interior_angle",
                    title=f"Сторона №{s_idx + 1} — внутренний угол",
                    values_by_pass={
                        i + 1: (segs_i[i].interior_angle or "—") for i in range(n)
                    },
                )
            )

    return len(discrepancies) == 0, discrepancies


def build_discrepancy_focus_prompt(consensus: ConsensusResult) -> str:
    """
    Строит промпт-инъекцию для повторного арбитражного вызова моделей:
    перечисляет ВСЕ конкретные спорные места и невязки предыдущего раунда и даёт
    жёсткое задание перепроверить первоисточник именно в этих точках.
    """
    next_round = consensus.round_number + 1
    labels = consensus.pass_labels_map()
    bullet_lines: list[str] = []
    for idx, item in enumerate(consensus.discrepancies, start=1):
        bullet_lines.append(f"  {idx}) {item.summary(labels)}")

    closure_lines: list[str] = []
    for p_i in range(1, len(consensus.pass_outcomes) + 1):
        err = consensus.pass_closure_ft(p_i)
        closure_lines.append(f"  - {labels[p_i]}: невязка контура = {err:.4f} ft")

    disputed_block = "\n".join(bullet_lines) if bullet_lines else "  (общая проверка геометрии)"
    closure_block = "\n".join(closure_lines)
    return (
        f"CRITICAL RE-VERIFICATION TASK (ARBITRATION ROUND #{next_round}):\n"
        "Independent readings of this exact document disagreed ONLY on the following specific item(s):\n"
        f"{disputed_block}\n\n"
        "Closure error of each previous reading:\n"
        f"{closure_block}\n\n"
        "INSTRUCTIONS FOR THIS RE-CHECK:\n"
        "1. Focus specifically on the disputed item(s) above in the original source text / survey image "
        "(first verify drawing orientation & North Arrow).\n"
        "2. Re-read every character and digit at the disputed spot with extreme care: verify quadrant "
        "letters (N vs S, E vs W), degree/minute/second digits, fractional inches (1/2\", 1/4\", 3/4\"), "
        "and distance digits (watch for upside-down 6 vs 9 and faded 3 vs 8, 8 vs 0, 1 vs 7, 5 vs 6, 0 vs 6, 0 vs 9).\n"
        "3. Cross-check against opposite parallel sides, perpendicular 90° corners, and total polygon "
        "vector closure (∑ΔX = 0, ∑ΔY = 0).\n"
        "4. Do NOT average values — return the exact reading supported by the document and geometry, "
        "and briefly explain your verification of the disputed point in Russian in `anomaly_note`."
    )


def build_pass_targets(
    cfg: dict[str, Any],
    *,
    primary_provider: str | None = None,
    primary_model: str | None = None,
    primary_api_key: str | None = None,
    passes: int | None = None,
) -> list[PassTarget]:
    """Собирает список из 1, 2 или 3 целей независимых проходов LLM из настроек."""
    api_cfg = cfg.get("api", {})
    cons_cfg = api_cfg.get("consensus") or {}
    count = int(passes if passes is not None else (cons_cfg.get("passes") or 1))
    count = max(1, min(3, count))

    p1_prov = str(primary_provider or api_cfg.get("provider") or "hydra").strip().lower()
    providers_map = api_cfg.get("providers") or {}
    p1_default_model = (
        (providers_map.get(p1_prov) or {}).get("selected_model")
        or api_cfg.get("model")
        or "grok-4.7"
    )
    p1_model = str(primary_model or p1_default_model).strip()
    targets = [
        PassTarget(
            pass_index=1,
            provider=p1_prov,
            model=p1_model,
            api_key=primary_api_key,
        )
    ]
    if count >= 2:
        p2_prov = str(cons_cfg.get("pass2_provider") or p1_prov).strip().lower()
        p2_def = (providers_map.get(p2_prov) or {}).get("selected_model") or p1_model
        p2_model = str(cons_cfg.get("pass2_model") or p2_def).strip()
        p2_key = primary_api_key if p2_prov == p1_prov else None
        targets.append(
            PassTarget(
                pass_index=2,
                provider=p2_prov,
                model=p2_model,
                api_key=p2_key,
            )
        )
    if count >= 3:
        p3_prov = str(cons_cfg.get("pass3_provider") or p1_prov).strip().lower()
        p3_def = (providers_map.get(p3_prov) or {}).get("selected_model") or p1_model
        p3_model = str(cons_cfg.get("pass3_model") or p3_def).strip()
        p3_key = primary_api_key if p3_prov == p1_prov else None
        targets.append(
            PassTarget(
                pass_index=3,
                provider=p3_prov,
                model=p3_model,
                api_key=p3_key,
            )
        )
    return targets


def _combine_usages(
    usages: Sequence[TokenUsage | None],
    *,
    label_summary: str = "",
) -> TokenUsage:
    valid = [u for u in usages if u is not None]
    if not valid:
        return TokenUsage(available=False, provider_label=label_summary)
    p_sum = sum(u.prompt_tokens for u in valid)
    c_sum = sum(u.completion_tokens for u in valid)
    t_sum = sum(u.total_tokens for u in valid)
    any_avail = any(u.available for u in valid)
    if len(valid) == 1 and not label_summary:
        return valid[0]
    return TokenUsage(
        prompt_tokens=p_sum,
        completion_tokens=c_sum,
        total_tokens=t_sum,
        provider=valid[0].provider,
        provider_label=label_summary or f"{len(valid)} прох.",
        model="",
        available=any_avail,
    )


def run_multipass_consensus(
    text: str | None = None,
    pdf_path: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
    *,
    image_paths: Sequence[str | Path] | None = None,
    pdf_pages: str | Sequence[int] | None = None,
    rotation_deg: int | Sequence[int] | None | int = 0,
    enhance_scan: bool | None = None,
    auto_orient: bool = False,
    ask_on_doubt: bool | None = None,
    targets: Sequence[PassTarget] | None = None,
    passes: int | None = None,
    primary_provider: str | None = None,
    primary_model: str | None = None,
    primary_api_key: str | None = None,
    key_secret: str = "",
    progress: Callable[[str], None] | None = None,
    focus_instruction: str | None = None,
    prior_usage: TokenUsage | None = None,
    round_number: int = 1,
    prepared_input: tuple[str, list[str], list[str]] | None = None,
) -> ConsensusResult:
    """
    Выполняет 2 или 3 независимых параллельных вызова LLM (по одному на каждый PassTarget),
    сравнивает геометрию и метаданные и возвращает ``ConsensusResult``.
    ВАЖНО: при согласованном ответе 2+ независимых проходов ИИ система НИКОГДА не подменяет
    единогласно прочитанные цифры своими эвристиками (даже при выключенном «Спрашивать при сомнении»).
    """
    cfg_copy = copy.deepcopy(cfg) if cfg is not None else load_config()
    eff_ask_on_doubt = (
        bool(cfg_copy.get("api", {}).get("ask_on_doubt", True))
        if ask_on_doubt is None
        else bool(ask_on_doubt)
    )
    pass_targets = (
        list(targets)
        if targets is not None
        else build_pass_targets(
            cfg_copy,
            primary_provider=primary_provider,
            primary_model=primary_model,
            primary_api_key=primary_api_key,
            passes=passes,
        )
    )
    if not pass_targets:
        raise LLMParseError("не задано ни одного прохода LLM")

    # Предварительно проверяем наличие ключей для всех выбранных провайдеров,
    # чтобы выдать понятную ошибку с номером прохода до старта рендера и потоков.
    for pt in pass_targets:
        if ((cfg_copy.get("api", {}).get("reserves") or {}).get("step1") or {}).get("enabled"):
            continue  # Let failed primary authorization enter its reserve schedule.
        resolved = resolve_api_target(
            cfg_copy,
            provider=pt.provider,
            model=pt.model,
            api_key=pt.api_key,
            key_secret=key_secret,
        )
        if not resolved["api_key"] and not ((cfg_copy.get("api", {}).get("reserves") or {}).get("step1") or {}).get("enabled"):
            p_lbl = resolved["provider_label"]
            env_hint = f" (или {resolved['env_key']})" if resolved.get("env_key") else ""
            raise LLMParseError(
                f"Проход #{pt.pass_index} ({p_lbl} / {resolved['model']}): "
                f"не задан API-ключ для провайдера {p_lbl}{env_hint}"
            )

    orient_usage: TokenUsage | None = None
    if prepared_input is not None:
        combined, image_data_urls, base_warnings = (
            prepared_input[0],
            list(prepared_input[1]),
            list(prepared_input[2]),
        )
    else:
        p1 = pass_targets[0]
        combined, image_data_urls, base_warnings, orient_usage = _prepare_parse_input(
            text,
            pdf_path,
            cfg_copy,
            use_llm=True,
            image_paths=image_paths,
            pdf_pages=pdf_pages,
            rotation_deg=rotation_deg or 0,
            enhance_scan=enhance_scan,
            auto_orient=auto_orient,
            orient_provider=p1.provider,
            orient_model=p1.model,
            orient_api_key=p1.api_key,
            key_secret=key_secret,
            progress=progress,
        )

    n_passes = len(pass_targets)
    if progress:
        round_tag = f" [повторный арбитраж, раунд #{round_number}]" if round_number > 1 else ""
        progress(
            f"Параллельный запуск {n_passes} независимых проходов LLM{round_tag}…"
        )

    def _run_single_pass(pt: PassTarget) -> ParseOutcome:
        def _pass_progress(msg: str) -> None:
            if progress:
                progress(f"[Проход #{pt.pass_index}] {msg}")

        parsed_model, mode, usage = _extract_with_step1_reserve(
            combined,
            cfg_copy,
            api_key=pt.api_key,
            progress=_pass_progress,
            provider=pt.provider,
            model=pt.model,
            key_secret=key_secret,
            image_data_urls=image_data_urls or None,
            focus_instruction=focus_instruction,
        )
        # Внутри отдельных проходов НИКОГДА не меняем цифры/буквы эвристикой опечаток,
        # чтобы compare_legal_descriptions сравнивал буквально то, что прочитала каждая модель!
        parsed_model, repair_notes = _repair_llm_geometry(
            parsed_model,
            from_vision=bool(image_data_urls),
            source_text=combined,
            auto_apply_typos=False,
        )
        p_warnings = list(base_warnings) + list(repair_notes)
        if mode != "structured-outputs":
            p_warnings.append(
                f"Проход #{pt.pass_index}: провайдер не поддержал Structured Outputs ({mode})"
            )
        parsed_model._extraction_sources = ((usage.provider, usage.model),)
        return ParseOutcome(
            data=parsed_model,
            source="llm-vision" if image_data_urls else "llm",
            warnings=p_warnings,
            usage=usage,
            provider=usage.provider,
            provider_label=usage.provider_label,
            model=usage.model,
            llm_mode=mode,
            prepared_text=combined,
            prepared_images=list(image_data_urls),
            base_warnings=list(base_warnings),
        )

    outcomes_by_index: dict[int, ParseOutcome] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=n_passes) as pool:
        future_map = {
            pool.submit(_run_single_pass, pt): pt for pt in pass_targets
        }
        for fut in concurrent.futures.as_completed(future_map):
            pt = future_map[fut]
            try:
                outcomes_by_index[pt.pass_index] = fut.result()
            except Exception as exc:  # noqa: BLE001
                raise LLMParseError(
                    f"Проход #{pt.pass_index} ({pt.provider} / {pt.model}): {exc}"
                ) from exc

    ordered_outcomes = [_with_check(outcomes_by_index[pt.pass_index], combined) for pt in pass_targets]
    agreed, discrepancies = compare_legal_descriptions(ordered_outcomes)

    usage_items: list[TokenUsage | None] = [o.usage for o in ordered_outcomes]
    if orient_usage is not None:
        usage_items.insert(0, orient_usage)
    if prior_usage is not None:
        usage_items.insert(0, prior_usage)
    badge_summary = " + ".join(
        f"#{i + 1}:{o.model or o.provider}" for i, o in enumerate(ordered_outcomes)
    )
    if round_number > 1:
        badge_summary += f" (раунд #{round_number})"
    total_usage = _combine_usages(usage_items, label_summary=badge_summary)

    first = ordered_outcomes[0]
    if agreed and n_passes >= 2:
        if round_number > 1:
            consensus_banner = (
                f"✓ Конфликт разрешён на повторной проверке (раунд #{round_number}): "
                f"все {n_passes} прохода сошлись во мнении!"
            )
        else:
            consensus_banner = (
                f"✓ Консенсус {n_passes}/{n_passes} независимых проходов LLM: "
                "ответы полностью совпали"
            )
        merged_warns: list[str] = [consensus_banner]
        for out in ordered_outcomes:
            for w in out.warnings:
                if w not in merged_warns:
                    merged_warns.append(w)
        # ЖЁСТКИЙ ЗАПРЕТ: при согласованности 2+ мнений LLM мы НЕ трогаем согласованные цифры,
        # а формируем только список подозрений (typo_suspicions) для прицельной проверки или решения юзера!
        suspicions = detect_typo_suspicions(
            first.data,
            source_text=combined,
            unanimous_llm_passes=n_passes,
        )
        for susp in suspicions:
            warn_line = f"⚠ {susp.reason_ru}"
            if warn_line not in merged_warns:
                merged_warns.append(warn_line)
        consensus_data = first.data.model_copy()
        consensus_data._extraction_sources = tuple((o.provider, o.model) for o in ordered_outcomes)
        selected = ParseOutcome(
            data=consensus_data,
            source=first.source,
            warnings=merged_warns,
            usage=total_usage,
            provider=first.provider,
            provider_label=f"Консенсус {n_passes}/{n_passes}",
            model=", ".join(o.model for o in ordered_outcomes if o.model),
            llm_mode=first.llm_mode,
            typo_suspicions=suspicions,
            prepared_text=combined,
            prepared_images=list(image_data_urls),
            base_warnings=list(base_warnings),
        )
    else:
        sel_data = first.data
        sel_warns = list(first.warnings)
        if n_passes == 1 and not eff_ask_on_doubt:
            sel_data, extra_notes = _repair_llm_geometry(
                sel_data,
                from_vision=bool(image_data_urls),
                source_text=combined,
                auto_apply_typos=True,
                unanimous_llm_passes=1,
            )
            for en in extra_notes:
                if en not in sel_warns:
                    sel_warns.append(en)
        suspicions_single = (
            detect_typo_suspicions(sel_data, source_text=combined, unanimous_llm_passes=1)
            if agreed
            else []
        )
        for susp in suspicions_single:
            warn_line = f"⚠ {susp.reason_ru}"
            if warn_line not in sel_warns:
                sel_warns.append(warn_line)
        selected = ParseOutcome(
            data=sel_data,
            source=first.source,
            warnings=sel_warns,
            usage=total_usage,
            provider=first.provider,
            provider_label=first.provider_label,
            model=first.model,
            llm_mode=first.llm_mode,
            typo_suspicions=suspicions_single,
            prepared_text=combined,
            prepared_images=list(image_data_urls),
            base_warnings=list(base_warnings),
        )

    return ConsensusResult(
        agreed=agreed,
        pass_outcomes=ordered_outcomes,
        pass_targets=pass_targets,
        discrepancies=discrepancies,
        selected_outcome=_with_check(selected, combined),
        total_usage=total_usage,
        round_number=round_number,
        prepared_text=combined,
        prepared_images=image_data_urls,
        base_warnings=base_warnings,
    )


def recheck_consensus_discrepancies(
    consensus: ConsensusResult,
    cfg: dict[str, Any] | None = None,
    *,
    key_secret: str = "",
    progress: Callable[[str], None] | None = None,
) -> ConsensusResult:
    """
    Повторный параллельный вызов тех же проходов («Попробуй разобраться ещё раз»)
    с инъекцией в промпт задания сосредоточиться именно на спорных пунктах.
    """
    focus_prompt = build_discrepancy_focus_prompt(consensus)
    return run_multipass_consensus(
        cfg=cfg,
        targets=consensus.pass_targets,
        key_secret=key_secret,
        progress=progress,
        focus_instruction=focus_prompt,
        prior_usage=consensus.total_usage,
        round_number=consensus.round_number + 1,
        prepared_input=(
            consensus.prepared_text,
            consensus.prepared_images,
            consensus.base_warnings,
        ),
    )


def build_typo_suspicion_focus_prompt(
    suspicions: Sequence[TypoSuspicion],
    *,
    extra_attention_notes: Sequence[str] | None = None,
    round_number: int = 2,
) -> str:
    """
    Формирует прицельную инъекцию промпта на зону внимания (подозрение на опечатку или
    геометрическую аномалию) БЕЗ давления «подогнать ответ под замыкание».
    """
    lines: list[str] = [
        f"TARGETED ATTENTION-ZONE VERIFICATION (ROUND #{round_number}):",
        "Our survey geometry engine detected a closure/geometry suspicion in the extracted calls.",
        "Zoom in with extreme care on the exact attention zone(s) below in the attached document:",
    ]
    for idx, susp in enumerate(suspicions, start=1):
        if susp.segment_index > 0 and susp.suggested_value:
            lines.append(
                f"  {idx}. ATTENTION ON SIDE #{susp.segment_index}: previously read as "
                f"'{susp.original_value}' (leaves closure gap {susp.closure_before_ft:.3f} ft; "
                f"'{susp.suggested_value}' would close to {susp.closure_after_ft:.3f} ft, "
                f"character difference {susp.digit_pair})."
            )
        else:
            lines.append(f"  {idx}. ATTENTION ZONE: {susp.reason_ru}")
    for note in extra_attention_notes or ():
        lines.append(f"  - GEOMETRY CHECKPOINT: {note}")

    lines.extend(
        [
            "",
            "STRICT ANTI-HALLUCINATION & VERBATIM VERIFICATION RULES:",
            "1. Re-read the exact digits, decimal points, fractional inches, degrees/minutes/seconds, "
            "and N/S/E/W quadrant letters at the flagged side(s) AND check adjacent sides/angles "
            "(also verify whether a small jog/chamfer segment was missed or a building/setback number was confused with a lot line).",
            "2. DO NOT GUESS OR FORCE CLOSURE! If the source PDF/photo genuinely prints the original number "
            "(for example, if it really says '54' and NOT '56'), YOU MUST OUTPUT '54' AGAIN! "
            "Never substitute a clearly printed number just to make the polygon close!",
            "3. Only change a value if magnified visual/text inspection proves the previous reading misread "
            "a glyph in the source document.",
            "4. In `anomaly_note` (in Russian), explicitly report what exact digits/letters are printed "
            "in the source document in this attention zone and your conclusion.",
        ]
    )
    return "\n".join(lines)


def recheck_typo_suspicion(
    previous_outcome: ParseOutcome,
    cfg: dict[str, Any] | None = None,
    *,
    targets: Sequence[PassTarget] | None = None,
    primary_provider: str | None = None,
    primary_model: str | None = None,
    primary_api_key: str | None = None,
    key_secret: str = "",
    extra_attention_notes: Sequence[str] | None = None,
    round_number: int = 2,
    progress: Callable[[str], None] | None = None,
) -> ConsensusResult | ParseOutcome:
    """
    Запускает дополнительный раунд проходов LLM (1, 2 или 3 прохода в зависимости от конфигурации)
    с прицельной инъекцией промпта на зону подозрительной стороны/опечатки, переиспользуя уже
    подготовленные страницы PDF / фотографии без повторного рендеринга.
    """
    cfg_copy = copy.deepcopy(cfg) if cfg is not None else load_config()
    focus_prompt = build_typo_suspicion_focus_prompt(
        previous_outcome.typo_suspicions,
        extra_attention_notes=extra_attention_notes,
        round_number=round_number,
    )
    prep = (
        previous_outcome.prepared_text,
        list(previous_outcome.prepared_images),
        list(previous_outcome.base_warnings),
    )
    eff_targets = (
        list(targets)
        if targets is not None
        else build_pass_targets(
            cfg_copy,
            primary_provider=primary_provider,
            primary_model=primary_model,
            primary_api_key=primary_api_key,
        )
    )
    if len(eff_targets) >= 2:
        return run_multipass_consensus(
            cfg=cfg_copy,
            targets=eff_targets,
            ask_on_doubt=True,
            key_secret=key_secret,
            progress=progress,
            focus_instruction=focus_prompt,
            prior_usage=previous_outcome.usage,
            round_number=round_number,
            prepared_input=prep,
        )
    t1 = eff_targets[0]
    return parse_legal_description_full(
        cfg=cfg_copy,
        ask_on_doubt=True,
        use_llm=True,
        provider=t1.provider,
        model=t1.model,
        api_key=t1.api_key,
        key_secret=key_secret,
        progress=progress,
        focus_instruction=focus_prompt,
        prepared_input=prep,
        prior_usage=previous_outcome.usage,
    )

