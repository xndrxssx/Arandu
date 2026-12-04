from unittest.mock import Mock, patch

import requests
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.contas.services import criar_aluno, criar_bibliotecario

from .isbn import ErroConsultaIsbn, consultar_isbn_brasilapi, normalizar_isbn


class ConsultaIsbnBrasilApiTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bibliotecario, _ = criar_bibliotecario(
            nome='Bibliotecária ISBN',
            email='bib_isbn@escola.gov.br',
            matricula='BIB-ISBN-01',
            enviar_email=False,
        )
        cls.aluno, _ = criar_aluno(
            nome='Aluno ISBN',
            email='aluno_isbn@escola.gov.br',
            matricula='2026-ISBN-01',
            enviar_email=False,
        )

    def test_normalizar_isbn_remove_hifens_e_valida_formato(self):
        self.assertEqual(normalizar_isbn('978-85-457-0287-0'), '9788545702870')
        self.assertEqual(normalizar_isbn('853590277x'), '853590277X')

        with self.assertRaises(ErroConsultaIsbn) as ctx_vazio:
            normalizar_isbn('   ')
        self.assertEqual(ctx_vazio.exception.status_code, 400)

        with self.assertRaises(ErroConsultaIsbn) as ctx_invalido:
            normalizar_isbn('12345')
        self.assertEqual(ctx_invalido.exception.status_code, 400)

    @patch('apps.arandu.isbn.requests.get')
    def test_consultar_isbn_brasilapi_mapeia_campos_esperados(self, mock_get):
        resposta = Mock()
        resposta.status_code = 200
        resposta.json.return_value = {
            'isbn': '9788545702870',
            'title': 'Dom Casmurro',
            'subtitle': 'Edição comentada',
            'authors': ['Machado de Assis', ''],
            'publisher': 'Editora Exemplo',
            'synopsis': 'Clássico da literatura brasileira.',
            'year': 2020,
            'cover_url': 'https://exemplo.com/capa.jpg',
            'provider': 'cbl',
        }
        mock_get.return_value = resposta

        dados = consultar_isbn_brasilapi('978-85-457-0287-0')
        self.assertEqual(dados['isbn'], '9788545702870')
        self.assertEqual(dados['titulo'], 'Dom Casmurro: Edição comentada')
        self.assertEqual(dados['autores'], ['Machado de Assis'])
        self.assertEqual(dados['editora'], 'Editora Exemplo')
        self.assertEqual(dados['ano_publicacao'], 2020)
        self.assertEqual(dados['sinopse'], 'Clássico da literatura brasileira.')
        self.assertEqual(dados['capa_url'], 'https://exemplo.com/capa.jpg')
        self.assertEqual(dados['fonte'], 'BrasilAPI (cbl)')

    @patch('apps.arandu.isbn.requests.get')
    def test_consultar_isbn_brasilapi_trata_404_e_erro_rede(self, mock_get):
        resposta_404 = Mock(status_code=404)
        mock_get.return_value = resposta_404
        with self.assertRaises(ErroConsultaIsbn) as ctx_404:
            consultar_isbn_brasilapi('9788545702870')
        self.assertEqual(ctx_404.exception.status_code, 404)

        mock_get.side_effect = requests.Timeout('timeout')
        with self.assertRaises(ErroConsultaIsbn) as ctx_timeout:
            consultar_isbn_brasilapi('9788545702870')
        self.assertEqual(ctx_timeout.exception.status_code, 502)

    @patch('apps.arandu.isbn.requests.get')
    def test_endpoint_buscar_isbn_exige_bibliotecario_e_retorna_metadados(self, mock_get):
        url = reverse('gestao-livros-buscar-isbn')

        resp_anon = self.client.get(url, {'isbn': '9788545702870'})
        self.assertEqual(resp_anon.status_code, status.HTTP_401_UNAUTHORIZED)

        self.client.force_authenticate(user=self.aluno.user)
        resp_aluno = self.client.get(url, {'isbn': '9788545702870'})
        self.assertEqual(resp_aluno.status_code, status.HTTP_403_FORBIDDEN)

        resposta = Mock()
        resposta.status_code = 200
        resposta.json.return_value = {
            'isbn': '9788545702870',
            'title': 'Vidas Secas',
            'subtitle': None,
            'authors': ['Graciliano Ramos'],
            'publisher': 'Record',
            'synopsis': 'Romance modernista.',
            'year': 2019,
            'cover_url': None,
            'provider': 'cbl',
        }
        mock_get.return_value = resposta

        self.client.force_authenticate(user=self.bibliotecario.user)
        resp_ok = self.client.get(url, {'isbn': '978-85-457-0287-0'})
        self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_ok.data['titulo'], 'Vidas Secas')
        self.assertEqual(resp_ok.data['autores'], ['Graciliano Ramos'])
        self.assertEqual(resp_ok.data['editora'], 'Record')
