import io
import shutil
import tempfile
import threading
import zipfile
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.signals import request_finished
from django.db import close_old_connections, connections
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase, APITransactionTestCase

from apps.arandu.models import (
    Autor,
    Avaliacao,
    Categoria,
    Editora,
    Emprestimo,
    Livro,
    RegistroAcesso,
)
from apps.arandu.services import ErroRegraEmprestimo, solicitar_emprestimo
from apps.arandu.storage import PrivateMediaStorage, PublicMediaStorage, private_storage
from apps.arandu.validators import validar_arquivo_digital
from apps.contas.models import PerfilUsuario, Turma

User = get_user_model()


def _criar_pdf_valido(nome='obra.pdf'):
    conteudo = b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n'
    return SimpleUploadedFile(nome, conteudo, content_type='application/pdf')


def _criar_epub_valido(nome='obra.epub'):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        zf.writestr('META-INF/container.xml', '<container version="1.0"/>')
    return SimpleUploadedFile(nome, buffer.getvalue(), content_type='application/epub+zip')


def _criar_zip_sem_mimetype(nome='falso.epub'):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as zf:
        zf.writestr('readme.txt', 'nao sou epub')
    return SimpleUploadedFile(nome, buffer.getvalue(), content_type='application/epub+zip')


class CatalogoBaseMixin:
    def setUp(self):
        super().setUp()
        cache.clear()
        self._temp_private_dir = tempfile.mkdtemp(prefix='arandu_test_private_')
        self._original_private_location = private_storage.location
        private_storage.location = self._temp_private_dir
        if 'location' in private_storage.__dict__:
            private_storage.__dict__['location'] = self._temp_private_dir

        self.turma_3a = Turma.objects.create(
            nome='3º Ano A',
            turno=Turma.TURNO_INTEGRAL,
            ano_letivo=2026,
            ativa=True,
        )

        self.bib_password = 'Bib@2026Seguro'
        self.bib_user = User.objects.create_user(
            username='carlos.bib@arandu.edu.br',
            email='carlos.bib@arandu.edu.br',
            password=self.bib_password,
            is_active=True,
        )
        self.bib_perfil = PerfilUsuario.objects.create(
            user=self.bib_user,
            nome='Prof. Carlos Mendes',
            email='carlos.bib@arandu.edu.br',
            matricula='BIB-2026-10',
            tipo=PerfilUsuario.TIPO_BIBLIOTECARIO,
            ativo=True,
        )

        self.aluno_password = 'Aluno@2026Seguro'
        self.aluno_user = User.objects.create_user(
            username='maria.aluna@arandu.edu.br',
            email='maria.aluna@arandu.edu.br',
            password=self.aluno_password,
            is_active=True,
        )
        self.aluno_perfil = PerfilUsuario.objects.create(
            user=self.aluno_user,
            nome='Maria Eduarda',
            email='maria.aluna@arandu.edu.br',
            matricula='2026-01001',
            tipo=PerfilUsuario.TIPO_ALUNO,
            turma=self.turma_3a,
            ativo=True,
        )

        self.outro_aluno_user = User.objects.create_user(
            username='joao.aluno@arandu.edu.br',
            email='joao.aluno@arandu.edu.br',
            password=self.aluno_password,
            is_active=True,
        )
        self.outro_aluno_perfil = PerfilUsuario.objects.create(
            user=self.outro_aluno_user,
            nome='João Pedro',
            email='joao.aluno@arandu.edu.br',
            matricula='2026-01002',
            tipo=PerfilUsuario.TIPO_ALUNO,
            turma=self.turma_3a,
            ativo=True,
        )

        self.cat_lit = Categoria.objects.create(
            nome='Literatura Brasileira',
            descricao='Clássicos e autores nacionais.',
        )
        self.cat_mat = Categoria.objects.create(
            nome='Matemática',
            descricao='Apostilas e exercícios de revisão.',
        )

        self.autor_machado = Autor.objects.create(
            nome='Machado de Assis',
            nacionalidade='Brasileira',
        )
        self.autor_graciliano = Autor.objects.create(
            nome='Graciliano Ramos',
            nacionalidade='Brasileira',
        )
        self.autor_colaborador = Autor.objects.create(
            nome='Coordenação de Matemática',
            nacionalidade='Brasileira',
        )

        self.editora_escola = Editora.objects.create(
            nome='Acervo CETI PJO',
            cidade='Recife',
        )

        # Obra 1: Domínio Público em PDF
        self.livro_dp_pdf = Livro.objects.create(
            titulo='Dom Casmurro',
            categoria=self.cat_lit,
            editora=self.editora_escola,
            isbn='978-85-359-0277-8',
            ano_publicacao=1899,
            sinopse='Narrativa clássica de Bentinho e Capitu.',
            arquivo_pdf=_criar_pdf_valido('dom-casmurro.pdf'),
            quantidade_total=1,
            quantidade_disponivel=1,
            dominio_publico=True,
            ativo=True,
            cadastrado_por=self.bib_perfil,
        )
        self.livro_dp_pdf.autores.add(self.autor_machado)

        # Obra 2: Domínio Público em EPUB
        self.livro_dp_epub = Livro.objects.create(
            titulo='Memórias Póstumas de Brás Cubas',
            categoria=self.cat_lit,
            editora=self.editora_escola,
            ano_publicacao=1881,
            sinopse='Obra de domínio público em formato EPUB.',
            arquivo_pdf=_criar_epub_valido('bras-cubas.epub'),
            quantidade_total=1,
            quantidade_disponivel=1,
            dominio_publico=True,
            ativo=True,
            cadastrado_por=self.bib_perfil,
        )
        self.livro_dp_epub.autores.add(self.autor_machado)

        # Obra 3: Aluguel Temporário em PDF (disponível, 2 autores para testar distinct na busca)
        self.livro_aluguel = Livro.objects.create(
            titulo='Vidas Secas',
            categoria=self.cat_lit,
            editora=self.editora_escola,
            isbn='9788501012074',
            ano_publicacao=1938,
            sinopse='Retrato da seca no sertão nordestino.',
            arquivo_pdf=_criar_pdf_valido('vidas-secas.pdf'),
            quantidade_total=3,
            quantidade_disponivel=2,
            dominio_publico=False,
            ativo=True,
            cadastrado_por=self.bib_perfil,
        )
        self.livro_aluguel.autores.add(self.autor_graciliano, self.autor_colaborador)

        # Obra 4: Aluguel Temporário sem exemplares disponíveis
        self.livro_esgotado = Livro.objects.create(
            titulo='Caderno ENEM Matemática',
            categoria=self.cat_mat,
            ano_publicacao=2026,
            sinopse='Revisão completa de matemática.',
            arquivo_pdf=_criar_pdf_valido('enem-mat.pdf'),
            quantidade_total=1,
            quantidade_disponivel=0,
            dominio_publico=False,
            ativo=True,
            cadastrado_por=self.bib_perfil,
        )
        self.livro_esgotado.autores.add(self.autor_colaborador)

        # Obra 5: Oculta (ativo=False) — não deve aparecer no catálogo público/aluno
        self.livro_oculto = Livro.objects.create(
            titulo='Rascunho Interno',
            categoria=self.cat_mat,
            ano_publicacao=2026,
            quantidade_total=1,
            quantidade_disponivel=1,
            dominio_publico=True,
            ativo=False,
        )

    def tearDown(self):
        private_storage.location = self._original_private_location
        if 'location' in private_storage.__dict__:
            private_storage.__dict__['location'] = self._original_private_location
        shutil.rmtree(self._temp_private_dir, ignore_errors=True)
        super().tearDown()

    def autenticar_como(self, identificador, password):
        resp = self.client.post(
            reverse('auth-login'),
            {'identificador': identificador, 'password': password},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {resp.data['access']}")
        return resp.data


class ValidadoresERegraHibridaTests(CatalogoBaseMixin, APITestCase):
    """Valida a regra híbrida PDF/EPUB (domínio público aceita ambos; aluguel só PDF)."""

    def test_arquivo_txt_renomeado_para_pdf_eh_rejeitado(self):
        falso_pdf = SimpleUploadedFile('malware.pdf', b'texto comum disfarcado', content_type='application/pdf')
        with self.assertRaises(ValidationError):
            validar_arquivo_digital(falso_pdf)

    def test_zip_sem_mimetype_renomeado_para_epub_eh_rejeitado(self):
        with self.assertRaises(ValidationError):
            validar_arquivo_digital(_criar_zip_sem_mimetype())

    def test_epub_valido_em_dominio_publico_passa_e_detecta_formato(self):
        self.assertEqual(self.livro_dp_epub.formato, Livro.FORMATO_EPUB)
        self.assertTrue(self.livro_dp_epub.pode_baixar_direto)
        self.assertFalse(self.livro_dp_epub.pode_ler_online_direto)

    def test_epub_em_aluguel_temporario_eh_rejeitado_no_clean(self):
        livro_invalido = Livro(
            titulo='Aluguel em EPUB Inválido',
            categoria=self.cat_lit,
            ano_publicacao=2024,
            arquivo_pdf=_criar_epub_valido('aluguel.epub'),
            quantidade_total=2,
            quantidade_disponivel=2,
            dominio_publico=False,
            ativo=True,
        )
        with self.assertRaises(ValidationError) as ctx:
            livro_invalido.full_clean()
        self.assertIn('arquivo_pdf', ctx.exception.message_dict)


class CatalogoLivrosAPITests(CatalogoBaseMixin, APITestCase):
    """Testes da T3.1 — Catálogo paginado, filtros, busca, detalhes e zero N+1."""

    def test_catalogo_exige_autenticacao(self):
        resp = self.client.get(reverse('catalogo-livros-list'))
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_listagem_paginada_omite_inativos_e_nao_expoe_url_privada(self):
        self.autenticar_como('2026-01001', self.aluno_password)
        resp = self.client.get(reverse('catalogo-livros-list'))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # Envelope AranduPagination
        for chave in ('count', 'total_pages', 'current_page', 'next', 'previous', 'results'):
            self.assertIn(chave, resp.data)

        self.assertEqual(resp.data['count'], 4)
        titulos = [item['titulo'] for item in resp.data['results']]
        self.assertNotIn('Rascunho Interno', titulos)

        primeiro = resp.data['results'][0]
        self.assertNotIn('arquivo_pdf', primeiro)
        self.assertIn('nome_arquivo', primeiro)
        self.assertIn('tamanho_arquivo', primeiro)
        self.assertIn('formato', primeiro)
        self.assertTrue(primeiro['possui_arquivo'])
        self.assertNotIn('/', primeiro['nome_arquivo'])

    def test_busca_por_titulo_autor_e_isbn_sem_duplicar(self):
        self.autenticar_como('2026-01001', self.aluno_password)

        # Busca por autor compartilhado / múltiplos autores não duplica livro
        resp_autor = self.client.get(reverse('catalogo-livros-list'), {'search': 'Graciliano'})
        self.assertEqual(resp_autor.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_autor.data['count'], 1)
        self.assertEqual(resp_autor.data['results'][0]['titulo'], 'Vidas Secas')

        # Busca por ISBN
        resp_isbn = self.client.get(reverse('catalogo-livros-list'), {'search': '9788501012074'})
        self.assertEqual(resp_isbn.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_isbn.data['count'], 1)
        self.assertEqual(resp_isbn.data['results'][0]['titulo'], 'Vidas Secas')

    def test_filtros_categoria_slug_uuid_dominio_publico_disponivel_e_formato(self):
        self.autenticar_como('2026-01001', self.aluno_password)

        # Categoria por slug
        r_slug = self.client.get(reverse('catalogo-livros-list'), {'categoria': self.cat_mat.slug})
        self.assertEqual(r_slug.data['count'], 1)
        self.assertEqual(r_slug.data['results'][0]['titulo'], 'Caderno ENEM Matemática')

        # Categoria por UUID
        r_uuid = self.client.get(reverse('catalogo-livros-list'), {'categoria': str(self.cat_lit.id)})
        self.assertEqual(r_uuid.data['count'], 3)

        # Domínio público
        r_dp = self.client.get(reverse('catalogo-livros-list'), {'dominio_publico': 'true'})
        self.assertEqual(r_dp.data['count'], 2)

        # Disponível = false (apenas o esgotado em aluguel temporário)
        r_indisp = self.client.get(reverse('catalogo-livros-list'), {'disponivel': 'false'})
        self.assertEqual(r_indisp.data['count'], 1)
        self.assertEqual(r_indisp.data['results'][0]['titulo'], 'Caderno ENEM Matemática')

        # Formato = EPUB
        r_epub = self.client.get(reverse('catalogo-livros-list'), {'formato': 'epub'})
        self.assertEqual(r_epub.data['count'], 1)
        self.assertEqual(r_epub.data['results'][0]['titulo'], 'Memórias Póstumas de Brás Cubas')

    def test_agregacoes_nota_media_e_total_acessos_sem_distorcao_join(self):
        Avaliacao.objects.create(usuario=self.aluno_perfil, livro=self.livro_dp_pdf, nota=5, comentario='Excelente!')
        Avaliacao.objects.create(usuario=self.outro_aluno_perfil, livro=self.livro_dp_pdf, nota=3, comentario='Bom')
        for _ in range(3):
            RegistroAcesso.objects.create(
                usuario=self.aluno_perfil,
                livro=self.livro_dp_pdf,
                tipo=RegistroAcesso.TIPO_DOWNLOAD,
            )

        self.autenticar_como('2026-01001', self.aluno_password)
        resp = self.client.get(reverse('catalogo-livros-detail', args=[self.livro_dp_pdf.id]))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['nota_media'], 4.0)
        self.assertEqual(resp.data['total_avaliacoes'], 2)
        self.assertEqual(resp.data['total_acessos'], 3)
        self.assertEqual(resp.data['minha_avaliacao']['nota'], 5)
        self.assertEqual(resp.data['cadastrado_por_nome'], 'Prof. Carlos Mendes')

    def test_regras_pode_ler_e_pode_baixar_nos_detalhes(self):
        self.autenticar_como('2026-01001', self.aluno_password)

        # 1. Domínio Público PDF → pode_baixar=True e pode_ler=True sem empréstimo
        r_dp_pdf = self.client.get(reverse('catalogo-livros-detail', args=[self.livro_dp_pdf.id]))
        self.assertTrue(r_dp_pdf.data['pode_baixar'])
        self.assertTrue(r_dp_pdf.data['pode_ler'])

        # 2. Domínio Público EPUB → pode_baixar=True e pode_ler=False (leitor web só PDF)
        r_dp_epub = self.client.get(reverse('catalogo-livros-detail', args=[self.livro_dp_epub.id]))
        self.assertTrue(r_dp_epub.data['pode_baixar'])
        self.assertFalse(r_dp_epub.data['pode_ler'])

        # 3. Aluguel Temporário PDF sem empréstimo → ambos False
        r_aluguel_sem = self.client.get(reverse('catalogo-livros-detail', args=[self.livro_aluguel.id]))
        self.assertFalse(r_aluguel_sem.data['pode_baixar'])
        self.assertFalse(r_aluguel_sem.data['pode_ler'])
        self.assertIsNone(r_aluguel_sem.data['meu_emprestimo'])

        # 4. Aluguel Temporário PDF com empréstimo ATIVO → pode_ler=True, pode_baixar=False
        emprestimo = Emprestimo.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_aluguel,
            data_prevista_devolucao=timezone.localdate() + timedelta(days=7),
            status=Emprestimo.STATUS_ATIVO,
        )
        r_aluguel_com = self.client.get(reverse('catalogo-livros-detail', args=[self.livro_aluguel.id]))
        self.assertFalse(r_aluguel_com.data['pode_baixar'])
        self.assertTrue(r_aluguel_com.data['pode_ler'])
        self.assertEqual(r_aluguel_com.data['meu_emprestimo']['id'], str(emprestimo.id))

        # 5. Bibliotecário pode ler aluguel temporário mesmo sem empréstimo
        self.autenticar_como('BIB-2026-10', self.bib_password)
        r_bib = self.client.get(reverse('catalogo-livros-detail', args=[self.livro_aluguel.id]))
        self.assertFalse(r_bib.data['pode_baixar'])
        self.assertTrue(r_bib.data['pode_ler'])

    def test_obra_inativa_retorna_404_nos_detalhes(self):
        self.autenticar_como('2026-01001', self.aluno_password)
        resp = self.client.get(reverse('catalogo-livros-detail', args=[self.livro_oculto.id]))
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_listagem_catalogo_nao_faz_n_mais_1_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.autenticar_como('2026-01001', self.aluno_password)

        with CaptureQueriesContext(connection) as ctx_inicial:
            resp_inicial = self.client.get(reverse('catalogo-livros-list'))
        self.assertEqual(resp_inicial.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp_inicial.data['results']), 4)

        # Adiciona mais 3 livros com autores, avaliações e acessos — número de queries deve permanecer idêntico (O(1))
        for idx in range(3):
            extra = Livro.objects.create(
                titulo=f'Obra Extra {idx}',
                categoria=self.cat_lit,
                editora=self.editora_escola,
                ano_publicacao=2020 + idx,
                arquivo_pdf=_criar_pdf_valido(f'extra-{idx}.pdf'),
                quantidade_total=2,
                quantidade_disponivel=2,
                dominio_publico=True,
                ativo=True,
                cadastrado_por=self.bib_perfil,
            )
            extra.autores.add(self.autor_machado)
            Avaliacao.objects.create(usuario=self.aluno_perfil, livro=extra, nota=5)
            RegistroAcesso.objects.create(
                usuario=self.aluno_perfil,
                livro=extra,
                tipo=RegistroAcesso.TIPO_DOWNLOAD,
            )

        with CaptureQueriesContext(connection) as ctx_apos:
            resp_apos = self.client.get(reverse('catalogo-livros-list'))
        self.assertEqual(resp_apos.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp_apos.data['results']), 7)
        self.assertEqual(len(ctx_inicial), len(ctx_apos))
        self.assertLessEqual(len(ctx_apos), 7)


