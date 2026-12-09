from django.db import migrations

TAGS = [
    ('Кіно', 'kino'),
    ('Серіали', 'serialy'),
    ('Мультфільми', 'multfilmy'),
    ('Аніме', 'anime'),
    ('Ігри', 'ihry'),
    ('Музика', 'muzyka'),
    ('Меми', 'memy'),
    ('Інтернет', 'internet'),
    ('Історія', 'istoriia'),
    ('Наука', 'nauka'),
    ('Географія', 'heohrafiia'),
    ('Література', 'literatura'),
    ('Спорт', 'sport'),
    ('Їжа', 'yizha'),
    ('Україна', 'ukraina'),
    ('Загальне', 'zahalne'),
]


def create_tags(apps, schema_editor):
    Tag = apps.get_model('quiz', 'Tag')
    for order, (name, slug) in enumerate(TAGS):
        Tag.objects.get_or_create(slug=slug, defaults={'name': name, 'order': order})


def remove_tags(apps, schema_editor):
    apps.get_model('quiz', 'Tag').objects.filter(slug__in=[slug for _, slug in TAGS]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('quiz', '0005_tags_public_profiles'),
    ]

    operations = [
        migrations.RunPython(create_tags, remove_tags),
    ]
