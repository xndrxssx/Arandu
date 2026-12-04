import re

import requests

BRASILAPI_ISBN_URL = 'https://brasilapi.com.br/api/isbn/v1/{isbn}'
_ISBN_REGEX = re.compile(r'^(?:\d{9}[\dXx]|\d{13})$')


class ErroConsultaIsbn(Exception):
    """Erro controlado ao validar ou consultar metadados por ISBN na BrasilAPI."""

    def __init__(self, detail, status_code=400):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def normalizar_isbn(isbn_bruto):
    """Remove hifens/espaços e valida o formato ISBN-10 ou ISBN-13."""
    limpo = re.sub(r'[\s-]+', '', (isbn_bruto or '').strip())
    if not limpo:
        raise ErroConsultaIsbn('Informe um ISBN-10 ou ISBN-13 para consultar.', status_code=400)
    if not _ISBN_REGEX.match(limpo):
        raise ErroConsultaIsbn('ISBN inválido. Informe um ISBN-10 ou ISBN-13 válido.', status_code=400)
    return limpo.upper()


def consultar_isbn_brasilapi(isbn_bruto, timeout=10):
    """Consulta metadados bibliográficos na BrasilAPI e normaliza para o contrato do Arandu."""
    isbn_limpo = normalizar_isbn(isbn_bruto)
    url = BRASILAPI_ISBN_URL.format(isbn=isbn_limpo)

    try:
        resposta = requests.get(
            url,
            headers={'Accept': 'application/json'},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise ErroConsultaIsbn(
            'Não foi possível consultar a BrasilAPI no momento. Tente novamente em instantes.',
            status_code=502,
        ) from exc

    if resposta.status_code == 404:
        raise ErroConsultaIsbn(
            'Nenhum livro encontrado para este ISBN na BrasilAPI.',
            status_code=404,
        )
    if resposta.status_code == 400:
        raise ErroConsultaIsbn('ISBN inválido.', status_code=400)
    if resposta.status_code != 200:
        raise ErroConsultaIsbn(
            'Não foi possível consultar a BrasilAPI no momento. Tente novamente em instantes.',
            status_code=502,
        )

    try:
        dados = resposta.json()
    except ValueError as exc:
        raise ErroConsultaIsbn(
            'Resposta inválida recebida da BrasilAPI.',
            status_code=502,
        ) from exc

    titulo_base = (dados.get('title') or '').strip()
    subtitulo = (dados.get('subtitle') or '').strip()
    titulo = f'{titulo_base}: {subtitulo}' if titulo_base and subtitulo else titulo_base

    autores = [
        autor.strip()
        for autor in (dados.get('authors') or [])
        if isinstance(autor, str) and autor.strip()
    ]

    ano_bruto = dados.get('year')
    try:
        ano_publicacao = int(ano_bruto) if ano_bruto is not None else None
    except (TypeError, ValueError):
        ano_publicacao = None

    provedor = (dados.get('provider') or '').strip()
    fonte = f'BrasilAPI ({provedor})' if provedor else 'BrasilAPI'

    return {
        'isbn': (dados.get('isbn') or isbn_limpo).strip(),
        'titulo': titulo,
        'autores': autores,
        'editora': (dados.get('publisher') or '').strip() or None,
        'ano_publicacao': ano_publicacao,
        'sinopse': (dados.get('synopsis') or '').strip(),
        'capa_url': (dados.get('cover_url') or '').strip() or None,
        'fonte': fonte,
        'fonte_url': url,
        'aviso_direitos': (
            'Metadados obtidos via BrasilAPI. Confira as informações e os direitos autorais antes de publicar.'
        ),
    }
