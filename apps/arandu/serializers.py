import os

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.contas.models import PerfilUsuario
from apps.contas.permissions import obter_perfil_usuario

from .dominio_publico import (
    ErroIntegracaoDominioPublico,
    baixar_capa_internet_archive,
    baixar_pdf_internet_archive,
    validar_url_capa_externa,
    validar_url_internet_archive,
)
from .models import Autor, Avaliacao, Categoria, Editora, Emprestimo, Livro
from .services import obter_max_renovacoes
from .validators import detectar_formato_arquivo, validar_arquivo_digital, validar_isbn


def _serializar_categorias_livro(obj):
    """Retorna lista deduplicada de categorias da obra com a categoria principal primeiro."""
    categorias = []
    vistos = set()

    principal = getattr(obj, 'categoria', None)
    if principal is not None:
        categorias.append(principal)
        vistos.add(principal.pk)

    for cat in obj.categorias.all():
        if cat.pk not in vistos:
            categorias.append(cat)
            vistos.add(cat.pk)

    return CategoriaResumoSerializer(categorias, many=True).data


class CategoriaResumoSerializer(serializers.ModelSerializer):
    class Meta:
        model = Categoria
        fields = ['id', 'nome', 'slug']


class CategoriaSerializer(serializers.ModelSerializer):
    total_livros = serializers.SerializerMethodField()

    class Meta:
        model = Categoria
        fields = ['id', 'nome', 'slug', 'descricao', 'total_livros', 'criado_em']
        read_only_fields = ['id', 'slug', 'total_livros', 'criado_em']

    @extend_schema_field(serializers.IntegerField)
    def get_total_livros(self, obj):
        if hasattr(obj, 'total_livros'):
            return int(obj.total_livros or 0)
        return (
            Livro.objects.filter(ativo=True)
            .filter(Q(categoria=obj) | Q(categorias=obj))
            .distinct()
            .count()
        )

    def validate_nome(self, value):
        nome = value.strip()
        if not nome:
            raise serializers.ValidationError(_('O nome da categoria é obrigatório.'))
        qs = Categoria.objects.filter(nome__iexact=nome)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(_('Já existe uma categoria com este nome.'))
        return nome


class AutorResumoSerializer(serializers.ModelSerializer):
    class Meta:
        model = Autor
        fields = ['id', 'nome']


class AutorSerializer(serializers.ModelSerializer):
    total_livros = serializers.SerializerMethodField()

    class Meta:
        model = Autor
        fields = ['id', 'nome', 'nacionalidade', 'biografia', 'total_livros', 'criado_em']
        read_only_fields = ['id', 'total_livros', 'criado_em']

    @extend_schema_field(serializers.IntegerField)
    def get_total_livros(self, obj):
        if hasattr(obj, 'total_livros'):
            return int(obj.total_livros or 0)
        return (
            Livro.objects.filter(ativo=True)
            .filter(Q(categoria=obj) | Q(categorias=obj))
            .distinct()
            .count()
        )

    def validate_nome(self, value):
        nome = value.strip()
        if not nome:
            raise serializers.ValidationError(_('O nome do autor é obrigatório.'))
        return nome


class EditoraResumoSerializer(serializers.ModelSerializer):
    class Meta:
        model = Editora
        fields = ['id', 'nome']


class EditoraSerializer(serializers.ModelSerializer):
    total_livros = serializers.SerializerMethodField()

    class Meta:
        model = Editora
        fields = ['id', 'nome', 'cidade', 'site', 'total_livros', 'criado_em']
        read_only_fields = ['id', 'total_livros', 'criado_em']

    @extend_schema_field(serializers.IntegerField)
    def get_total_livros(self, obj):
        if hasattr(obj, 'total_livros'):
            return int(obj.total_livros or 0)
        return (
            Livro.objects.filter(ativo=True)
            .filter(Q(categoria=obj) | Q(categorias=obj))
            .distinct()
            .count()
        )

    def validate_nome(self, value):
        nome = value.strip()
        if not nome:
            raise serializers.ValidationError(_('O nome da editora é obrigatório.'))
        qs = Editora.objects.filter(nome__iexact=nome)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(_('Já existe uma editora com este nome.'))
        return nome


class EmprestimoResumoLivroSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    dias_restantes = serializers.IntegerField(read_only=True)
    pode_ler = serializers.BooleanField(read_only=True)

    class Meta:
        model = Emprestimo
        fields = [
            'id',
            'status',
            'status_display',
            'data_emprestimo',
            'data_prevista_devolucao',
            'dias_restantes',
            'renovacoes',
            'pode_ler',
        ]


class AvaliacaoSerializer(serializers.ModelSerializer):
    usuario_id = serializers.UUIDField(source='usuario.id', read_only=True)
    usuario_nome = serializers.CharField(source='usuario.nome', read_only=True)
    usuario_turma = serializers.SerializerMethodField()

    class Meta:
        model = Avaliacao
        fields = [
            'id',
            'usuario_id',
            'usuario_nome',
            'usuario_turma',
            'nota',
            'comentario',
            'criado_em',
            'atualizado_em',
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_usuario_turma(self, obj):
        turma = getattr(obj.usuario, 'turma', None)
        return turma.nome if turma is not None else None


class AvaliacaoCreateUpdateSerializer(serializers.Serializer):
    nota = serializers.IntegerField(min_value=1, max_value=5)
    comentario = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=2000,
    )

    def validate_comentario(self, value):
        if value is None:
            return None
        texto = value.strip()
        return texto or None


class LivroListSerializer(serializers.ModelSerializer):
    """Serializer de listagem do catálogo — nunca expõe a URL direta do arquivo privado."""

    autores = AutorResumoSerializer(many=True, read_only=True)
    categoria = CategoriaResumoSerializer(read_only=True)
    categorias = serializers.SerializerMethodField()
    editora = EditoraResumoSerializer(read_only=True)
    formato_display = serializers.CharField(source='get_formato_display', read_only=True)
    disponivel = serializers.BooleanField(read_only=True)
    possui_arquivo = serializers.BooleanField(read_only=True)
    possui_pdf = serializers.BooleanField(read_only=True)
    nome_arquivo = serializers.SerializerMethodField()
    tamanho_arquivo = serializers.SerializerMethodField()
    nota_media = serializers.SerializerMethodField()
    total_avaliacoes = serializers.SerializerMethodField()
    total_acessos = serializers.SerializerMethodField()
    meu_emprestimo = serializers.SerializerMethodField()

    class Meta:
        model = Livro
        fields = [
            'id',
            'titulo',
            'autores',
            'categoria',
            'categorias',
            'editora',
            'isbn',
            'ano_publicacao',
            'capa',
            'formato',
            'formato_display',
            'possui_arquivo',
            'possui_pdf',
            'nome_arquivo',
            'tamanho_arquivo',
            'quantidade_total',
            'quantidade_disponivel',
            'disponivel',
            'dominio_publico',
            'ativo',
            'nota_media',
            'total_avaliacoes',
            'total_acessos',
            'meu_emprestimo',
            'criado_em',
        ]
        read_only_fields = fields

    def _obter_emprestimo_aberto_usuario(self, obj):
        if hasattr(obj, 'emprestimos_abertos_usuario'):
            lista = obj.emprestimos_abertos_usuario
            return lista[0] if lista else None

        request = self.context.get('request')
        perfil = obter_perfil_usuario(getattr(request, 'user', None)) if request else None
        if perfil is None:
            return None

        return (
            Emprestimo.objects.filter(
                livro=obj,
                usuario=perfil,
                status__in=[Emprestimo.STATUS_ATIVO, Emprestimo.STATUS_ATRASADO],
            )
            .order_by('-data_emprestimo')
            .first()
        )

    @extend_schema_field(CategoriaResumoSerializer(many=True))
    def get_categorias(self, obj):
        return _serializar_categorias_livro(obj)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_nome_arquivo(self, obj):
        if not obj.arquivo_pdf or not obj.arquivo_pdf.name:
            return None
        return os.path.basename(obj.arquivo_pdf.name)

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_tamanho_arquivo(self, obj):
        if not obj.arquivo_pdf or not obj.arquivo_pdf.name:
            return None
        try:
            return obj.arquivo_pdf.size
        except (OSError, ValueError):
            return None

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_nota_media(self, obj):
        media = getattr(obj, 'nota_media', None)
        if media is None:
            return None
        return round(float(media), 2)

    @extend_schema_field(serializers.IntegerField)
    def get_total_avaliacoes(self, obj):
        if hasattr(obj, 'total_avaliacoes'):
            return int(obj.total_avaliacoes or 0)
        return obj.avaliacoes.count()

    @extend_schema_field(serializers.IntegerField)
    def get_total_acessos(self, obj):
        if hasattr(obj, 'total_acessos'):
            return int(obj.total_acessos or 0)
        return obj.registros_acesso.count()

    @extend_schema_field(EmprestimoResumoLivroSerializer(allow_null=True))
    def get_meu_emprestimo(self, obj):
        emprestimo = self._obter_emprestimo_aberto_usuario(obj)
        if emprestimo is None:
            return None
        return EmprestimoResumoLivroSerializer(emprestimo).data


