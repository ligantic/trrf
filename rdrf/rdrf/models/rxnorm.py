from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _


class RxNormRelease(models.Model):
    class Status(models.TextChoices):
        STAGING = "staging", _("Staging")
        READY = "ready", _("Ready")
        ACTIVE = "active", _("Active")
        SUPERSEDED = "superseded", _("Superseded")
        FAILED = "failed", _("Failed")

    source_identifier = models.CharField(max_length=100)
    source_date = models.DateField(null=True, blank=True)
    identity_source = models.CharField(max_length=100)
    identity_parsing_rule = models.TextField(blank=True)
    checksum_sha256 = models.CharField(max_length=64)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.STAGING
    )
    created_at = models.DateTimeField(auto_now_add=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    counts = models.JSONField(default=dict, blank=True)
    relationships_complete = models.BooleanField(default=False)
    catalog_data_retained = models.BooleanField(default=True)

    class Meta:
        verbose_name = _("RxNorm release")
        verbose_name_plural = _("RxNorm releases")
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.source_identifier} (snapshot {self.pk})"


class RxNormImport(models.Model):
    class Mode(models.TextChoices):
        RECONCILIATION = "reconciliation", _("Reconciliation")
        FULL_REBUILD = "full_rebuild", _("Full rebuild")

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        RUNNING = "running", _("Running")
        SUCCEEDED = "succeeded", _("Succeeded")
        FAILED = "failed", _("Failed")

    release = models.ForeignKey(
        RxNormRelease,
        on_delete=models.PROTECT,
        related_name="imports",
        null=True,
        blank=True,
    )
    mode = models.CharField(max_length=20, choices=Mode.choices)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )
    received_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    counts = models.JSONField(default=dict, blank=True)
    error_summary = models.TextField(blank=True)

    class Meta:
        verbose_name = _("RxNorm import")
        verbose_name_plural = _("RxNorm imports")
        ordering = ["-id"]

    def __str__(self):
        return f"RxNorm import {self.pk}"


class RxNormConcept(models.Model):
    release = models.ForeignKey(
        RxNormRelease, on_delete=models.CASCADE, related_name="concepts"
    )
    rxcui = models.CharField(max_length=50)
    canonical_name = models.TextField()
    tty = models.CharField(max_length=10)
    suppression = models.CharField(max_length=1, default="N")

    class Meta:
        verbose_name = _("RxNorm concept")
        verbose_name_plural = _("RxNorm concepts")
        constraints = [
            models.UniqueConstraint(
                fields=["release", "rxcui"],
                name="rxnorm_concept_release_rxcui",
            ),
            models.UniqueConstraint(
                fields=["id", "release"], name="rxnorm_concept_id_release"
            ),
        ]

    def __str__(self):
        return f"{self.canonical_name} ({self.rxcui}, {self.tty})"


class RxNormSearchName(models.Model):
    release = models.ForeignKey(
        RxNormRelease, on_delete=models.CASCADE, related_name="search_names"
    )
    concept = models.ForeignKey(
        RxNormConcept, on_delete=models.CASCADE, related_name="search_names"
    )
    rxaui = models.CharField(max_length=50)
    name = models.TextField()
    tty = models.CharField(max_length=10)
    suppression = models.CharField(max_length=1, default="N")
    normalized_name = models.TextField()

    class Meta:
        verbose_name = _("RxNorm search name")
        verbose_name_plural = _("RxNorm search names")
        constraints = [
            models.UniqueConstraint(
                fields=["release", "rxaui"], name="rxnorm_name_release_rxaui"
            ),
        ]
        indexes = [
            models.Index(
                fields=["release", "normalized_name"],
                name="rxnorm_name_release_norm",
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.concept_id and self.release_id:
            if not RxNormConcept.objects.filter(
                pk=self.concept_id, release_id=self.release_id
            ).exists():
                raise ValidationError(
                    {
                        "concept": _(
                            "The concept must belong to the same release."
                        )
                    }
                )


class RxNormRelationship(models.Model):
    release = models.ForeignKey(
        RxNormRelease, on_delete=models.CASCADE, related_name="relationships"
    )
    source = models.ForeignKey(
        RxNormConcept,
        on_delete=models.CASCADE,
        related_name="outgoing_relationships",
    )
    target = models.ForeignKey(
        RxNormConcept,
        on_delete=models.CASCADE,
        related_name="incoming_relationships",
    )
    rela = models.CharField(max_length=100)
    rui = models.CharField(max_length=50)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["release", "rui"], name="rxnorm_relation_release_rui"
            )
        ]
        indexes = [
            models.Index(
                fields=["release", "source", "rela"],
                name="rxnorm_relation_source",
            ),
            models.Index(
                fields=["release", "target", "rela"],
                name="rxnorm_relation_target",
            ),
        ]

    def clean(self):
        super().clean()
        for field in ("source", "target"):
            concept_id = getattr(self, f"{field}_id")
            if (
                concept_id
                and self.release_id
                and not RxNormConcept.objects.filter(
                    pk=concept_id, release_id=self.release_id
                ).exists()
            ):
                raise ValidationError(
                    {field: _("The concept must belong to the same release.")}
                )


class RxNormActiveRelease(models.Model):
    id = models.PositiveSmallIntegerField(
        primary_key=True, default=1, editable=False
    )
    release = models.OneToOneField(
        RxNormRelease, on_delete=models.PROTECT, related_name="active_pointer"
    )

    class Meta:
        verbose_name = _("RxNorm active release")
        verbose_name_plural = _("RxNorm active release")
        constraints = [
            models.CheckConstraint(
                check=Q(id=1), name="rxnorm_single_active_pointer"
            )
        ]

    def __str__(self):
        return str(self.release)
