import os

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_ipv46_address
from django.db import connection
from django.db.models import Avg, Count, FloatField, IntegerField, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import FileResponse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import filters, mixins, status, viewsets

try:
    from botocore.exceptions import ClientError
except ImportError:  # pragma: no cover
    ClientError = None
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.contas.models import PerfilUsuario
from apps.contas.permissions import IsBibliotecario, IsUsuarioAtivo, obter_perfil_usuario
from core.pagination import AranduPagination

from .dominio_publico import (
    AUTORES_BRASILEIROS_REFERENCIA,
    ErroIntegracaoDominioPublico,
    buscar_livro_por_isbn,
    buscar_obras_internet_archive,
)
from .filters import EmprestimoFilter, EmprestimoGestaoFilter, LivroFilter, LivroGestaoFilter
from .models import Autor, Avaliacao, Categoria, Editora, Emprestimo, Livro, RegistroAcesso
from .serializers import (
    AcervoPublicoDetailSerializer,
    AcervoPublicoListSerializer,
    AutorSerializer,
    AvaliacaoCreateUpdateSerializer,
    AvaliacaoSerializer,
    CategoriaSerializer,
    EditoraSerializer,
    EmprestimoCreateSerializer,
    EmprestimoSerializer,
    GestaoResumoSerializer,
    LivroDetailSerializer,
    LivroGestaoSerializer,
    LivroGestaoWriteSerializer,
    LivroListSerializer,
    SessaoAnonimaAcervoSerializer,
)
from .isbn import ErroConsultaIsbn, consultar_isbn_brasilapi
from .services import (
    ErroRegraEmprestimo,
    devolver_emprestimo,
    queryset_emprestimos_detalhados,
    renovar_emprestimo,
    sincronizar_atrasos,
    solicitar_emprestimo,
)


def _construir_queryset_catalogo(request, incluir_minha_avaliacao=False):
    """Monta queryset otimizado de livros ativos sem N+1 nem multiplicação de linhas em agregações."""
    nota_media_subquery = Subquery(
        Avaliacao.objects.filter(livro=OuterRef('pk'))
        .order_by()
        .values('livro')
        .annotate(media=Avg('nota'))
        .values('media')[:1],
        output_field=FloatField(),
    )
    total_avaliacoes_subquery = Subquery(
        Avaliacao.objects.filter(livro=OuterRef('pk'))
        .order_by()
        .values('livro')
        .annotate(total=Count('id'))
        .values('total')[:1],
        output_field=IntegerField(),
    )
    total_acessos_subquery = Subquery(
        RegistroAcesso.objects.filter(livro=OuterRef('pk'))
        .order_by()
        .values('livro')
        .annotate(total=Count('id'))
        .values('total')[:1],
        output_field=IntegerField(),
    )

    prefetches = ['autores', 'categorias']
    perfil = obter_perfil_usuario(getattr(request, 'user', None))
    if perfil is not None:
        prefetches.append(
            Prefetch(
                'emprestimos',
                queryset=Emprestimo.objects.filter(
                    usuario=perfil,
                    status__in=[Emprestimo.STATUS_ATIVO, Emprestimo.STATUS_ATRASADO],
                ).order_by('-data_emprestimo'),
                to_attr='emprestimos_abertos_usuario',
            )
        )
        if incluir_minha_avaliacao:
            prefetches.append(
                Prefetch(
                    'avaliacoes',
                    queryset=Avaliacao.objects.select_related('usuario', 'usuario__turma').filter(
                        usuario=perfil
                    ),
                    to_attr='avaliacoes_usuario',
                )
            )

    return (
        Livro.objects.filter(ativo=True)
        .select_related('categoria', 'editora', 'cadastrado_por')
        .prefetch_related(*prefetches)
        .annotate(
            nota_media=nota_media_subquery,
            total_avaliacoes=Coalesce(total_avaliacoes_subquery, Value(0)),
            total_acessos=Coalesce(total_acessos_subquery, Value(0)),
        )
        .order_by('titulo')
    )


