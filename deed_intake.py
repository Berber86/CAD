"""
Шаг 0: собрать описания участка — одна кнопка от block/lot до папки файлов.

Модуль связывает готовые куски в один проход. Источник — по району, и
правила одного сайта на другой не переносятся:

* Staten Island / Richmond County → Richmond County Clerk (``rcclerk.py``,
  первый настроенный вариант): ``rcclerk.results_url`` → страница списка;
* Manhattan, Bronx, Brooklyn, Queens → ACRIS (``acris.py`` + читалка
  ``acris_viewer.py``): прямой запрос списка сразу по 99 строк, документ —
  дискета Save → OK в настоящем браузере, PDF — из «Загрузок».

Дальше русло одно:

1. страница списка документов участка;
2. ``rcclerk.parse_document_rows`` + ``rcclerk.choose_documents`` → что качать
   (Deed новее 2015 года, иначе свежая Mortgage с 2015 года и древний Deed как старый;
   нашему лоту — свежий и старый, соседу — свежий);
3. ``rcclerk.download_with_fallback`` → лестница «прямо → браузер → человек»;
4. ``deed_pages`` + ``deed_store`` → страницы описания, обрезанная копия, имя,
   паспорт, ``_manifest.json``.

Сеть, OCR и браузер здесь не вызываются напрямую: их передают параметрами
(``fetch_list``, ``downloader``, ``page_finder``). Поэтому весь проход, включая
аварии, проверяется тестами без интернета и без GUI.

Соседи на этом шаге вводятся **руками** и помечаются ролью «сосед»: номер лота
в поле — и файл получит имя ``LOT 30 NEW.pdf``. Автоматическое определение
соседей по геометрии города — отдельная тема (решение заказчика 15.11.2026).
"""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

import acris
import acris_viewer
import deed_pages
import deed_store
import ocr_pages
import rcclerk

#: Папка описаний внутри папки проекта (как в схеме шага).
DESCR_DIR_NAME = "01_описания"

#: Сколько ждать появления PDF в «Загрузках» (Клерк и читалка ACRIS одинаково).
#: 45 с хватает на проверку Cloudflare и сохранение; «долгая капча» на странице
#: «Данные» возвращает прежние 300 с для обоих источников.
PDF_WAIT_SEC = 45.0
PDF_WAIT_LONG_SEC = 300.0

#: Режимы открытия документов ACRIS:
#: - ``auto`` — сначала прямая ссылка читалки, при любом сбое (включая HTTP 429) —
#:   запасной путь через общий список и клик ``IMG`` в браузере;
#: - ``list_img`` — сначала поиск в браузере и клик ``IMG`` в списке;
#: - ``direct`` — только прямая ссылка (кроме свежих без ``document_id``).
ACRIS_OPEN_MODES = ("auto", "list_img", "direct")

Progress = Callable[[str], None]
StopCheck = Callable[[], bool]

#: ``downloader(строка списка, куда скачать)`` → путь (или ``(путь, ступень)``).
Downloader = Callable[[rcclerk.DeedRow, Path], object]
#: ``fetch_list(block, lot)`` → HTML страницы списка.
ListFetcher = Callable[[int, int], str]
#: ``page_finder(pdf)`` → ``deed_pages.DescriptionPages``.
PageFinder = Callable[[Path], deed_pages.DescriptionPages]
#: ``acris_fetch_page(код района, block, lot, страница)`` → HTML результатов ACRIS.
AcrisPageFetcher = Callable[[int, int, int, int], str]
#: ``acris_id_fetcher(crfn)`` → document_id документа ACRIS.
AcrisIdFetcher = Callable[[str], str]
#: ``acris_open_data_fetcher(код района, block, lot)`` → строки списка из NYC Open Data.
AcrisOpenDataFetcher = Callable[[int, int, int], list[acris.AcrisRow]]


class IntakeCancelled(RuntimeError):
    """Пользователь нажал «Стоп» — собранное остаётся, проход прекращается."""


def parse_lot_list(text: str | Iterable[int]) -> list[int]:
    """
    Номера лотов из поля «соседи»: ``"30, 28 35"`` → ``[28, 30, 35]``.

    Мусор — ошибка, а не тихий пропуск: молча потерять соседа дороже, чем
    показать человеку, что он вписал.
    """
    if isinstance(text, str):
        tokens = [chunk for chunk in text.replace(";", ",").replace(" ", ",").split(",") if chunk.strip()]
    else:
        tokens = [str(item) for item in text]
    lots: set[int] = set()
    for token in tokens:
        try:
            value = int(str(token).strip())
        except (TypeError, ValueError):
            raise ValueError(f"«{token}» — не номер лота") from None
        if value <= 0:
            raise ValueError(f"номер лота должен быть положительным: {value}")
        lots.add(value)
    return sorted(lots)


@dataclass
class IntakeOutcome:
    """Что получилось из прохода Шага 0."""

    folder: Path
    records: list[deed_store.StoredDeed] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)   # чего не хватает и почему
    notes: list[str] = field(default_factory=list)     # что произошло по ходу
    page_search_skipped: bool = False

    @property
    def ok(self) -> bool:
        """Наш участок собран хотя бы одним документом."""
        return any(record.role == "our" for record in self.records)

    @property
    def our_records(self) -> list[deed_store.StoredDeed]:
        return [record for record in self.records if record.role == "our"]

    def report(self, *, include_notes: bool = True) -> str:
        """Короткий отчёт для экрана Шага 0 (и для журнала).

        ``include_notes=False`` удобно для GUI, где события уже выведены отдельными
        строками с точным временем и не должны дублироваться без временных меток.
        """
        lines: list[str] = [f"Папка описаний: {self.folder}"]
        if self.records:
            lines.append("")
            lines.append("Собрано:")
            lines.extend(f"  • {record.file}"
                         + (f" — {record.doc_type} от {record.doc_date}" if record.doc_type else "")
                         + (f", описание стр. {record.pages}" if record.pages else
                            (", полный PDF (страницы ищет Шаг 1)" if self.page_search_skipped
                             else ", страницы описания не найдены"))
                         for record in self.records)
        else:
            lines.append("")
            lines.append("Ни одного документа собрать не удалось.")
        if self.missing:
            lines.append("")
            lines.append("Чего не хватает:")
            lines.extend(f"  • {item}" for item in self.missing)
        if include_notes and self.notes:
            lines.append("")
            lines.append("Как шло:")
            lines.extend(f"  • {item}" for item in self.notes)
        return "\n".join(lines)


def _default_fetch_list(block: int, lot: int) -> str:
    return rcclerk.fetch_list_html(block, lot)


def _default_downloader(row: rcclerk.DeedRow, destination: Path) -> tuple[Path, str]:
    return rcclerk.download_with_fallback(row.endorsement_id, destination)


