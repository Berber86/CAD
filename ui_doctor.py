"""
ИИ-доктор браузера (UI Doctor) для автопотока Шага 0.

Вызывается только как «скорая помощь», когда штатная детерминированная
автоматика браузера упёрлась в неожиданный сбой или застряла (вкладку
перекрыл баннер/попап, подвис просмотрщик, не прожалась кнопка, сменилась
разметка формы).

Модель по умолчанию — Hydra ``gpt-6-luna`` с ``reasoning_effort = "medium"``.
Работает короткими раундами:
- не более ``MAX_ROUNDS`` (2) раундов на один сбой;
- не более ``MAX_COMMANDS_PER_ROUND`` (4) безопасных команд за раунд
  (клик по координатам окна ``0..1000``, двойной клик, ввод текста,
  разрешённая клавиша, пауза);
- проверка принадлежности и фокуса целевого окна браузера перед каждым
  действием, защита от клика по кнопке закрытия окна и мгновенный отказ
  при проверке Cloudflare / CAPTCHA;
- подробное журналирование всех гипотез, идей для последующей
  автоматизации, команд, исходов и снимков экрана (``UI_DOCTOR_LOG.jsonl``
  и ``UI_DOCTOR_*.png``) в папку задания.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Sequence

import browser_save
import llm_parser


DOCTOR_PROVIDER = "hydra"
DOCTOR_MODEL = "gpt-6-luna"
DOCTOR_REASONING = "medium"
MAX_ROUNDS = 2
MAX_COMMANDS_PER_ROUND = 4
MIN_PAUSE_SEC = 0.15
MAX_PAUSE_SEC = 5.0
MAX_WAIT_PAUSE_SEC = 8.0
MAX_TEXT_LEN = 200
MAX_INCIDENTS_PER_SESSION = 6
DOCTOR_TIMEOUT_SEC = 120.0
LOG_FILE_NAME = "UI_DOCTOR_LOG.jsonl"

ALLOWED_KEYS: tuple[str, ...] = (
    "Enter",
    "Escape",
    "Tab",
    "F5",
    "BackSpace",
    "Down",
    "Up",
    "Home",
    "Delete",
    "Ctrl+S",
    "Ctrl+A",
    "Ctrl+L",
    "Ctrl+T",
    "Alt+Left",
)
_KEY_CANONICAL = {name.lower(): name for name in ALLOWED_KEYS}
_KEY_ALIASES = {
    "return": "Enter",
    "esc": "Escape",
    "backspace": "BackSpace",
    "arrowdown": "Down",
    "arrowup": "Up",
    "del": "Delete",
    "ctrl+s": "Ctrl+S",
    "control+s": "Ctrl+S",
    "ctrl+a": "Ctrl+A",
    "control+a": "Ctrl+A",
    "ctrl+l": "Ctrl+L",
    "control+l": "Ctrl+L",
    "ctrl+t": "Ctrl+T",
    "control+t": "Ctrl+T",
    "alt+left": "Alt+Left",
    "alt+arrowleft": "Alt+Left",
}


class DoctorStopped(RuntimeError):
    """Пользователь нажал «Стоп» во время работы ИИ-доктора."""


@dataclass(frozen=True)
class DoctorAction:
    """Одна безопасная команда ИИ-доктора."""

    cmd: str  # "click" | "double_click" | "type" | "key" | "wait"
    x: int | None = None
    y: int | None = None
    text: str = ""
    clear_first: bool = True
    press_enter: bool = False
    key: str = ""
    pause: float = 0.6
    note: str = ""

    def describe(self) -> str:
        if self.cmd in {"click", "double_click"}:
            tag = "двойной клик" if self.cmd == "double_click" else "клик"
            base = f"{tag} ({self.x}, {self.y})"
        elif self.cmd == "type":
            preview = self.text if len(self.text) <= 32 else self.text[:29] + "…"
            enter_note = "+Enter" if self.press_enter else ""
            base = f"ввод {preview!r}{enter_note}"
        elif self.cmd == "key":
            base = f"клавиша {self.key}"
        else:
            base = "пауза"
        tail = f" [{self.note}]" if self.note else ""
        return f"{base} → пауза {self.pause:g}с{tail}"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"cmd": self.cmd, "pause": round(self.pause, 2)}
        if self.x is not None and self.y is not None:
            payload["x"] = self.x
            payload["y"] = self.y
        if self.text:
            payload["text"] = self.text
            payload["clear_first"] = self.clear_first
            payload["press_enter"] = self.press_enter
        if self.key:
            payload["key"] = self.key
        if self.note:
            payload["note"] = self.note
        return payload


@dataclass(frozen=True)
class DoctorPlan:
    """Разобранный ответ модели за один раунд."""

    status: str  # "act" | "resolved" | "give_up"
    diagnosis: str
    plan_idea: str
    give_up_reason: str = ""
    actions: tuple[DoctorAction, ...] = ()


@dataclass
class DoctorRoundRecord:
    """Фактический протокол одного раунда лечения."""

    round_no: int
    diagnosis: str
    plan_idea: str
    status: str
    give_up_reason: str = ""
    screenshot_before: str = ""
    screenshot_after: str = ""
    proposed_actions: list[dict[str, Any]] = field(default_factory=list)
    executed_actions: list[dict[str, Any]] = field(default_factory=list)
    verified: bool = False
    verify_detail: Any = None
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "round": self.round_no,
            "status": self.status,
            "diagnosis": self.diagnosis,
            "plan_idea": self.plan_idea,
            "give_up_reason": self.give_up_reason,
            "screenshot_before": self.screenshot_before,
            "screenshot_after": self.screenshot_after,
            "proposed_actions": list(self.proposed_actions),
            "executed_actions": list(self.executed_actions),
            "verified": bool(self.verified),
            "error": self.error,
        }


@dataclass
class DoctorOutcome:
    """Итог обращения к ИИ-доктору по одному сбою."""

    resolved: bool
    acted: bool = False
    gave_up: bool = False
    give_up_reason: str = ""
    skipped_reason: str = ""
    rounds_used: int = 0
    verify_result: Any = None
    rounds: list[DoctorRoundRecord] = field(default_factory=list)
    log_path: Path | None = None
    usages: list[llm_parser.TokenUsage] = field(default_factory=list)

    @property
    def last_diagnosis(self) -> str:
        for item in reversed(self.rounds):
            if item.diagnosis:
                return item.diagnosis
        return ""

    @property
    def last_plan_idea(self) -> str:
        for item in reversed(self.rounds):
            if item.plan_idea:
                return item.plan_idea
        return ""


DOCTOR_SYSTEM_PROMPT = """You are UI Doctor for a Windows CAD/deed-intake desktop app that automates a browser window.
You receive ONE screenshot of the browser window (and brief context about what failed and what state is expected).
Return ONE valid JSON object only (no markdown, no code fences) with this exact shape:
{
  "status": "act" | "resolved" | "give_up",
  "diagnosis": "short clear diagnosis in Russian of what is on screen and why automation got stuck",
  "plan_idea": "short concrete idea in Russian for developers on how to automate this case reliably in Python code later",
  "give_up_reason": "empty unless status == give_up (e.g. cloudflare_captcha, login_required, wrong_site, broken_server)",
  "actions": [
    {
      "cmd": "click" | "double_click" | "type" | "key" | "wait",
      "x": 0..1000,
      "y": 0..1000,
      "text": "...",
      "clear_first": true,
      "press_enter": false,
      "key": "Enter" | "Escape" | "Tab" | "F5" | "BackSpace" | "Down" | "Up" | "Home" | "Delete" | "Ctrl+S" | "Ctrl+A" | "Ctrl+L" | "Ctrl+T" | "Alt+Left",
      "pause": 0.2..5.0,
      "note": "short reason in Russian"
    }
  ]
}