@extend_schema_view(
    list=extend_schema(
        tags=['Catálogo'],
        summary='Listar obras ativas do catálogo',
        responses={200: LivroListSerializer(many=True)},
    ),
    retrieve=extend_schema(
        tags=['Catálogo'],
        summary='Detalhar obra do catálogo',
        responses={200: LivroDetailSerializer},
    ),
)
class LivroCatalogoViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Catálogo paginado, filtros, detalhes e avaliações de obras ativas."""

    permission_classes = [IsAuthenticated, IsUsuarioAtivo]
    http_method_names = ['get', 'post', 'head', 'options']
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = LivroFilter
    search_fields = ['titulo', 'autores__nome', 'isbn']
    ordering_fields = ['titulo', 'ano_publicacao', 'criado_em', 'nota_media', 'total_acessos']
    ordering = ['titulo']

    def get_queryset(self):
        incluir_avaliacao = self.action == 'retrieve'
        return _construir_queryset_catalogo(
            self.request,
            incluir_minha_avaliacao=incluir_avaliacao,
        )

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return LivroDetailSerializer
        if self.action == 'avaliacoes':
            if self.request.method == 'POST':
                return AvaliacaoCreateUpdateSerializer
            return AvaliacaoSerializer
        return LivroListSerializer

    def filter_queryset(self, queryset):
        return super().filter_queryset(queryset).distinct()

    @extend_schema(
        methods=['GET'],
        tags=['Catálogo'],
        summary='Listar avaliações da obra (paginado)',
        responses={200: AvaliacaoSerializer(many=True)},
    )
    @extend_schema(
        methods=['POST'],
        tags=['Catálogo'],
        summary='Criar ou atualizar avaliação da obra (1 por usuário/livro)',
        request=AvaliacaoCreateUpdateSerializer,
        responses={200: AvaliacaoSerializer, 201: AvaliacaoSerializer},
    )
    @action(detail=True, methods=['get', 'post'], url_path='avaliacoes', url_name='avaliacoes')
    def avaliacoes(self, request, pk=None):
        livro = self.get_object()

        if request.method == 'GET':
            qs = (
                Avaliacao.objects.filter(livro=livro)
                .select_related('usuario', 'usuario__turma')
                .order_by('-criado_em')
            )
            page = self.paginate_queryset(qs)
            if page is not None:
                serializer = AvaliacaoSerializer(page, many=True)
                return self.get_paginated_response(serializer.data)
            serializer = AvaliacaoSerializer(qs, many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)

        perfil = obter_perfil_usuario(request.user)
        if perfil is None:
            return Response(
                {
                    'detail': _(
                        'É necessário possuir um perfil escolar vinculado para avaliar obras.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = AvaliacaoCreateUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        avaliacao, criada = Avaliacao.objects.update_or_create(
            usuario=perfil,
            livro=livro,
            defaults={
                'nota': serializer.validated_data['nota'],
                'comentario': serializer.validated_data.get('comentario'),
            },
        )
        avaliacao = (
            Avaliacao.objects.select_related('usuario', 'usuario__turma')
            .get(pk=avaliacao.pk)
        )
        dados = AvaliacaoSerializer(avaliacao).data
        return Response(
            dados,
            status=status.HTTP_201_CREATED if criada else status.HTTP_200_OK,
        )

    @extend_schema(
        tags=['Leitura e Download Protegidos'],
        summary='Ler obra em PDF online (streaming inline protegido)',
        responses={(200, 'application/pdf'): OpenApiTypes.BINARY},
    )
    @action(detail=True, methods=['get'], url_path='ler', url_name='ler')
    def ler(self, request, pk=None):
        livro = self.get_object()
        perfil = obter_perfil_usuario(request.user)
        if perfil is not None:
            sincronizar_atrasos(usuario=perfil)

        if not livro.possui_arquivo:
            return Response(
                {
                    'detail': _('Esta obra ainda não possui arquivo digital disponível.'),
                    'code': 'arquivo_indisponivel',
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        if livro.formato != Livro.FORMATO_PDF:
            return Response(
                {
                    'detail': _(
                        'O leitor online da plataforma suporta apenas arquivos PDF. Use o download para obras em EPUB.'
                    ),
                    'code': 'formato_nao_suportado_leitor',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        eh_staff = bool(request.user.is_superuser or request.user.is_staff)
        eh_bib = bool(perfil and perfil.eh_bibliotecario)
        emprestimo_ativo = None

        if not (livro.dominio_publico or eh_staff or eh_bib):
            if perfil is not None:
                emprestimo_ativo = (
                    Emprestimo.objects.filter(
                        usuario=perfil,
                        livro=livro,
                        status=Emprestimo.STATUS_ATIVO,
                        data_prevista_devolucao__gte=timezone.localdate(),
                    )
                    .order_by('-data_emprestimo')
                    .first()
                )
            if emprestimo_ativo is None:
                return Response(
                    {
                        'detail': _(
                            'É necessário possuir um empréstimo ativo desta obra para lê-la na plataforma.'
                        ),
                        'code': 'emprestimo_necessario',
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        arquivo = _abrir_arquivo_livro(livro)
        if arquivo is None:
            return Response(
                {
                    'detail': _('O arquivo digital desta obra não foi localizado no armazenamento.'),
                    'code': 'arquivo_nao_encontrado_storage',
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        RegistroAcesso.objects.create(
            usuario=perfil,
            livro=livro,
            emprestimo=emprestimo_ativo,
            tipo=RegistroAcesso.TIPO_LEITURA,
            ip=_obter_ip_cliente(request),
        )

        response = FileResponse(
            arquivo,
            as_attachment=False,
            filename=_nome_arquivo_entrega(livro),
            content_type='application/pdf',
        )
        response['Cache-Control'] = 'private, no-store, no-cache, must-revalidate'
        response['Pragma'] = 'no-cache'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    @extend_schema(
        tags=['Leitura e Download Protegidos'],
        summary='Baixar obra em domínio público (PDF ou EPUB)',
        responses={
            (200, 'application/pdf'): OpenApiTypes.BINARY,
            (200, 'application/epub+zip'): OpenApiTypes.BINARY,
        },
    )
    @action(detail=True, methods=['get'], url_path='download', url_name='download')
    def download(self, request, pk=None):
        livro = self.get_object()

        if not livro.dominio_publico:
            return Response(
                {
                    'detail': _(
                        'Obras em aluguel temporário estão disponíveis apenas para leitura online na plataforma.'
                    ),
                    'code': 'download_bloqueado',
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        if not livro.possui_arquivo:
            return Response(
                {
                    'detail': _('Esta obra ainda não possui arquivo digital disponível.'),
                    'code': 'arquivo_indisponivel',
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        arquivo = _abrir_arquivo_livro(livro)
        if arquivo is None:
            return Response(
                {
                    'detail': _('O arquivo digital desta obra não foi localizado no armazenamento.'),
                    'code': 'arquivo_nao_encontrado_storage',
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        perfil = obter_perfil_usuario(request.user)
        RegistroAcesso.objects.create(
            usuario=perfil,
            livro=livro,
            emprestimo=None,
            tipo=RegistroAcesso.TIPO_DOWNLOAD,
            ip=_obter_ip_cliente(request),
        )

        content_type = (
            'application/epub+zip'
            if livro.formato == Livro.FORMATO_EPUB
            else 'application/pdf'
        )
        response = FileResponse(
            arquivo,
            as_attachment=True,
            filename=_nome_arquivo_entrega(livro),
            content_type=content_type,
        )
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response


def _obter_ip_cliente(request):
    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded_for:
        candidato = forwarded_for.split(',')[0].strip()
    else:
        candidato = (request.META.get('REMOTE_ADDR') or '').strip()

    if not candidato:
        return None
    try:
        validate_ipv46_address(candidato)
        return candidato
    except DjangoValidationError:
        return None


def _nome_arquivo_entrega(livro):
    extensao = '.epub' if livro.formato == Livro.FORMATO_EPUB else '.pdf'
    base = slugify(livro.titulo)
    if base:
        return f'{base}{extensao}'
    if livro.arquivo_pdf and livro.arquivo_pdf.name:
        return os.path.basename(livro.arquivo_pdf.name)
    return f'obra{extensao}'


def _abrir_arquivo_livro(livro):
    if not livro.arquivo_pdf or not livro.arquivo_pdf.name:
        return None
    try:
        return livro.arquivo_pdf.open('rb')
    except (FileNotFoundError, OSError):
        return None
    except Exception as exc:
        if ClientError is not None and isinstance(exc, ClientError):
            return None
        raise


class AuxiliarCatalogoPermissaoMixin:
    """GET liberado a qualquer usuário ativo; POST restrito a bibliotecários."""

    def get_permissions(self):
        if self.action == 'create':
            return [IsAuthenticated(), IsBibliotecario()]
        return [IsAuthenticated(), IsUsuarioAtivo()]


@extend_schema_view(
    list=extend_schema(tags=['Auxiliares do Catálogo'], summary='Listar categorias do acervo'),
    retrieve=extend_schema(tags=['Auxiliares do Catálogo'], summary='Detalhar categoria'),
    create=extend_schema(tags=['Auxiliares do Catálogo'], summary='Cadastrar nova categoria (Bibliotecário)'),
)
class CategoriaViewSet(
    AuxiliarCatalogoPermissaoMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = CategoriaSerializer
    http_method_names = ['get', 'post', 'head', 'options']
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['nome', 'slug', 'descricao']
    ordering_fields = ['nome', 'criado_em', 'total_livros']
    ordering = ['nome']

    def get_queryset(self):
        total_livros_subquery = Subquery(
            Livro.objects.filter(ativo=True)
            .filter(Q(categoria=OuterRef('pk')) | Q(categorias=OuterRef('pk')))
            .order_by()
            .values('ativo')
            .annotate(total=Count('id', distinct=True))
            .values('total')[:1],
            output_field=IntegerField(),
        )
        return Categoria.objects.annotate(
            total_livros=Coalesce(total_livros_subquery, Value(0))
        ).order_by('nome')


@extend_schema_view(
    list=extend_schema(tags=['Auxiliares do Catálogo'], summary='Listar autores cadastrados'),
    retrieve=extend_schema(tags=['Auxiliares do Catálogo'], summary='Detalhar autor'),
    create=extend_schema(tags=['Auxiliares do Catálogo'], summary='Cadastrar novo autor (Bibliotecário)'),
)
class AutorViewSet(
    AuxiliarCatalogoPermissaoMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = AutorSerializer
    http_method_names = ['get', 'post', 'head', 'options']
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['nome', 'nacionalidade']
    ordering_fields = ['nome', 'criado_em', 'total_livros']
    ordering = ['nome']

    def get_queryset(self):
        return Autor.objects.annotate(
            total_livros=Count('livros', filter=Q(livros__ativo=True), distinct=True)
        ).order_by('nome')


@extend_schema_view(
    list=extend_schema(tags=['Auxiliares do Catálogo'], summary='Listar editoras cadastradas'),
    retrieve=extend_schema(tags=['Auxiliares do Catálogo'], summary='Detalhar editora'),
    create=extend_schema(tags=['Auxiliares do Catálogo'], summary='Cadastrar nova editora (Bibliotecário)'),
)
class EditoraViewSet(
    AuxiliarCatalogoPermissaoMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = EditoraSerializer
    http_method_names = ['get', 'post', 'head', 'options']
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['nome', 'cidade']
    ordering_fields = ['nome', 'criado_em', 'total_livros']
    ordering = ['nome']

    def get_queryset(self):
        return Editora.objects.annotate(
            total_livros=Count('livros', filter=Q(livros__ativo=True), distinct=True)
        ).order_by('nome')


def _construir_queryset_gestao_livros():
    """Queryset completo de gestão (inclui obras ativas e ocultas) com agregações sem N+1."""
    nota_media_subquery = Subquery(
        Avaliacao.objects.filter(livro=OuterRef('pk'))
        .order_by()
        .values('livro')
        .annotate(media=Avg('nota'))
        .values('media')[:1],
        output_field=FloatField(),
    )
    total_avaliacoes_subquery = Subquery(
        Avaliacao.objects.filter(livro=OuterRef('pk'))
        .order_by()
        .values('livro')
        .annotate(total=Count('id'))
        .values('total')[:1],
        output_field=IntegerField(),
    )
    total_acessos_subquery = Subquery(
        RegistroAcesso.objects.filter(livro=OuterRef('pk'))
        .order_by()
        .values('livro')
        .annotate(total=Count('id'))
        .values('total')[:1],
        output_field=IntegerField(),
    )
    emprestimos_ativos_subquery = Subquery(
        Emprestimo.objects.filter(
            livro=OuterRef('pk'),
            status__in=[Emprestimo.STATUS_ATIVO, Emprestimo.STATUS_ATRASADO],
        )
        .order_by()
        .values('livro')
        .annotate(total=Count('id'))
        .values('total')[:1],
        output_field=IntegerField(),
    )

    return (
        Livro.objects.all()
        .select_related('categoria', 'editora', 'cadastrado_por')
        .prefetch_related('autores', 'categorias')
        .annotate(
            nota_media=nota_media_subquery,
            total_avaliacoes=Coalesce(total_avaliacoes_subquery, Value(0)),
            total_acessos=Coalesce(total_acessos_subquery, Value(0)),
            emprestimos_ativos=Coalesce(emprestimos_ativos_subquery, Value(0)),
        )
        .order_by('-criado_em')
    )


@extend_schema_view(
    list=extend_schema(
        tags=['Gestão — Acervo'],
        summary='Listar todas as obras do acervo (ativas e ocultas)',
        responses={200: LivroGestaoSerializer(many=True)},
    ),
    retrieve=extend_schema(
        tags=['Gestão — Acervo'],
        summary='Detalhar obra na gestão do acervo',
        responses={200: LivroGestaoSerializer},
    ),
    create=extend_schema(
        tags=['Gestão — Acervo'],
        summary='Cadastrar obra com upload de PDF/EPUB e capa',
        request=LivroGestaoWriteSerializer,
        responses={201: LivroGestaoSerializer},
    ),
    partial_update=extend_schema(
        tags=['Gestão — Acervo'],
        summary='Atualizar obra, substituir arquivo ou ativar/ocultar no catálogo',
        request=LivroGestaoWriteSerializer,
        responses={200: LivroGestaoSerializer},
    ),
)
class LivroGestaoViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """CRUD de gestão do acervo exclusivo para bibliotecários (suporta multipart/form-data e JSON)."""

    permission_classes = [IsAuthenticated, IsBibliotecario]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    http_method_names = ['get', 'post', 'patch', 'head', 'options']
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = LivroGestaoFilter
    search_fields = ['titulo', 'autores__nome', 'isbn']
    ordering_fields = [
        'titulo',
        'ano_publicacao',
        'criado_em',
        'atualizado_em',
        'ativo',
        'quantidade_disponivel',
        'total_acessos',
    ]
    ordering = ['-criado_em']

    def get_queryset(self):
        return _construir_queryset_gestao_livros()

    def get_serializer_class(self):
        if self.action in ('create', 'update', 'partial_update'):
            return LivroGestaoWriteSerializer
        return LivroGestaoSerializer

    def filter_queryset(self, queryset):
        return super().filter_queryset(queryset).distinct()

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        livro = serializer.save()

        livro_anotado = self.get_queryset().get(pk=livro.pk)
        dados = LivroGestaoSerializer(livro_anotado, context=self.get_serializer_context()).data
        headers = self.get_success_headers(dados)
        return Response(dados, status=status.HTTP_201_CREATED, headers=headers)

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        livro = serializer.save()

        livro_anotado = self.get_queryset().get(pk=livro.pk)
        dados = LivroGestaoSerializer(livro_anotado, context=self.get_serializer_context()).data
        return Response(dados, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Gestão — Acervo'],
        summary='Pesquisar obras em português (PDF) no Internet Archive para conferência',
        responses={200: OpenApiTypes.OBJECT},
    )
    @action(
        detail=False,
        methods=['get'],
        url_path='buscar-dominio-publico',
        url_name='buscar-dominio-publico',
    )
    def buscar_dominio_publico(self, request):
        termo = (request.query_params.get('q') or '').strip()
        try:
            limite = int(request.query_params.get('limite', 8))
        except (TypeError, ValueError):
            limite = 8

        try:
            resultados = buscar_obras_internet_archive(termo, limite=limite)
        except ErroIntegracaoDominioPublico as exc:
            return Response(
                {'detail': str(exc.message)},
                status=exc.status_code,
            )

        return Response(
            {
                'resultados': resultados,
                'autores_referencia': list(AUTORES_BRASILEIROS_REFERENCIA),
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        tags=['Gestão — Acervo'],
        summary='Consultar metadados bibliográficos por ISBN (BrasilAPI com fallback Google Books / Open Library)',
        parameters=[
            OpenApiParameter(
                name='isbn',
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description='Código ISBN-10 ou ISBN-13 (com ou sem hífens).',
            ),
        ],
        responses={200: OpenApiTypes.OBJECT},
    )
    @action(
        detail=False,
        methods=['get'],
        url_path='buscar-isbn',
        url_name='buscar-isbn',
    )
    def buscar_isbn(self, request):
        isbn = (request.query_params.get('isbn') or '').strip()
        try:
            metadados = consultar_isbn_brasilapi(isbn)
            return Response(metadados, status=status.HTTP_200_OK)
        except ErroConsultaIsbn as exc:
            if exc.status_code == 400:
                return Response({'detail': exc.detail}, status=exc.status_code)

        try:
            resultado = buscar_livro_por_isbn(isbn)
        except ErroIntegracaoDominioPublico as exc:
            return Response(
                {'detail': str(exc.message)},
                status=exc.status_code,
            )

        if resultado is None:
            return Response(
                {'detail': _('Nenhum livro encontrado para o ISBN informado.')},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(resultado, status=status.HTTP_200_OK)


class GestaoResumoView(APIView):
    """Retorna métricas agregadas do painel de gestão em uma única consulta SQL."""

    permission_classes = [IsAuthenticated, IsBibliotecario]

    @extend_schema(
        tags=['Gestão — Acervo'],
        summary='Resumo agregado de indicadores da biblioteca',
        responses={200: GestaoResumoSerializer},
    )
    def get(self, request):
        livro_table = connection.ops.quote_name(Livro._meta.db_table)
        emp_table = connection.ops.quote_name(Emprestimo._meta.db_table)
        reg_table = connection.ops.quote_name(RegistroAcesso._meta.db_table)
        perfil_table = connection.ops.quote_name(PerfilUsuario._meta.db_table)

        sql = f"""
            SELECT
                (SELECT COUNT(*) FROM {livro_table}) AS total_obras,
                (SELECT COUNT(*) FROM {livro_table} WHERE ativo = TRUE) AS obras_ativas,
                (SELECT COUNT(*) FROM {emp_table} WHERE status = %s) AS emprestimos_ativos,
                (SELECT COUNT(*) FROM {emp_table} WHERE status = %s) AS em_atraso,
                (SELECT COUNT(*) FROM {reg_table} WHERE tipo = %s) AS total_leituras,
                (SELECT COUNT(*) FROM {reg_table} WHERE tipo = %s) AS total_downloads,
                (SELECT COUNT(*) FROM {perfil_table} WHERE tipo = %s) AS total_alunos
        """
        params = [
            Emprestimo.STATUS_ATIVO,
            Emprestimo.STATUS_ATRASADO,
            RegistroAcesso.TIPO_LEITURA,
            RegistroAcesso.TIPO_DOWNLOAD,
            PerfilUsuario.TIPO_ALUNO,
        ]

        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            row = cursor.fetchone()

        payload = {
            'total_obras': int(row[0] or 0),
            'obras_ativas': int(row[1] or 0),
            'emprestimos_ativos': int(row[2] or 0),
            'em_atraso': int(row[3] or 0),
            'total_leituras': int(row[4] or 0),
            'total_downloads': int(row[5] or 0),
            'total_alunos': int(row[6] or 0),
        }
        return Response(payload, status=status.HTTP_200_OK)


def _resposta_erro_emprestimo(exc):
    return Response(
        {'detail': str(exc.message), 'code': exc.code},
        status=exc.status_code,
    )


def _queryset_emprestimos():
    return queryset_emprestimos_detalhados()


@extend_schema_view(
    retrieve=extend_schema(
        tags=['Empréstimos'],
        summary='Detalhar empréstimo',
        responses={200: EmprestimoSerializer},
    ),
    create=extend_schema(
        tags=['Empréstimos'],
        summary='Solicitar novo empréstimo digital (transação ACID)',
        request=EmprestimoCreateSerializer,
        responses={201: EmprestimoSerializer},
    ),
)
class EmprestimoViewSet(
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Operações transacionais ACID de empréstimos (solicitar, listar meus, devolver e renovar)."""

    permission_classes = [IsAuthenticated, IsUsuarioAtivo]
    http_method_names = ['get', 'post', 'head', 'options']
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_class = EmprestimoFilter
    ordering_fields = ['data_emprestimo', 'data_prevista_devolucao', 'data_devolucao', 'status']
    ordering = ['-data_emprestimo']
    serializer_class = EmprestimoSerializer

    def get_queryset(self):
        base = _queryset_emprestimos()
        user = getattr(self.request, 'user', None)
        if user is not None and (user.is_superuser or user.is_staff):
            return base
        perfil = obter_perfil_usuario(user)
        if perfil is None:
            return base.none()
        if perfil.eh_bibliotecario:
            return base
        return base.filter(usuario=perfil)

    def get_serializer_class(self):
        if self.action == 'create':
            return EmprestimoCreateSerializer
        return EmprestimoSerializer

    def retrieve(self, request, *args, **kwargs):
        perfil = obter_perfil_usuario(request.user)
        if perfil is not None:
            sincronizar_atrasos(usuario=perfil)
        return super().retrieve(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        perfil = obter_perfil_usuario(request.user)
        if perfil is None:
            return Response(
                {
                    'detail': _(
                        'É necessário possuir um perfil escolar vinculado para solicitar empréstimos.'
                    ),
                    'code': 'perfil_nao_vinculado',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            emprestimo = solicitar_emprestimo(
                usuario=perfil,
                livro_id=serializer.validated_data['livro'],
                observacoes=serializer.validated_data.get('observacoes'),
            )
        except ErroRegraEmprestimo as exc:
            return _resposta_erro_emprestimo(exc)

        dados = EmprestimoSerializer(emprestimo, context=self.get_serializer_context()).data
        return Response(dados, status=status.HTTP_201_CREATED)

    @extend_schema(
        tags=['Empréstimos'],
        summary='Listar meus empréstimos (paginado com filtro por status)',
        responses={200: EmprestimoSerializer(many=True)},
    )
    @action(detail=False, methods=['get'], url_path='meus', url_name='meus')
    def meus(self, request):
        perfil = obter_perfil_usuario(request.user)
        if perfil is None:
            qs = _queryset_emprestimos().none()
        else:
            sincronizar_atrasos(usuario=perfil)
            qs = self.filter_queryset(_queryset_emprestimos().filter(usuario=perfil))

        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = EmprestimoSerializer(
                page,
                many=True,
                context=self.get_serializer_context(),
            )
            return self.get_paginated_response(serializer.data)

        serializer = EmprestimoSerializer(
            qs,
            many=True,
            context=self.get_serializer_context(),
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Empréstimos'],
        summary='Devolver empréstimo (idempotente e ACID; dono ou bibliotecário)',
        request=None,
        responses={200: EmprestimoSerializer},
    )
    @action(detail=True, methods=['post'], url_path='devolver', url_name='devolver')
    def devolver(self, request, pk=None):
        perfil = obter_perfil_usuario(request.user)
        try:
            emprestimo, _ = devolver_emprestimo(
                pk,
                ator_perfil=perfil,
                ator_user=request.user,
            )
        except ErroRegraEmprestimo as exc:
            return _resposta_erro_emprestimo(exc)

        serializer = EmprestimoSerializer(emprestimo, context=self.get_serializer_context())
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=['Empréstimos'],
        summary='Renovar prazo do empréstimo (apenas titular, sem atraso e dentro do limite)',
        request=None,
        responses={200: EmprestimoSerializer},
    )
    @action(detail=True, methods=['post'], url_path='renovar', url_name='renovar')
    def renovar(self, request, pk=None):
        perfil = obter_perfil_usuario(request.user)
        try:
            emprestimo = renovar_emprestimo(pk, ator_perfil=perfil)
        except ErroRegraEmprestimo as exc:
            return _resposta_erro_emprestimo(exc)

        serializer = EmprestimoSerializer(emprestimo, context=self.get_serializer_context())
        return Response(serializer.data, status=status.HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(
        tags=['Gestão — Empréstimos'],
        summary='Listar todos os empréstimos da biblioteca (Bibliotecário)',
        responses={200: EmprestimoSerializer(many=True)},
    ),
    retrieve=extend_schema(
        tags=['Gestão — Empréstimos'],
        summary='Detalhar empréstimo na gestão (Bibliotecário)',
        responses={200: EmprestimoSerializer},
    ),
)
class EmprestimoGestaoViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Monitoramento completo de empréstimos exclusivo para bibliotecários."""

    permission_classes = [IsAuthenticated, IsBibliotecario]
    serializer_class = EmprestimoSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = EmprestimoGestaoFilter
    search_fields = [
        'usuario__nome',
        'usuario__matricula',
        'usuario__email',
        'livro__titulo',
        'livro__isbn',
    ]
    ordering_fields = ['data_emprestimo', 'data_prevista_devolucao', 'data_devolucao', 'status']
    ordering = ['-data_emprestimo']

    def get_queryset(self):
        return _queryset_emprestimos().order_by('-data_emprestimo')

    def list(self, request, *args, **kwargs):
        sincronizar_atrasos()
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        sincronizar_atrasos()
        return super().retrieve(request, *args, **kwargs)


SESSAO_ACERVO_PUBLICO_KEY = 'arandu_acervo_publico'
MAX_ULTIMAS_BUSCAS_SESSAO = 5
MAX_OBRAS_VISUALIZADAS_SESSAO = 10
MAX_TAMANHO_VALOR_SESSAO = 100
FILTROS_SESSAO_PUBLICA = (
    'categoria',
    'dominio_publico',
    'disponivel',
    'formato',
    'autor',
    'editora',
    'ano_publicacao',
    'ordering',
)


def _construir_queryset_acervo_publico():
    """Queryset público otimizado (somente obras ativas, sem dados privados ou de usuários)."""
    nota_media_subquery = Subquery(
        Avaliacao.objects.filter(livro=OuterRef('pk'))
        .order_by()
        .values('livro')
        .annotate(media=Avg('nota'))
        .values('media')[:1],
        output_field=FloatField(),
    )
    total_avaliacoes_subquery = Subquery(
        Avaliacao.objects.filter(livro=OuterRef('pk'))
        .order_by()
        .values('livro')
        .annotate(total=Count('id'))
        .values('total')[:1],
        output_field=IntegerField(),
    )

    return (
        Livro.objects.filter(ativo=True)
        .select_related('categoria', 'editora')
        .prefetch_related('autores', 'categorias')
        .annotate(
            nota_media=nota_media_subquery,
            total_avaliacoes=Coalesce(total_avaliacoes_subquery, Value(0)),
        )
        .order_by('titulo')
    )


def _ler_estado_sessao_publica(request):
    dados = request.session.get(SESSAO_ACERVO_PUBLICO_KEY)
    if not isinstance(dados, dict):
        dados = {}

    ultimas_buscas = [
        str(item) for item in dados.get('ultimas_buscas', []) if isinstance(item, str)
    ][:MAX_ULTIMAS_BUSCAS_SESSAO]

    filtros_brutos = dados.get('ultimos_filtros')
    ultimos_filtros = (
        {
            str(k): str(v)
            for k, v in filtros_brutos.items()
            if k in FILTROS_SESSAO_PUBLICA and isinstance(v, str)
        }
        if isinstance(filtros_brutos, dict)
        else {}
    )

    obras_visualizadas = [
        str(item) for item in dados.get('obras_visualizadas', []) if isinstance(item, str)
    ][:MAX_OBRAS_VISUALIZADAS_SESSAO]

    try:
        total_consultas = max(0, int(dados.get('total_consultas', 0)))
    except (TypeError, ValueError):
        total_consultas = 0

    return {
        'total_consultas': total_consultas,
        'ultimas_buscas': ultimas_buscas,
        'ultimos_filtros': ultimos_filtros,
        'obras_visualizadas': obras_visualizadas,
    }


def _serializar_sessao_publica(request, estado):
    user = getattr(request, 'user', None)
    anonima = not bool(user and user.is_authenticated)
    return {
        'anonima': anonima,
        'total_consultas': estado['total_consultas'],
        'ultimas_buscas': estado['ultimas_buscas'],
        'ultimos_filtros': estado['ultimos_filtros'],
        'obras_visualizadas': estado['obras_visualizadas'],
    }


def _registrar_consulta_sessao_publica(request, termo_busca=None, filtros=None, livro_id=None):
    estado = _ler_estado_sessao_publica(request)
    estado['total_consultas'] += 1

    termo = (termo_busca or '').strip()[:MAX_TAMANHO_VALOR_SESSAO]
    if termo:
        termo_lower = termo.lower()
        buscas = [b for b in estado['ultimas_buscas'] if b.lower() != termo_lower]
        buscas.insert(0, termo)
        estado['ultimas_buscas'] = buscas[:MAX_ULTIMAS_BUSCAS_SESSAO]

    if filtros:
        filtros_limpos = {
            chave: valor.strip()[:MAX_TAMANHO_VALOR_SESSAO]
            for chave, valor in filtros.items()
            if chave in FILTROS_SESSAO_PUBLICA and isinstance(valor, str) and valor.strip()
        }
        if filtros_limpos:
            estado['ultimos_filtros'] = filtros_limpos

    if livro_id is not None:
        livro_str = str(livro_id)
        obras = [oid for oid in estado['obras_visualizadas'] if oid != livro_str]
        obras.insert(0, livro_str)
        estado['obras_visualizadas'] = obras[:MAX_OBRAS_VISUALIZADAS_SESSAO]

    request.session[SESSAO_ACERVO_PUBLICO_KEY] = estado
    request.session.modified = True
    return _serializar_sessao_publica(request, estado)


class AcervoPublicoPagination(AranduPagination):
    """Paginação padrão enriquecida com o bloco de sessão anônima no schema OpenAPI."""

    def get_paginated_response_schema(self, schema):
        base = super().get_paginated_response_schema(schema)
        base['properties']['sessao'] = {
            'type': 'object',
            'properties': {
                'anonima': {'type': 'boolean', 'example': True},
                'total_consultas': {'type': 'integer', 'example': 1},
                'ultimas_buscas': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'example': ['Machado de Assis'],
                },
                'ultimos_filtros': {
                    'type': 'object',
                    'additionalProperties': {'type': 'string'},
                    'example': {'dominio_publico': 'true'},
                },
                'obras_visualizadas': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'example': [],
                },
            },
        }
        return base


@extend_schema_view(
    list=extend_schema(
        tags=['API Pública (Consumo Externo)'],
        summary='Consultar acervo público (sem autenticação, paginado e com sessão anônima)',
        description=(
            'Endpoint público destinado a consumo externo e visitantes anônimos. '
            'Retorna somente metadados públicos de obras ativas e registra buscas/filtros '
            'recentes na sessão anônima (request.session).'
        ),
        responses={200: AcervoPublicoListSerializer(many=True)},
    ),
    retrieve=extend_schema(
        tags=['API Pública (Consumo Externo)'],
        summary='Detalhar obra pública do acervo (sem autenticação)',
        description=(
            'Retorna metadados públicos e sinopse de uma obra ativa, registrando '
            'a visualização na sessão anônima (request.session).'
        ),
        responses={200: AcervoPublicoDetailSerializer},
    ),
)
class AcervoPublicoViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """API pública paginada do acervo para consumo externo com suporte a sessão anônima."""

    permission_classes = [AllowAny]
    pagination_class = AcervoPublicoPagination
    throttle_scope = 'public_catalog'
    http_method_names = ['get', 'delete', 'head', 'options']
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = LivroFilter
    search_fields = ['titulo', 'autores__nome', 'isbn']
    ordering_fields = ['titulo', 'ano_publicacao', 'criado_em', 'nota_media']
    ordering = ['titulo']

    def get_queryset(self):
        return _construir_queryset_acervo_publico()

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return AcervoPublicoDetailSerializer
        if self.action == 'sessao':
            return SessaoAnonimaAcervoSerializer
        return AcervoPublicoListSerializer

    def filter_queryset(self, queryset):
        return super().filter_queryset(queryset).distinct()

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)

        termo_busca = (request.query_params.get('search') or '').strip()
        filtros = {
            chave: request.query_params.get(chave, '')
            for chave in FILTROS_SESSAO_PUBLICA
            if request.query_params.get(chave)
        }
        sessao = _registrar_consulta_sessao_publica(
            request,
            termo_busca=termo_busca,
            filtros=filtros,
        )

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            response.data['sessao'] = sessao
            return response

        serializer = self.get_serializer(queryset, many=True)
        return Response({'results': serializer.data, 'sessao': sessao}, status=status.HTTP_200_OK)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        _registrar_consulta_sessao_publica(request, livro_id=instance.pk)
        serializer = self.get_serializer(instance)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        methods=['GET'],
        tags=['API Pública (Consumo Externo)'],
        summary='Consultar estado atual da sessão anônima no acervo público',
        responses={200: SessaoAnonimaAcervoSerializer},
    )
    @extend_schema(
        methods=['DELETE'],
        tags=['API Pública (Consumo Externo)'],
        summary='Limpar histórico salvo na sessão anônima do acervo público',
        responses={200: SessaoAnonimaAcervoSerializer},
    )
    @action(detail=False, methods=['get', 'delete'], url_path='sessao', url_name='sessao')
    def sessao(self, request):
        if request.method == 'DELETE':
            request.session.pop(SESSAO_ACERVO_PUBLICO_KEY, None)
            request.session.modified = True

        estado = _ler_estado_sessao_publica(request)
        return Response(_serializar_sessao_publica(request, estado), status=status.HTTP_200_OK)
