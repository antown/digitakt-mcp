"""Run one transfer stage outside a client's short tool timeout. Preview unless explicitly confirmed."""

import argparse
import json
import sys
from contextlib import nullcontext

from . import direct, pattern_progress, pattern_upload, sample_batch, sample_replace
from .diagnostic_kit import diagnostic_set
from .drive_target import QUESTION, TARGET, destination_path

_DIAGNOSTIC_PARENT = "work/digitakt-transfer"


def _stage(args, manifest, wav):
    if args.stage in ("plan", "rehearse", "compare"):
        return direct.check(
            manifest, simulate=args.stage == "rehearse", request=args.stage == "compare", destination=args.destination
        ), None
    if args.stage == "samples":
        return sample_batch.preview(
            manifest, limit=args.limit, resume=args.resume, request=args.live, destination=args.destination
        ), sample_batch.upload
    if args.stage in ("change", "restore"):
        if not wav or not args.number:
            raise ValueError("Укажите номер в VIEW RAM и WAV замены.")
        preview = sample_replace.preview(
            manifest, args.number, wav, restore=args.stage == "restore", request=args.live, destination=args.destination
        )
        return preview, sample_replace.upload
    if not args.patterns:
        raise ValueError("Укажите адреса паттернов.")
    if args.batch:
        return pattern_upload.preview_batch(manifest, args.patterns, request=args.live), pattern_upload.upload
    return pattern_upload.preview(
        manifest, args.patterns, request=args.live, template_a01_sha256=args.template_a01_sha256
    ), pattern_upload.upload


def _print(report):
    print(
        json.dumps({k: v for k, v in report.items() if k != "confirmation_id"}, ensure_ascii=False, indent=2),
        flush=True,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Один этап прямого переноса. Без параметров связи порты закрыты.")
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--manifest")
    sources.add_argument("--diagnostic", action="store_true", help="Временный комплект из двух технических WAV.")
    parser.add_argument("--first", type=int, choices=range(1, 16), help="Первый из двух тестовых паттернов банка A.")
    parser.add_argument("stage", choices=("plan", "rehearse", "samples", "patterns", "change", "restore", "compare"))
    parser.add_argument("--live", action="store_true", help="Проверить прибор по USB без записи.")
    parser.add_argument("--confirm", action="store_true", help="Запросить подтверждение записи после проверки прибора.")
    parser.add_argument("--patterns", nargs="+", help="Явные адреса по порядку, например A02 A03.")
    parser.add_argument("--batch", action="store_true", help="Одна очередь после проверки первого паттерна.")
    parser.add_argument("--template-a01-sha256", help="Полная сумма проверенного исходного A01 тестовой копии.")
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--number", type=int)
    parser.add_argument("--wav")
    parser.add_argument("--destination", help="Выбранная папка сэмплов на +Drive, например /Live/Drums.")
    args = parser.parse_args(argv)
    if args.live and args.stage in ("plan", "rehearse") or args.stage == "compare" and not args.live:
        parser.error("compare требует --live. Для plan и rehearse доступ к прибору выключен.")
    if args.confirm and (not args.live or args.stage == "compare" or not sys.stdin.isatty()):
        parser.error("Подтверждение возможно только в интерактивном терминале с --live на этапе записи.")
    if args.stage != "samples" and (args.resume or args.limit != 1) or args.patterns and args.stage != "patterns":
        parser.error("Параметры адреса или продолжения не относятся к выбранному этапу.")
    if args.stage not in ("change", "restore") and (args.number or args.wav) or args.diagnostic and args.wav:
        parser.error("Проверьте параметры замены WAV.")
    if args.diagnostic and args.stage in ("change", "restore") and args.number != 1:
        parser.error("Для диагностики замены используется номер 001.")
    if args.batch and (args.stage != "patterns" or not args.patterns or args.template_a01_sha256 is not None):
        parser.error("--batch применяется к явному списку паттернов после отдельной проверки первого паттерна.")
    if args.first is not None and not args.diagnostic:
        parser.error("--first применим только к --diagnostic.")
    if args.template_a01_sha256 is not None and (args.stage != "patterns" or args.patterns != ["A01"]):
        parser.error("--template-a01-sha256 применим только к отдельной передаче паттерна A01.")
    # Preserve the explicit folder of a transfer begun with a legacy CLI process.
    if args.resume and args.destination is None and TARGET:
        args.destination = TARGET
    if args.stage in ("samples", "change", "restore") and args.destination is None:
        if not sys.stdin.isatty():
            parser.error(f"{QUESTION} Передайте ответ в --destination.")
        try:
            args.destination = input(QUESTION + " ")
        except EOFError:
            parser.error("Папка не выбрана. Загрузка отменена.")
    if args.destination is not None:
        if args.stage not in ("samples", "change", "restore", "rehearse"):
            parser.error("--destination нужен для сэмплов или имитации.")
        try:
            args.destination = destination_path(args.destination)
        except ValueError as exc:
            parser.error(str(exc))
    source = (
        diagnostic_set(_DIAGNOSTIC_PARENT, first=args.first or 1)
        if args.diagnostic
        else nullcontext((args.manifest, args.wav))
    )
    def status(event):
        print(pattern_progress.format_event(event), file=sys.stderr, flush=True)

    with source as paths, pattern_progress.listen(status):
        preview, send = _stage(args, *paths)
        _print(preview)
        if preview.get("blockers") or preview.get("samples_and_patterns_equal") is False:
            return 2
        if not args.confirm:
            return 0
        if not send or "confirmation_id" not in preview:
            print("Нет подтверждённых изменений для передачи.")
            return 0
        if args.diagnostic and args.stage == "change" and preview["reuse"]:
            raise ValueError("Файл замены для диагностики уже есть. Сначала проверьте его происхождение.")
        challenge = "SEND " + preview["manifest_sha256"][:12]
        answer = input(
            "Только с разрешения владельца. Сверьте отдельный проект, остановку секвенсора и объём записи. "
            f"Введите {challenge} для этого этапа или нажмите Enter для отмены. "
        )
        if answer != challenge:
            print("Запись отменена.")
            return 1
        _print(send(preview["confirmation_id"], project_confirmed=True, send=True))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, EOFError) as exc:
        sys.exit(f"Остановлено. Проверьте состояние перед следующей попыткой. {exc}")