Strict rules:
1. Coordinate space: x and y are integers 0..1000 relative to the attached browser window screenshot (0,0 = top-left; 1000,1000 = bottom-right). NEVER use pixel coordinates!
2. Maximum 4 actions per round. Prefer minimal, surgical recovery steps (e.g. dismiss modal/cookie banner, click Save/Download/Search/OK button, focus an input, press Escape or F5, wait for loading spinner).
3. Put realistic pauses ("pause" in seconds) after actions that trigger page loads, dropdowns, or dialogs.
4. Safety: NEVER click the window close/minimize/maximize buttons in the top-right corner (x >= 910 and y <= 45). NEVER try to solve Cloudflare, Turnstile, or CAPTCHA challenges — if any human verification/captcha appears, return status="give_up", give_up_reason="cloudflare_captcha", actions=[].
5. If an explicit server rate-limit or error banner like "HTTP 429 Too Many Requests", "Too Many Requests", "HTTP 405 Method Not Allowed", "403 Forbidden", or "503 Service Unavailable" is visible over the document/viewer, NEVER spam Save/Download/OK clicks again (that extends the block); return status="give_up", give_up_reason="http_429_rate_limit" (or "broken_server"), actions=[].
6. If the desired end state is ALREADY achieved on the screenshot, return status="resolved", actions=[].
7. Always fill "diagnosis" and "plan_idea" so engineers can inspect logs and turn recurring fixes into deterministic code."""


def enabled_in_config(cfg: Mapping[str, Any] | None) -> bool:
    """Читает флаг ``deed_intake.ai_doctor_enabled`` из настроек (по умолчанию True)."""
    if not isinstance(cfg, Mapping):
        return True
    intake = cfg.get("deed_intake")
    if not isinstance(intake, Mapping):
        return True
    raw = intake.get("ai_doctor_enabled")
    if raw is None:
        return True
    return bool(raw)


def _doctor_request_cfg(cfg: Mapping[str, Any] | None) -> dict[str, Any]:
    """Копия конфига с принудительной моделью Hydra ``gpt-6-luna`` и ``medium``."""
    out = dict(cfg) if isinstance(cfg, Mapping) else {}
    api = dict(out.get("api") or {})
    api["max_retries"] = 0
    api["timeout_sec"] = DOCTOR_TIMEOUT_SEC
    providers = dict(api.get("providers") or {})
    hydra_cfg = dict(providers.get(DOCTOR_PROVIDER) or {})
    reasoning = dict(hydra_cfg.get("reasoning_by_model") or {})
    reasoning[DOCTOR_MODEL] = DOCTOR_REASONING
    hydra_cfg["reasoning_by_model"] = reasoning
    providers[DOCTOR_PROVIDER] = hydra_cfg
    api["providers"] = providers
    out["api"] = api
    return out


def resolve_hydra_key(
    cfg: Mapping[str, Any] | None,
    *,
    key_secret: str = "",
    explicit_provider: str = "",
    explicit_api_key: str = "",
) -> str | None:
    """Аккуратно достаёт ключ Hydra из настроек, .env или открытого сеанса."""
    if str(explicit_provider or "").strip().lower() == DOCTOR_PROVIDER and explicit_api_key:
        return str(explicit_api_key).strip()
    base_cfg = _doctor_request_cfg(cfg)
    try:
        target = llm_parser.resolve_api_target(
            base_cfg,
            provider=DOCTOR_PROVIDER,
            model=DOCTOR_MODEL,
            key_secret=key_secret,
        )
    except Exception:  # noqa: BLE001 - отсутствие/блокировка ключа не должна ронять этап
        return None
    key = str(target.get("api_key") or "").strip()
    return key or None


def _clamp_int(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = round(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    return max(low, min(high, num))


def _clamp_pause(value: Any, *, allow_wait: bool = False) -> float:
    default = 0.7
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")):
        return default
    cap = MAX_WAIT_PAUSE_SEC if allow_wait else MAX_PAUSE_SEC
    return max(MIN_PAUSE_SEC, min(cap, num))


def _is_forbidden_window_corner(x: int, y: int) -> bool:
    """Верхний правый угол окна — кнопки свернуть/развернуть/закрыть браузер."""
    return x >= 910 and y <= 45


def _canonical_key(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    low = re.sub(r"\s+", "", text).lower()
    if low in _KEY_CANONICAL:
        return _KEY_CANONICAL[low]
    if low in _KEY_ALIASES:
        return _KEY_ALIASES[low]
    return None


def _clean_text(raw: Any) -> str:
    text = str(raw or "")
    cleaned = "".join(ch for ch in text if ord(ch) >= 32)
    return cleaned[:MAX_TEXT_LEN]


def parse_doctor_response(data: Mapping[str, Any]) -> DoctorPlan:
    """Строго валидирует и нормализует JSON-ответ ИИ-доктора."""
    if not isinstance(data, Mapping):
        raise ValueError("Ответ ИИ-доктора не является JSON-объектом.")
    raw_status = str(data.get("status") or "act").strip().lower()
    if raw_status not in {"act", "resolved", "give_up"}:
        raw_status = "act"
    diagnosis = _clean_text(data.get("diagnosis") or "").strip()[:500]
    plan_idea = _clean_text(data.get("plan_idea") or "").strip()[:500]
    give_up_reason = _clean_text(data.get("give_up_reason") or "").strip()[:160]

    actions: list[DoctorAction] = []
    raw_actions = data.get("actions")
    if raw_status == "act" and isinstance(raw_actions, Sequence) and not isinstance(raw_actions, (str, bytes)):
        for item in raw_actions:
            if len(actions) >= MAX_COMMANDS_PER_ROUND:
                break
            if not isinstance(item, Mapping):
                continue
            cmd = str(
                item.get("cmd") or item.get("command") or item.get("action") or item.get("type") or ""
            ).strip().lower().replace("-", "_")
            note = _clean_text(item.get("note") or item.get("reason") or "").strip()[:160]
            if cmd in {"click", "left_click", "double_click", "dblclick"}:
                x = _clamp_int(item.get("x"), 6, 994)
                y = _clamp_int(item.get("y"), 6, 994)
                if x is None or y is None or _is_forbidden_window_corner(x, y):
                    continue
                canonical_cmd = "double_click" if cmd in {"double_click", "dblclick"} else "click"
                actions.append(DoctorAction(
                    cmd=canonical_cmd,
                    x=x,
                    y=y,
                    pause=_clamp_pause(item.get("pause")),
                    note=note,
                ))
            elif cmd in {"type", "input", "fill", "text"}:
                text = _clean_text(item.get("text") or item.get("value") or "")
                if not text:
                    continue
                actions.append(DoctorAction(
                    cmd="type",
                    text=text,
                    clear_first=bool(item.get("clear_first", True)),
                    press_enter=bool(item.get("press_enter", False)),
                    pause=_clamp_pause(item.get("pause")),
                    note=note,
                ))
            elif cmd in {"key", "press", "hotkey", "shortcut"}:
                key_name = _canonical_key(item.get("key") or item.get("name") or item.get("shortcut"))
                if not key_name:
                    continue
                actions.append(DoctorAction(
                    cmd="key",
                    key=key_name,
                    pause=_clamp_pause(item.get("pause")),
                    note=note,
                ))
            elif cmd in {"wait", "sleep", "pause"}:
                actions.append(DoctorAction(
                    cmd="wait",
                    pause=_clamp_pause(item.get("pause") or item.get("seconds"), allow_wait=True),
                    note=note,
                ))
    if raw_status == "give_up":
        actions = []
    return DoctorPlan(
        status=raw_status,
        diagnosis=diagnosis,
        plan_idea=plan_idea,
        give_up_reason=give_up_reason,
        actions=tuple(actions),
    )


def _safe_slug(text: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in str(text or ""))
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned[:48] or "item"


def _grab_window_to_file(hwnd: int, destination: Path) -> Path | None:
    """Делает снимок целевого окна и сохраняет в PNG."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    image = browser_save.grab_window_image(hwnd)
    if image is None:
        return None
    try:
        if image.width < 200 or image.height < 150:
            return None
        image.convert("RGB").save(destination, format="PNG", optimize=True)
        return destination
    except Exception:  # noqa: BLE001
        return None


