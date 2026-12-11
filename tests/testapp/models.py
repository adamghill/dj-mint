from django.db import models


class Tag(models.Model):
    label = models.CharField(max_length=20)


class Author(models.Model):
    name = models.CharField(max_length=20)
    city = models.CharField(max_length=20, null=True)
    tags = models.ManyToManyField(Tag, related_name="authors", blank=True)


class Book(models.Model):
    title = models.CharField(max_length=50)
    pages = models.IntegerField()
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
