from django.core.management.base import BaseCommand, CommandError
from django.db import router

from rdrf.models.rxnorm import RxNormImport
from rdrf.services.rxnorm_import import (
    RxNormImportError,
    reconcile_abandoned_import,
)


class Command(BaseCommand):
    help = "Mark a verified abandoned RxNorm import as failed."

    def add_arguments(self, parser):
        parser.add_argument("--import-id", type=int, required=True)
        parser.add_argument(
            "--confirm-no-processes",
            action="store_true",
            help="Confirm that no import process is active or starting on any replica.",
        )

    def handle(self, *args, **options):
        if not options["confirm_no_processes"]:
            raise CommandError(
                "Check all replicas for active or starting RxNorm imports, "
                "then pass --confirm-no-processes."
            )
        database = router.db_for_write(RxNormImport)
        try:
            reconcile_abandoned_import(options["import_id"], database)
        except RxNormImportError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS("Abandoned RxNorm import marked failed."))