def make_downloader(
    *,
    auto_save=None,
    downloads_dir: str | Path | None = None,
    base_url: str = rcclerk.BASE_URL,
    progress: Progress | None = None,
    should_stop: StopCheck | None = None,
    watch_timeout: float | None = None,
    fail_dir: str | Path | None = None,
    ui_doctor=None,
):
    """
    Загрузчик по лестнице; при поддержке Windows безопасно нажимает Ctrl+S в
    браузере только после того, как просмотрщик PDF уже загружен.

    ``fail_dir`` — папка задания: аварийные снимки CLERK_FAIL и снимки
    «доктора» браузера должны лежать рядом с заданием, а не во временных
    файлах, иначе по живому прогону нечего разбирать.
    """

    def download(row: rcclerk.DeedRow, destination: Path) -> tuple[Path, str]:
        options: dict = {"base": base_url}
        if downloads_dir is not None:
            options["downloads_dir"] = downloads_dir
        if progress is not None:
            options["on_step"] = progress  # шаги лестницы видны в журнале Шага 0
        if should_stop is not None:
            options["should_stop"] = should_stop  # «Стоп» прерывает ожидание сразу
        if auto_save is not None:
            options["auto_save"] = auto_save
        if watch_timeout is not None:
            options["watch_timeout"] = float(watch_timeout)  # «долгая капча»: 300 вместо 45
        if ui_doctor is not None:
            options["ui_doctor"] = ui_doctor
        shot_dir = Path(fail_dir) if fail_dir is not None else Path(destination).parent
        options["fail_dir"] = shot_dir

        def doctor(endorsement_id: int | str) -> None:
            pinned = None
            handle_fn = getattr(auto_save, "window_handle", None)
            if callable(handle_fn):
                try:
                    pinned = handle_fn(endorsement_id)
                except Exception:  # noqa: BLE001
                    pinned = None
            rcclerk.browser_doctor(
                endorsement_id, folder=shot_dir, emit=progress, target_handle=pinned,
            )

        options["prompt_operator"] = doctor
        return rcclerk.download_with_fallback(row.endorsement_id, destination, **options)

    return download


def normalize_acris_open_mode(value: object) -> str:
    """Нормализует настройку открытия документов ACRIS (``auto`` / ``list_img`` / ``direct``)."""
    raw = str(value or "").strip().lower()
    if raw in {"list_img", "list", "img", "browser", "browser_list"}:
        return "list_img"
    if raw in {"direct", "url"}:
        return "direct"
    return "auto"


def acris_open_mode_from_config(cfg: object) -> str:
    """Читает ``deed_intake.acris_open_mode`` из словаря настроек."""
    if not isinstance(cfg, dict):
        return "auto"
    section = cfg.get("deed_intake")
    if not isinstance(section, dict):
        return "auto"
    return normalize_acris_open_mode(section.get("acris_open_mode"))


def _is_acris_rate_limit(exc: BaseException) -> bool:
    if getattr(exc, "reason", "") == "rate_limit" or bool(getattr(exc, "rate_limited", False)):
        return True
    return acris_viewer._is_rate_limit_error(str(exc))  # noqa: SLF001


def _looks_like_acris_doc_id(value: str) -> bool:
    return bool(re.fullmatch(r"(?:\d{16}|[A-Za-z]{1,4}_\d{6,20})", str(value or "").strip()))