class AvaliacoesLivroAPITests(CatalogoBaseMixin, APITestCase):
    """Testes de GET/POST /api/livros/<uuid>/avaliacoes/."""

    def test_criar_atualizar_e_listar_avaliacoes_paginadas(self):
        self.autenticar_como('2026-01001', self.aluno_password)
        url = reverse('catalogo-livros-avaliacoes', args=[self.livro_dp_pdf.id])

        # Criar primeira avaliação → 201
        r_create = self.client.post(url, {'nota': 4, 'comentario': 'Leitura ótima!'}, format='json')
        self.assertEqual(r_create.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r_create.data['nota'], 4)
        self.assertEqual(r_create.data['usuario_nome'], 'Maria Eduarda')
        self.assertEqual(r_create.data['usuario_turma'], '3º Ano A')

        # Reenviar POST pelo mesmo usuário → atualiza (200) mantendo 1 avaliação por usuário/livro
        r_update = self.client.post(url, {'nota': 5, 'comentario': 'Reavaliando: obra-prima!'}, format='json')
        self.assertEqual(r_update.status_code, status.HTTP_200_OK)
        self.assertEqual(r_update.data['nota'], 5)
        self.assertEqual(Avaliacao.objects.filter(livro=self.livro_dp_pdf).count(), 1)

        # Nota fora do intervalo 1..5 → 400
        r_invalida = self.client.post(url, {'nota': 6}, format='json')
        self.assertEqual(r_invalida.status_code, status.HTTP_400_BAD_REQUEST)

        # Listagem paginada
        r_list = self.client.get(url)
        self.assertEqual(r_list.status_code, status.HTTP_200_OK)
        self.assertEqual(r_list.data['count'], 1)
        self.assertEqual(r_list.data['results'][0]['comentario'], 'Reavaliando: obra-prima!')


class AuxiliaresCatalogoAPITests(CatalogoBaseMixin, APITestCase):
    """Testes de GET/POST /api/categorias/, /api/autores/ e /api/editoras/."""

    def test_aluno_lista_auxiliares_mas_recebe_403_no_post(self):
        self.autenticar_como('2026-01001', self.aluno_password)

        for nome_rota in ('catalogo-categorias-list', 'catalogo-autores-list', 'catalogo-editoras-list'):
            r_get = self.client.get(reverse(nome_rota))
            self.assertEqual(r_get.status_code, status.HTTP_200_OK)
            self.assertIn('results', r_get.data)

            r_post = self.client.post(reverse(nome_rota), {'nome': 'Novo Item'}, format='json')
            self.assertEqual(r_post.status_code, status.HTTP_403_FORBIDDEN)

    def test_bibliotecario_cria_auxiliares_e_bloqueia_duplicados(self):
        self.autenticar_como('BIB-2026-10', self.bib_password)

        # Categoria
        r_cat = self.client.post(
            reverse('catalogo-categorias-list'),
            {'nome': 'História do Brasil', 'descricao': 'Acervo histórico.'},
            format='json',
        )
        self.assertEqual(r_cat.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r_cat.data['slug'], 'historia-do-brasil')

        r_cat_dup = self.client.post(
            reverse('catalogo-categorias-list'),
            {'nome': 'história do brasil'},
            format='json',
        )
        self.assertEqual(r_cat_dup.status_code, status.HTTP_400_BAD_REQUEST)

        # Autor
        r_autor = self.client.post(
            reverse('catalogo-autores-list'),
            {'nome': 'Carolina Maria de Jesus', 'nacionalidade': 'Brasileira'},
            format='json',
        )
        self.assertEqual(r_autor.status_code, status.HTTP_201_CREATED)

        # Editora
        r_ed = self.client.post(
            reverse('catalogo-editoras-list'),
            {'nome': 'Editora Nova Fronteira', 'cidade': 'Rio de Janeiro'},
            format='json',
        )
        self.assertEqual(r_ed.status_code, status.HTTP_201_CREATED)

        # Confere contagem de total_livros contando apenas obras ativas
        r_cats = self.client.get(reverse('catalogo-categorias-list'), {'search': 'Matemática'})
        self.assertEqual(r_cats.status_code, status.HTTP_200_OK)
        self.assertEqual(r_cats.data['results'][0]['total_livros'], 1)