class LivroDetailSerializer(LivroListSerializer):
    """Detalhes completos da obra no catálogo com permissões calculadas de leitura e download."""

    cadastrado_por_nome = serializers.SerializerMethodField()
    pode_ler = serializers.SerializerMethodField()
    pode_baixar = serializers.SerializerMethodField()
    minha_avaliacao = serializers.SerializerMethodField()

    class Meta(LivroListSerializer.Meta):
        fields = LivroListSerializer.Meta.fields + [
            'sinopse',
            'cadastrado_por_nome',
            'pode_ler',
            'pode_baixar',
            'minha_avaliacao',
            'atualizado_em',
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_cadastrado_por_nome(self, obj):
        if obj.cadastrado_por is None:
            return None
        return obj.cadastrado_por.nome

    @extend_schema_field(serializers.BooleanField)
    def get_pode_baixar(self, obj):
        return bool(obj.pode_baixar_direto)

    @extend_schema_field(serializers.BooleanField)
    def get_pode_ler(self, obj):
        if not obj.ativo or not obj.possui_pdf:
            return False
        if obj.dominio_publico:
            return True

        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        if user is not None and (user.is_superuser or user.is_staff):
            return True

        perfil = obter_perfil_usuario(user) if user else None
        if perfil is not None and perfil.eh_bibliotecario:
            return True

        emprestimo = self._obter_emprestimo_aberto_usuario(obj)
        return bool(emprestimo and emprestimo.pode_ler)

    @extend_schema_field(AvaliacaoSerializer(allow_null=True))
    def get_minha_avaliacao(self, obj):
        if hasattr(obj, 'avaliacoes_usuario'):
            lista = obj.avaliacoes_usuario
            avaliacao = lista[0] if lista else None
        else:
            request = self.context.get('request')
            perfil = obter_perfil_usuario(getattr(request, 'user', None)) if request else None
            if perfil is None:
                return None
            avaliacao = (
                Avaliacao.objects.select_related('usuario', 'usuario__turma')
                .filter(livro=obj, usuario=perfil)
                .first()
            )

        if avaliacao is None:
            return None
        return AvaliacaoSerializer(avaliacao).data


class LivroGestaoSerializer(LivroListSerializer):
    """Leitura completa de obras na gestão do acervo (inclui obras ocultas e empréstimos ativos)."""

    cadastrado_por_nome = serializers.SerializerMethodField()
    emprestimos_ativos = serializers.SerializerMethodField()

    class Meta(LivroListSerializer.Meta):
        fields = LivroListSerializer.Meta.fields + [
            'sinopse',
            'cadastrado_por_nome',
            'emprestimos_ativos',
            'atualizado_em',
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_cadastrado_por_nome(self, obj):
        if obj.cadastrado_por is None:
            return None
        return obj.cadastrado_por.nome

    @extend_schema_field(serializers.IntegerField)
    def get_emprestimos_ativos(self, obj):
        if hasattr(obj, 'emprestimos_ativos'):
            return int(obj.emprestimos_ativos or 0)
        return obj.emprestimos.filter(
            status__in=[Emprestimo.STATUS_ATIVO, Emprestimo.STATUS_ATRASADO]
        ).count()


class LivroGestaoWriteSerializer(serializers.ModelSerializer):
    """Cadastro e edição (multipart/form-data ou JSON) de obras pelo bibliotecário."""

    categoria = serializers.PrimaryKeyRelatedField(
        queryset=Categoria.objects.all(),
        required=False,
    )
    categorias = serializers.PrimaryKeyRelatedField(
        queryset=Categoria.objects.all(),
        many=True,
        required=False,
        help_text=_('Lista de categorias/gêneros da obra (permite mais de uma).'),
    )
    autores = serializers.PrimaryKeyRelatedField(
        queryset=Autor.objects.all(),
        many=True,
        required=False,
    )
    autores_nomes = serializers.ListField(
        child=serializers.CharField(max_length=150),
        required=False,
        write_only=True,
        help_text=_('Opcional: lista de nomes de autores para vincular/criar automaticamente.'),
    )
    editora_nome = serializers.CharField(
        max_length=150,
        required=False,
        allow_blank=True,
        allow_null=True,
        write_only=True,
        help_text=_('Opcional: nome da editora para vincular/criar automaticamente.'),
    )
    isbn = serializers.CharField(
        max_length=20,
        required=False,
        allow_blank=True,
        allow_null=True,
        validators=[validar_isbn],
    )
    arquivo_pdf = serializers.FileField(
        required=False,
        allow_null=True,
        validators=[validar_arquivo_digital],
    )
    arquivo_url_externa = serializers.URLField(
        required=False,
        allow_blank=True,
        allow_null=True,
        write_only=True,
    )
    capa_url_externa = serializers.URLField(
        required=False,
        allow_blank=True,
        allow_null=True,
        write_only=True,
    )
    quantidade_total = serializers.IntegerField(min_value=1, required=False, default=1)
    quantidade_disponivel = serializers.IntegerField(min_value=0, required=False)

    class Meta:
        model = Livro
        fields = [
            'titulo',
            'autores',
            'autores_nomes',
            'editora',
            'editora_nome',
            'categoria',
            'categorias',
            'isbn',
            'ano_publicacao',
            'sinopse',
            'capa',
            'capa_url_externa',
            'arquivo_pdf',
            'arquivo_url_externa',
            'quantidade_total',
            'quantidade_disponivel',
            'dominio_publico',
            'ativo',
        ]

    def validate_titulo(self, value):
        titulo = value.strip()
        if not titulo:
            raise serializers.ValidationError(_('O título da obra é obrigatório.'))
        return titulo

    def validate_isbn(self, value):
        if value is None:
            return None
        isbn_limpo = value.strip() or None
        if isbn_limpo is not None:
            qs = Livro.objects.filter(isbn=isbn_limpo)
            if self.instance is not None:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(_('Já existe uma obra cadastrada com este ISBN.'))
        return isbn_limpo

    def validate_ano_publicacao(self, value):
        ano_atual = timezone.localdate().year
        if value > ano_atual + 1:
            raise serializers.ValidationError(_('O ano de publicação não pode estar no futuro.'))
        return value

    def validate(self, attrs):
        instance = self.instance

        categorias_enviadas = attrs.get('categorias', serializers.empty)
        categoria_enviada = attrs.get('categoria', serializers.empty)

        if categorias_enviadas is not serializers.empty:
            if len(categorias_enviadas) == 0:
                raise serializers.ValidationError({
                    'categorias': _('Selecione pelo menos uma categoria para a obra.'),
                })
            if categoria_enviada is serializers.empty:
                if instance is None or instance.categoria not in categorias_enviadas:
                    attrs['categoria'] = categorias_enviadas[0]
        elif instance is None and categoria_enviada is serializers.empty:
            raise serializers.ValidationError({
                'categoria': _('Selecione pelo menos uma categoria para a obra.'),
            })

        dominio_publico = attrs.get(
            'dominio_publico',
            instance.dominio_publico if instance is not None else False,
        )
        arquivo = attrs.get('arquivo_pdf', serializers.empty)

        arquivo_url_externa = (attrs.get('arquivo_url_externa') or '').strip()
        capa_url_externa = (attrs.get('capa_url_externa') or '').strip()

        if arquivo_url_externa:
            try:
                validar_url_internet_archive(arquivo_url_externa)
            except ErroIntegracaoDominioPublico as exc:
                raise serializers.ValidationError({'arquivo_url_externa': str(exc.message)})

        if capa_url_externa:
            try:
                validar_url_capa_externa(capa_url_externa)
            except ErroIntegracaoDominioPublico as exc:
                raise serializers.ValidationError({'capa_url_externa': str(exc.message)})

        if arquivo is not serializers.empty and arquivo is not None:
            formato_resolvido = detectar_formato_arquivo(arquivo)
        elif arquivo_url_externa:
            formato_resolvido = Livro.FORMATO_PDF
        elif instance is not None:
            formato_resolvido = instance.formato
        else:
            formato_resolvido = Livro.FORMATO_PDF

        if not dominio_publico and formato_resolvido == Livro.FORMATO_EPUB:
            raise serializers.ValidationError({
                'arquivo_pdf': _(
                    'Obras em aluguel temporário devem estar em formato PDF para leitura no navegador.'
                )
            })

        total = attrs.get(
            'quantidade_total',
            instance.quantidade_total if instance is not None else 1,
        )
        if 'quantidade_disponivel' in attrs:
            disponivel = attrs['quantidade_disponivel']
        elif instance is None:
            disponivel = total
            attrs['quantidade_disponivel'] = disponivel
        elif 'quantidade_total' in attrs:
            delta = total - instance.quantidade_total
            disponivel = max(0, min(total, instance.quantidade_disponivel + delta))
            attrs['quantidade_disponivel'] = disponivel
        else:
            disponivel = instance.quantidade_disponivel

        if disponivel > total:
            raise serializers.ValidationError({
                'quantidade_disponivel': _(
                    'A quantidade disponível não pode ser maior que o total de exemplares.'
                )
            })

        return attrs

    def _vincular_autores(self, livro, autores_ids, autores_nomes):
        autores_finais = list(autores_ids) if autores_ids is not None else []
        if autores_nomes is not None:
            for nome_bruto in autores_nomes:
                nome = nome_bruto.strip()
                if not nome:
                    continue
                autor = Autor.objects.filter(nome__iexact=nome).first()
                if autor is None:
                    autor = Autor.objects.create(nome=nome)
                if autor not in autores_finais:
                    autores_finais.append(autor)

        if autores_ids is not None or autores_nomes is not None:
            livro.autores.set(autores_finais)

    def _aplicar_midias_externas(self, validated_data):
        arquivo_url_externa = (validated_data.pop('arquivo_url_externa', None) or '').strip()
        capa_url_externa = (validated_data.pop('capa_url_externa', None) or '').strip()
        titulo = validated_data.get('titulo') or (self.instance.titulo if self.instance else 'obra')

        if arquivo_url_externa and not validated_data.get('arquivo_pdf'):
            try:
                validated_data['arquivo_pdf'] = baixar_pdf_internet_archive(
                    arquivo_url_externa,
                    titulo_fallback=titulo,
                )
            except ErroIntegracaoDominioPublico as exc:
                raise serializers.ValidationError({'arquivo_pdf': str(exc.message)})

        if capa_url_externa and not validated_data.get('capa'):
            try:
                capa_baixada = baixar_capa_internet_archive(
                    capa_url_externa,
                    titulo_fallback=titulo,
                )
                if capa_baixada is not None:
                    validated_data['capa'] = capa_baixada
            except ErroIntegracaoDominioPublico:
                pass

    def _vincular_editora(self, validated_data):
        if 'editora_nome' not in validated_data:
            return
        editora_nome = (validated_data.pop('editora_nome') or '').strip()
        if validated_data.get('editora') is not None:
            return
        if not editora_nome:
            validated_data['editora'] = None
            return
        editora = Editora.objects.filter(nome__iexact=editora_nome).first()
        if editora is None:
            editora = Editora.objects.create(nome=editora_nome)
        validated_data['editora'] = editora

    def _vincular_categorias(self, livro, categorias_lista):
        if categorias_lista is not None:
            finais = []
            vistos = set()
            if livro.categoria_id is not None:
                finais.append(livro.categoria)
                vistos.add(livro.categoria_id)
            for cat in categorias_lista:
                if cat.pk not in vistos:
                    finais.append(cat)
                    vistos.add(cat.pk)
            livro.categorias.set(finais)
        elif livro.categoria_id is not None:
            livro.categorias.add(livro.categoria)

    @transaction.atomic
    def create(self, validated_data):
        autores_ids = validated_data.pop('autores', None)
        autores_nomes = validated_data.pop('autores_nomes', None)
        categorias_lista = validated_data.pop('categorias', None)
        self._vincular_editora(validated_data)
        self._aplicar_midias_externas(validated_data)

        request = self.context.get('request')
        perfil = obter_perfil_usuario(getattr(request, 'user', None)) if request else None
        if perfil is not None:
            validated_data['cadastrado_por'] = perfil

        livro = Livro.objects.create(**validated_data)
        self._vincular_autores(livro, autores_ids, autores_nomes)
        self._vincular_categorias(livro, categorias_lista)
        return livro

    @transaction.atomic
    def update(self, instance, validated_data):
        autores_ids = validated_data.pop('autores', None)
        autores_nomes = validated_data.pop('autores_nomes', None)
        categorias_lista = validated_data.pop('categorias', None)
        self._vincular_editora(validated_data)
        self._aplicar_midias_externas(validated_data)

        for campo, valor in validated_data.items():
            setattr(instance, campo, valor)
        instance.save()

        self._vincular_autores(instance, autores_ids, autores_nomes)
        self._vincular_categorias(instance, categorias_lista)
        return instance


class GestaoResumoSerializer(serializers.Serializer):
    total_obras = serializers.IntegerField()
    obras_ativas = serializers.IntegerField()
    emprestimos_ativos = serializers.IntegerField()
    em_atraso = serializers.IntegerField()
    total_leituras = serializers.IntegerField()
    total_downloads = serializers.IntegerField()
    total_alunos = serializers.IntegerField()


class EmprestimoLivroDetalhesSerializer(serializers.ModelSerializer):
    """Resumo da obra dentro de um empréstimo — nunca expõe a URL direta do arquivo privado."""

    autores = AutorResumoSerializer(many=True, read_only=True)
    categoria = CategoriaResumoSerializer(read_only=True)
    categorias = serializers.SerializerMethodField()
    editora = EditoraResumoSerializer(read_only=True)
    formato_display = serializers.CharField(source='get_formato_display', read_only=True)

    class Meta:
        model = Livro
        fields = [
            'id',
            'titulo',
            'autores',
            'categoria',
            'categorias',
            'editora',
            'capa',
            'formato',
            'formato_display',
            'dominio_publico',
            'quantidade_disponivel',
            'quantidade_total',
        ]
        read_only_fields = fields

    @extend_schema_field(CategoriaResumoSerializer(many=True))
    def get_categorias(self, obj):
        return _serializar_categorias_livro(obj)


class EmprestimoUsuarioDetalhesSerializer(serializers.ModelSerializer):
    """Resumo do usuário vinculado ao empréstimo."""

    turma_nome = serializers.SerializerMethodField()

    class Meta:
        model = PerfilUsuario
        fields = ['id', 'nome', 'email', 'matricula', 'turma_nome']
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_turma_nome(self, obj):
        return obj.turma.nome if obj.turma is not None else None


class EmprestimoSerializer(serializers.ModelSerializer):
    """Representação completa de um empréstimo digital com permissões e flags de renovação."""

    livro = serializers.UUIDField(source='livro_id', read_only=True)
    livro_detalhes = EmprestimoLivroDetalhesSerializer(source='livro', read_only=True)
    usuario = serializers.UUIDField(source='usuario_id', read_only=True)
    usuario_detalhes = EmprestimoUsuarioDetalhesSerializer(source='usuario', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    max_renovacoes = serializers.SerializerMethodField()
    pode_renovar = serializers.SerializerMethodField()
    dias_restantes = serializers.IntegerField(read_only=True)
    esta_vencido = serializers.BooleanField(read_only=True)
    pode_ler = serializers.BooleanField(read_only=True)
    pode_baixar = serializers.BooleanField(read_only=True)

    class Meta:
        model = Emprestimo
        fields = [
            'id',
            'livro',
            'livro_detalhes',
            'usuario',
            'usuario_detalhes',
            'data_emprestimo',
            'data_prevista_devolucao',
            'data_devolucao',
            'status',
            'status_display',
            'renovacoes',
            'max_renovacoes',
            'pode_renovar',
            'dias_restantes',
            'esta_vencido',
            'pode_ler',
            'pode_baixar',
            'observacoes',
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.IntegerField)
    def get_max_renovacoes(self, obj):
        return obter_max_renovacoes()

    @extend_schema_field(serializers.BooleanField)
    def get_pode_renovar(self, obj):
        return (
            obj.status == Emprestimo.STATUS_ATIVO
            and obj.data_prevista_devolucao >= timezone.localdate()
            and obj.renovacoes < obter_max_renovacoes()
        )


class EmprestimoCreateSerializer(serializers.Serializer):
    """Payload de solicitação de um novo empréstimo digital."""

    livro = serializers.UUIDField(required=True)
    observacoes = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        max_length=1000,
    )


class AcervoPublicoListSerializer(serializers.ModelSerializer):
    """Serializer público do acervo para consumo externo (somente metadados públicos)."""

    autores = AutorResumoSerializer(many=True, read_only=True)
    categoria = CategoriaResumoSerializer(read_only=True)
    categorias = serializers.SerializerMethodField()
    editora = EditoraResumoSerializer(read_only=True)
    formato_display = serializers.CharField(source='get_formato_display', read_only=True)
    disponivel = serializers.BooleanField(read_only=True)
    nota_media = serializers.SerializerMethodField()
    total_avaliacoes = serializers.SerializerMethodField()

    class Meta:
        model = Livro
        fields = [
            'id',
            'titulo',
            'autores',
            'categoria',
            'categorias',
            'editora',
            'isbn',
            'ano_publicacao',
            'capa',
            'formato',
            'formato_display',
            'disponivel',
            'dominio_publico',
            'nota_media',
            'total_avaliacoes',
            'criado_em',
        ]
        read_only_fields = fields

    @extend_schema_field(CategoriaResumoSerializer(many=True))
    def get_categorias(self, obj):
        return _serializar_categorias_livro(obj)

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_nota_media(self, obj):
        media = getattr(obj, 'nota_media', None)
        if media is None:
            return None
        return round(float(media), 2)

    @extend_schema_field(serializers.IntegerField)
    def get_total_avaliacoes(self, obj):
        if hasattr(obj, 'total_avaliacoes'):
            return int(obj.total_avaliacoes or 0)
        return obj.avaliacoes.count()


class AcervoPublicoDetailSerializer(AcervoPublicoListSerializer):
    """Detalhes públicos de uma obra ativa do acervo (sem arquivos privados ou dados pessoais)."""

    class Meta(AcervoPublicoListSerializer.Meta):
        fields = AcervoPublicoListSerializer.Meta.fields + [
            'sinopse',
            'atualizado_em',
        ]
        read_only_fields = fields


class SessaoAnonimaAcervoSerializer(serializers.Serializer):
    """Resumo do estado de navegação armazenado em request.session para visitantes anônimos."""

    anonima = serializers.BooleanField(read_only=True)
    total_consultas = serializers.IntegerField(read_only=True)
    ultimas_buscas = serializers.ListField(child=serializers.CharField(), read_only=True)
    ultimos_filtros = serializers.DictField(child=serializers.CharField(), read_only=True)
    obras_visualizadas = serializers.ListField(child=serializers.CharField(), read_only=True)

