import json

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from constance.releases import ReleasePreviewError
from constance.releases import ReleaseService
from constance.releases import ReleaseVersionConflict
from constance.releases import ReleaseNotFound
from constance.utils import import_module_attr


def _parse_set_values(values):
    changes = {}
    for item in values or []:
        if "=" not in item:
            raise CommandError("--set expects KEY=VALUE")
        key, value = item.split("=", 1)
        changes[key.strip()] = value
    return changes


def _load_json_argument(value):
    if not value:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise CommandError(f"invalid JSON argument: {exc}") from exc


def _build_backend(options):
    backend_path = options.get("backend")
    if not backend_path:
        return None
    return import_module_attr(backend_path)()


class Command(BaseCommand):
    help = "Review, confirm and reconcile versioned grouped Constance releases"

    def add_arguments(self, parser):
        subparsers = parser.add_subparsers(dest="command")

        preview = subparsers.add_parser("preview", help="Validate a release and create a preview record")
        preview.add_argument("--set", dest="sets", action="append", help="KEY=VALUE; repeat for each field")
        preview.add_argument("--changes-json", help="JSON mapping or list of changes")
        preview.add_argument("--group", help="Strict group name")
        preview.add_argument("--actor", default="")
        preview.add_argument("--request-id", default="")
        preview.add_argument("--expected-version", type=int)
        preview.add_argument("--groups-json", help="Optional group mapping JSON")
        preview.add_argument("--rules-json", help="Optional field rule mapping JSON")
        preview.add_argument("--no-persist", action="store_true")
        preview.add_argument("--backend", help="Dotted Constance backend class path")

        confirm = subparsers.add_parser("confirm", help="Confirm a persisted preview token")
        confirm.add_argument("token")
        confirm.add_argument("--actor", default="")
        confirm.add_argument("--request-id", default="")
        confirm.add_argument("--raise-on-commit-error", action="store_true")
        confirm.add_argument("--backend", help="Dotted Constance backend class path")

        reconcile = subparsers.add_parser("reconcile", help="Preview recovery reconciliation")
        reconcile.add_argument("--release", help="Release token, id or version")
        reconcile.add_argument("--action", choices=["rollback", "complete"], default="rollback")
        reconcile.add_argument("--backend", help="Dotted Constance backend class path")

        recover = subparsers.add_parser("recover", help="Build and confirm a reconciliation plan")
        recover.add_argument("--release", help="Release token, id or version")
        recover.add_argument("--action", choices=["rollback", "complete"], default="rollback")
        recover.add_argument("--actor", default="")
        recover.add_argument("--request-id", default="")
        recover.add_argument("--backend", help="Dotted Constance backend class path")

    def handle(self, command=None, **options):
        if command == "preview":
            changes = _parse_set_values(options.get("sets"))
            changes_json = _load_json_argument(options.get("changes_json"))
            if changes_json is not None:
                if isinstance(changes_json, dict) and all(isinstance(key, str) for key in changes_json):
                    changes.update(changes_json)
                else:
                    changes = changes_json
            if not changes:
                raise CommandError("preview requires at least one --set KEY=VALUE or --changes-json")

            service = ReleaseService(
                _build_backend(options),
                groups=_load_json_argument(options.get("groups_json")),
                rules=_load_json_argument(options.get("rules_json")),
            )
            try:
                preview = service.preview(
                    changes,
                    group=options.get("group"),
                    actor=options.get("actor", ""),
                    request_id=options.get("request_id", ""),
                    persist=not options.get("no_persist", False),
                    expected_version=options.get("expected_version"),
                )
                if not preview.valid:
                    raise ReleasePreviewError(preview.errors, preview.group_errors)
            except ReleaseVersionConflict as exc:
                raise CommandError(str(exc)) from exc

            payload = preview.to_dict()
            payload["valid"] = preview.valid
            self.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return

        if command == "confirm":
            service = ReleaseService(_build_backend(options))
            try:
                receipt = service.confirm(
                    options["token"],
                    actor=options.get("actor", ""),
                    request_id=options.get("request_id", ""),
                    raise_on_commit_error=options.get("raise_on_commit_error", False),
                )
            except (ReleasePreviewError, ReleaseVersionConflict, ReleaseNotFound) as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2, default=str))
            if not receipt.success and options.get("raise_on_commit_error"):
                raise CommandError("release commit failed; see receipt item states")
            return

        if command == "reconcile":
            service = ReleaseService(_build_backend(options))
            try:
                report = service.reconcile_preview(
                    release_id=options.get("release"),
                    action=options.get("action", "rollback"),
                )
            except ReleaseNotFound as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, default=str))
            return

        if command == "recover":
            service = ReleaseService(_build_backend(options))
            try:
                report = service.reconcile_preview(
                    release_id=options.get("release"),
                    action=options.get("action", "rollback"),
                )
                receipt = service.confirm_recovery(
                    report,
                    actor=options.get("actor", ""),
                    request_id=options.get("request_id", ""),
                )
            except ReleaseNotFound as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2, default=str))
            return

        raise CommandError("Invalid command")
