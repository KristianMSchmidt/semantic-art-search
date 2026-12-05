import random

from django.db import models
from django.contrib.postgres.indexes import GinIndex


class RequestSource(models.TextChoices):
    WEB = "web", "Website"
    API = "api", "REST API"
    MAP = "map", "Art map"
    MCP = "mcp", "MCP server"


class SearchLog(models.Model):
    """
    One row per new search (first page only), from the website, the REST
    API or the art map's search box. Searches by uploaded image have mode UPLOAD and an empty query (the
    uploads themselves, and their Jina cost, are in ImageSearchLog). The MCP
    server logs every search_artworks call, later pages included, since its
    daily Jina cap is counted from these rows (see artsearch/mcp_server.py). Filter
    lists are empty when the filter covers everything; mode and filters are
    null on rows logged before they were recorded.
    """

    class SearchMode(models.TextChoices):
        IMAGE = "image", "Visual"
        TITLE = "title", "Title"
        UPLOAD = "upload", "Uploaded image"

    query = models.TextField(editable=False)
    timestamp = models.DateTimeField(auto_now_add=True, editable=False)
    username = models.CharField(max_length=255, editable=False, blank=True, null=True)
    search_mode = models.CharField(
        max_length=10, choices=SearchMode.choices, editable=False, null=True
    )
    museums = models.JSONField(editable=False, null=True)
    work_types = models.JSONField(editable=False, null=True)
    year_from = models.IntegerField(editable=False, null=True)
    year_to = models.IntegerField(editable=False, null=True)
    # Rows from before API searches were logged all came from the website
    source = models.CharField(
        max_length=10,
        choices=RequestSource.choices,
        default=RequestSource.WEB,
        editable=False,
    )

    class Meta:
        # The MCP server's daily cap counts today's MCP rows on every search
        indexes = [models.Index(fields=["source", "timestamp"])]

    def __str__(self):
        return f"{self.query} @ {self.timestamp.strftime('%Y-%m-%d %H:%M:%S')}"


class ImageSearchLog(models.Model):
    """
    One row per image upload for image search (the image itself is not stored).
    EMBEDDED and FAILED rows may each have cost one Jina image embedding; their
    count for today enforces the daily cap in image_upload_service.
    """

    class Status(models.TextChoices):
        EMBEDDED = "embedded", "Embedded (Jina call)"
        CACHED = "cached", "Cached (no Jina call)"
        DAILY_CAP = "daily_cap", "Refused (daily cap reached)"
        REJECTED = "rejected", "Rejected (not a usable image)"
        FAILED = "failed", "Failed (Jina error)"

    Source = RequestSource

    timestamp = models.DateTimeField(auto_now_add=True, editable=False)
    status = models.CharField(max_length=20, choices=Status.choices, editable=False)
    source = models.CharField(max_length=10, choices=Source.choices, editable=False)

    class Meta:
        # The daily cap counts today's rows by status on every new upload
        indexes = [models.Index(fields=["status", "timestamp"])]

    def __str__(self):
        return f"{self.status} @ {self.timestamp.strftime('%Y-%m-%d %H:%M:%S')}"


def new_random_key() -> float:
    """Default for ArtworkStats.random_key (a named function, so migrations can reference it)."""
    return random.random()