class GestaoAcervoEResumoAPITests(CatalogoBaseMixin, APITestCase):
    """Testes da T3.2 — Gestão do acervo (multipart PDF/EPUB), ativar/ocultar e /api/gestao/resumo/."""

    def test_aluno_recebe_403_na_gestao_de_livros_e_resumo(self):
        self.autenticar_como('2026-01001', self.aluno_password)

        self.assertEqual(
            self.client.get(reverse('gestao-livros-list')).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.post(reverse('gestao-livros-list'), {'titulo': 'Teste'}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.get(reverse('gestao-resumo')).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_bibliotecario_lista_todas_as_obras_inclusive_ocultas_e_filtra_ativo(self):
        self.autenticar_como('BIB-2026-10', self.bib_password)

        resp_todas = self.client.get(reverse('gestao-livros-list'))
        self.assertEqual(resp_todas.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_todas.data['count'], 5)

        resp_ocultas = self.client.get(reverse('gestao-livros-list'), {'ativo': 'false'})
        self.assertEqual(resp_ocultas.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_ocultas.data['count'], 1)
        self.assertEqual(resp_ocultas.data['results'][0]['titulo'], 'Rascunho Interno')

    def test_upload_multipart_pdf_valido_preenche_cadastrado_por_e_protege_url(self):
        self.autenticar_como('BIB-2026-10', self.bib_password)

        resp = self.client.post(
            reverse('gestao-livros-list'),
            {
                'titulo': 'O Cortiço',
                'categoria': str(self.cat_lit.id),
                'editora': str(self.editora_escola.id),
                'autores_nomes': ['Aluísio Azevedo'],
                'ano_publicacao': 1890,
                'sinopse': 'Romance naturalista brasileiro.',
                'arquivo_pdf': _criar_pdf_valido('o-cortico.pdf'),
                'quantidade_total': 4,
                'dominio_publico': 'false',
                'ativo': 'true',
            },
            format='multipart',
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertNotIn('arquivo_pdf', resp.data)
        self.assertEqual(resp.data['formato'], Livro.FORMATO_PDF)
        self.assertTrue(resp.data['possui_arquivo'])
        self.assertEqual(resp.data['cadastrado_por_nome'], 'Prof. Carlos Mendes')
        self.assertEqual(resp.data['quantidade_total'], 4)
        self.assertEqual(resp.data['quantidade_disponivel'], 4)
        self.assertEqual(resp.data['autores'][0]['nome'], 'Aluísio Azevedo')

    def test_upload_txt_renomeado_para_pdf_eh_rejeitado_com_400(self):
        self.autenticar_como('BIB-2026-10', self.bib_password)

        falso_pdf = SimpleUploadedFile('falso.pdf', b'nao e um pdf valido', content_type='application/pdf')
        resp = self.client.post(
            reverse('gestao-livros-list'),
            {
                'titulo': 'Arquivo Malicioso',
                'categoria': str(self.cat_lit.id),
                'ano_publicacao': 2025,
                'arquivo_pdf': falso_pdf,
                'dominio_publico': 'false',
            },
            format='multipart',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('arquivo_pdf', resp.data)

    def test_upload_epub_aceito_em_dominio_publico_e_rejeitado_em_aluguel(self):
        self.autenticar_como('BIB-2026-10', self.bib_password)

        # Em aluguel temporário (dominio_publico=False) → 400
        resp_negado = self.client.post(
            reverse('gestao-livros-list'),
            {
                'titulo': 'Aluguel EPUB Bloqueado',
                'categoria': str(self.cat_lit.id),
                'ano_publicacao': 2024,
                'arquivo_pdf': _criar_epub_valido('aluguel.epub'),
                'dominio_publico': 'false',
            },
            format='multipart',
        )
        self.assertEqual(resp_negado.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('arquivo_pdf', resp_negado.data)

        # Em domínio público (dominio_publico=True) → 201
        resp_ok = self.client.post(
            reverse('gestao-livros-list'),
            {
                'titulo': 'Iracema',
                'categoria': str(self.cat_lit.id),
                'ano_publicacao': 1865,
                'arquivo_pdf': _criar_epub_valido('iracema.epub'),
                'dominio_publico': 'true',
            },
            format='multipart',
        )
        self.assertEqual(resp_ok.status_code, status.HTTP_201_CREATED, resp_ok.data)
        self.assertEqual(resp_ok.data['formato'], Livro.FORMATO_EPUB)

    def test_patch_ocultar_ativar_obra_e_ajustar_estoque(self):
        self.autenticar_como('BIB-2026-10', self.bib_password)
        url = reverse('gestao-livros-detail', args=[self.livro_aluguel.id])

        # Ocultar obra via PATCH JSON
        r_ocultar = self.client.patch(url, {'ativo': False}, format='json')
        self.assertEqual(r_ocultar.status_code, status.HTTP_200_OK)
        self.assertFalse(r_ocultar.data['ativo'])

        # Aumentar quantidade_total de 3 -> 5 (disponível deve subir proporcionalmente de 2 -> 4)
        r_estoque = self.client.patch(url, {'ativo': True, 'quantidade_total': 5}, format='json')
        self.assertEqual(r_estoque.status_code, status.HTTP_200_OK)
        self.assertTrue(r_estoque.data['ativo'])
        self.assertEqual(r_estoque.data['quantidade_total'], 5)
        self.assertEqual(r_estoque.data['quantidade_disponivel'], 4)

    def test_resumo_agregado_retorna_metricas_em_uma_consulta_sql(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        Emprestimo.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_aluguel,
            data_prevista_devolucao=timezone.localdate() + timedelta(days=7),
            status=Emprestimo.STATUS_ATIVO,
        )
        Emprestimo.objects.create(
            usuario=self.outro_aluno_perfil,
            livro=self.livro_esgotado,
            data_prevista_devolucao=timezone.localdate() - timedelta(days=2),
            status=Emprestimo.STATUS_ATRASADO,
        )
        RegistroAcesso.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_aluguel,
            tipo=RegistroAcesso.TIPO_LEITURA,
        )
        RegistroAcesso.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_dp_pdf,
            tipo=RegistroAcesso.TIPO_DOWNLOAD,
        )

        self.autenticar_como('BIB-2026-10', self.bib_password)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse('gestao-resumo'))

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['total_obras'], 5)
        self.assertEqual(resp.data['obras_ativas'], 4)
        self.assertEqual(resp.data['emprestimos_ativos'], 1)
        self.assertEqual(resp.data['em_atraso'], 1)
        self.assertEqual(resp.data['total_leituras'], 1)
        self.assertEqual(resp.data['total_downloads'], 1)
        self.assertEqual(resp.data['total_alunos'], 2)
        # 2 queries de auth (user + perfil) + 1 única query SQL agregada para todas as métricas
        self.assertLessEqual(len(ctx), 3)


class AdminAranduTests(CatalogoBaseMixin, APITestCase):
    """Testes da task T5.1 — Django Admin de Arandu e action ACID idempotente de devolução."""

    def setUp(self):
        super().setUp()
        self.super_user = User.objects.create_superuser(
            username='admin.arandu@arandu.edu.br',
            email='admin.arandu@arandu.edu.br',
            password='Super@2026Seguro',
        )

    def test_admin_changelist_e_action_devolver_emprestimo_acid_idempotente(self):
        self.client.force_login(self.super_user)

        resp_livros = self.client.get(reverse('admin:arandu_livro_changelist'))
        self.assertEqual(resp_livros.status_code, status.HTTP_200_OK)

        resp_livro_change = self.client.get(
            reverse('admin:arandu_livro_change', args=[self.livro_aluguel.id])
        )
        self.assertEqual(resp_livro_change.status_code, status.HTTP_200_OK)
        if self.livro_aluguel.arquivo_pdf:
            self.assertContains(resp_livro_change, self.livro_aluguel.arquivo_pdf.name)

        resp_cat_change = self.client.get(
            reverse('admin:arandu_categoria_change', args=[self.livro_aluguel.categoria_id])
        )
        self.assertEqual(resp_cat_change.status_code, status.HTTP_200_OK)

        emprestimo = Emprestimo.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_aluguel,
            data_prevista_devolucao=timezone.localdate() + timedelta(days=7),
            status=Emprestimo.STATUS_ATIVO,
        )
        url_emp_list = reverse('admin:arandu_emprestimo_changelist')

        # 1ª devolução via action ACID: incrementa estoque 2 -> 3 e emite messages.SUCCESS
        resp_1 = self.client.post(
            url_emp_list,
            {
                'action': 'marcar_como_devolvidos',
                'index': 0,
                'select_across': 0,
                '_selected_action': [str(emprestimo.pk)],
            },
        )
        self.assertEqual(resp_1.status_code, status.HTTP_302_FOUND)

        emprestimo.refresh_from_db()
        self.livro_aluguel.refresh_from_db()
        self.assertEqual(emprestimo.status, Emprestimo.STATUS_DEVOLVIDO)
        self.assertIsNotNone(emprestimo.data_devolucao)
        self.assertEqual(self.livro_aluguel.quantidade_disponivel, 3)

        msgs_1 = [str(m) for m in get_messages(resp_1.wsgi_request)]
        self.assertTrue(any('1 empréstimo(s) devolvido(s)' in msg for msg in msgs_1), msgs_1)

        # 2ª execução da mesma action: idempotente, estoque permanece em 3
        resp_2 = self.client.post(
            url_emp_list,
            {
                'action': 'marcar_como_devolvidos',
                'index': 0,
                'select_across': 0,
                '_selected_action': [str(emprestimo.pk)],
            },
        )
        self.assertEqual(resp_2.status_code, status.HTTP_302_FOUND)
        self.livro_aluguel.refresh_from_db()
        self.assertEqual(self.livro_aluguel.quantidade_disponivel, 3)

        msgs_2 = [str(m) for m in get_messages(resp_2.wsgi_request)]
        self.assertTrue(any('idempotência preservada' in msg for msg in msgs_2), msgs_2)


