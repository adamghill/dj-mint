from django.db import models


class Tag(models.Model):
    label = models.CharField(max_length=20)


class Author(models.Model):
    name = models.CharField(max_length=20)
    city = models.CharField(max_length=20, null=True)
    tags = models.ManyToManyField(Tag, related_name="authors", blank=True)


class Book(models.Model):
    title = models.CharField(max_length=50)
    pages = models.IntegerField(db_index=True)
    doc = models.JSONField(null=True)
    flag = models.BooleanField(default=True)
    author = models.ForeignKey(Author, models.CASCADE, null=True, related_name="books")


class Profile(models.Model):
    author = models.OneToOneField(Author, models.CASCADE, related_name="profile")
    bio = models.CharField(max_length=50)


class Attachment(models.Model):
    title = models.CharField(max_length=50)
    file = models.FileField(upload_to="x/")


class CustomInit(models.Model):
    a = models.IntegerField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.custom = True


class Place(models.Model):
    name = models.CharField(max_length=30)
    code = models.UUIDField(unique=True)


class Restaurant(Place):
    """Multi-table inheritance: select_related/filters cross the parent link."""

    rating = models.DecimalField(max_digits=4, decimal_places=2)
    opened = models.DateTimeField()
    serves = models.BooleanField(default=True)


class Gadget(models.Model):
    """A wide model for differential fuzzing: every common column type, a self-FK, a to_field FK
    (whose lookup value is `slug`, not the pk), reverse FK/M2M, and a Meta.ordering."""

    slug = models.CharField(max_length=20, unique=True)
    code = models.UUIDField()
    price = models.DecimalField(max_digits=10, decimal_places=2)
    made = models.DateTimeField()
    day = models.DateField()
    span = models.DurationField()
    ratio = models.FloatField()
    notes = models.TextField(null=True)
    ok = models.BooleanField(default=False)
    parent = models.ForeignKey("self", models.SET_NULL, null=True, related_name="children")
    ref = models.ForeignKey(
        "self",
        models.SET_NULL,
        null=True,
        to_field="slug",
        related_name="refs",
        db_column="ref_slug",
    )
    maker = models.ForeignKey(Author, models.SET_NULL, null=True, related_name="gadgets")
    place = models.ForeignKey(Place, models.SET_NULL, null=True, related_name="gadgets")
    tags = models.ManyToManyField(Tag, related_name="gadgets", blank=True)

    class Meta:
        ordering = ["day", "id"]


# Postgres-only column types. Defined only on Postgres runs (DJ_MINT_TEST_DB=postgres:NAME) so
# SQLite runs - and installs without psycopg - never import django.contrib.postgres.
from testapp.settings import is_postgres  # noqa: E402

if is_postgres():
    from django.contrib.postgres.fields import ArrayField, HStoreField

    class PgThing(models.Model):
        name = models.CharField(max_length=20)
        tags = ArrayField(models.CharField(max_length=10), default=list)
        nums = ArrayField(models.IntegerField(), null=True)
        grid = ArrayField(ArrayField(models.IntegerField()), null=True)
        attrs = HStoreField(null=True)
