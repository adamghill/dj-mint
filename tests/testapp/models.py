from django.db import models
from django.db.models.fields.related import ReverseManyToOneDescriptor
from django.db.models.lookups import StartsWith
from django.db.models.query_utils import PathInfo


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


class StartsWithRel(models.ForeignObjectRel):
    """Lets ReverseManyToOneDescriptor work from the reverse side too."""

    @property
    def foreign_related_fields(self):
        return tuple(lhs_field for lhs_field, rhs_field in self.field.related_fields)

    def get_attname(self):
        return self.name


class StartsWithRelation(models.ForeignObject):
    """A relation with no join columns: its whole ON clause is an extra restriction
    (`to.slug LIKE from.slug || '%'`), reversed when joined from the other side. Adapted from
    Django's own tests/foreign_object/models/empty_join.py."""

    auto_created = False
    many_to_many = False
    many_to_one = True
    one_to_many = False
    one_to_one = False
    rel_class = StartsWithRel

    def __init__(self, *args, **kwargs):
        kwargs["on_delete"] = models.DO_NOTHING
        super().__init__(*args, **kwargs)

    @property
    def field(self):
        return self.remote_field

    def get_extra_restriction(self, alias, related_alias):
        to_field = self.remote_field.model._meta.get_field(self.to_fields[0])
        from_field = self.model._meta.get_field(self.from_fields[0])
        return StartsWith(to_field.get_col(alias), from_field.get_col(related_alias))

    def get_joining_fields(self, reverse_join=False):
        return ()

    def get_path_info(self, filtered_relation=None):
        to_opts = self.remote_field.model._meta
        return [
            PathInfo(
                from_opts=self.model._meta,
                to_opts=to_opts,
                target_fields=(to_opts.pk,),
                join_field=self,
                m2m=False,
                direct=False,
                filtered_relation=filtered_relation,
            )
        ]

    def get_reverse_path_info(self, filtered_relation=None):
        to_opts = self.model._meta
        return [
            PathInfo(
                from_opts=self.remote_field.model._meta,
                to_opts=to_opts,
                target_fields=(to_opts.pk,),
                join_field=self.remote_field,
                m2m=False,
                direct=False,
                filtered_relation=filtered_relation,
            )
        ]

    def contribute_to_class(self, cls, name, private_only=False):
        super().contribute_to_class(cls, name, private_only)
        setattr(cls, self.name, ReverseManyToOneDescriptor(self))


class SlugPage(models.Model):
    slug = models.CharField(max_length=20, unique=True)
    descendants = StartsWithRelation(
        "self", from_fields=["slug"], to_fields=["slug"], related_name="ascendants"
    )

    class Meta:
        ordering = ["slug"]


# Postgres-only column types. Defined only on Postgres runs (DJ_MINT_TEST_DB=postgres:NAME) so
# SQLite runs - and installs without psycopg - never import django.contrib.postgres.
from testapp.settings import is_postgres

if is_postgres():
    from django.contrib.postgres.fields import (
        ArrayField,
        DateRangeField,
        DateTimeRangeField,
        HStoreField,
    )

    class PgThing(models.Model):
        name = models.CharField(max_length=20)
        tags = ArrayField(models.CharField(max_length=10), default=list)
        nums = ArrayField(models.IntegerField(), null=True)
        grid = ArrayField(ArrayField(models.IntegerField()), null=True)
        attrs = HStoreField(null=True)
        span = DateTimeRangeField(null=True)
        days = DateRangeField(null=True)