def _default_ask_doctor(
    *,
    image_path: Path,
    user_text: str,
    cfg: dict[str, Any],
    api_key: str,
    key_secret: str,
    on_usage: Callable[[llm_parser.TokenUsage], None] | None,
) -> tuple[dict[str, Any], llm_parser.TokenUsage | None]:
    urls, _notes = llm_parser.render_image_files_base64(
        [image_path], max_side_px=1600, enhance_scan=False, output_format="jpeg",
    )
    data, usage = llm_parser.ask_llm_json(
        DOCTOR_SYSTEM_PROMPT,
        user_text,
        cfg,
        image_data_urls=urls,
        api_key=api_key,
        provider=DOCTOR_PROVIDER,
        model=DOCTOR_MODEL,
        key_secret=key_secret,
        task_label=f"ИИ-доктор ({DOCTOR_MODEL} / {DOCTOR_REASONING})",
        attempts=2,
        on_usage=on_usage,
    )
    return data, usage


def _build_user_prompt(
    *,
    stage: str,
    goal: str,
    symptom: str,
    item_id: str,
    window_title: str,
    bounds: tuple[int, int, int, int],
    round_no: int,
    max_rounds: int,
    history: Sequence[DoctorRoundRecord],
) -> str:
    width = max(1, bounds[2] - bounds[0])
    height = max(1, bounds[3] - bounds[1])
    lines = [
        f"Stage: {stage}",
        f"Item ID / label: {item_id or '-'}",
        f"Round: {round_no} of {max_rounds}",
        f"Browser window title: {window_title!r}",
        f"Window size (pixels): {width}x{height}",
        f"Expected goal: {goal}",
        f"Failure / symptom: {symptom}",
    ]
    if history:
        lines.append("Previous rounds tried on this same incident:")
        for prev in history:
            acts = "; ".join(
                str(act.get("cmd"))
                + (f"({act.get('x')},{act.get('y')})" if "x" in act else "")
                + (f"[{act.get('key')}]" if act.get("key") else "")
                for act in prev.executed_actions
            ) or "none"
            lines.append(
                f"  - Round {prev.round_no}: status={prev.status}, "
                f"diagnosis={prev.diagnosis!r}, actions=[{acts}], verified={prev.verified}"
            )
        lines.append("Do not repeat the exact same ineffective clicks; adapt based on the updated screenshot.")
    return "\n".join(lines)