def make_acris_downloader(
    *,
    downloads_dir: str | Path | None = None,
    progress: Progress | None = None,
    should_stop: StopCheck | None = None,
    viewer_download=None,
    warmup_url: str | None = None,
    crfn_opener=None,
    row_opener=None,
    row_meta: dict[str, acris.AcrisRow] | None = None,
    browser_fallback: bool = True,
    open_mode: str = "auto",
    download_wait_sec: float | None = None,
    fail_dir: str | Path | None = None,
    ui_doctor=None,
):
    """
    Загрузчик ACRIS: читалка в настоящем браузере (дискета Save → OK),
    PDF забирается из «Загрузок». Строка здесь — адаптированная
    ``rcclerk.DeedRow``, у которой ``endorsement_id`` — это ``document_id``.
    ``warmup_url`` — глубокая ссылка поиска по этому лоту: если читалка по
    прямой ссылке покажет HTTP 405 (нет серверной сессии поиска), загрузчик
    сначала откроет поиск в браузере и повторит.

    Запасной путь (``acris_browser`` — форма BBL → список → клик ``IMG``):
    1) включается сразу, если ``endorsement_id`` — не ``document_id``, а CRFN
       (свежего документа ещё нет в NYC Open Data);
    2) при ``browser_fallback=True`` (в режиме ``auto``) автоматически страхует
       прямую ссылку: если ``DocumentImageView`` не сработал (включая HTTP 429),
       запускается открытие строки из общего списка кликом ``IMG``;
    3) в режиме ``list_img`` идёт через общий список первым шагом.
    """
    download_it = viewer_download or acris_viewer.download_pdf_via_viewer
    mode = normalize_acris_open_mode(open_mode)

    def _say(message: str) -> None:
        if progress is not None:
            progress(message)

    def download(row: rcclerk.DeedRow, destination: Path) -> tuple[Path, str]:
        options: dict = {
            "downloads_dir": downloads_dir,
            "progress": progress,
            "should_stop": should_stop,
        }
        if warmup_url:
            options["warmup_url"] = warmup_url
        if download_wait_sec is not None:
            options["download_wait_sec"] = float(download_wait_sec)  # «долгая капча»: 300 вместо 45
        if fail_dir is not None:
            options["fail_dir"] = fail_dir
        if ui_doctor is not None:
            options["ui_doctor"] = ui_doctor

        endorsement = str(row.endorsement_id or "").strip()
        has_doc_id = _looks_like_acris_doc_id(endorsement)
        meta = row_meta.get(endorsement) if isinstance(row_meta, dict) else None
        has_list_opener = row_opener is not None or crfn_opener is not None

        def run_direct() -> tuple[Path, str]:
            return download_it(
                acris.document_image_url(endorsement), destination, **options,
            )

        def run_list_opener(fallback_from: rcclerk.ManualStepNeeded | None = None) -> tuple[Path, str]:
            list_options = dict(options)
            list_options.pop("warmup_url", None)
            try:
                if row_opener is not None:
                    return row_opener(row, meta, destination, list_options)
                if crfn_opener is not None:
                    crfn_key = (
                        meta.crfn
                        if (meta is not None and meta.crfn)
                        else ("" if has_doc_id else endorsement)
                    )
                    return crfn_opener(crfn_key, destination, list_options)
            except rcclerk.DownloadStopped:
                raise
            except rcclerk.ManualStepNeeded as list_manual:
                if fallback_from is not None:
                    combined_reason = (
                        "rate_limit"
                        if (_is_acris_rate_limit(list_manual) or _is_acris_rate_limit(fallback_from))
                        else (fallback_from.reason or list_manual.reason)
                    )
                    raise rcclerk.ManualStepNeeded(
                        f"{fallback_from} Запасной путь через список ACRIS тоже не сработал: {list_manual}",
                        url=list_manual.url or fallback_from.url,
                        folder=fallback_from.folder or list_manual.folder,
                        reason=combined_reason,
                    ) from list_manual
                raise
            except Exception as exc:  # noqa: BLE001
                if "остановлено пользователем" in str(exc).lower():
                    raise rcclerk.DownloadStopped(str(exc)) from exc
                if _is_acris_rate_limit(exc):
                    rate_msg = f"сервер ACRIS временно ограничил частоту запросов ({exc})."
                    if fallback_from is not None:
                        raise rcclerk.ManualStepNeeded(
                            f"{fallback_from} Запасной путь через список ACRIS тоже упёрся в ограничение частоты: {exc}",
                            url=fallback_from.url or (acris.document_image_url(endorsement) if has_doc_id else acris.search_page_url()),
                            folder=fallback_from.folder or downloads_dir,
                            reason="rate_limit",
                        ) from exc
                    raise rcclerk.ManualStepNeeded(
                        rate_msg,
                        url=acris.document_image_url(endorsement) if has_doc_id else acris.search_page_url(),
                        folder=downloads_dir,
                        reason="rate_limit",
                    ) from exc
                if fallback_from is not None:
                    raise rcclerk.ManualStepNeeded(
                        f"{fallback_from} Запасной путь через список ACRIS тоже не сработал: {exc}",
                        url=fallback_from.url,
                        folder=fallback_from.folder,
                        reason="rate_limit" if _is_acris_rate_limit(fallback_from) else fallback_from.reason,
                    ) from exc
                raise rcclerk.ManualStepNeeded(
                    f"не удалось открыть документ через список ACRIS ({exc}).",
                    url=acris.document_image_url(endorsement) if has_doc_id else acris.search_page_url(),
                    folder=downloads_dir,
                    reason="browser_list",
                ) from exc
            raise rcclerk.ManualStepNeeded(
                f"NYC Open Data не знает CRFN {endorsement or '?'} — document_id не получить; "
                "откройте документ в ACRIS вручную (кнопка IMG) и скачайте PDF.",
            )

        if not has_doc_id:
            if not has_list_opener:
                raise rcclerk.ManualStepNeeded(
                    f"NYC Open Data не знает CRFN {endorsement or '?'} — document_id не получить; "
                    "откройте документ в ACRIS вручную (кнопка IMG) и скачайте PDF.",
                )
            return run_list_opener()

        if mode == "list_img" and has_list_opener:
            try:
                return run_list_opener()
            except rcclerk.ManualStepNeeded as list_exc:
                _say("открытие через список ACRIS не сработало — пробую прямую ссылку документа…")
                try:
                    return run_direct()
                except rcclerk.ManualStepNeeded as direct_exc:
                    combined_reason = (
                        "rate_limit"
                        if (_is_acris_rate_limit(list_exc) or _is_acris_rate_limit(direct_exc))
                        else (direct_exc.reason or list_exc.reason)
                    )
                    raise rcclerk.ManualStepNeeded(
                        f"{list_exc} Прямая ссылка документа тоже не сработала: {direct_exc}",
                        url=direct_exc.url or list_exc.url,
                        folder=direct_exc.folder or list_exc.folder,
                        reason=combined_reason,
                    ) from direct_exc

        try:
            return run_direct()
        except rcclerk.ManualStepNeeded as direct_exc:
            if mode == "direct" or not browser_fallback or not has_list_opener:
                raise
            has_row_locator = bool(
                row_opener is not None
                or (meta is not None and (meta.crfn or meta.reel_pg_file or (meta.doc_type and (meta.doc_date or meta.recorded))))
                or (not has_doc_id and endorsement)
            )
            if not has_row_locator:
                raise
            if _is_acris_rate_limit(direct_exc):
                _say("прямая ссылка ограничена (HTTP 429) — пробую 2-й путь через общий список ACRIS и клик IMG…")
            else:
                _say("прямая ссылка не дала документ — пробую запасной путь через общий список ACRIS и клик IMG…")
            return run_list_opener(fallback_from=direct_exc)

    return download


def _default_page_finder(
    pdf: Path, *, dpi: int = ocr_pages.DEFAULT_DPI, progress: Progress | None = None,
) -> deed_pages.DescriptionPages:
    return deed_pages.find_description_pages(pdf, dpi=dpi, progress=progress)


def _row_label(row: rcclerk.DeedRow) -> str:
    """«DEED (Поступок) №2640217 от 2022-09-03» — вид, слово сайта, номер и дата."""
    kind = row.kind if row.kind != rcclerk.KIND_OTHER else "документ"
    site_word = f" ({row.doc_type})" if row.doc_type and row.doc_type.upper() != kind else ""
    when = row.doc_date.isoformat() if row.doc_date else "без даты"
    return f"{kind}{site_word} №{row.endorsement_id} от {when}"


def _acris_row_label(row: acris.AcrisRow) -> str:
    """ACRIS log label that distinguishes the public CRFN from image document_id."""
    kind = row.kind if row.kind != rcclerk.KIND_OTHER else "документ"
    site_word = f" ({row.doc_type})" if row.doc_type and row.doc_type.upper() != kind else ""
    ids = []
    if row.crfn:
        ids.append(f"CRFN {row.crfn}")
    if row.document_id and row.document_id != row.crfn:
        ids.append(f"document_id {row.document_id}")
    if not ids:
        ids.append("ID неизвестен")
    doc_date = row.doc_date or (row.recorded.date() if row.recorded else None)
    when = doc_date.isoformat() if doc_date else "без даты"
    return f"{kind}{site_word} {'; '.join(ids)} от {when}"


def is_richmond_borough(value: object) -> bool:
    """Only explicit Staten Island/Richmond County identifies this clerk site."""
    import re
    text = re.sub(r"\s+", " ", str(value or "").strip()).casefold()
    return text in {"staten island", "staten island, ny", "staten island, new york",
                    "richmond county", "richmond county, ny", "richmond county, new york"}


def acris_borough_code(value: object) -> int | None:
    """Код района ACRIS (1–4) или ``None``, если район не для ACRIS."""
    try:
        return acris.borough_code(value)
    except (TypeError, ValueError):
        return None


