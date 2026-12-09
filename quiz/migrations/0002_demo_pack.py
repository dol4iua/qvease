from django.db import migrations

DEMO = {
    'Космос': [
        (100, 'Яка планета найближча до Сонця?', 'Меркурій'),
        (200, 'Яка планета найбільша в Сонячній системі?', 'Юпітер'),
        (300, 'Хто став першою людиною в космосі?', 'Юрій Гагарін'),
        (400, 'Як називається галактика, у якій ми живемо?', 'Чумацький Шлях'),
        (500, 'Хто став першим космонавтом незалежної України?', 'Леонід Каденюк'),
    ],
    'Міста України': [
        (100, 'Яке місто є столицею України?', 'Київ'),
        (200, 'Яке місто називають «перлиною біля моря»?', 'Одеса'),
        (300, 'Яке місто називають містом Лева?', 'Львів'),
        (400, 'У якому місті розташований острів Хортиця?', 'Запоріжжя'),
        (500, 'Яке місто відоме фортецею над каньйоном річки Смотрич?', 'Камʼянець-Подільський'),
    ],
    'Тварини': [
        (100, 'Яка наземна тварина найбільша у світі?', 'Слон'),
        (200, 'Яка наземна тварина найшвидша?', 'Гепард'),
        (300, 'Скільки сердець має восьминіг?', 'Три'),
        (400, 'Яка тварина найбільша на Землі?', 'Синій кит'),
        (500, 'Як англійською називають дитинча кенгуру?', 'Joey (джої)'),
    ],
}


def create_demo(apps, schema_editor):
    Pack = apps.get_model('quiz', 'Pack')
    Theme = apps.get_model('quiz', 'Theme')
    Question = apps.get_model('quiz', 'Question')
    pack = Pack.objects.create(title='Приклад: перша гра')
    for order, (name, questions) in enumerate(DEMO.items()):
        theme = Theme.objects.create(pack=pack, name=name, order=order)
        for points, text, answer in questions:
            Question.objects.create(theme=theme, points=points, text=text, answer=answer)


class Migration(migrations.Migration):
    dependencies = [('quiz', '0001_initial')]

    operations = [migrations.RunPython(create_demo, migrations.RunPython.noop)]