def _sleep_checked(seconds: float, sleep_fn: Callable[[float], None], should_stop: Callable[[], bool] | None) -> None:
    remaining = max(0.0, float(seconds))
    while remaining > 0.0:
        if should_stop is not None and should_stop():
            raise DoctorStopped("ИИ-доктор остановлен пользователем.")
        chunk = min(remaining, 0.2)
        sleep_fn(chunk)
        remaining -= chunk


def _append_log_entry(folder: Path | None, entry: dict[str, Any]) -> Path | None:
    if folder is None:
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / LOG_FILE_NAME
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return path
    except OSError:
        return None


def _window_title_for(hwnd: int, windows: Sequence[browser_save.BrowserWindow]) -> str:
    for win in windows:
        if int(win.handle) == int(hwnd):
            return str(win.title or "")
    return ""


def _is_supported_target(hwnd: int, windows: Sequence[browser_save.BrowserWindow]) -> bool:
    for win in windows:
        if int(win.handle) == int(hwnd):
            return browser_save.is_supported_browser(win.executable, win.image_path)
    return False


def _focus_ok_for_action(
    hwnd: int,
    *,
    focus_fn: Callable[[int], bool],
    active_handle_fn: Callable[[], int],
    windows_fn: Callable[[], Sequence[browser_save.BrowserWindow]],
) -> bool:
    """Активирует окно перед действием и проверяет, что фокус не ушёл в чужую программу."""
    active_pre = int(active_handle_fn() or 0)
    if active_pre and active_pre != int(hwnd):
        try:
            for win in windows_fn():
                if (
                    int(win.handle) == active_pre
                    and browser_save.is_supported_browser(win.executable, win.image_path)
                    and browser_save.looks_like_save_dialog(win.title)
                ):
                    return True
        except Exception:  # noqa: BLE001
            pass
    if not focus_fn(hwnd):
        return False
    active = int(active_handle_fn() or 0)
    if active == int(hwnd):
        return True
    # Допускаем открытый диалог «Сохранить как» браузера
    if active:
        try:
            for win in windows_fn():
                if int(win.handle) == active and browser_save.looks_like_save_dialog(win.title):
                    return True
        except Exception:  # noqa: BLE001
            pass
    return False