def step0_source_name(borough: object) -> str:
    """Какой сайт собирает этот район: ``"Richmond County Clerk"``, ``"ACRIS"`` или ``""``."""
    if is_richmond_borough(borough):
        return "Richmond County Clerk"
    if acris_borough_code(borough) is not None:
        return "ACRIS"
    return ""


def collect_deeds(
    *,
    block: int | str,
    lot: int | str,
    borough: str = "",
    identity_by_lot: dict[str, dict] | None = None,
    neighbours: Sequence[int] | str = (),
    folder: str | Path | None = None,
    base_url: str = rcclerk.BASE_URL,
    with_old_for_neighbour: bool = False,
    fetch_list: ListFetcher | None = None,
    list_browser: ListFetcher | None = None,
    downloader: Downloader | None = None,
    acris_fetch_page: AcrisPageFetcher | None = None,
    acris_downloader: Downloader | None = None,
    acris_id_fetcher: AcrisIdFetcher | None = None,
    acris_open_data_fetcher: AcrisOpenDataFetcher | None = None,
    acris_open_mode: str = "auto",
    auto_save=None,
    ocr_dpi: int = ocr_pages.DEFAULT_DPI,
    downloads_dir: str | Path | None = None,
    page_finder: PageFinder | None = None,
    search_pages: bool = True,
    progress: Progress | None = None,
    should_stop: StopCheck | None = None,
    on_record: Callable[[deed_store.StoredDeed], None] | None = None,
    pdf_wait_sec: float | None = None,
    include_our: bool = True,
    ui_doctor=None,
) -> IntakeOutcome:
    """
    Собирает описания нашего участка и соседей в ``folder`` (по умолчанию
    ``01_описания`` в текущей папке).

    ``include_our=False`` — собрать только соседей: так автопоток докачивает
    соседей отдельным проходом после того, как наш участок уже скачан ранним
    проходом (номера соседей нейронки назвали позже).

    ``on_record`` вызывается сразу после сохранения каждого документа:
    автопоток в этот момент запускает поиск страниц и разбор этого PDF, не
    дожидаясь скачивания остальных файлов.

    Авария одного документа не отменяет остальные: проход идёт дальше, а причина
    попадает в ``missing``/``notes`` — так человек видит и то, что собралось, и
    что именно надо доделать руками.

    ``auto_save`` — безопасный хук, который ждёт загруженный PDF в браузере и
    отправляет Ctrl+S однократно; ``downloads_dir`` — папка «Загрузки».

    Источник выбирается по району: Staten Island / Richmond County — Клерк
    округа Richmond (``rcclerk``), Manhattan/Bronx/Brooklyn/Queens — ACRIS
    (``acris`` + ``acris_viewer``). Другой район — ``ValueError``: данные не
    должны попадать на чужой сайт.

    Когда прямой метод списка мёртв (сеть, истёкший сертификат, Cloudflare),
    Richmond-маршрут открывает список в настоящем браузере и разбирает
    сохранённую страницу; ``list_browser`` подменяет этот резерв, а подменённый
    ``fetch_list`` заменяет стадию списка целиком.
    """
    if not isinstance(search_pages, bool):
        raise ValueError("search_pages must be boolean")
    block_no = int(block)
    lot_no = int(lot)
    if block_no <= 0 or lot_no <= 0:
        raise ValueError("block and lot must be positive")
    if is_richmond_borough(borough):
        return _collect_deeds_richmond(
            block_no=block_no, lot_no=lot_no, borough=borough,
            identity_by_lot=identity_by_lot, neighbours=neighbours, folder=folder,
            base_url=base_url, with_old_for_neighbour=with_old_for_neighbour,
            fetch_list=fetch_list, list_browser=list_browser, downloader=downloader, auto_save=auto_save,
            ocr_dpi=ocr_dpi, downloads_dir=downloads_dir, page_finder=page_finder,
            search_pages=search_pages, progress=progress, should_stop=should_stop,
            on_record=on_record, pdf_wait_sec=pdf_wait_sec, include_our=include_our,
            ui_doctor=ui_doctor,
        )
    code = acris_borough_code(borough)
    if code is None:
        raise ValueError(
            "укажите район: Staten Island / Richmond County (Richmond County Clerk) "
            "или Manhattan, Bronx, Brooklyn, Queens (ACRIS)"
        )
    return _collect_deeds_acris(
        code=code, block_no=block_no, lot_no=lot_no, borough=borough,
        identity_by_lot=identity_by_lot, neighbours=neighbours, folder=folder,
        with_old_for_neighbour=with_old_for_neighbour,
        acris_fetch_page=acris_fetch_page, acris_downloader=acris_downloader,
        acris_id_fetcher=acris_id_fetcher,
        acris_open_data_fetcher=acris_open_data_fetcher,
        acris_open_mode=acris_open_mode,
        downloads_dir=downloads_dir,
        ocr_dpi=ocr_dpi, page_finder=page_finder,
        search_pages=search_pages, progress=progress, should_stop=should_stop,
        on_record=on_record, pdf_wait_sec=pdf_wait_sec, include_our=include_our,
        ui_doctor=ui_doctor,
    )