class EmprestimoAcidTests(CatalogoBaseMixin, APITestCase):
    """Testes da task T4.1 — Serviço transacional ACID de empréstimos e endpoints."""

    def test_solicitar_emprestimo_sucesso_decrementa_estoque_e_envia_email_on_commit(self):
        self.autenticar_como('2026-01001', self.aluno_password)
        mail.outbox.clear()

        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                reverse('emprestimos-list'),
                {'livro': str(self.livro_aluguel.id), 'observacoes': 'Leitura bimestral'},
                format='json',
            )

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data['status'], Emprestimo.STATUS_ATIVO)
        self.assertEqual(resp.data['livro'], str(self.livro_aluguel.id))
        self.assertEqual(resp.data['usuario'], str(self.aluno_perfil.id))
        self.assertEqual(resp.data['livro_detalhes']['quantidade_disponivel'], 1)
        self.assertEqual(resp.data['observacoes'], 'Leitura bimestral')
        self.assertTrue(resp.data['pode_ler'])
        self.assertTrue(resp.data['pode_renovar'])

        self.livro_aluguel.refresh_from_db()
        self.assertEqual(self.livro_aluguel.quantidade_disponivel, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.livro_aluguel.titulo, mail.outbox[0].subject)

    def test_solicitar_emprestimo_regras_negocio_dominio_publico_duplicado_esgotado_e_atraso(self):
        self.autenticar_como('2026-01001', self.aluno_password)
        mail.outbox.clear()

        # 1) Obra em domínio público não exige empréstimo
        with self.captureOnCommitCallbacks(execute=True):
            resp_dp = self.client.post(
                reverse('emprestimos-list'),
                {'livro': str(self.livro_dp_pdf.id)},
                format='json',
            )
        self.assertEqual(resp_dp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_dp.data['code'], 'obra_dominio_publico')
        self.livro_dp_pdf.refresh_from_db()
        self.assertEqual(self.livro_dp_pdf.quantidade_disponivel, 1)
        self.assertEqual(len(mail.outbox), 0)

        # 2) Obra esgotada (quantidade_disponivel=0)
        resp_esgotado = self.client.post(
            reverse('emprestimos-list'),
            {'livro': str(self.livro_esgotado.id)},
            format='json',
        )
        self.assertEqual(resp_esgotado.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_esgotado.data['code'], 'sem_exemplares_disponiveis')

        # 3) Empréstimo duplicado para a mesma obra
        resp_ok = self.client.post(
            reverse('emprestimos-list'),
            {'livro': str(self.livro_aluguel.id)},
            format='json',
        )
        self.assertEqual(resp_ok.status_code, status.HTTP_201_CREATED)

        resp_dup = self.client.post(
            reverse('emprestimos-list'),
            {'livro': str(self.livro_aluguel.id)},
            format='json',
        )
        self.assertEqual(resp_dup.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_dup.data['code'], 'emprestimo_duplicado')

        # 4) Aluno com empréstimo vencido (mesmo ainda marcado como ATIVO) é atualizado para ATRASADO e bloqueado
        emp_existente = Emprestimo.objects.get(pk=resp_ok.data['id'])
        emp_existente.data_prevista_devolucao = timezone.localdate() - timedelta(days=2)
        emp_existente.save(update_fields=['data_prevista_devolucao'])

        livro_novo = Livro.objects.create(
            titulo='O Cortiço',
            categoria=self.cat_lit,
            ano_publicacao=1890,
            quantidade_total=2,
            quantidade_disponivel=2,
            dominio_publico=False,
            ativo=True,
            cadastrado_por=self.bib_perfil,
        )
        resp_atraso = self.client.post(
            reverse('emprestimos-list'),
            {'livro': str(livro_novo.id)},
            format='json',
        )
        self.assertEqual(resp_atraso.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_atraso.data['code'], 'usuario_com_atraso')
        emp_existente.refresh_from_db()
        self.assertEqual(emp_existente.status, Emprestimo.STATUS_ATRASADO)
        livro_novo.refresh_from_db()
        self.assertEqual(livro_novo.quantidade_disponivel, 2)

    def test_devolver_emprestimo_idempotente_e_permissoes(self):
        emp = Emprestimo.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_aluguel,
            data_prevista_devolucao=timezone.localdate() + timedelta(days=7),
            status=Emprestimo.STATUS_ATIVO,
        )
        url_devolver = reverse('emprestimos-devolver', args=[emp.id])

        # Outro aluno não pode devolver o empréstimo alheio
        self.autenticar_como('2026-01002', self.aluno_password)
        resp_outro = self.client.post(url_devolver)
        self.assertEqual(resp_outro.status_code, status.HTTP_403_FORBIDDEN)

        # Titular devolve e estoque sobe 2 -> 3
        self.autenticar_como('2026-01001', self.aluno_password)
        resp_1 = self.client.post(url_devolver)
        self.assertEqual(resp_1.status_code, status.HTTP_200_OK, resp_1.data)
        self.assertEqual(resp_1.data['status'], Emprestimo.STATUS_DEVOLVIDO)
        self.assertIsNotNone(resp_1.data['data_devolucao'])
        self.assertEqual(resp_1.data['livro_detalhes']['quantidade_disponivel'], 3)
        self.livro_aluguel.refresh_from_db()
        self.assertEqual(self.livro_aluguel.quantidade_disponivel, 3)

        # 2ª devolução (idempotente) pelo bibliotecário mantém estoque em 3 (não ultrapassa quantidade_total)
        self.autenticar_como('BIB-2026-10', self.bib_password)
        resp_2 = self.client.post(url_devolver)
        self.assertEqual(resp_2.status_code, status.HTTP_200_OK, resp_2.data)
        self.assertEqual(resp_2.data['status'], Emprestimo.STATUS_DEVOLVIDO)
        self.livro_aluguel.refresh_from_db()
        self.assertEqual(self.livro_aluguel.quantidade_disponivel, 3)

    def test_renovar_emprestimo_limite_atraso_e_apenas_titular(self):
        prazo_inicial = timezone.localdate() + timedelta(days=5)
        emp = Emprestimo.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_aluguel,
            data_prevista_devolucao=prazo_inicial,
            status=Emprestimo.STATUS_ATIVO,
        )
        url_renovar = reverse('emprestimos-renovar', args=[emp.id])

        # Outro aluno e bibliotecário recebem 403 (apenas titular pode renovar)
        self.autenticar_como('2026-01002', self.aluno_password)
        self.assertEqual(self.client.post(url_renovar).status_code, status.HTTP_403_FORBIDDEN)

        self.autenticar_como('BIB-2026-10', self.bib_password)
        self.assertEqual(self.client.post(url_renovar).status_code, status.HTTP_403_FORBIDDEN)

        # Titular renova 2 vezes (0 -> 1 -> 2)
        self.autenticar_como('2026-01001', self.aluno_password)
        resp_r1 = self.client.post(url_renovar)
        self.assertEqual(resp_r1.status_code, status.HTTP_200_OK, resp_r1.data)
        self.assertEqual(resp_r1.data['renovacoes'], 1)
        self.assertEqual(
            resp_r1.data['data_prevista_devolucao'],
            (prazo_inicial + timedelta(days=7)).isoformat(),
        )
        self.assertTrue(resp_r1.data['pode_renovar'])

        resp_r2 = self.client.post(url_renovar)
        self.assertEqual(resp_r2.status_code, status.HTTP_200_OK, resp_r2.data)
        self.assertEqual(resp_r2.data['renovacoes'], 2)
        self.assertFalse(resp_r2.data['pode_renovar'])

        # 3ª tentativa rejeitada por limite
        resp_r3 = self.client.post(url_renovar)
        self.assertEqual(resp_r3.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_r3.data['code'], 'limite_renovacoes_atingido')

        # Empréstimo vencido é marcado como ATRASADO e não pode ser renovado
        emp.refresh_from_db()
        emp.renovacoes = 0
        emp.data_prevista_devolucao = timezone.localdate() - timedelta(days=1)
        emp.save(update_fields=['renovacoes', 'data_prevista_devolucao'])

        resp_vencido = self.client.post(url_renovar)
        self.assertEqual(resp_vencido.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_vencido.data['code'], 'emprestimo_atrasado')
        emp.refresh_from_db()
        self.assertEqual(emp.status, Emprestimo.STATUS_ATRASADO)

    def test_meus_emprestimos_gestao_emprestimos_e_comando_atualizar_atrasos(self):
        emp_vencido = Emprestimo.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_aluguel,
            data_prevista_devolucao=timezone.localdate() - timedelta(days=3),
            status=Emprestimo.STATUS_ATIVO,
        )
        emp_ativo_outro = Emprestimo.objects.create(
            usuario=self.outro_aluno_perfil,
            livro=self.livro_esgotado,
            data_prevista_devolucao=timezone.localdate() + timedelta(days=10),
            status=Emprestimo.STATUS_ATIVO,
        )

        # Management command sincroniza apenas o vencido
        call_command('atualizar_atrasos')
        emp_vencido.refresh_from_db()
        emp_ativo_outro.refresh_from_db()
        self.assertEqual(emp_vencido.status, Emprestimo.STATUS_ATRASADO)
        self.assertEqual(emp_ativo_outro.status, Emprestimo.STATUS_ATIVO)

        # GET /api/emprestimos/meus/ retorna somente os do aluno autenticado, paginado e filtrável
        self.autenticar_como('2026-01001', self.aluno_password)
        resp_meus = self.client.get(reverse('emprestimos-meus'), {'status': 'ATRASADO'})
        self.assertEqual(resp_meus.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_meus.data['count'], 1)
        self.assertEqual(resp_meus.data['results'][0]['id'], str(emp_vencido.id))

        # Aluno recebe 403 em /api/gestao/emprestimos/
        resp_gestao_aluno = self.client.get(reverse('gestao-emprestimos-list'))
        self.assertEqual(resp_gestao_aluno.status_code, status.HTTP_403_FORBIDDEN)

        # Bibliotecário lista todos com busca e filtro por turma/status
        self.autenticar_como('BIB-2026-10', self.bib_password)
        resp_gestao = self.client.get(
            reverse('gestao-emprestimos-list'),
            {'status': 'ATIVO', 'search': 'João', 'turma': str(self.turma_3a.id)},
        )
        self.assertEqual(resp_gestao.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_gestao.data['count'], 1)
        self.assertEqual(resp_gestao.data['results'][0]['id'], str(emp_ativo_outro.id))