def run_ui_doctor(
    *,
    stage: str,
    goal: str,
    symptom: str,
    hwnd: int | None,
    cfg: Mapping[str, Any] | None,
    key_secret: str = "",
    explicit_provider: str = "",
    explicit_api_key: str = "",
    folder: str | Path | None = None,
    item_id: str = "",
    verify_fn: Callable[[], Any] | None = None,
    max_rounds: int = MAX_ROUNDS,
    progress: Callable[[str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_usage: Callable[[llm_parser.TokenUsage], None] | None = None,
    # Инъекции для автономного тестирования без Win32 и сети:
    ask_fn: Callable[..., tuple[dict[str, Any], llm_parser.TokenUsage | None]] | None = None,
    windows_fn: Callable[[], Sequence[browser_save.BrowserWindow]] | None = None,
    active_handle_fn: Callable[[], int] | None = None,
    bounds_fn: Callable[[int], tuple[int, int, int, int] | None] | None = None,
    focus_fn: Callable[[int], bool] | None = None,
    grab_fn: Callable[[int, Path], Path | None] | None = None,
    click_fn: Callable[[int, int, int], bool] | None = None,
    double_click_fn: Callable[[int, int, int], bool] | None = None,
    type_fn: Callable[[str], bool] | None = None,
    key_fn: Callable[[str], bool] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DoctorOutcome:
    """
    Запускает до ``max_rounds`` (максимум 2) раундов диагностики и восстановления UI.

    На каждом раунде:
    1) делает снимок окна браузера (сохраняется на диск в ``folder``),
    2) спрашивает Hydra ``gpt-6-luna`` (``medium``) о гипотезе, идее для кода
       и до 4 безопасных командах с паузами,
    3) выполняет команды с жёсткой проверкой фокуса целевого окна и лимитов,
    4) перепроверяет целевое состояние через ``verify_fn()``.

    В конце записывает полный отчёт (идеи + команды + исходы + пути к PNG)
    в ``UI_DOCTOR_LOG.jsonl``.
    """
    def say(line: str) -> None:
        if progress is not None:
            try:
                progress(line)
            except Exception:  # noqa: BLE001
                pass

    def check_stop() -> None:
        if should_stop is not None and should_stop():
            raise DoctorStopped("ИИ-доктор остановлен пользователем.")

    check_stop()
    rounds_limit = max(1, min(int(max_rounds or MAX_ROUNDS), MAX_ROUNDS))
    win_list_fn = windows_fn or browser_save.list_windows
    act_handle_fn = active_handle_fn or browser_save.active_window_handle
    get_bounds_fn = bounds_fn or browser_save.window_bounds
    bring_focus_fn = focus_fn or browser_save.foreground
    save_shot_fn = grab_fn or _grab_window_to_file
    do_click_fn = click_fn or (
        lambda target_h, px, py: browser_save.click_browser_window(
            target_h, px, py, verify_active_after=False,
        )
    )
    do_dbl_click_fn = double_click_fn or browser_save.double_click_browser_window
    do_type_fn = type_fn or browser_save.type_text
    do_key_fn = key_fn or browser_save.press_named_key

    # Если передан api_key из ask_fn-теста — позволяем тестам подменять ask_fn без реального ключа
    api_key = resolve_hydra_key(
        cfg,
        key_secret=key_secret,
        explicit_provider=explicit_provider,
        explicit_api_key=explicit_api_key,
    )
    if not api_key and ask_fn is None:
        say(
            f"ИИ-доктор ({DOCTOR_MODEL}): нет открытого ключа Hydra — "
            "пропускаю лечение и оставляю обычный ручной шаг."
        )
        return DoctorOutcome(resolved=False, skipped_reason="missing_hydra_key")

    if ask_fn is None and not browser_save.available() and windows_fn is None:
        return DoctorOutcome(resolved=False, skipped_reason="platform_unavailable")

    # Проверяем, вдруг цель уже достигнута до первого снимка
    if verify_fn is not None:
        try:
            initial_check = verify_fn()
            if initial_check:
                return DoctorOutcome(resolved=True, verify_result=initial_check)
        except DoctorStopped:
            raise
        except Exception:  # noqa: BLE001
            pass

    target_hwnd = int(hwnd or 0)
    try:
        current_windows = list(win_list_fn())
    except Exception:  # noqa: BLE001
        current_windows = []
    if not target_hwnd and current_windows:
        picked = browser_save.pick_browser_window(
            current_windows, int(act_handle_fn() or 0), remember=False,
        )
        if picked is not None:
            target_hwnd = int(picked.handle)

    if not target_hwnd:
        say(f"ИИ-доктор ({stage}): окно браузера для диагностики не найдено.")
        return DoctorOutcome(resolved=False, skipped_reason="no_browser_window")

    # Быстрая страховка: не тратим деньги, если на закреплённом окне видна Cloudflare
    title_now = _window_title_for(target_hwnd, current_windows)
    was_save_dialog = bool(title_now and browser_save.looks_like_save_dialog(title_now))
    target_browser_key = ""
    for win in current_windows:
        if int(win.handle) == int(target_hwnd):
            target_browser_key = browser_save.browser_key(win.executable, win.image_path)
            break
    if title_now and browser_save.looks_like_cloudflare_page(title_now):
        say(f"ИИ-доктор ({stage}): заголовок окна показывает проверку Cloudflare — не трогаю.")
        return DoctorOutcome(
            resolved=False,
            gave_up=True,
            give_up_reason="cloudflare_captcha",
            skipped_reason="cloudflare_title",
        )

    artifact_dir = Path(folder) if folder is not None else None
    request_cfg = _doctor_request_cfg(cfg)
    slug = _safe_slug(item_id or stage)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    ask_impl = ask_fn or _default_ask_doctor
    usages: list[llm_parser.TokenUsage] = []
    rounds_records: list[DoctorRoundRecord] = []
    acted_any = False
    resolved = False
    gave_up = False
    give_up_reason = ""
    verify_result: Any = None

    def _rebind_target(live_windows: Sequence[browser_save.BrowserWindow]) -> bool:
        """Переподхватывает живое окно того же браузера, если диалог/попап закрылся после действий."""
        nonlocal target_hwnd, title_now, was_save_dialog
        if not (acted_any or was_save_dialog):
            return False
        eligible = [
            w for w in live_windows
            if browser_save.is_supported_browser(w.executable, w.image_path)
            and not browser_save.looks_like_save_dialog(w.title)
        ]
        if not eligible:
            return False
        same_browser = (
            [w for w in eligible if browser_save.browser_key(w.executable, w.image_path) == target_browser_key]
            if target_browser_key else []
        )
        pool = same_browser or eligible
        picked_next = browser_save.pick_browser_window(
            pool, int(act_handle_fn() or 0), preferred="auto", remember=False,
        )
        if picked_next is None:
            return False
        target_hwnd = int(picked_next.handle)
        title_now = str(picked_next.title or "")
        was_save_dialog = False
        return True

    say(
        f"ИИ-доктор ({DOCTOR_PROVIDER} {DOCTOR_MODEL}, {DOCTOR_REASONING}): "
        f"подключаюсь к сбою [{stage}] (до {rounds_limit} раундов)…"
    )

    def finalize_log() -> Path | None:
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "stage": stage,
            "item_id": str(item_id or ""),
            "goal": goal,
            "symptom": symptom,
            "model": f"{DOCTOR_PROVIDER}:{DOCTOR_MODEL}({DOCTOR_REASONING})",
            "hwnd": target_hwnd,
            "window_title": title_now,
            "resolved": resolved,
            "acted": acted_any,
            "gave_up": gave_up,
            "give_up_reason": give_up_reason,
            "rounds_used": len(rounds_records),
            "rounds": [item.to_dict() for item in rounds_records],
            "usage": {
                "calls": len(usages),
                "prompt_tokens": sum(int(u.prompt_tokens or 0) for u in usages if u.available),
                "completion_tokens": sum(int(u.completion_tokens or 0) for u in usages if u.available),
                "total_tokens": sum(int(u.total_tokens or 0) for u in usages if u.available),
            },
        }
        return _append_log_entry(artifact_dir, entry)

    for round_no in range(1, rounds_limit + 1):
        check_stop()
        try:
            current_windows = list(win_list_fn())
        except Exception:  # noqa: BLE001
            current_windows = []
        if current_windows and not _is_supported_target(target_hwnd, current_windows):
            if not _rebind_target(current_windows):
                # Если конкретное окно закрылось/не нашлось, не кликаем вслепую
                rounds_records.append(DoctorRoundRecord(
                    round_no=round_no,
                    diagnosis="",
                    plan_idea="",
                    status="aborted",
                    error="целевое окно браузера больше не найдено среди поддерживаемых браузеров",
                ))
                break
        title_now = _window_title_for(target_hwnd, current_windows) or title_now
        if title_now and browser_save.looks_like_cloudflare_page(title_now):
            gave_up = True
            give_up_reason = "cloudflare_captcha"
            say(f"ИИ-доктор [раунд {round_no}/{rounds_limit}]: появилась проверка Cloudflare — прекращаю.")
            break

        if not bring_focus_fn(target_hwnd):
            active_now = int(act_handle_fn() or 0)
            active_dlg = next(
                (
                    w for w in current_windows
                    if int(w.handle) == active_now
                    and browser_save.is_supported_browser(w.executable, w.image_path)
                    and browser_save.looks_like_save_dialog(w.title)
                    and (
                        not target_browser_key
                        or browser_save.browser_key(w.executable, w.image_path) == target_browser_key
                    )
                ),
                None,
            )
            if active_dlg is not None:
                target_hwnd = int(active_dlg.handle)
                title_now = str(active_dlg.title or "")
                was_save_dialog = True
            else:
                rounds_records.append(DoctorRoundRecord(
                    round_no=round_no,
                    diagnosis="",
                    plan_idea="",
                    status="aborted",
                    error="не удалось вывести целевое окно браузера на передний план",
                ))
                break
        bounds = get_bounds_fn(target_hwnd)
        if bounds is None or (bounds[2] - bounds[0]) < 200 or (bounds[3] - bounds[1]) < 150:
            rounds_records.append(DoctorRoundRecord(
                round_no=round_no,
                diagnosis="",
                plan_idea="",
                status="aborted",
                error="размеры целевого окна недоступны или окно свёрнуто",
            ))
            break

        with tempfile.TemporaryDirectory(prefix="tsai_ui_doc_") as tmpdir:
            if artifact_dir is not None:
                before_path = artifact_dir / f"UI_DOCTOR_{stage}_{slug}_r{round_no}_before_{stamp}.png"
            else:
                before_path = Path(tmpdir) / f"before_r{round_no}.png"
            captured = save_shot_fn(target_hwnd, before_path)
            if captured is None or not Path(captured).is_file():
                rounds_records.append(DoctorRoundRecord(
                    round_no=round_no,
                    diagnosis="",
                    plan_idea="",
                    status="aborted",
                    error="не удалось снять снимок окна браузера",
                ))
                break

            prompt_text = _build_user_prompt(
                stage=stage,
                goal=goal,
                symptom=symptom,
                item_id=item_id,
                window_title=title_now,
                bounds=bounds,
                round_no=round_no,
                max_rounds=rounds_limit,
                history=rounds_records,
            )
            try:
                raw_reply, usage = ask_impl(
                    image_path=Path(captured),
                    user_text=prompt_text,
                    cfg=request_cfg,
                    api_key=api_key or "",
                    key_secret=key_secret,
                    on_usage=on_usage,
                )
            except DoctorStopped:
                raise
            except Exception as exc:  # noqa: BLE001
                say(f"ИИ-доктор [раунд {round_no}/{rounds_limit}]: модель не ответила ({exc}).")
                rounds_records.append(DoctorRoundRecord(
                    round_no=round_no,
                    diagnosis="",
                    plan_idea="",
                    status="error",
                    screenshot_before=str(captured) if artifact_dir is not None else "",
                    error=str(exc),
                ))
                break

            if usage is not None:
                usages.append(usage)

            try:
                plan = parse_doctor_response(raw_reply)
            except Exception as exc:  # noqa: BLE001
                say(f"ИИ-доктор [раунд {round_no}/{rounds_limit}]: некорректный JSON ответа ({exc}).")
                rounds_records.append(DoctorRoundRecord(
                    round_no=round_no,
                    diagnosis="",
                    plan_idea="",
                    status="error",
                    screenshot_before=str(captured) if artifact_dir is not None else "",
                    error=f"bad_response: {exc}",
                ))
                break

            round_rec = DoctorRoundRecord(
                round_no=round_no,
                diagnosis=plan.diagnosis,
                plan_idea=plan.plan_idea,
                status=plan.status,
                give_up_reason=plan.give_up_reason,
                screenshot_before=str(captured) if artifact_dir is not None else "",
                proposed_actions=[act.to_dict() for act in plan.actions],
            )
            if plan.diagnosis:
                say(f"ИИ-доктор [раунд {round_no}/{rounds_limit}] гипотеза: {plan.diagnosis}")
            if plan.plan_idea:
                say(f"ИИ-доктор [раунд {round_no}/{rounds_limit}] идея для автоматизации: {plan.plan_idea}")

            if plan.status == "give_up":
                gave_up = True
                give_up_reason = plan.give_up_reason or "doctor_gave_up"
                say(
                    f"ИИ-доктор [раунд {round_no}/{rounds_limit}]: сдаюсь ({give_up_reason}) — "
                    "без вмешательства в экран."
                )
                rounds_records.append(round_rec)
                break

            if plan.status == "resolved":
                if verify_fn is not None:
                    try:
                        verify_result = verify_fn()
                    except DoctorStopped:
                        raise
                    except Exception:  # noqa: BLE001
                        verify_result = None
                resolved = bool(verify_result) if verify_fn is not None else True
                round_rec.verified = resolved
                round_rec.verify_detail = verify_result
                rounds_records.append(round_rec)
                if resolved:
                    say(f"ИИ-доктор [раунд {round_no}/{rounds_limit}]: цель подтверждена.")
                    break
                # Модель подумала, что уже всё готово, но verify_fn ещё False — даём 2-й раунд если остался
                say(f"ИИ-доктор [раунд {round_no}/{rounds_limit}]: цель пока не подтвердилась.")
                continue

            if not plan.actions:
                say(f"ИИ-доктор [раунд {round_no}/{rounds_limit}]: нет безопасных команд для выполнения.")
                rounds_records.append(round_rec)
                break

            say(
                f"ИИ-доктор [раунд {round_no}/{rounds_limit}] команды ({len(plan.actions)}): "
                + "; ".join(act.describe() for act in plan.actions)
            )

            # Выполняем до 4 команд раунда строго внутри целевого окна
            try:
                for act in plan.actions:
                    check_stop()
                    if act.cmd == "wait":
                        _sleep_checked(act.pause, sleep_fn, should_stop)
                        round_rec.executed_actions.append({**act.to_dict(), "ok": True})
                        continue

                    try:
                        live_wins_cmd = list(win_list_fn())
                    except Exception:  # noqa: BLE001
                        live_wins_cmd = []
                    if live_wins_cmd and not _is_supported_target(target_hwnd, live_wins_cmd):
                        if not _rebind_target(live_wins_cmd):
                            round_rec.executed_actions.append({
                                **act.to_dict(),
                                "ok": False,
                                "fail_reason": "target_closed",
                            })
                            round_rec.error = "целевое окно браузера закрылось и заменить его не удалось"
                            break

                    if not _focus_ok_for_action(
                        target_hwnd,
                        focus_fn=bring_focus_fn,
                        active_handle_fn=act_handle_fn,
                        windows_fn=win_list_fn,
                    ):
                        round_rec.executed_actions.append({
                            **act.to_dict(),
                            "ok": False,
                            "fail_reason": "focus_lost",
                        })
                        round_rec.error = "потерян фокус целевого окна браузера перед командой"
                        break

                    live_bounds = get_bounds_fn(target_hwnd)
                    if (
                        live_bounds is None
                        or (live_bounds[2] - live_bounds[0]) < 200
                        or (live_bounds[3] - live_bounds[1]) < 150
                    ):
                        round_rec.executed_actions.append({
                            **act.to_dict(),
                            "ok": False,
                            "fail_reason": "invalid_bounds",
                        })
                        round_rec.error = "недоступны координаты окна браузера"
                        break

                    ok = False
                    extra: dict[str, Any] = {}
                    if act.cmd in {"click", "double_click"}:
                        assert act.x is not None and act.y is not None
                        win_w = live_bounds[2] - live_bounds[0]
                        win_h = live_bounds[3] - live_bounds[1]
                        px = int(live_bounds[0] + round((act.x / 1000.0) * win_w))
                        py = int(live_bounds[1] + round((act.y / 1000.0) * win_h))
                        extra = {"px": px, "py": py}
                        if act.cmd == "double_click":
                            ok = bool(do_dbl_click_fn(target_hwnd, px, py))
                        else:
                            ok = bool(do_click_fn(target_hwnd, px, py))
                    elif act.cmd == "type":
                        if act.clear_first:
                            do_key_fn("Ctrl+A")
                            _sleep_checked(0.05, sleep_fn, should_stop)
                        ok = bool(do_type_fn(act.text))
                        if ok and act.press_enter:
                            _sleep_checked(0.1, sleep_fn, should_stop)
                            ok = bool(do_key_fn("Enter"))
                    elif act.cmd == "key":
                        ok = bool(do_key_fn(act.key))

                    round_rec.executed_actions.append({**act.to_dict(), **extra, "ok": ok})
                    if ok:
                        acted_any = True
                    _sleep_checked(act.pause, sleep_fn, should_stop)
            except DoctorStopped:
                round_rec.error = "stopped_by_user"
                rounds_records.append(round_rec)
                finalize_log()
                raise

            if artifact_dir is not None and round_rec.executed_actions:
                try:
                    live_wins_after = list(win_list_fn())
                except Exception:  # noqa: BLE001
                    live_wins_after = []
                if live_wins_after and not _is_supported_target(target_hwnd, live_wins_after):
                    _rebind_target(live_wins_after)
                after_path = artifact_dir / f"UI_DOCTOR_{stage}_{slug}_r{round_no}_after_{stamp}.png"
                saved_after = save_shot_fn(target_hwnd, after_path)
                if saved_after is not None:
                    round_rec.screenshot_after = str(saved_after)

            if verify_fn is not None:
                try:
                    verify_result = verify_fn()
                except DoctorStopped:
                    rounds_records.append(round_rec)
                    finalize_log()
                    raise
                except Exception:  # noqa: BLE001
                    verify_result = None
                round_rec.verified = bool(verify_result)
                round_rec.verify_detail = verify_result
                if round_rec.verified:
                    resolved = True
                    rounds_records.append(round_rec)
                    say(f"ИИ-доктор [раунд {round_no}/{rounds_limit}]: сбой успешно устранён!")
                    break
            rounds_records.append(round_rec)

    log_path = finalize_log()
    if not resolved and not gave_up and rounds_records:
        say(
            f"ИИ-доктор [{stage}]: за {len(rounds_records)} раунд(а) автоматически исправить не удалось; "
            f"журнал сохранён ({log_path.name if log_path else LOG_FILE_NAME})."
        )
    return DoctorOutcome(
        resolved=resolved,
        acted=acted_any,
        gave_up=gave_up,
        give_up_reason=give_up_reason,
        rounds_used=len(rounds_records),
        verify_result=verify_result,
        rounds=rounds_records,
        log_path=log_path,
        usages=usages,
    )


class UiDoctorSession:
    """Общий счётчик и фабрика вызовов ИИ-доктора на один запуск автопотока."""

    def __init__(
        self,
        *,
        cfg: Mapping[str, Any] | None,
        key_secret: str = "",
        explicit_provider: str = "",
        explicit_api_key: str = "",
        folder: str | Path | None = None,
        progress: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        on_usage: Callable[[llm_parser.TokenUsage], None] | None = None,
        max_incidents: int = MAX_INCIDENTS_PER_SESSION,
        max_rounds: int = MAX_ROUNDS,
        ask_fn: Callable[..., tuple[dict[str, Any], llm_parser.TokenUsage | None]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.key_secret = key_secret
        self.explicit_provider = explicit_provider
        self.explicit_api_key = explicit_api_key
        self.folder = Path(folder) if folder is not None else None
        self.progress = progress
        self.should_stop = should_stop
        self.on_usage = on_usage
        self.max_incidents = max(1, int(max_incidents or MAX_INCIDENTS_PER_SESSION))
        self.max_rounds = max(1, min(int(max_rounds or MAX_ROUNDS), MAX_ROUNDS))
        self.ask_fn = ask_fn
        self._lock = threading.Lock()
        self.incidents_used = 0
        self.usages: list[llm_parser.TokenUsage] = []

    def has_key(self) -> bool:
        if self.ask_fn is not None:
            return True
        return bool(resolve_hydra_key(
            self.cfg,
            key_secret=self.key_secret,
            explicit_provider=self.explicit_provider,
            explicit_api_key=self.explicit_api_key,
        ))

    def __call__(
        self,
        *,
        stage: str,
        goal: str,
        symptom: str,
        hwnd: int | None = None,
        folder: str | Path | None = None,
        item_id: str = "",
        verify_fn: Callable[[], Any] | None = None,
        **overrides: Any,
    ) -> DoctorOutcome:
        with self._lock:
            if self.incidents_used >= self.max_incidents:
                if self.progress is not None:
                    try:
                        self.progress(
                            f"ИИ-доктор ({stage}): лимит обращений за один автопоток "
                            f"({self.max_incidents}) исчерпан — пропускаю."
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return DoctorOutcome(resolved=False, skipped_reason="session_incident_cap")
            self.incidents_used += 1

        def collect_usage(usage: llm_parser.TokenUsage) -> None:
            with self._lock:
                self.usages.append(usage)
            if self.on_usage is not None:
                self.on_usage(usage)

        return run_ui_doctor(
            stage=stage,
            goal=goal,
            symptom=symptom,
            hwnd=hwnd,
            cfg=self.cfg,
            key_secret=self.key_secret,
            explicit_provider=self.explicit_provider,
            explicit_api_key=self.explicit_api_key,
            folder=folder if folder is not None else self.folder,
            item_id=item_id,
            verify_fn=verify_fn,
            max_rounds=self.max_rounds,
            progress=self.progress,
            should_stop=self.should_stop,
            on_usage=collect_usage,
            ask_fn=self.ask_fn,
            **overrides,
        )