def _collect_deeds_richmond(
    *,
    block_no: int,
    lot_no: int,
    borough: str = "",
    identity_by_lot: dict[str, dict] | None = None,
    neighbours: Sequence[int] | str = (),
    folder: str | Path | None = None,
    base_url: str = rcclerk.BASE_URL,
    with_old_for_neighbour: bool = False,
    fetch_list: ListFetcher | None = None,
    list_browser: ListFetcher | None = None,
    downloader: Downloader | None = None,
    auto_save=None,
    ocr_dpi: int = ocr_pages.DEFAULT_DPI,
    downloads_dir: str | Path | None = None,
    page_finder: PageFinder | None = None,
    search_pages: bool = True,
    progress: Progress | None = None,
    should_stop: StopCheck | None = None,
    on_record: Callable[[deed_store.StoredDeed], None] | None = None,
    pdf_wait_sec: float | None = None,
    include_our: bool = True,
    ui_doctor=None,
) -> IntakeOutcome:
    """Проход по Richmond County Clerk (Staten Island) — первый настроенный вариант.

    Если прямой запрос списка не проходит (Cloudflare, сеть, истёкший
    сертификат), список открывается в настоящем браузере и разбирается по
    сохранённой странице — ``list_browser`` подменяет этот резерв.
    """
    neighbour_lots = parse_lot_list(neighbours)
    target_dir = Path(folder) if folder is not None else Path.cwd() / DESCR_DIR_NAME
    target_dir.mkdir(parents=True, exist_ok=True)

    fetch = fetch_list or _default_fetch_list

    def fetch_list_in_browser(block: int, lot: int) -> str:
        return rcclerk.fetch_list_via_browser(
            block, lot,
            base=base_url, save_dir=target_dir,
            on_step=progress, should_stop=should_stop,
        )

    # Резерв списка через настоящий браузер живёт во встроенной цепочке: если
    # вызывающий подменил fetch_list, он владеет всей стадией списка целиком
    # (так сценарии тестируются без настоящего браузера).
    browser_fetch = list_browser
    if browser_fetch is None and fetch_list is None:
        browser_fetch = fetch_list_in_browser

    download = downloader or make_downloader(
        auto_save=auto_save, downloads_dir=downloads_dir, base_url=base_url,
        progress=progress, should_stop=should_stop, watch_timeout=pdf_wait_sec,
        fail_dir=target_dir, ui_doctor=ui_doctor,
    )
    find_pages = page_finder or (
        lambda pdf: _default_page_finder(pdf, dpi=ocr_dpi, progress=progress)
    )
    outcome = IntakeOutcome(folder=target_dir, page_search_skipped=not search_pages)

    def say(message: str) -> None:
        outcome.notes.append(message)
        if progress is not None:
            progress(message)

    def check_stop() -> None:
        if should_stop is not None and should_stop():
            raise IntakeCancelled("сбор описаний остановлен")

    plans: list[tuple[str, int]] = [("our", lot_no)] if include_our else []
    plans.extend(("neighbour", value) for value in neighbour_lots)
    if not plans:
        outcome.missing.append("не указан номер лота нашего участка")

    for role, lot_value in plans:
        check_stop()
        who = "наш участок" if role == "our" else "сосед"
        say(f"{who}: блок {block_no}, лот {lot_value} — читаю список документов…")
        try:
            html = fetch(block_no, lot_value)
        except Exception as exc:  # noqa: BLE001 - сеть бывает разной
            check_stop()
            if browser_fetch is not None:
                say(f"{who} (лот {lot_value}): прямой список не открылся ({exc}) — пробую резерв: открыть список в браузере…")
                try:
                    html = browser_fetch(block_no, lot_value)
                except rcclerk.DownloadStopped as stopped:
                    raise IntakeCancelled(str(stopped) or "сбор описаний остановлен") from stopped
                except Exception as browser_exc:  # noqa: BLE001 - браузер тоже может не ответить
                    check_stop()
                    heading = (
                        "список закрыт проверкой Cloudflare"
                        if isinstance(exc, rcclerk.CloudflareBlocked)
                        else "список не открылся"
                    )
                    outcome.missing.append(
                        f"{who} (лот {lot_value}): {heading} — {exc}; "
                        f"резерв через браузер тоже не удался — {browser_exc}"
                    )
                    continue
                say(f"{who} (лот {lot_value}): список прочитан через браузер")
            else:
                heading = (
                    "список закрыт проверкой Cloudflare"
                    if isinstance(exc, rcclerk.CloudflareBlocked)
                    else "список не открылся"
                )
                outcome.missing.append(f"{who} (лот {lot_value}): {heading} — {exc}")
                continue
        rows = rcclerk.parse_document_rows(html)
        if not rows:
            outcome.missing.append(
                f"{who} (лот {lot_value}): в списке нет строк документов — "
                f"страница пустая или устроена иначе: {rcclerk.results_url(block_no, lot_value, base=base_url)}"
            )
            continue
        listed = "; ".join(
            f"{row.doc_type or '?'} {row.doc_date.strftime('%d.%m.%Y') if row.doc_date else 'без даты'}"
            for row in rows
        )
        say(f"{who} (лот {lot_value}): строк в списке — {len(rows)}: {listed}")
        chosen = rcclerk.choose_documents(
            rows, role=role, with_old_for_neighbour=with_old_for_neighbour
        )
        if not chosen:
            outcome.missing.append(
                f"{who} (лот {lot_value}): ни Deed, ни Mortgage в списке нет "
                f"(строки: {', '.join(row.doc_type or '?' for row in rows[:6])})"
            )
            continue
        for row, tag in chosen:
            check_stop()
            outcome_item = _collect_one(
                block_no=block_no, lot_value=lot_value, role=role, row=row, tag=tag,
                borough=borough, identity=(identity_by_lot or {}).get(str(lot_value)),
                target_dir=target_dir, base_url=base_url,
                download=download, find_pages=find_pages if search_pages else None, ocr_dpi=ocr_dpi,
                say=say, missing=outcome.missing,
                on_record_will_report=on_record is not None,
            )
            if outcome_item is not None:
                outcome.records.append(outcome_item)
                if on_record is not None:
                    try:
                        on_record(outcome_item)
                    except Exception:  # noqa: BLE001 - конвейер не должен ронять сбор
                        say(f"  {outcome_item.file}: сразу запустить обработку не удалось — продолжу сбор")

    if outcome.records:
        deed_store.write_manifest(
            target_dir,
            block=block_no, lot=lot_no,
            missing=[{"reason": item} for item in outcome.missing],
        )
        say(
            f"документы соседей скачаны: {len(outcome.records)} шт."
            if not include_our else
            f"документы участка скачаны: {len(outcome.records)} шт."
        )
    if include_our and not outcome.ok \
            and not any("наш участок" in item for item in outcome.missing):
        outcome.missing.append("наш участок не собран")
    return outcome


#: Сколько страниц результатов ACRIS подряд готовы листать (по 99 строк).
_MAX_ACRIS_PAGES = 25


def _acris_as_clerk_row(row: acris.AcrisRow, index: int) -> rcclerk.DeedRow:
    """
    Строка ACRIS в виде строки Клерка — чтобы выбор Deed/Mortgage шёл тем же
    правилом (``rcclerk.choose_documents``). ``endorsement_id`` — document_id
    (пока не получен — CRFN); дата свежести — Doc Date, иначе Recorded/Filed.
    """
    doc_date = row.doc_date or (row.recorded.date() if row.recorded else None)
    return rcclerk.DeedRow(
        endorsement_id=row.document_id or row.crfn or row.reel_pg_file,
        doc_type=row.doc_type,
        doc_date=doc_date,
        index=index,
    )


def _fetch_acris_rows(
    code: int, block_no: int, lot_no: int, fetch_page: AcrisPageFetcher,
    *, on_first_page=None,
) -> list[acris.AcrisRow]:
    """Все строки лота: страницы по 99, пока ACRIS говорит, что есть дальше."""
    rows: list[acris.AcrisRow] = []
    seen: set[str] = set()
    for page_no in range(1, _MAX_ACRIS_PAGES + 1):
        html = fetch_page(code, block_no, lot_no, page_no)
        if page_no == 1 and on_first_page is not None:
            on_first_page(html)
        page = acris.parse_result_page(html)
        for row in page.rows:
            if row.crfn in seen:
                continue
            seen.add(row.crfn)
            rows.append(row)
        if not page.has_next or not page.rows:
            break
    return rows


