from django.db import router

from rdrf.models.rxnorm import RxNormConcept, RxNormRelationship, RxNormRelease
from rdrf.services.rxnorm_import import GRAPH_RELATIONSHIPS


class RxNormRelationshipsUnavailable(Exception):
    pass


def related_ingredients(release_id, rxcui):
    """Return ingredient paths from a retained snapshot, not inferred equivalences."""
    database = router.db_for_read(RxNormRelease)
    release = RxNormRelease.objects.using(database).get(pk=release_id)
    if (
        not release.catalog_data_retained
        or not release.relationships_complete
        or release.status
        not in (
            RxNormRelease.Status.ACTIVE,
            RxNormRelease.Status.SUPERSEDED,
        )
    ):
        raise RxNormRelationshipsUnavailable(
            "RxNorm relationships are unavailable for this release."
        )
    concept = RxNormConcept.objects.using(database).get(
        release=release, rxcui=rxcui
    )
    frontier = [(concept, ())]
    results = []
    for _ in range(4):
        if not frontier:
            break
        by_source = {}
        for node, path in frontier:
            by_source.setdefault(node.pk, []).append(path)
        relationships = (
            RxNormRelationship.objects.using(database)
            .filter(release=release, source_id__in=by_source)
            .select_related("source", "target")
            .order_by("source__rxcui", "rela", "target__rxcui", "rui")
        )
        next_frontier = []
        for relationship in relationships:
            source, target = relationship.source, relationship.target
            if (
                source.tty,
                relationship.rela,
                target.tty,
            ) not in GRAPH_RELATIONSHIPS:
                continue
            for path in by_source[source.pk]:
                edge = {
                    "source_rxcui": source.rxcui,
                    "rela": relationship.rela,
                    "target_rxcui": target.rxcui,
                    "rui": relationship.rui,
                }
                new_path = path + (edge,)
                if target.tty in ("IN", "PIN"):
                    results.append(
                        {
                            "rxcui": target.rxcui,
                            "name": target.canonical_name,
                            "tty": target.tty,
                            "path": list(new_path),
                        }
                    )
                if target.tty not in ("IN", "BN"):
                    next_frontier.append((target, new_path))
        frontier = next_frontier
    if concept.tty in ("IN", "PIN"):
        results.insert(
            0,
            {
                "rxcui": concept.rxcui,
                "name": concept.canonical_name,
                "tty": concept.tty,
                "path": [],
            },
        )
    return results
