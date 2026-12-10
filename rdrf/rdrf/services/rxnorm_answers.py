from django.core import signing
from django.db import router, transaction

from rdrf.models.rxnorm import (
    RxNormActiveRelease,
    RxNormConcept,
    RxNormRelationship,
    RxNormRelease,
)
from rdrf.services.rxnorm_import import GRAPH_RELATIONSHIPS
from rdrf.services.rxnorm_search import RxNormSearchUnavailable, search_rxnorm

TOKEN_SALT = "rdrf.rxnorm.selection.v1"


class RxNormAnswer(str):
    rxnorm_metadata: dict | None

    def __new__(cls, value, metadata):
        answer = super().__new__(cls, value)
        answer.rxnorm_metadata = metadata
        return answer


def active_catalogue():
    database = router.db_for_read(RxNormActiveRelease)
    pointer = (
        RxNormActiveRelease.objects.using(database)
        .select_related("release")
        .select_for_update()
        .filter(pk=1)
        .first()
    )
    if not pointer or not (
        pointer.release.status == RxNormRelease.Status.ACTIVE
        and pointer.release.relationships_complete
        and pointer.release.catalog_data_retained
    ):
        raise RxNormSearchUnavailable("The RxNorm catalogue is unavailable.")
    return pointer


def search_with_snapshots(query, binding):
    database = router.db_for_read(RxNormActiveRelease)
    with transaction.atomic(using=database):
        pointer = active_catalogue()
        results = search_rxnorm(query)
        release = pointer.release
        for result in results:
            concept = RxNormConcept.objects.using(database).get(
                release=release, rxcui=result["rxcui"]
            )
            frontier = [concept.pk]
            visited = set()
            edges = []
            while frontier:
                nodes = set(frontier) - visited
                if not nodes:
                    break
                visited.update(nodes)
                frontier = []
                relationships = (
                    RxNormRelationship.objects.using(database)
                    .filter(release=release, source_id__in=nodes)
                    .select_related("source", "target")
                    .order_by("source__rxcui", "rela", "target__rxcui", "rui")
                )
                for relation in relationships:
                    source, target = relation.source, relation.target
                    if (
                        source.tty,
                        relation.rela,
                        target.tty,
                    ) not in GRAPH_RELATIONSHIPS:
                        continue
                    edges.append(
                        {
                            "source": {
                                "rxcui": source.rxcui,
                                "name": source.canonical_name,
                                "tty": source.tty,
                                "suppression": source.suppression,
                            },
                            "rela": relation.rela,
                            "target": {
                                "rxcui": target.rxcui,
                                "name": target.canonical_name,
                                "tty": target.tty,
                                "suppression": target.suppression,
                            },
                            "rui": relation.rui,
                        }
                    )
                    frontier.append(target.pk)
            snapshot = {
                "version": 1,
                "concept": {
                    "rxcui": concept.rxcui,
                    "name": concept.canonical_name,
                    "tty": concept.tty,
                    "suppression": concept.suppression,
                },
                "matched_name": {
                    "name": result["matched_name"],
                    "suppression": result["matched_suppression"],
                },
                "release": {
                    "id": release.pk,
                    "source_identifier": release.source_identifier,
                    "source_date": release.source_date.isoformat()
                    if release.source_date
                    else None,
                    "identity_source": release.identity_source,
                    "identity_parsing_rule": release.identity_parsing_rule,
                    "checksum_sha256": release.checksum_sha256,
                },
                "relationships": edges,
            }
            result["token"] = signing.dumps(
                {"binding": binding, "snapshot": snapshot},
                salt=TOKEN_SALT,
                compress=True,
            )
    return results


def validate_selection(token, binding, text):
    payload = signing.loads(token, salt=TOKEN_SALT)
    if (
        payload["binding"] != binding
        or payload["snapshot"]["concept"]["name"] != text
    ):
        raise signing.BadSignature("Selection does not match the field value.")
    return payload["snapshot"]