def _page_text_snippet(html: str, limit: int = 180) -> str:
    """Первые слова текста страницы без тегов — образец для журнала при пустом разборе."""
    text = acris._TAG_RE.sub(" ", str(html or ""))  # noqa: SLF001 - общий разбор проекта
    return " ".join(text.split())[:limit]


def _collect_deeds_acris(
    *,
    code: int,
    block_no: int,
    lot_no: int,
    borough: str = "",
    identity_by_lot: dict[str, dict] | None = None,
    neighbours: Sequence[int] | str = (),
    folder: str | Path | None = None,
    with_old_for_neighbour: bool = False,
    acris_fetch_page: AcrisPageFetcher | None = None,
    acris_downloader: Downloader | None = None,
    acris_id_fetcher: AcrisIdFetcher | None = None,
    acris_open_data_fetcher: AcrisOpenDataFetcher | None = None,
    acris_open_mode: str = "auto",
    downloads_dir: str | Path | None = None,
    ocr_dpi: int = ocr_pages.DEFAULT_DPI,
    page_finder: PageFinder | None = None,
    search_pages: bool = True,
    progress: Progress | None = None,
    should_stop: StopCheck | None = None,
    on_record: Callable[[deed_store.StoredDeed], None] | None = None,
    pdf_wait_sec: float | None = None,
    include_our: bool = True,
    ui_doctor=None,
) -> IntakeOutcome:
    """
    Проход по ACRIS (Manhattan, Bronx, Brooklyn, Queens).

    Список — прямым запросом сразу по 99 строк; выбор Deed/Mortgage — тем же
    правилом, что у Клерка; ``document_id`` — по CRFN через NYC Open Data;
    документ — читалкой в браузере (дискета Save → OK, PDF из «Загрузок»).
    Дальше русло общее с Ричмондом: страницы описания, имя, паспорт, manifest.
    """
    neighbour_lots = parse_lot_list(neighbours)
    target_dir = Path(folder) if folder is not None else Path.cwd() / DESCR_DIR_NAME
    target_dir.mkdir(parents=True, exist_ok=True)

    fetch_page = acris_fetch_page or (
        lambda c, b, l, pg: acris.fetch_results_html(c, b, l, page=pg)
    )
    open_data_fetch = acris_open_data_fetcher or (
        acris.fetch_open_data_rows if acris_fetch_page is None else None
    )
    resolve_id = acris_id_fetcher or acris.fetch_document_id
    find_pages = page_finder or (
        lambda pdf: _default_page_finder(pdf, dpi=ocr_dpi, progress=progress)
    )
    outcome = IntakeOutcome(folder=target_dir, page_search_skipped=not search_pages)

    def say(message: str) -> None:
        outcome.notes.append(message)
        if progress is not None:
            progress(message)

    def check_stop() -> None:
        if should_stop is not None and should_stop():
            raise IntakeCancelled("сбор описаний остановлен")

    plans: list[tuple[str, int]] = [("our", lot_no)] if include_our else []
    plans.extend(("neighbour", value) for value in neighbour_lots)
    browser_docs_started = 0

    for role, lot_value in plans:
        check_stop()
        who = "наш участок" if role == "our" else "сосед"
        say(f"{who}: блок {block_no}, лот {lot_value} — читаю список документов в ACRIS…")
        first_page_html: list[str] = []
        rows: list[acris.AcrisRow] = []
        used_open_data = False
        used_browser_list = False
        direct_blocked = False
        list_errors: list[str] = []
        mode = normalize_acris_open_mode(acris_open_mode)

        def browser_list() -> list[acris.AcrisRow]:
            import acris_browser
            check_stop()
            say(f"{who} (лот {lot_value}): открываю поиск BBL в браузере и читаю список документов…")
            found = acris_browser.collect_bbl_documents(
                code, block_no, lot_value, progress=progress, should_stop=should_stop, fail_dir=target_dir)
            check_stop()
            return found

        # In explicit list mode the browser really is the first list source.
        if mode == "list_img":
            try:
                rows = browser_list()
                used_browser_list = bool(rows)
            except Exception as exc:  # noqa: BLE001
                check_stop()
                list_errors.append(f"список в браузере: {exc}")
                say(f"{who} (лот {lot_value}): список в браузере недоступен — пробую прямой запрос…")

        if not rows:
            try:
                rows = _fetch_acris_rows(code, block_no, lot_value, fetch_page,
                                         on_first_page=first_page_html.append)
                if not rows:
                    list_errors.append("нет строк документов: прямой список пуст или не распознан")
            except Exception as exc:  # noqa: BLE001
                check_stop()
                direct_blocked = isinstance(exc, acris.AcrisBlocked)
                list_errors.append(f"прямой список ACRIS: {exc}")
                say(f"{who} (лот {lot_value}): прямой список ACRIS закрыт ({exc}) — пробую резерв NYC Open Data…")

        if not rows and open_data_fetch is not None:
            try:
                rows = list(open_data_fetch(code, block_no, lot_value))
                used_open_data = bool(rows)
                if rows:
                    say(f"{who} (лот {lot_value}): резерв NYC Open Data вернул строк — {len(rows)} "
                        "(самые свежие записи последних недель там могут ещё отсутствовать)")
                else:
                    list_errors.append("в резерве NYC Open Data записей нет")
            except Exception as exc:  # noqa: BLE001
                check_stop()
                list_errors.append(f"резерв NYC Open Data тоже не ответил — {exc}")

        # The old fallback only applied to an already selected document. When
        # both list sources fail, perform discovery in the real browser too.
        if not rows and mode == "auto":
            try:
                rows = browser_list()
                used_browser_list = bool(rows)
            except Exception as exc:  # noqa: BLE001
                check_stop()
                list_errors.append(f"список в браузере: {exc}")

        if not rows:
            snippet = _page_text_snippet(first_page_html[0]) if first_page_html else ""
            detail = "; ".join(list_errors) or "список не открылся"
            if snippet:
                detail += f"; образец страницы: {snippet}"
            heading = "список закрыт страницей отказа ACRIS" if direct_blocked else "список документов не получен"
            outcome.missing.append(f"{who} (лот {lot_value}): {heading} — {detail}")
            continue
        listed = "; ".join(
            f"{row.doc_type or '?'} {row.doc_date.strftime('%d.%m.%Y') if row.doc_date else 'без даты'}"
            for row in rows
        )
        say(f"{who} (лот {lot_value}): строк в списке — {len(rows)}: {listed}")
        if all(row.doc_date is None and row.recorded is None for row in rows):
            say(f"{who} (лот {lot_value}): ACRIS не отдал даты в привычном виде — "
                f"образец строки: {rows[0].raw[:180]}")
        adapted_rows = [_acris_as_clerk_row(row, idx) for idx, row in enumerate(rows)]
        by_adapted = {id(clerk_row): row for clerk_row, row in zip(adapted_rows, rows)}
        chosen = rcclerk.choose_documents(
            adapted_rows, role=role, with_old_for_neighbour=with_old_for_neighbour,
        )
        if not chosen:
            outcome.missing.append(
                f"{who} (лот {lot_value}): ни Deed, ни Mortgage в ACRIS нет "
                f"(строки: {', '.join(row.doc_type or '?' for row in rows[:6])})"
            )
            continue
        # Загрузчик — на каждый лот свой: ссылка прогрева сессии поиска
        # в браузере относится именно к этому лоту (см. acris_viewer).
        # row_opener / crfn_opener — запасной путь в браузере: форма BBL →
        # список → клик IMG → та же читалка (и основной шаг для свежих
        # документов без document_id, а также при режиме list_img).
        row_meta_by_key: dict[str, acris.AcrisRow] = {}
        for r in rows:
            if r.document_id:
                row_meta_by_key[r.document_id] = r
            if r.crfn:
                row_meta_by_key[r.crfn] = r
            if r.reel_pg_file:
                row_meta_by_key[r.reel_pg_file] = r
        lot_browser_state = {"opened": used_browser_list}

        def row_opener(
            clerk_row_arg: rcclerk.DeedRow,
            acris_row_arg: acris.AcrisRow | None,
            destination: Path,
            options: dict,
        ):
            import acris_browser

            endorsement_val = str(clerk_row_arg.endorsement_id or "").strip()
            crfn_val = (acris_row_arg.crfn if acris_row_arg is not None else "") or (
                "" if _looks_like_acris_doc_id(endorsement_val) or (acris_row_arg and acris_row_arg.reel_pg_file) else endorsement_val
            )
            doc_type_val = (acris_row_arg.doc_type if acris_row_arg is not None else "") or clerk_row_arg.doc_type
            doc_date_val = (acris_row_arg.doc_date if acris_row_arg is not None else None) or clerk_row_arg.doc_date
            rec_date_val = (
                acris_row_arg.recorded.date()
                if acris_row_arg is not None and acris_row_arg.recorded is not None
                else None
            )
            reel_val = acris_row_arg.reel_pg_file if acris_row_arg is not None else ""
            doc_id_val = (acris_row_arg.document_id if acris_row_arg is not None else "") or endorsement_val
            label = (
                f"CRFN {crfn_val}"
                if crfn_val
                else f"{doc_type_val or 'документ'} ({reel_val or doc_date_val or doc_id_val or '?'})"
            )
            reuse_tab = bool(lot_browser_state["opened"])
            say(f"  {label}: открываю документ в браузере кликом IMG…")
            lot_browser_state["opened"] = True
            acris_browser.open_document_image(
                crfn_val, code, block_no, lot_value,
                doc_type=doc_type_val,
                doc_date=doc_date_val,
                recorded_date=rec_date_val,
                reel_pg_file=reel_val,
                document_id=doc_id_val,
                reuse_existing=reuse_tab,
                progress=progress, should_stop=should_stop, fail_dir=target_dir,
                **({"ui_doctor": ui_doctor} if ui_doctor is not None else {}),
            )
            return acris_viewer.download_pdf_via_viewer(
                acris.search_page_url(), destination, already_open=True, **options,
            )

        lot_download = acris_downloader or make_acris_downloader(
            downloads_dir=downloads_dir, progress=progress, should_stop=should_stop,
            warmup_url=acris.search_form_url(code, block_no, lot_value),
            row_opener=row_opener, row_meta=row_meta_by_key,
            open_mode="list_img" if used_browser_list else acris_open_mode,
            download_wait_sec=pdf_wait_sec,
            fail_dir=target_dir, ui_doctor=ui_doctor,
        )
        for clerk_row, tag in chosen:
            check_stop()
            if acris_downloader is None:
                import browser_save
                import time

                if browser_docs_started > 0 and browser_save.available():
                    for _ in range(10):
                        check_stop()
                        time.sleep(0.25)
                browser_docs_started += 1
            row = by_adapted[id(clerk_row)]
            if not row.document_id and row.crfn and not used_browser_list:
                try:
                    row.document_id = resolve_id(row.crfn)
                except Exception as exc:  # noqa: BLE001
                    # Не пропускаем документ: загрузчик пойдёт браузерным
                    # резервом по CRFN (endorsement_id адаптированной
                    # строки в этом случае — сам CRFN).
                    say(f"лот {lot_value}: document_id по CRFN {row.crfn} не получен ({exc}) — "
                        "попробую открыть документ в браузере кликом IMG")
            if row.document_id:
                row_meta_by_key[row.document_id] = row
            if row.crfn:
                row_meta_by_key[row.crfn] = row
            if row.reel_pg_file:
                row_meta_by_key[row.reel_pg_file] = row
            acris_clerk_row = _acris_as_clerk_row(row, 0)
            outcome_item = _collect_one(
                block_no=block_no, lot_value=lot_value, role=role,
                row=acris_clerk_row, tag=tag,
                borough=borough, identity=(identity_by_lot or {}).get(str(lot_value)),
                target_dir=target_dir, base_url=acris.BASE_URL,
                download=lot_download, find_pages=find_pages if search_pages else None,
                ocr_dpi=ocr_dpi, say=say, missing=outcome.missing,
                source_url=row.image_url or acris.search_form_url(code, block_no, lot_value),
                extra_notes=[
                    f"ACRIS: CRFN {row.crfn}" if row.crfn else (f"ACRIS: doc_id {row.document_id}" if row.document_id else f"ACRIS: Reel/Pg/File {row.reel_pg_file}")
                ],
                on_record_will_report=on_record is not None,
                display_label=_acris_row_label(row),
            )
            if outcome_item is not None:
                outcome.records.append(outcome_item)
                if on_record is not None:
                    try:
                        on_record(outcome_item)
                    except Exception:  # noqa: BLE001 - конвейер не должен ронять сбор
                        say(f"  {outcome_item.file}: сразу запустить обработку не удалось — продолжу сбор")

    if outcome.records:
        deed_store.write_manifest(
            target_dir,
            block=block_no, lot=lot_no,
            missing=[{"reason": item} for item in outcome.missing],
        )
        say(
            f"документы соседей скачаны: {len(outcome.records)} шт."
            if not include_our else
            f"документы участка скачаны: {len(outcome.records)} шт."
        )
    if include_our and not outcome.ok \
            and not any("наш участок" in item for item in outcome.missing):
        outcome.missing.append("наш участок не собран")
    return outcome


