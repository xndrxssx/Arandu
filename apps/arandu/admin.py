from django.contrib import admin, messages
from django.contrib.admin.widgets import AdminFileWidget
from django.utils import timezone

from .models import (
    Autor,
    Avaliacao,
    Categoria,
    Editora,
    Emprestimo,
    Livro,
    RegistroAcesso,
)
from .services import ErroRegraEmprestimo, devolver_emprestimo
from .storage import PrivateMediaStorage


class PrivateAdminFileWidget(AdminFileWidget):
    """Widget admin que exibe o nome do arquivo privado sem expor URL pública."""

    template_name = 'arandu/admin/widgets/private_file_input.html'

    def is_initial(self, value):
        return bool(value and getattr(value, 'name', None))


def _devolver_emprestimo_acid(emprestimo_id):
    """
    Devolve um empréstimo de forma idempotente no Django Admin delegando à camada ACID.
    """
    try:
        _, devolvido_agora = devolver_emprestimo(emprestimo_id)
        return devolvido_agora
    except ErroRegraEmprestimo:
        return False


class LivroInline(admin.TabularInline):
    model = Livro
    extra = 0
    fields = (
        'titulo',
        'formato',
        'ano_publicacao',
        'quantidade_disponivel',
        'quantidade_total',
        'dominio_publico',
        'ativo',
    )
    show_change_link = True


class EmprestimoLivroInline(admin.TabularInline):
    model = Emprestimo
    extra = 0
    fields = ('usuario', 'data_emprestimo', 'data_prevista_devolucao', 'status', 'renovacoes')
    readonly_fields = ('data_emprestimo',)
    show_change_link = True


class AvaliacaoLivroInline(admin.TabularInline):
    model = Avaliacao
    extra = 0
    fields = ('usuario', 'nota', 'comentario', 'criado_em')
    readonly_fields = ('criado_em',)
    show_change_link = True


@admin.register(Categoria)
class CategoriaAdmin(admin.ModelAdmin):
    list_display = ('nome', 'slug', 'criado_em')
    search_fields = ('nome', 'descricao')
    prepopulated_fields = {'slug': ('nome',)}
    readonly_fields = ('id', 'criado_em')
    fieldsets = (
        (
            'Identificação',
            {
                'fields': ('nome', 'slug', 'descricao'),
            },
        ),
        (
            'Auditoria',
            {
                'classes': ('collapse',),
                'fields': ('id', 'criado_em'),
            },
        ),
    )
    inlines = [LivroInline]


@admin.register(Autor)
class AutorAdmin(admin.ModelAdmin):
    list_display = ('nome', 'nacionalidade', 'criado_em')
    search_fields = ('nome', 'nacionalidade')
    readonly_fields = ('id', 'criado_em')
    fieldsets = (
        (
            'Dados do Autor',
            {
                'fields': ('nome', 'nacionalidade', 'biografia'),
            },
        ),
        (
            'Auditoria',
            {
                'classes': ('collapse',),
                'fields': ('id', 'criado_em'),
            },
        ),
    )


@admin.register(Editora)
class EditoraAdmin(admin.ModelAdmin):
    list_display = ('nome', 'cidade', 'site', 'criado_em')
    search_fields = ('nome', 'cidade')
    readonly_fields = ('id', 'criado_em')
    fieldsets = (
        (
            'Dados da Editora',
            {
                'fields': ('nome', 'cidade', 'site'),
            },
        ),
        (
            'Auditoria',
            {
                'classes': ('collapse',),
                'fields': ('id', 'criado_em'),
            },
        ),
    )
    inlines = [LivroInline]


@admin.register(Livro)
class LivroAdmin(admin.ModelAdmin):
    list_display = (
        'titulo',
        'categoria',
        'editora',
        'formato',
        'ano_publicacao',
        'quantidade_disponivel',
        'quantidade_total',
        'dominio_publico',
        'ativo',
    )
    list_filter = ('categoria', 'categorias', 'formato', 'dominio_publico', 'ativo', 'ano_publicacao', 'criado_em')
    search_fields = ('titulo', 'autores__nome', 'isbn', 'sinopse')
    readonly_fields = ('id', 'formato', 'criado_em', 'atualizado_em')
    autocomplete_fields = ['categoria', 'categorias', 'editora', 'autores', 'cadastrado_por']
    fieldsets = (
        (
            'Identificação da Obra',
            {
                'fields': ('titulo', 'autores', 'categoria', 'categorias', 'editora', 'isbn', 'ano_publicacao', 'sinopse'),
            },
        ),
        (
            'Arquivos e Direitos de Acesso',
            {
                'fields': ('capa', 'arquivo_pdf', 'formato', 'dominio_publico', 'ativo'),
            },
        ),
        (
            'Controle de Licenças / Estoque',
            {
                'fields': ('quantidade_total', 'quantidade_disponivel', 'cadastrado_por'),
            },
        ),
        (
            'Auditoria',
            {
                'classes': ('collapse',),
                'fields': ('id', 'criado_em', 'atualizado_em'),
            },
        ),
    )
    inlines = [EmprestimoLivroInline, AvaliacaoLivroInline]
    actions = ('ativar_obras', 'ocultar_obras')

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if isinstance(getattr(db_field, 'storage', None), PrivateMediaStorage):
            kwargs['widget'] = PrivateAdminFileWidget
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if form.instance.categoria_id:
            form.instance.categorias.add(form.instance.categoria_id)

    @admin.action(description='Ativar obras selecionadas no catálogo')
    def ativar_obras(self, request, queryset):
        atualizadas = queryset.update(ativo=True)
        self.message_user(
            request,
            f'{atualizadas} obra(s) ativada(s) no catálogo.',
            level=messages.SUCCESS,
        )

    @admin.action(description='Ocultar obras selecionadas do catálogo')
    def ocultar_obras(self, request, queryset):
        atualizadas = queryset.update(ativo=False)
        self.message_user(
            request,
            f'{atualizadas} obra(s) ocultada(s) do catálogo.',
            level=messages.SUCCESS,
        )