class ArtworkStats(models.Model):
    """
    Denormalized stats table for fast artwork counting queries.
    One row per artwork. Enables O(1) database queries instead of O(n) Qdrant scans.

    Supports queries:
    - Count artworks per museum
    - Count artworks per work type (with deduplication)
    - Count artworks matching museum + work type filters
    - Filter by production year range
    - Sample colourful artworks for the default home page view
    - Browse in random order (random_key)

    Design: One row per artwork (not per work type) to avoid double-counting
    artworks with multiple work types. This makes counting queries simple and fast.
    """

    museum_slug = models.CharField(max_length=10)
    object_number = models.CharField(
        max_length=100, help_text="Stable and unique public artwork identifier"
    )
    searchable_work_types = models.JSONField(
        help_text="List of searchable work types for this artwork"
    )
    production_date_start = models.IntegerField(null=True, blank=True)
    production_date_end = models.IntegerField(null=True, blank=True)
    colorfulness = models.FloatField(
        null=True,
        blank=True,
        help_text=(
            "Colour spread of the bucket thumbnail (0 = greyscale), set by "
            "compute_colorfulness (null = not scored yet)"
        ),
    )
    excluded_from_default_view = models.BooleanField(
        default=False,
        help_text=(
            "Never shown in the default home page view (e.g. MET tobacco "
            "trade cards); set by load_artwork_stats"
        ),
    )
    random_key = models.FloatField(
        default=new_random_key,
        help_text=(
            "Fixed random position in [0, 1) for browsing in random order: a "
            "seed picks a start point and pages read on from there, which an "
            "index makes cheap (see browse_service)"
        ),
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["museum_slug", "object_number"],
                name="uniq_stats_museum_object",
            ),
        ]
        indexes = [
            # Fast museum filtering
            models.Index(fields=["museum_slug"]),
            # PostgreSQL GIN index with jsonb_path_ops for optimal JSONB array queries
            # Optimized for @> (contains) and ?| (overlap) operators used in work type filtering
            # jsonb_path_ops uses less space and is faster than default jsonb_ops for these operations
            GinIndex(
                fields=["searchable_work_types"],
                name="idx_searchable_work_types_gin",
                opclasses=["jsonb_path_ops"],
            ),
            # Production year range filtering
            models.Index(fields=["production_date_start"]),
            models.Index(fields=["production_date_end"]),
            # Random order browsing (id breaks ties between equal keys)
            models.Index(fields=["random_key", "id"]),
        ]

    def __str__(self):
        return f"{self.museum_slug}:{self.object_number}"


class ArtworkDescription(models.Model):
    """
    Cached AI-generated artwork descriptions.
    Stores OpenAI GPT-4o vision descriptions to avoid redundant API calls.

    Design: One row per artwork. Uses same composite key as ArtworkStats.
    The unique constraint automatically creates a composite index on
    (museum_slug, object_number) which optimizes lookups.
    """

    museum_slug = models.CharField(max_length=10)
    object_number = models.CharField(
        max_length=100, help_text="Stable and unique public artwork identifier"
    )
    description = models.TextField(help_text="AI-generated artwork description")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["museum_slug", "object_number"],
                name="uniq_description_museum_object",
            ),
        ]

    def __str__(self):
        return f"{self.museum_slug}:{self.object_number}"


class ArtMapData(models.Model):
    """
    Stores pre-computed UMAP 2D coordinates for the art map visualization.
    One row per generation run. Latest row is served to the frontend.
    Stored in PostgreSQL so data persists across deploys (unlike static files).

    Two payloads:
    - geometry: packed binary (float32 x/y, uint8 museum/work_type indices)
    - metadata: JSON string (object_number, title, artist, production_date)
    """

    geometry = models.BinaryField(
        null=True, blank=True, help_text="Packed binary geometry data"
    )
    metadata = models.TextField(help_text="JSON string of metadata (titles, artists, etc.)")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def version(self):
        return self.created_at.strftime("%Y%m%d%H%M%S")

    def __str__(self):
        meta_kb = len(self.metadata) / 1024 if self.metadata else 0
        geo_kb = len(self.geometry) / 1024 if self.geometry else 0
        return f"ArtMapData (geo {geo_kb:.0f} KB + meta {meta_kb:.0f} KB, {self.created_at.strftime('%Y-%m-%d %H:%M')})"


class ExampleQuery(models.Model):
    """
    Example search queries displayed on the homepage.
    Stored in database to allow editing in production without redeployment.
    """

    query = models.CharField(max_length=200, unique=True)
    is_active = models.BooleanField(
        default=True, help_text="Whether this query is shown on the homepage"
    )
    all_work_types = models.BooleanField(
        default=False,
        help_text="If true, select all work types when clicked. If false, select only paintings.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["query"]
        verbose_name = "Example Query"
        verbose_name_plural = "Example Queries"

    def __str__(self):
        return self.query