def merge_outcomes(first: IntakeOutcome, second: IntakeOutcome) -> IntakeOutcome:
    """Слияние двух проходов сбора одной папки (наш участок + соседи)."""
    return IntakeOutcome(
        folder=first.folder,
        records=[*first.records, *second.records],
        missing=[*first.missing, *second.missing],
        notes=[*first.notes, *second.notes],
        page_search_skipped=bool(first.page_search_skipped and second.page_search_skipped),
    )


def _collect_one(
    *,
    block_no: int,
    lot_value: int,
    role: str,
    borough: str = "",
    identity: dict | None = None,
    row: rcclerk.DeedRow,
    tag: str,
    target_dir: Path,
    base_url: str,
    download: Downloader,
    find_pages: PageFinder | None,
    ocr_dpi: int,
    say: Progress,
    missing: list[str],
    source_url: str = "",
    extra_notes: Iterable[str] = (),
    on_record_will_report: bool = False,
    display_label: str | None = None,
) -> deed_store.StoredDeed | None:
    """Один документ: скачать → найти описание → обрезать → положить с паспортом."""
    name = Path(rcclerk.document_file_name(role, lot_value, tag)).stem
    say(f"  {name}: качаю {display_label or _row_label(row)}")
    with tempfile.TemporaryDirectory(prefix="deed_intake_") as tmp:
        raw = Path(tmp) / f"{name}.pdf"
        try:
            result = download(row, raw)
        except rcclerk.DownloadStopped as exc:
            raise IntakeCancelled(str(exc) or "сбор описаний остановлен") from exc
        except (rcclerk.CloudflareBlocked, rcclerk.ManualStepNeeded) as exc:
            missing.append(f"{name}: нужен ручной шаг — {exc}")
            say(f"  {name}: пропускаю только этот документ и продолжаю сбор остальных — {exc}")
            return None
        except rcclerk.RcclerkError as exc:
            missing.append(f"{name}: не скачался — {exc}")
            say(f"  {name}: не скачался; продолжаю сбор остальных документов — {exc}")
            return None
        except Exception as exc:  # noqa: BLE001
            missing.append(f"{name}: не скачался — {exc}")
            say(f"  {name}: не скачался; продолжаю сбор остальных документов — {exc}")
            return None
        saved, rung = (result if isinstance(result, tuple) else (result, "direct"))
        saved = Path(saved)
        if not saved.is_file():
            missing.append(f"{name}: загрузчик не создал файл {saved}")
            return None
        if rung != "direct":
            say(f"  {name}: скачано ступенью «{rung}»")
        pages = ""
        trimmed_path: Path | None = None
        found = deed_pages.DescriptionPages()
        if find_pages is None:
            if on_record_will_report:
                pass
            else:
                say(f"  {name}: PDF скачан")
        else:
            say(f"  {name}: ищу начало и конец описания (локальный OCR, {int(ocr_dpi)} dpi)…")
            try:
                found = find_pages(saved)
            except Exception as exc:  # noqa: BLE001
                say(f"  {name}: страницы описания не искались — {exc}")
            if found.pages:
                pages = found.pages_spec
                trimmed_path = Path(tmp) / f"{name}_p{pages}.pdf"
                try:
                    deed_pages.trim_pdf(saved, found.pages, trimmed_path)
                except Exception as exc:  # noqa: BLE001
                    say(f"  {name}: не удалось сделать обрезанную копию — {exc}")
                    trimmed_path = None
                else:
                    say(f"  {name}: описание на стр. {pages} (копия {trimmed_path.name})")
            else:
                say(f"  {name}: страницы описания не найдены — файл кладу целиком")
        notes = [f"ступень загрузки: {rung}"] if rung != "direct" else []
        notes.extend(extra_notes)
        if row.clerk_number:
            notes.append(f"клерк: {row.clerk_number}")
        if row.doc_type and row.doc_type.upper() != row.kind:
            notes.append(f"тип на сайте: {row.doc_type}")
        record = deed_store.store_pdf(
            target_dir, saved,
            role=role, lot=lot_value, tag=tag, block=block_no, borough=borough, identity=identity,
            doc_type=row.kind, doc_date=row.doc_date,
            endorsement_id=row.endorsement_id,
            source_url=source_url or rcclerk.document_pdf_url(row.endorsement_id, base=base_url),
            pages=pages, trimmed_source=trimmed_path, text=found.text, notes=notes,
        )
        return record