class EmprestimoConcorrenciaTests(APITransactionTestCase):
    """Testa lock pessimista PostgreSQL (`select_for_update`) com duas threads simultâneas."""

    def test_duas_requisicoes_simultaneas_para_1_exemplar_concedem_apenas_1_emprestimo(self):
        turma = Turma.objects.create(nome='2º Ano B', turno=Turma.TURNO_MANHA, ano_letivo=2026)
        categoria = Categoria.objects.create(nome='Ficção Concorrência')

        user_1 = User.objects.create_user('c1@arandu.edu.br', 'c1@arandu.edu.br', 'Senha@2026')
        perfil_1 = PerfilUsuario.objects.create(
            user=user_1,
            nome='Aluno Concorrente 1',
            email='c1@arandu.edu.br',
            matricula='CONC-001',
            tipo=PerfilUsuario.TIPO_ALUNO,
            turma=turma,
            ativo=True,
        )
        user_2 = User.objects.create_user('c2@arandu.edu.br', 'c2@arandu.edu.br', 'Senha@2026')
        perfil_2 = PerfilUsuario.objects.create(
            user=user_2,
            nome='Aluno Concorrente 2',
            email='c2@arandu.edu.br',
            matricula='CONC-002',
            tipo=PerfilUsuario.TIPO_ALUNO,
            turma=turma,
            ativo=True,
        )

        livro = Livro.objects.create(
            titulo='Capitães da Areia',
            categoria=categoria,
            ano_publicacao=1937,
            quantidade_total=1,
            quantidade_disponivel=1,
            dominio_publico=False,
            ativo=True,
        )

        barreira = threading.Barrier(2)
        sucessos = []
        erros = []
        trava_lista = threading.Lock()

        def worker(perfil):
            try:
                barreira.wait(timeout=5)
                emp = solicitar_emprestimo(perfil, livro.id, enviar_email=False)
                with trava_lista:
                    sucessos.append(emp.id)
            except ErroRegraEmprestimo as exc:
                with trava_lista:
                    erros.append(exc.code)
            finally:
                connections.close_all()

        t1 = threading.Thread(target=worker, args=(perfil_1,))
        t2 = threading.Thread(target=worker, args=(perfil_2,))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        self.assertEqual(len(sucessos), 1, f'Sucessos inesperados: {sucessos}, erros: {erros}')
        self.assertEqual(erros, ['sem_exemplares_disponiveis'])
        self.assertEqual(Emprestimo.objects.filter(livro=livro).count(), 1)
        livro.refresh_from_db()
        self.assertEqual(livro.quantidade_disponivel, 0)


class StorageBucketTests(TestCase):
    """Valida a abstração de bucket S3/MinIO vs disco local sem expor URL privada."""

    def test_private_storage_nunca_expoe_url_publica_no_disco_ou_s3(self):
        storage_local = PrivateMediaStorage()
        with self.assertRaises(ValueError):
            storage_local.url('livros/pdfs/obra.pdf')

        with override_settings(
            USE_S3_STORAGE=True,
            AWS_ACCESS_KEY_ID='arandu_minio',
            AWS_SECRET_ACCESS_KEY='arandu_minio_secret_2026',
            AWS_STORAGE_BUCKET_NAME='arandu-acervo',
            AWS_PRIVATE_STORAGE_BUCKET_NAME='arandu-acervo',
            AWS_S3_ENDPOINT_URL='http://minio:9000',
            AWS_PRIVATE_MEDIA_LOCATION='private',
        ):
            storage_s3 = PrivateMediaStorage()
            backend = storage_s3.get_backend()
            self.assertEqual(backend.bucket_name, 'arandu-acervo')
            self.assertEqual(backend.location, 'private')
            with self.assertRaises(ValueError):
                storage_s3.url('livros/pdfs/obra.pdf')

    @override_settings(
        USE_S3_STORAGE=True,
        AWS_ACCESS_KEY_ID='arandu_minio',
        AWS_SECRET_ACCESS_KEY='arandu_minio_secret_2026',
        AWS_STORAGE_BUCKET_NAME='arandu-acervo',
        AWS_S3_ENDPOINT_URL='http://minio:9000',
        AWS_S3_PUBLIC_DOMAIN='localhost:19000/arandu-acervo',
        AWS_S3_URL_PROTOCOL='http:',
        AWS_S3_ADDRESSING_STYLE='path',
        AWS_PUBLIC_MEDIA_LOCATION='public',
    )
    def test_public_media_storage_gera_url_do_prefixo_publico(self):
        public_storage = PublicMediaStorage()
        self.assertEqual(public_storage.bucket_name, 'arandu-acervo')
        self.assertEqual(public_storage.location, 'public')
        self.assertEqual(
            public_storage.url('capas/teste.jpg'),
            'http://localhost:19000/arandu-acervo/public/capas/teste.jpg',
        )


