from django.db import router, transaction
from django.db.models import Case, F, IntegerField, Value, When, Window
from django.db.models.functions import RowNumber

from rdrf.models.rxnorm import RxNormActiveRelease, RxNormSearchName
from rdrf.services.rxnorm_import import _normalized_name


class RxNormSearchUnavailable(Exception):
    pass


def search_rxnorm(query, limit=20):
    if not isinstance(query, str) or len(query) > 200:
        raise ValueError(
            "Search query must be a string of at most 200 characters."
        )
    if not isinstance(limit, int) or not 1 <= limit <= 20:
        raise ValueError("Search result limit must be between 1 and 20.")
    database = router.db_for_read(RxNormActiveRelease)
    normalized = _normalized_name(query)
    if not normalized:
        return []
    with transaction.atomic(using=database):
        pointer = (
            RxNormActiveRelease.objects.using(database)
            .select_related("release")
            .select_for_update()
            .filter(pk=1)
            .first()
        )
        if (
            pointer is None
            or not pointer.release.relationships_complete
            or not pointer.release.catalog_data_retained
        ):
            raise RxNormSearchUnavailable(
                "The RxNorm catalogue is unavailable."
            )
        names = list(
            RxNormSearchName.objects.using(database)
            .filter(
                release_id=pointer.release_id,
                normalized_name__startswith=normalized,
            )
            .annotate(
                rank=Case(
                    When(normalized_name=normalized, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .annotate(
                row_number=Window(
                    expression=RowNumber(),
                    partition_by=[F("concept_id")],
                    order_by=[
                        F("rank").asc(),
                        F("suppression").asc(),
                        F("normalized_name").asc(),
                        F("pk").asc(),
                    ],
                )
            )
            .filter(row_number=1)
            .select_related("concept")
            .order_by(
                "rank", "suppression", "normalized_name", "concept__rxcui"
            )[:limit]
        )
    return [
        {
            "release_id": pointer.release_id,
            "rxcui": item.concept.rxcui,
            "name": item.concept.canonical_name,
            "tty": item.concept.tty,
            "suppression": item.concept.suppression,
            "matched_name": item.name,
            "matched_suppression": item.suppression,
        }
        for item in names
    ]