def build_folder_for(address: str, *, parent: str | Path | None = None) -> Path:
    """
    Папка под адрес: ``<parent>/01_описания`` — или ``<parent>/<адрес>/01_описания``,
    если родительская папка общая для нескольких объектов.
    """
    root = Path(parent) if parent is not None else Path.cwd()
    slug = " ".join(str(address or "").split())
    if not slug:
        return root / DESCR_DIR_NAME
    safe = "".join(ch for ch in slug if ch not in '<>:"/\\|?*').strip(" .")
    return root / (safe or DESCR_DIR_NAME) / DESCR_DIR_NAME


def copy_manual_pdf(
    folder: str | Path, source: str | Path, *, role: str, lot: int | str, tag: str = "NEW",
    block: int | str = "", borough: str = "", identity: dict | None = None, notes: Iterable[str] = (),
) -> deed_store.StoredDeed:
    """
    Файл, скачанный руками (ступень 3 лестницы): назвать и положить по схеме.

    Нужен, когда браузер не справился, а документ у человека уже есть — имя и
    паспорт делает программа, чтобы папка описаний оставалась одинаковой.
    """
    return deed_store.store_pdf(
        folder, source, role=role, lot=lot, tag=tag, block=block, borough=borough, identity=identity,
        notes=[*notes, "файл скачан вручную"],
    )


def adopt_downloads(
    folder: str | Path, *, role: str, lot: int | str, tag: str = "NEW",
    block: int | str = "", borough: str = "", identity: dict | None = None, downloads: str | Path | None = None,
) -> deed_store.StoredDeed | None:
    """
    Забрать из «Загрузок» самый свежий PDF и положить его по схеме.

    Ручной вход: браузер уже скачал файл, программа больше не ждёт, а забирает готовое.
    """
    target = Path(folder)
    target.mkdir(parents=True, exist_ok=True)
    source = (
        rcclerk.find_new_pdf(downloads)
        if downloads is not None
        else rcclerk.find_new_pdf(rcclerk.candidate_downloads_dirs())
    )
    if source is None:
        return None
    return copy_manual_pdf(
        target, source, role=role, lot=lot, tag=tag, block=block, borough=borough, identity=identity,
        notes=[f"взято из загрузок: {source.name}"],
    )