class ArquivoProtegidoTests(CatalogoBaseMixin, APITestCase):
    """Testes da task T4.2 — Endpoints protegidos /ler/ e /download/ + RegistroAcesso."""

    def _ler_stream(self, resp):
        request_finished.disconnect(close_old_connections)
        try:
            return b''.join(resp.streaming_content)
        finally:
            request_finished.connect(close_old_connections)

    def test_endpoints_exigem_autenticacao(self):
        resp_ler = self.client.get(reverse('catalogo-livros-ler', args=[self.livro_dp_pdf.id]))
        resp_dl = self.client.get(reverse('catalogo-livros-download', args=[self.livro_dp_pdf.id]))
        self.assertEqual(resp_ler.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(resp_dl.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_ler_obra_aluguel_exige_emprestimo_ativo_nao_vencido(self):
        self.autenticar_como('2026-01001', self.aluno_password)
        url_ler = reverse('catalogo-livros-ler', args=[self.livro_aluguel.id])

        # Sem empréstimo -> 403 e nenhum RegistroAcesso criado
        resp_sem = self.client.get(url_ler)
        self.assertEqual(resp_sem.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(resp_sem.data['code'], 'emprestimo_necessario')
        self.assertEqual(RegistroAcesso.objects.count(), 0)

        # Com empréstimo ATIVO válido -> 200 inline PDF + headers + RegistroAcesso(LEITURA)
        emp = Emprestimo.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_aluguel,
            data_prevista_devolucao=timezone.localdate() + timedelta(days=7),
            status=Emprestimo.STATUS_ATIVO,
        )
        resp_ok = self.client.get(url_ler)
        self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_ok['Content-Type'], 'application/pdf')
        self.assertIn('inline;', resp_ok['Content-Disposition'])
        self.assertIn('private', resp_ok['Cache-Control'])
        self.assertIn('no-store', resp_ok['Cache-Control'])
        self.assertEqual(resp_ok['X-Content-Type-Options'], 'nosniff')
        conteudo = self._ler_stream(resp_ok)
        self.assertTrue(conteudo.startswith(b'%PDF-'))

        acesso = RegistroAcesso.objects.get()
        self.assertEqual(acesso.tipo, RegistroAcesso.TIPO_LEITURA)
        self.assertEqual(acesso.usuario, self.aluno_perfil)
        self.assertEqual(acesso.livro, self.livro_aluguel)
        self.assertEqual(acesso.emprestimo, emp)

        # Empréstimo vencido é sincronizado para ATRASADO e bloqueia /ler/
        emp.data_prevista_devolucao = timezone.localdate() - timedelta(days=1)
        emp.save(update_fields=['data_prevista_devolucao'])
        resp_vencido = self.client.get(url_ler)
        self.assertEqual(resp_vencido.status_code, status.HTTP_403_FORBIDDEN)
        emp.refresh_from_db()
        self.assertEqual(emp.status, Emprestimo.STATUS_ATRASADO)

    def test_ler_liberado_para_bibliotecario_e_dominio_publico_pdf_mas_rejeita_epub(self):
        # Bibliotecário lê obra de aluguel sem empréstimo
        self.autenticar_como('BIB-2026-10', self.bib_password)
        resp_bib = self.client.get(reverse('catalogo-livros-ler', args=[self.livro_aluguel.id]))
        self.assertEqual(resp_bib.status_code, status.HTTP_200_OK)
        self.assertTrue(self._ler_stream(resp_bib).startswith(b'%PDF-'))
        self.assertEqual(
            RegistroAcesso.objects.filter(
                usuario=self.bib_perfil,
                livro=self.livro_aluguel,
                tipo=RegistroAcesso.TIPO_LEITURA,
            ).count(),
            1,
        )

        # Aluno lê obra de domínio público em PDF sem empréstimo
        self.autenticar_como('2026-01002', self.aluno_password)
        resp_dp_pdf = self.client.get(reverse('catalogo-livros-ler', args=[self.livro_dp_pdf.id]))
        self.assertEqual(resp_dp_pdf.status_code, status.HTTP_200_OK)
        self.assertTrue(self._ler_stream(resp_dp_pdf).startswith(b'%PDF-'))

        # Leitor online rejeita obra EPUB com 400 (orientando usar /download/)
        resp_dp_epub = self.client.get(reverse('catalogo-livros-ler', args=[self.livro_dp_epub.id]))
        self.assertEqual(resp_dp_epub.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_dp_epub.data['code'], 'formato_nao_suportado_leitor')

    def test_download_bloqueia_aluguel_temporario_e_libera_dominio_publico_pdf_e_epub(self):
        # Mesmo com empréstimo ativo, obra de aluguel temporário retorna 403 no /download/
        Emprestimo.objects.create(
            usuario=self.aluno_perfil,
            livro=self.livro_aluguel,
            data_prevista_devolucao=timezone.localdate() + timedelta(days=7),
            status=Emprestimo.STATUS_ATIVO,
        )
        self.autenticar_como('2026-01001', self.aluno_password)

        resp_bloqueado = self.client.get(
            reverse('catalogo-livros-download', args=[self.livro_aluguel.id])
        )
        self.assertEqual(resp_bloqueado.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(resp_bloqueado.data['code'], 'download_bloqueado')
        self.assertEqual(
            RegistroAcesso.objects.filter(tipo=RegistroAcesso.TIPO_DOWNLOAD).count(),
            0,
        )

        # Domínio público PDF -> download direto (attachment) sem empréstimo
        resp_pdf = self.client.get(
            reverse('catalogo-livros-download', args=[self.livro_dp_pdf.id])
        )
        self.assertEqual(resp_pdf.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_pdf['Content-Type'], 'application/pdf')
        self.assertIn('attachment;', resp_pdf['Content-Disposition'])
        self.assertTrue(self._ler_stream(resp_pdf).startswith(b'%PDF-'))

        # Domínio público EPUB -> download direto (attachment application/epub+zip)
        resp_epub = self.client.get(
            reverse('catalogo-livros-download', args=[self.livro_dp_epub.id])
        )
        self.assertEqual(resp_epub.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_epub['Content-Type'], 'application/epub+zip')
        self.assertIn('attachment;', resp_epub['Content-Disposition'])
        self.assertTrue(self._ler_stream(resp_epub).startswith(b'PK'))

        downloads = RegistroAcesso.objects.filter(
            usuario=self.aluno_perfil,
            tipo=RegistroAcesso.TIPO_DOWNLOAD,
        )
        self.assertEqual(downloads.count(), 2)
        self.assertTrue(all(reg.emprestimo is None for reg in downloads))



class DominioPublicoIntegracaoTests(APITestCase):
    """Testes unitários da integração controlada com Internet Archive (mocks HTTP e SSRF)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.temp_media = tempfile.mkdtemp(prefix='arandu_ia_media_')
        cls.temp_private = tempfile.mkdtemp(prefix='arandu_ia_private_')
        cls.override = override_settings(
            MEDIA_ROOT=cls.temp_media,
            PRIVATE_MEDIA_ROOT=cls.temp_private,
            USE_S3_STORAGE=False,
        )
        cls.override.enable()

    @classmethod
    def tearDownClass(cls):
        cls.override.disable()
        shutil.rmtree(cls.temp_media, ignore_errors=True)
        shutil.rmtree(cls.temp_private, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        from apps.contas.services import criar_aluno, criar_bibliotecario

        cache.clear()
        self.bib_password = 'Bib@2026!Teste'
        self.aluno_password = 'Aluno@2026!Teste'

        self.bib_perfil, _ = criar_bibliotecario(
            nome='Bibliotecária Teste',
            email='bib.ia@arandu.edu.br',
            matricula='BIB-IA-01',
            senha=self.bib_password,
            precisa_trocar_senha=False,
            enviar_email=False,
        )
        self.aluno_perfil, _ = criar_aluno(
            nome='Aluno Teste',
            email='aluno.ia@arandu.edu.br',
            matricula='2026-IA-01',
            senha=self.aluno_password,
            precisa_trocar_senha=False,
            enviar_email=False,
        )
        self.categoria = Categoria.objects.create(nome='Literatura Brasileira')

    def _autenticar(self, identificador, password):
        resp = self.client.post(
            reverse('auth-login'),
            {'identificador': identificador, 'password': password},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {resp.data['access']}")

    def test_aluno_nao_pode_pesquisar_dominio_publico(self):
        self._autenticar('2026-IA-01', self.aluno_password)
        url = reverse('gestao-livros-buscar-dominio-publico')
        resp = self.client.get(url, {'q': 'Machado'})
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_busca_internet_archive_mockada_retorna_procedencia(self):
        from unittest.mock import MagicMock, patch

        self._autenticar('BIB-IA-01', self.bib_password)

        search_resp = MagicMock(status_code=200, headers={})
        search_resp.json.return_value = {
            'response': {
                'docs': [
                    {
                        'identifier': 'dom-casmurro-1899',
                        'title': 'Dom Casmurro',
                        'creator': 'Machado de Assis',
                        'year': 1899,
                        'licenseurl': 'https://creativecommons.org/publicdomain/mark/1.0/',
                    }
                ]
            }
        }
        with patch('apps.arandu.dominio_publico.requests.get', return_value=search_resp):
            url = reverse('gestao-livros-buscar-dominio-publico')
            resp = self.client.get(url, {'q': 'Dom Casmurro'})

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp.data['resultados']), 1)
        item = resp.data['resultados'][0]
        self.assertEqual(item['identificador'], 'dom-casmurro-1899')
        self.assertEqual(item['fonte'], 'Internet Archive')
        self.assertEqual(item['formato'], 'PDF')
        self.assertTrue(item['autor_referencia_br'])
        self.assertTrue(item['requer_conferencia_direitos'])
        self.assertEqual(
            item['arquivo_url'],
            'https://archive.org/details/dom-casmurro-1899',
        )

    def test_protecao_ssrf_rejeita_hosts_nao_autorizados_e_redirecionamento(self):
        from unittest.mock import MagicMock, patch

        from apps.arandu.dominio_publico import (
            ErroIntegracaoDominioPublico,
            baixar_pdf_internet_archive,
            validar_url_internet_archive,
        )

        for url_invalida in (
            'http://archive.org/download/a/b.pdf',
            'https://169.254.169.254/latest/meta-data/',
            'https://127.0.0.1/teste.pdf',
            'https://evil.com/livro.pdf',
            'https://user:pass@archive.org/livro.pdf',
        ):
            with self.assertRaises(ErroIntegracaoDominioPublico):
                validar_url_internet_archive(url_invalida)

        redirect_resp = MagicMock(
            status_code=302,
            headers={'Location': 'https://evil.com/malicioso.pdf'},
        )
        with patch('apps.arandu.dominio_publico.requests.get', return_value=redirect_resp):
            with self.assertRaises(ErroIntegracaoDominioPublico):
                baixar_pdf_internet_archive('https://archive.org/download/item/livro.pdf')

    def test_importacao_pdf_externo_valida_assinatura_e_publica_livro(self):
        from unittest.mock import MagicMock, patch

        self._autenticar('BIB-IA-01', self.bib_password)

        # 1) Conteúdo falso (sem %PDF-) deve ser rejeitado com 400
        fake_pdf_resp = MagicMock(status_code=200, headers={'Content-Length': '12'})
        fake_pdf_resp.iter_content.return_value = [b'<html>nao</html>']

        with patch('apps.arandu.dominio_publico.requests.get', return_value=fake_pdf_resp):
            resp_erro = self.client.post(
                reverse('gestao-livros-list'),
                {
                    'titulo': 'Dom Casmurro',
                    'autores_nomes': ['Machado de Assis'],
                    'categoria': str(self.categoria.id),
                    'ano_publicacao': 1899,
                    'dominio_publico': True,
                    'ativo': True,
                    'arquivo_url_externa': 'https://archive.org/download/dom-casmurro/dom.pdf',
                },
                format='json',
            )
        self.assertEqual(resp_erro.status_code, status.HTTP_400_BAD_REQUEST)

        # 2) PDF legítimo (%PDF-) cria o livro e respeita dominio_publico informado (False)
        valid_pdf_resp = MagicMock(status_code=200, headers={'Content-Length': '24'})
        valid_pdf_resp.iter_content.return_value = [b'%PDF-1.4\n1 0 obj\n%%EOF\n']

        with patch('apps.arandu.dominio_publico.requests.get', return_value=valid_pdf_resp):
            resp_ok = self.client.post(
                reverse('gestao-livros-list'),
                {
                    'titulo': 'Dom Casmurro',
                    'autores_nomes': ['Machado de Assis'],
                    'categoria': str(self.categoria.id),
                    'ano_publicacao': 1899,
                    'dominio_publico': False,
                    'ativo': True,
                    'arquivo_url_externa': 'https://archive.org/download/dom-casmurro/dom.pdf',
                },
                format='json',
            )
        self.assertEqual(resp_ok.status_code, status.HTTP_201_CREATED)
        livro = Livro.objects.get(pk=resp_ok.data['id'])
        self.assertTrue(livro.possui_pdf)
        self.assertFalse(livro.dominio_publico)
        self.assertEqual(list(livro.autores.values_list('nome', flat=True)), ['Machado de Assis'])


    def test_busca_isbn_google_books_valida_e_retorna_metadados(self):
        from unittest.mock import MagicMock, patch

        self._autenticar('BIB-IA-01', self.bib_password)
        url = reverse('gestao-livros-buscar-isbn')

        # ISBN inválido -> 400 sem chamar API externa
        resp_invalido = self.client.get(url, {'isbn': '123456'})
        self.assertEqual(resp_invalido.status_code, status.HTTP_400_BAD_REQUEST)

        # ISBN não encontrado em ambas as APIs -> 404
        not_found_google = MagicMock(status_code=200, headers={})
        not_found_google.json.return_value = {'totalItems': 0, 'items': []}
        not_found_ol = MagicMock(status_code=404, headers={})
        with patch('apps.arandu.dominio_publico.requests.get', side_effect=[not_found_google, not_found_ol]):
            resp_404 = self.client.get(url, {'isbn': '978-85-359-0277-8'})
        self.assertEqual(resp_404.status_code, status.HTTP_404_NOT_FOUND)

        # ISBN válido encontrado -> 200 com capa HTTPS e aviso de direitos
        ok_resp = MagicMock(status_code=200, headers={})
        ok_resp.json.return_value = {
            'totalItems': 1,
            'items': [
                {
                    'volumeInfo': {
                        'title': 'Dom Casmurro',
                        'authors': ['Machado de Assis'],
                        'publisher': 'Companhia das Letras',
                        'publishedDate': '2016-05-01',
                        'description': '<p>Edição escolar anotada.</p>',
                        'infoLink': 'https://books.google.com/books?id=teste',
                        'imageLinks': {
                            'thumbnail': 'http://books.google.com/books/content?id=teste&printsec=frontcover',
                        },
                    }
                }
            ],
        }
        with patch('apps.arandu.dominio_publico.requests.get', return_value=ok_resp):
            resp_200 = self.client.get(url, {'isbn': '978-85-359-0277-8'})

        self.assertEqual(resp_200.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_200.data['titulo'], 'Dom Casmurro')
        self.assertEqual(resp_200.data['editora'], 'Companhia das Letras')
        self.assertEqual(resp_200.data['ano_publicacao'], 2016)
        self.assertEqual(resp_200.data['fonte'], 'Google Books')
        self.assertTrue(resp_200.data['capa_url'].startswith('https://books.google.com/'))

    def test_publicar_livro_com_editora_nome_e_capa_google_books(self):
        from unittest.mock import MagicMock, patch

        from PIL import Image

        self._autenticar('BIB-IA-01', self.bib_password)
        img_buf = io.BytesIO()
        Image.new('RGB', (40, 60), color=(20, 80, 120)).save(img_buf, format='JPEG')
        cover_resp = MagicMock(
            status_code=200,
            headers={'Content-Length': str(len(img_buf.getvalue())), 'Content-Type': 'image/jpeg'},
        )
        cover_resp.iter_content.return_value = [img_buf.getvalue()]

        with patch('apps.arandu.dominio_publico.requests.get', return_value=cover_resp):
            resp = self.client.post(
                reverse('gestao-livros-list'),
                {
                    'titulo': 'Memórias Póstumas',
                    'autores_nomes': ['Machado de Assis'],
                    'editora_nome': 'Penguin Companhia',
                    'categoria': str(self.categoria.id),
                    'isbn': '978-85-359-0277-8',
                    'ano_publicacao': 2014,
                    'dominio_publico': False,
                    'ativo': True,
                    'capa_url_externa': 'https://books.google.com/books/content?id=teste',
                },
                format='json',
            )

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        livro = Livro.objects.get(pk=resp.data['id'])
        self.assertIsNotNone(livro.editora)
        self.assertEqual(livro.editora.nome, 'Penguin Companhia')
        self.assertTrue(bool(livro.capa))
        self.assertFalse(livro.dominio_publico)


    def test_isbn_fallback_open_library_apos_429_e_erro_dns_e_indisponibilidade_total(self):
        from unittest.mock import MagicMock, patch

        import requests as req_lib

        self._autenticar('BIB-IA-01', self.bib_password)
        url = reverse('gestao-livros-buscar-isbn')

        ol_book_resp = MagicMock(status_code=200, headers={})
        ol_book_resp.json.return_value = {
            'title': 'Dom Casmurro',
            'isbn_13': ['9788535914849'],
            'publishers': ['Companhia das Letras'],
            'publish_date': '2009',
            'authors': [{'key': '/authors/OL12345A'}],
            'covers': [987654],
        }
        ol_author_resp = MagicMock(status_code=200, headers={})
        ol_author_resp.json.return_value = {'name': 'Machado de Assis'}

        # Cenário 2: Google Books retorna 429 (sem retentativa) -> Open Library funciona
        cache.clear()
        google_429 = MagicMock(status_code=429, headers={})
        with patch(
            'apps.arandu.dominio_publico.requests.get',
            side_effect=[google_429, ol_book_resp, ol_author_resp],
        ) as mock_get:
            resp_429_fb = self.client.get(url, {'isbn': '9788535914849'})
        self.assertEqual(resp_429_fb.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_429_fb.data['fonte'], 'Open Library')
        self.assertEqual(resp_429_fb.data['titulo'], 'Dom Casmurro')
        self.assertEqual(resp_429_fb.data['autores'], ['Machado de Assis'])
        self.assertEqual(resp_429_fb.data['editora'], 'Companhia das Letras')
        self.assertEqual(resp_429_fb.data['ano_publicacao'], 2009)
        self.assertEqual(resp_429_fb.data['capa_url'], 'https://covers.openlibrary.org/b/id/987654-M.jpg')
        self.assertEqual(mock_get.call_count, 3)

        # Cenário 3: Google Books com erro DNS (esgota 2 retentativas) -> Open Library funciona
        cache.clear()
        with patch('apps.arandu.dominio_publico.time.sleep'), patch(
            'apps.arandu.dominio_publico.requests.get',
            side_effect=[
                req_lib.ConnectionError('dns fail 1'),
                req_lib.ConnectionError('dns fail 2'),
                req_lib.ConnectionError('dns fail 3'),
                ol_book_resp,
                ol_author_resp,
            ],
        ):
            resp_dns_fb = self.client.get(url, {'isbn': '9788535914849'})
        self.assertEqual(resp_dns_fb.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_dns_fb.data['fonte'], 'Open Library')

        # Cenário 4: Ambas as APIs indisponíveis -> 502 amigável
        cache.clear()
        with patch('apps.arandu.dominio_publico.time.sleep'), patch(
            'apps.arandu.dominio_publico.requests.get',
            side_effect=[
                MagicMock(status_code=429, headers={}),
                req_lib.ConnectionError('ol down 1'),
                req_lib.ConnectionError('ol down 2'),
                req_lib.ConnectionError('ol down 3'),
            ],
        ):
            resp_down = self.client.get(url, {'isbn': '9788535914849'})
        self.assertEqual(resp_down.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertIn('Google Books', resp_down.data['detail'])
        self.assertIn('Open Library', resp_down.data['detail'])

        # Cenário 6: Metadados incompletos na Open Library (sem capa, sem sinopse, sem autor)
        cache.clear()
        ol_parcial = MagicMock(status_code=200, headers={})
        ol_parcial.json.return_value = {'title': 'Obra Sem Metadados Completos'}
        with patch(
            'apps.arandu.dominio_publico.requests.get',
            side_effect=[MagicMock(status_code=429, headers={}), ol_parcial],
        ):
            resp_parcial = self.client.get(url, {'isbn': '9788535914849'})
        self.assertEqual(resp_parcial.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_parcial.data['titulo'], 'Obra Sem Metadados Completos')
        self.assertEqual(resp_parcial.data['autores'], [])
        self.assertIsNone(resp_parcial.data['editora'])
        self.assertIsNone(resp_parcial.data['capa_url'])


    def test_busca_ia_rapida_cache_e_importacao_sob_demanda(self):
        from unittest.mock import MagicMock, patch

        from apps.arandu.dominio_publico import (
            BUSCA_IA_CACHE_TTL_SECONDS,
            _resolver_url_pdf_por_identificador,
        )

        self._autenticar('BIB-IA-01', self.bib_password)
        url_busca = reverse('gestao-livros-buscar-dominio-publico')
        url_publicar = reverse('gestao-livros-list')

        # 1) Busca por Machado de Assis (1 única requisição ao advancedsearch.php)
        # Inclui um item com identificador inválido/incompleto que deve ser ignorado sem perder os demais
        search_machado = MagicMock(status_code=200, headers={})
        search_machado.json.return_value = {
            'response': {
                'docs': [
                    {'identifier': 'machado ok invalido', 'title': 'Incompleto'},
                    {'identifier': 'machado-ok', 'title': 'Memórias Póstumas', 'creator': 'Machado de Assis', 'year': 1881},
                ]
            }
        }

        cache.clear()
        with patch('apps.arandu.dominio_publico.requests.get', return_value=search_machado) as mock_get:
            resp1 = self.client.get(url_busca, {'q': 'Machado de Assis'})
        self.assertEqual(resp1.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp1.data['resultados']), 1)
        self.assertEqual(resp1.data['resultados'][0]['identificador'], 'machado-ok')
        self.assertEqual(resp1.data['resultados'][0]['arquivo_url'], 'https://archive.org/details/machado-ok')
        self.assertEqual(mock_get.call_count, 1)

        # 2) Segunda busca com cache: 0 requisições HTTP
        with patch('apps.arandu.dominio_publico.requests.get') as mock_cached:
            resp2 = self.client.get(url_busca, {'q': 'Machado de Assis'})
        self.assertEqual(resp2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp2.data['resultados']), 1)
        mock_cached.assert_not_called()

        # 3) Busca por José de Alencar + verificação de TTL de 30 min
        search_alencar = MagicMock(status_code=200, headers={})
        search_alencar.json.return_value = {
            'response': {'docs': [{'identifier': 'iracema-1865', 'title': 'Iracema', 'creator': 'José de Alencar', 'year': 1865}]}
        }
        with patch('apps.arandu.dominio_publico.cache.set', wraps=cache.set) as mock_cache_set, patch(
            'apps.arandu.dominio_publico.requests.get',
            return_value=search_alencar,
        ):
            resp_alencar = self.client.get(url_busca, {'q': 'José de Alencar'})
        self.assertEqual(resp_alencar.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_alencar.data['resultados'][0]['identificador'], 'iracema-1865')
        self.assertTrue(resp_alencar.data['resultados'][0]['autor_referencia_br'])
        mock_cache_set.assert_called_with(
            'arandu:ia_busca:jose_de_alencar:8',
            resp_alencar.data['resultados'],
            BUSCA_IA_CACHE_TTL_SECONDS,
        )

        # 4) Seleção/importação com nome de PDF contendo espaços/parênteses (codificação %20 sem erro de URL)
        meta_espacos = MagicMock(status_code=200, headers={})
        meta_espacos.json.return_value = {
            'files': [{'name': 'Dom Casmurro (Machado).pdf', 'format': 'Text PDF', 'size': '2048'}]
        }
        with patch('apps.arandu.dominio_publico.requests.get', return_value=meta_espacos):
            url_resolvida = _resolver_url_pdf_por_identificador('dom-casmurro-1899')
        self.assertEqual(
            url_resolvida,
            'https://archive.org/download/dom-casmurro-1899/Dom%20Casmurro%20%28Machado%29.pdf',
        )

        # 5) Importação completa via /details/<id> com PDF válido
        pdf_resp = MagicMock(status_code=200, headers={'Content-Length': '24'})
        pdf_resp.iter_content.return_value = [b'%PDF-1.4\n1 0 obj\n%%EOF\n']
        with patch('apps.arandu.dominio_publico.requests.get', side_effect=[meta_espacos, pdf_resp]):
            resp_pub = self.client.post(
                url_publicar,
                {
                    'titulo': 'Dom Casmurro',
                    'autores_nomes': ['Machado de Assis'],
                    'categoria': str(self.categoria.id),
                    'ano_publicacao': 1899,
                    'dominio_publico': True,
                    'ativo': True,
                    'arquivo_url_externa': 'https://archive.org/details/dom-casmurro-1899',
                },
                format='json',
            )
        self.assertEqual(resp_pub.status_code, status.HTTP_201_CREATED)

        # 6) Seleção de obra sem PDF válido (somente EPUB ou > 25MB) -> 400 claro
        meta_sem_pdf = MagicMock(status_code=200, headers={})
        meta_sem_pdf.json.return_value = {
            'files': [{'name': 'livro.epub', 'format': 'EPUB', 'size': '20000'}]
        }
        with patch('apps.arandu.dominio_publico.requests.get', return_value=meta_sem_pdf):
            resp_sem_pdf = self.client.post(
                url_publicar,
                {
                    'titulo': 'Obra Sem PDF',
                    'autores_nomes': ['Autor'],
                    'categoria': str(self.categoria.id),
                    'ano_publicacao': 1900,
                    'dominio_publico': True,
                    'ativo': True,
                    'arquivo_url_externa': 'https://archive.org/details/obra-sem-pdf',
                },
                format='json',
            )
        self.assertEqual(resp_sem_pdf.status_code, status.HTTP_400_BAD_REQUEST)

        # 7) Tentativa com URL de domínio não autorizado -> 400 (SSRF)
        resp_ssrf = self.client.post(
            url_publicar,
            {
                'titulo': 'Obra SSRF',
                'autores_nomes': ['Autor'],
                'categoria': str(self.categoria.id),
                'ano_publicacao': 1900,
                'dominio_publico': True,
                'ativo': True,
                'arquivo_url_externa': 'https://evil.com/livro.pdf',
            },
            format='json',
        )
        self.assertEqual(resp_ssrf.status_code, status.HTTP_400_BAD_REQUEST)


class AcervoPublicoESessaoAnonimaTests(APITestCase):
    """Testes da API pública externa (/api/publico/acervo/) e sessões anônimas (request.session)."""

    def setUp(self):
        cache.clear()
        self.categoria_lit = Categoria.objects.create(nome='Literatura Brasileira')
        self.categoria_cie = Categoria.objects.create(nome='Ciências')
        self.autor_machado = Autor.objects.create(nome='Machado de Assis')
        self.autor_clarice = Autor.objects.create(nome='Clarice Lispector')
        self.editora = Editora.objects.create(nome='Editora Arandu')

        self.livro_publico = Livro.objects.create(
            titulo='Dom Casmurro',
            categoria=self.categoria_lit,
            editora=self.editora,
            isbn='9788535914849',
            ano_publicacao=1899,
            sinopse='Clássico brasileiro em domínio público.',
            formato=Livro.FORMATO_PDF,
            dominio_publico=True,
            quantidade_total=1,
            quantidade_disponivel=1,
            ativo=True,
        )
        self.livro_publico.autores.add(self.autor_machado)

        self.livro_aluguel = Livro.objects.create(
            titulo='A Hora da Estrela',
            categoria=self.categoria_lit,
            editora=self.editora,
            isbn='9788532530783',
            ano_publicacao=1977,
            sinopse='Romance de Clarice Lispector.',
            formato=Livro.FORMATO_PDF,
            dominio_publico=False,
            quantidade_total=2,
            quantidade_disponivel=2,
            ativo=True,
        )
        self.livro_aluguel.autores.add(self.autor_clarice)

        self.livro_oculto = Livro.objects.create(
            titulo='Rascunho Interno',
            categoria=self.categoria_cie,
            ano_publicacao=2025,
            dominio_publico=False,
            quantidade_total=1,
            quantidade_disponivel=1,
            ativo=False,
        )

    def test_acervo_publico_responde_sem_autenticacao_e_nao_expoe_dados_privados(self):
        url = reverse('publico-acervo-list')
        resp = self.client.get(url)

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['count'], 2)
        self.assertEqual(resp.data['current_page'], 1)
        self.assertIn('total_pages', resp.data)
        self.assertIn('results', resp.data)
        self.assertIn('sessao', resp.data)

        titulos = [item['titulo'] for item in resp.data['results']]
        self.assertIn('Dom Casmurro', titulos)
        self.assertIn('A Hora da Estrela', titulos)
        self.assertNotIn('Rascunho Interno', titulos)

        campos_privados = {
            'arquivo_pdf',
            'nome_arquivo',
            'tamanho_arquivo',
            'cadastrado_por',
            'cadastrado_por_nome',
            'meu_emprestimo',
            'minha_avaliacao',
            'total_acessos',
        }
        for item in resp.data['results']:
            self.assertTrue(campos_privados.isdisjoint(set(item.keys())))

        # Filtros e busca funcionam sem autenticação
        resp_filtrado = self.client.get(url, {'dominio_publico': 'true', 'search': 'Machado'})
        self.assertEqual(resp_filtrado.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_filtrado.data['count'], 1)
        self.assertEqual(resp_filtrado.data['results'][0]['titulo'], 'Dom Casmurro')

    def test_detalhe_acervo_publico_retorna_sinopse_e_oculta_obra_inativa(self):
        url_ativo = reverse('publico-acervo-detail', kwargs={'pk': self.livro_publico.pk})
        resp = self.client.get(url_ativo)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['titulo'], 'Dom Casmurro')
        self.assertEqual(resp.data['sinopse'], 'Clássico brasileiro em domínio público.')
        self.assertNotIn('arquivo_pdf', resp.data)

        url_oculto = reverse('publico-acervo-detail', kwargs={'pk': self.livro_oculto.pk})
        resp_oculto = self.client.get(url_oculto)
        self.assertEqual(resp_oculto.status_code, status.HTTP_404_NOT_FOUND)

    def test_sessao_anonima_persiste_buscas_filtros_visualizacoes_e_limpeza(self):
        url_list = reverse('publico-acervo-list')
        url_detail = reverse('publico-acervo-detail', kwargs={'pk': self.livro_publico.pk})
        url_sessao = reverse('publico-acervo-sessao')

        # 1) Primeira consulta anônima cria sessão (cookie sessionid) e grava busca + filtros
        resp1 = self.client.get(url_list, {'search': 'Machado', 'dominio_publico': 'true'})
        self.assertEqual(resp1.status_code, status.HTTP_200_OK)
        self.assertIn('sessionid', resp1.cookies)
        self.assertTrue(resp1.data['sessao']['anonima'])
        self.assertEqual(resp1.data['sessao']['total_consultas'], 1)
        self.assertEqual(resp1.data['sessao']['ultimas_buscas'], ['Machado'])
        self.assertEqual(resp1.data['sessao']['ultimos_filtros'], {'dominio_publico': 'true'})

        # 2) Novas buscas acumulam na mesma sessão anônima (com deduplicação e limite de 5)
        for termo in ['Clarice', 'machado', 'Literatura', 'Romance', 'Poesia', 'Ciência']:
            resp_busca = self.client.get(url_list, {'search': termo})
            self.assertEqual(resp_busca.status_code, status.HTTP_200_OK)

        # 3) Visualizar detalhe registra obra em obras_visualizadas
        resp_detalhe = self.client.get(url_detail)
        self.assertEqual(resp_detalhe.status_code, status.HTTP_200_OK)

        # 4) GET /api/publico/acervo/sessao/ retorna estado acumulado sem incrementar total_consultas
        resp_sessao = self.client.get(url_sessao)
        self.assertEqual(resp_sessao.status_code, status.HTTP_200_OK)
        self.assertTrue(resp_sessao.data['anonima'])
        self.assertEqual(resp_sessao.data['total_consultas'], 8)
        self.assertEqual(
            resp_sessao.data['ultimas_buscas'],
            ['Ciência', 'Poesia', 'Romance', 'Literatura', 'machado'],
        )
        self.assertEqual(resp_sessao.data['obras_visualizadas'], [str(self.livro_publico.pk)])
        self.assertIn('arandu_acervo_publico', self.client.session)

        # 5) DELETE /api/publico/acervo/sessao/ limpa o histórico da sessão anônima
        resp_clear = self.client.delete(url_sessao)
        self.assertEqual(resp_clear.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_clear.data['total_consultas'], 0)
        self.assertEqual(resp_clear.data['ultimas_buscas'], [])
        self.assertEqual(resp_clear.data['ultimos_filtros'], {})
        self.assertEqual(resp_clear.data['obras_visualizadas'], [])
        self.assertNotIn('arandu_acervo_publico', self.client.session)

    def test_schema_e_docs_publicos_incluem_endpoint_acervo_publico(self):
        resp_docs = self.client.get(reverse('api-docs'))
        self.assertEqual(resp_docs.status_code, status.HTTP_200_OK)

        resp_schema = self.client.get(reverse('api-schema'))
        self.assertEqual(resp_schema.status_code, status.HTTP_200_OK)
        self.assertIn(b'/api/publico/acervo/', resp_schema.content)


class MultiplasCategoriasEAluguelBibliotecarioTests(CatalogoBaseMixin, APITestCase):
    """Valida múltiplas categorias/gêneros por obra e empréstimo aberto a professores/bibliotecários."""

    def setUp(self):
        cache.clear()
        self.criar_estrutura_base()
        self.categoria_ficcao = Categoria.objects.create(nome='Ficção Científica')
        self.categoria_aventura = Categoria.objects.create(nome='Aventura')

    def test_cadastrar_editar_e_filtrar_livro_com_multiplas_categorias(self):
        self._autenticar('BIB-001', self.bib_password)

        resp_create = self.client.post(
            reverse('gestao-livros-list'),
            {
                'titulo': 'Viagem ao Centro da Terra',
                'autores_nomes': ['Júlio Verne'],
                'categorias': [str(self.categoria_ficcao.id), str(self.categoria_aventura.id)],
                'ano_publicacao': 1864,
                'dominio_publico': True,
                'ativo': True,
            },
            format='json',
        )
        self.assertEqual(resp_create.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp_create.data['categoria']['id'], str(self.categoria_ficcao.id))
        cat_ids = [c['id'] for c in resp_create.data['categorias']]
        self.assertEqual(cat_ids, [str(self.categoria_ficcao.id), str(self.categoria_aventura.id)])

        livro_id = resp_create.data['id']

        # Filtro no catálogo autenticado e no acervo público encontra pela categoria secundária
        resp_cat_sec = self.client.get(
            reverse('catalogo-livros-list'),
            {'categoria': str(self.categoria_aventura.id)},
        )
        self.assertEqual(resp_cat_sec.status_code, status.HTTP_200_OK)
        self.assertEqual([item['id'] for item in resp_cat_sec.data['results']], [livro_id])

        resp_pub_sec = self.client.get(
            reverse('publico-acervo-list'),
            {'categoria': self.categoria_aventura.slug},
        )
        self.assertEqual(resp_pub_sec.status_code, status.HTTP_200_OK)
        self.assertEqual([item['id'] for item in resp_pub_sec.data['results']], [livro_id])
        self.assertEqual(len(resp_pub_sec.data['results'][0]['categorias']), 2)

        # Contagem em /api/categorias/ contabiliza obras associadas via M2M
        resp_categorias = self.client.get(reverse('catalogo-categorias-list'))
        self.assertEqual(resp_categorias.status_code, status.HTTP_200_OK)
        por_id = {c['id']: c['total_livros'] for c in resp_categorias.data['results']}
        self.assertEqual(por_id[str(self.categoria_aventura.id)], 1)

        # Atualização substituindo lista de categorias sincroniza categoria principal
        resp_patch = self.client.patch(
            reverse('gestao-livros-detail', kwargs={'pk': livro_id}),
            {'categorias': [str(self.categoria_aventura.id)]},
            format='json',
        )
        self.assertEqual(resp_patch.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_patch.data['categoria']['id'], str(self.categoria_aventura.id))
        self.assertEqual([c['id'] for c in resp_patch.data['categorias']], [str(self.categoria_aventura.id)])

    def test_bibliotecario_pode_solicitar_listar_renovar_e_devolver_emprestimo(self):
        self._autenticar('BIB-001', self.bib_password)

        resp_emp = self.client.post(
            reverse('emprestimos-list'),
            {'livro': str(self.livro_aluguel.id)},
            format='json',
        )
        self.assertEqual(resp_emp.status_code, status.HTTP_201_CREATED)
        emprestimo_id = resp_emp.data['id']

        resp_meus = self.client.get(reverse('emprestimos-meus'))
        self.assertEqual(resp_meus.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_meus.data['count'], 1)
        self.assertEqual(resp_meus.data['results'][0]['id'], emprestimo_id)

        resp_renovar = self.client.post(reverse('emprestimos-renovar', kwargs={'pk': emprestimo_id}))
        self.assertEqual(resp_renovar.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_renovar.data['renovacoes'], 1)

        resp_devolver = self.client.post(reverse('emprestimos-devolver', kwargs={'pk': emprestimo_id}))
        self.assertEqual(resp_devolver.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_devolver.data['status'], 'DEVOLVIDO')