@admin.register(Emprestimo)
class EmprestimoAdmin(admin.ModelAdmin):
    list_display = (
        'livro',
        'usuario',
        'data_emprestimo',
        'data_prevista_devolucao',
        'data_devolucao',
        'status',
        'renovacoes',
    )
    list_filter = ('status', 'data_emprestimo', 'data_prevista_devolucao')
    search_fields = ('livro__titulo', 'livro__isbn', 'usuario__nome', 'usuario__matricula')
    date_hierarchy = 'data_emprestimo'
    readonly_fields = ('id', 'data_emprestimo')
    autocomplete_fields = ['livro', 'usuario']
    fieldsets = (
        (
            'Vínculo',
            {
                'fields': ('usuario', 'livro', 'status'),
            },
        ),
        (
            'Prazos e Renovações',
            {
                'fields': ('data_emprestimo', 'data_prevista_devolucao', 'data_devolucao', 'renovacoes'),
            },
        ),
        (
            'Observações e Auditoria',
            {
                'classes': ('collapse',),
                'fields': ('observacoes', 'id'),
            },
        ),
    )
    actions = ('marcar_como_devolvidos', 'sincronizar_atrasos_action')

    @admin.action(description='Marcar empréstimos selecionados como devolvidos (ACID)')
    def marcar_como_devolvidos(self, request, queryset):
        devolvidos = 0
        ja_devolvidos = 0
        for emp_id in queryset.values_list('pk', flat=True):
            if _devolver_emprestimo_acid(emp_id):
                devolvidos += 1
            else:
                ja_devolvidos += 1

        if devolvidos > 0:
            self.message_user(
                request,
                f'{devolvidos} empréstimo(s) devolvido(s) com atualização atômica de estoque.',
                level=messages.SUCCESS,
            )
        if ja_devolvidos > 0:
            self.message_user(
                request,
                f'{ja_devolvidos} empréstimo(s) já estavam marcados como devolvidos (idempotência preservada).',
                level=messages.INFO,
            )

    @admin.action(description='Sincronizar atrasos (marcar vencidos como ATRASADO)')
    def sincronizar_atrasos_action(self, request, queryset):
        hoje = timezone.localdate()
        atualizados = queryset.filter(
            status=Emprestimo.STATUS_ATIVO,
            data_prevista_devolucao__lt=hoje,
        ).update(status=Emprestimo.STATUS_ATRASADO)
        if atualizados > 0:
            self.message_user(
                request,
                f'{atualizados} empréstimo(s) vencido(s) atualizado(s) para ATRASADO.',
                level=messages.WARNING,
            )
        else:
            self.message_user(
                request,
                'Nenhum empréstimo selecionado estava vencido em andamento.',
                level=messages.INFO,
            )


@admin.register(Avaliacao)
class AvaliacaoAdmin(admin.ModelAdmin):
    list_display = ('livro', 'usuario', 'nota', 'criado_em')
    list_filter = ('nota', 'criado_em')
    search_fields = ('livro__titulo', 'usuario__nome', 'comentario')
    readonly_fields = ('id', 'criado_em', 'atualizado_em')
    autocomplete_fields = ['livro', 'usuario']
    fieldsets = (
        (
            'Avaliação',
            {
                'fields': ('livro', 'usuario', 'nota', 'comentario'),
            },
        ),
        (
            'Auditoria',
            {
                'classes': ('collapse',),
                'fields': ('id', 'criado_em', 'atualizado_em'),
            },
        ),
    )


@admin.register(RegistroAcesso)
class RegistroAcessoAdmin(admin.ModelAdmin):
    list_display = ('livro', 'usuario', 'tipo', 'ip', 'acessado_em')
    list_filter = ('tipo', 'acessado_em')
    search_fields = ('livro__titulo', 'usuario__nome', 'ip')
    date_hierarchy = 'acessado_em'
    readonly_fields = ('id', 'usuario', 'livro', 'emprestimo', 'tipo', 'ip', 'acessado_em')
    fieldsets = (
        (
            'Detalhes do Acesso',
            {
                'fields': ('tipo', 'livro', 'usuario', 'emprestimo', 'ip'),
            },
        ),
        (
            'Auditoria',
            {
                'fields': ('id', 'acessado_em'),
            },
        ),
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
