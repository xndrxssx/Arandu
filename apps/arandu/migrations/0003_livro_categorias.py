# Generated manually for Arandu (Django 3.2.11)

from django.db import migrations, models
import django.db.models.deletion


def popular_categorias_existentes(apps, schema_editor):
    Livro = apps.get_model('arandu', 'Livro')
    for livro in Livro.objects.exclude(categoria_id__isnull=True).iterator():
        livro.categorias.add(livro.categoria_id)


class Migration(migrations.Migration):

    dependencies = [
        ('arandu', '0002_livro_formato_e_arquivo_digital'),
    ]

    operations = [
        migrations.AlterField(
            model_name='livro',
            name='categoria',
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name='livros',
                to='arandu.categoria',
                verbose_name='Categoria Principal',
            ),
        ),
        migrations.AddField(
            model_name='livro',
            name='categorias',
            field=models.ManyToManyField(
                blank=True,
                related_name='livros_categorias',
                to='arandu.Categoria',
                verbose_name='Categorias / Gêneros',
            ),
        ),
        migrations.RunPython(popular_categorias_existentes, migrations.RunPython.noop),
    ]
