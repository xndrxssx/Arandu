import io
import ipaddress
import logging
import os
import re
import time
import unicodedata
from urllib.parse import quote, urljoin, urlparse

import requests
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from PIL import Image, UnidentifiedImageError

from .validators import MAX_PDF_SIZE_BYTES, validar_arquivo_digital, validar_isbn

IA_SEARCH_URL = 'https://archive.org/advancedsearch.php'
IA_METADATA_URL_TEMPLATE = 'https://archive.org/metadata/{identifier}'
IA_DOWNLOAD_URL_TEMPLATE = 'https://archive.org/download/{identifier}/{filename}'
IA_DETAILS_URL_TEMPLATE = 'https://archive.org/details/{identifier}'
IA_COVER_URL_TEMPLATE = 'https://archive.org/services/img/{identifier}'
GOOGLE_BOOKS_VOLUMES_URL = 'https://www.googleapis.com/books/v1/volumes'
OPEN_LIBRARY_ISBN_URL_TEMPLATE = 'https://openlibrary.org/isbn/{isbn}.json'
OPEN_LIBRARY_AUTHOR_URL_TEMPLATE = 'https://openlibrary.org{key}.json'
OPEN_LIBRARY_COVER_URL_TEMPLATE = 'https://covers.openlibrary.org/b/id/{cover_id}-M.jpg'
OPEN_LIBRARY_DETAILS_URL_TEMPLATE = 'https://openlibrary.org/isbn/{isbn}'

DOMINIOS_INTERNET_ARCHIVE = ('archive.org',)
DOMINIOS_CAPA_EXTERNA = (
    'archive.org',
    'books.google.com',
    'books.googleusercontent.com',
    'covers.openlibrary.org',
)
DOMINIOS_GOOGLE_BOOKS = ('www.googleapis.com',)
DOMINIOS_OPEN_LIBRARY = ('openlibrary.org',)

ISBN_CACHE_TTL_SECONDS = 3600
BUSCA_IA_CACHE_TTL_SECONDS = 30 * 60
DNS_RETRY_ATTEMPTS = 2
DNS_RETRY_DELAY_SECONDS = 0.25

logger = logging.getLogger(__name__)

MAX_CAPA_SIZE_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3
SEARCH_TIMEOUT = (5, 12)
DOWNLOAD_TIMEOUT = (5, 25)
USER_AGENT = 'AranduBibliotecaEscolar/1.0 (+https://arandulivros.com.br)'

LICENCAS_DOMINIO_PUBLICO_CONHECIDAS = (
    'creativecommons.org/publicdomain/mark/',
    'creativecommons.org/publicdomain/zero/',
)

# Referência editorial (não substitui conferência da edição específica nem da Lei 9.610/1998).
AUTORES_BRASILEIROS_REFERENCIA = (
    {'nome': 'Machado de Assis', 'ano_falecimento': 1908},
    {'nome': 'José de Alencar', 'ano_falecimento': 1877},
    {'nome': 'Aluísio Azevedo', 'ano_falecimento': 1913},
    {'nome': 'Castro Alves', 'ano_falecimento': 1871},
    {'nome': 'Bernardo Guimarães', 'ano_falecimento': 1884},
    {'nome': 'Joaquim Manuel de Macedo', 'ano_falecimento': 1882},
    {'nome': 'Lima Barreto', 'ano_falecimento': 1922},
    {'nome': 'Raul Pompeia', 'ano_falecimento': 1895},
    {'nome': 'Olavo Bilac', 'ano_falecimento': 1918},
    {'nome': 'Euclides da Cunha', 'ano_falecimento': 1909},
    {'nome': 'Cruz e Sousa', 'ano_falecimento': 1898},
    {'nome': 'Gonçalves Dias', 'ano_falecimento': 1864},
)


class ErroIntegracaoDominioPublico(Exception):
    """Erro controlado na consulta ou importação de obra em fonte externa."""

    def __init__(self, message, status_code=502):
        super().__init__(str(message))
        self.message = message
        self.status_code = status_code


def _normalizar_texto(valor):
    texto = unicodedata.normalize('NFKD', str(valor or ''))
    texto = ''.join(ch for ch in texto if not unicodedata.combining(ch))
    return re.sub(r'\s+', ' ', texto).strip().lower()


_AUTORES_NORMALIZADOS = {
    _normalizar_texto(item['nome']): item for item in AUTORES_BRASILEIROS_REFERENCIA
}


def autor_consta_na_referencia_brasileira(autores_lista):
    for autor in autores_lista:
        norm = _normalizar_texto(autor)
        if not norm:
            continue
        if norm in _AUTORES_NORMALIZADOS:
            return _AUTORES_NORMALIZADOS[norm]
        for chave, info in _AUTORES_NORMALIZADOS.items():
            if chave in norm or norm in chave:
                return info
    return None


def _validar_url_dominios(url, dominios_permitidos, mensagem_dominio):
    """Garante HTTPS estrito e domínio na allowlist para mitigar SSRF."""
    if not url or not isinstance(url, str):
        raise ErroIntegracaoDominioPublico(_('URL externa inválida.'), status_code=400)

    parsed = urlparse(url.strip())
    if parsed.scheme != 'https':
        raise ErroIntegracaoDominioPublico(
            _('Apenas URLs HTTPS externas autorizadas são permitidas.'),
            status_code=400,
        )
    if parsed.username or parsed.password:
        raise ErroIntegracaoDominioPublico(
            _('URL externa não pode conter credenciais embutidas.'),
            status_code=400,
        )

    host = (parsed.hostname or '').lower().rstrip('.')
    if not host:
        raise ErroIntegracaoDominioPublico(_('Host da URL externa inválido.'), status_code=400)

    try:
        ipaddress.ip_address(host)
        raise ErroIntegracaoDominioPublico(
            _('Endereços IP diretos não são permitidos para importação.'),
            status_code=400,
        )
    except ValueError:
        pass

    if parsed.port not in (None, 443):
        raise ErroIntegracaoDominioPublico(
            _('Porta não permitida para URL externa.'),
            status_code=400,
        )

    permitido = any(
        host == dominio or host.endswith(f'.{dominio}')
        for dominio in dominios_permitidos
    )
    if not permitido:
        raise ErroIntegracaoDominioPublico(mensagem_dominio, status_code=400)

    return url.strip()


def validar_url_internet_archive(url):
    """Garante HTTPS estrito e domínio permitido (*.archive.org) para mitigar SSRF."""
    return _validar_url_dominios(
        url,
        DOMINIOS_INTERNET_ARCHIVE,
        _('Domínio externo não autorizado. Somente archive.org é permitido.'),
    )


def validar_url_capa_externa(url):
    """Garante HTTPS estrito e domínio permitido para capas (archive.org ou Google Books)."""
    return _validar_url_dominios(
        url,
        DOMINIOS_CAPA_EXTERNA,
        _('Domínio de capa externa não autorizado.'),
    )


def validar_url_google_books(url):
    """Garante HTTPS estrito para consultas à Google Books API."""
    return _validar_url_dominios(
        url,
        DOMINIOS_GOOGLE_BOOKS,
        _('Domínio inválido para consulta ao Google Books.'),
    )


def validar_url_open_library(url):
    """Garante HTTPS estrito para consultas à Open Library API."""
    return _validar_url_dominios(
        url,
        DOMINIOS_OPEN_LIBRARY,
        _('Domínio inválido para consulta à Open Library.'),
    )


def _requisicao_segura_ia(
    url,
    *,
    params=None,
    stream=False,
    timeout=SEARCH_TIMEOUT,
    validador_url=validar_url_internet_archive,
    permitir_404=False,
    session=None,
):
    """
    Executa GET validando cada redirecionamento contra SSRF.
    Faz retentativa curta apenas para falhas transitórias de conexão/DNS (nunca em 429).
    """
    atual = validador_url(url)
    headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
    http_get = session.get if session is not None else requests.get

    for _salto in range(MAX_REDIRECTS + 1):
        resp = None
        for tentativa in range(DNS_RETRY_ATTEMPTS + 1):
            try:
                resp = http_get(
                    atual,
                    params=params,
                    headers=headers,
                    stream=stream,
                    timeout=timeout,
                    allow_redirects=False,
                )
                break
            except requests.Timeout as exc:
                logger.warning('Timeout ao consultar fonte externa (%s)', atual)
                raise ErroIntegracaoDominioPublico(
                    _('Tempo esgotado ao consultar a fonte externa.'),
                    status_code=504,
                ) from exc
            except requests.ConnectionError as exc:
                if tentativa < DNS_RETRY_ATTEMPTS:
                    time.sleep(DNS_RETRY_DELAY_SECONDS)
                    continue
                logger.warning('Falha de conexão/DNS ao consultar fonte externa (%s): %s', atual, type(exc).__name__)
                raise ErroIntegracaoDominioPublico(
                    _('Não foi possível conectar à fonte externa no momento.'),
                    status_code=502,
                ) from exc
            except requests.RequestException as exc:
                logger.warning('Erro HTTP inesperado ao consultar fonte externa (%s): %s', atual, type(exc).__name__)
                raise ErroIntegracaoDominioPublico(
                    _('Não foi possível consultar a fonte externa no momento.'),
                    status_code=502,
                ) from exc

        if resp.status_code in (301, 302, 303, 307, 308):
            destino = resp.headers.get('Location')
            resp.close()
            if not destino:
                raise ErroIntegracaoDominioPublico(
                    _('Redirecionamento inválido na fonte externa.'),
                    status_code=502,
                )
            atual = validador_url(urljoin(atual, destino))
            params = None
            continue

        if permitir_404 and resp.status_code == 404:
            return resp

        if resp.status_code == 429:
            resp.close()
            logger.warning('Rate limit (HTTP 429) na fonte externa (%s)', atual)
            raise ErroIntegracaoDominioPublico(
                _('Limite de requisições atingido na fonte externa.'),
                status_code=429,
            )

        if resp.status_code >= 400:
            status_externo = resp.status_code
            resp.close()
            logger.warning('Erro HTTP %s na fonte externa (%s)', status_externo, atual)
            raise ErroIntegracaoDominioPublico(
                _('A fonte externa retornou erro ao consultar os dados.'),
                status_code=502,
            )

        return resp

    raise ErroIntegracaoDominioPublico(
        _('Limite de redirecionamentos excedido ao consultar a fonte externa.'),
        status_code=502,
    )


def _limpar_html_basico(texto):
    if isinstance(texto, list):
        texto = ' '.join(str(x) for x in texto if x)
    if not texto:
        return ''
    sem_tags = re.sub(r'<[^>]+>', ' ', str(texto))
    return re.sub(r'\s+', ' ', sem_tags).strip()


def _extrair_ano(valor):
    if isinstance(valor, int):
        return valor if 1400 <= valor <= 2100 else None
    if isinstance(valor, list) and valor:
        valor = valor[0]
    match = re.search(r'(1[4-9]\d{2}|20\d{2})', str(valor or ''))
    return int(match.group(1)) if match else None


def _extrair_autores(valor):
    if isinstance(valor, list):
        return [str(v).strip() for v in valor if str(v).strip()]
    if isinstance(valor, str) and valor.strip():
        return [valor.strip()]
    return []


def _licenca_indicada_como_aberta(licenca_url, rights):
    texto_licenca = f'{licenca_url or ""} {rights or ""}'.lower()
    return any(padrao in texto_licenca for padrao in LICENCAS_DOMINIO_PUBLICO_CONHECIDAS) or (
        'public domain' in texto_licenca
    )


def _escolher_arquivo_pdf(files):
    candidatos = []
    for item in files or []:
        name = str(item.get('name') or '')
        if not name.lower().endswith('.pdf'):
            continue
        fmt = str(item.get('format') or '').lower()
        if 'text pdf' not in fmt and 'pdf' not in fmt and not name.lower().endswith('.pdf'):
            continue
        try:
            tamanho = int(item.get('size')) if item.get('size') is not None else None
        except (TypeError, ValueError):
            tamanho = None
        if tamanho is not None and tamanho > MAX_PDF_SIZE_BYTES:
            continue
        prioridade = 0 if 'text pdf' in fmt else 1
        candidatos.append((prioridade, tamanho or 0, name, tamanho))

    if not candidatos:
        return None
    candidatos.sort(key=lambda x: (x[0], x[1]))
    _, _, nome, tamanho = candidatos[0]
    return {'name': nome, 'size': tamanho}


def _sanitizar_query(termo):
    limpo = re.sub(r'["\\()\[\]{}:^~*?]+', ' ', str(termo or ''))
    return re.sub(r'\s+', ' ', limpo).strip()


def _montar_item_busca_ia(doc):
    """Monta item de busca diretamente do advancedsearch.php sem chamadas /metadata por candidato."""
    if not isinstance(doc, dict):
        return None

    identifier = str(doc.get('identifier') or '').strip()
    if not identifier or not re.match(r'^[A-Za-z0-9._-]+$', identifier):
        return None

    titulo = str(doc.get('title') or identifier).strip()
    autores = _extrair_autores(doc.get('creator'))
    ano = _extrair_ano(doc.get('year'))
    sinopse = _limpar_html_basico(doc.get('description'))
    licenca_url = str(doc.get('licenseurl') or '').strip() or None
    direitos = str(doc.get('rights') or '').strip() or None

    ref_autor = autor_consta_na_referencia_brasileira(autores)
    indicacao_aberta = _licenca_indicada_como_aberta(licenca_url, direitos)
    fonte_url = IA_DETAILS_URL_TEMPLATE.format(identifier=identifier)

    return {
        'identificador': identifier,
        'titulo': titulo[:200],
        'autores': autores,
        'ano_publicacao': ano,
        'sinopse': sinopse[:1200] if sinopse else '',
        'formato': 'PDF',
        'tamanho_arquivo': None,
        'arquivo_url': fonte_url,
        'capa_url': IA_COVER_URL_TEMPLATE.format(identifier=identifier),
        'fonte': 'Internet Archive',
        'fonte_url': fonte_url,
        'licenca_url': licenca_url,
        'direitos': direitos,
        'indicacao_dominio_publico_fonte': indicacao_aberta,
        'autor_referencia_br': bool(ref_autor),
        'autor_falecimento_referencia': ref_autor['ano_falecimento'] if ref_autor else None,
        'requer_conferencia_direitos': True,
        'aviso_direitos': _(
            'Confira se o autor e esta edição específica (tradução, notas, prefácio e '
            'ilustrações) estão em domínio público no Brasil (Lei nº 9.610/1998) antes de publicar.'
        ),
    }


def _resolver_url_pdf_por_identificador(identifier):
    """Consulta /metadata/{identifier} sob demanda na importação para localizar PDF <= 25 MB."""
    if not identifier or not re.match(r'^[A-Za-z0-9._-]+$', identifier):
        raise ErroIntegracaoDominioPublico(_('Identificador da obra inválido.'), status_code=400)

    meta_resp = _requisicao_segura_ia(
        IA_METADATA_URL_TEMPLATE.format(identifier=identifier),
        timeout=SEARCH_TIMEOUT,
    )
    try:
        meta = meta_resp.json()
    except ValueError as exc:
        raise ErroIntegracaoDominioPublico(
            _('Metadados inválidos recebidos do Internet Archive.'),
            status_code=502,
        ) from exc
    finally:
        meta_resp.close()

    pdf_info = _escolher_arquivo_pdf(meta.get('files'))
    if pdf_info is None:
        raise ErroIntegracaoDominioPublico(
            _('Esta obra não possui um arquivo PDF válido de até 25 MB disponível no Internet Archive.'),
            status_code=400,
        )

    nome_codificado = quote(pdf_info['name'].lstrip('/'), safe='/')
    return IA_DOWNLOAD_URL_TEMPLATE.format(identifier=identifier, filename=nome_codificado)


def buscar_obras_internet_archive(termo, limite=8):
    """
    Pesquisa obras em português com PDF no Internet Archive usando apenas advancedsearch.php.
    Metadados completos do arquivo são resolvidos sob demanda apenas na importação.
    """
    termo_limpo = _sanitizar_query(termo)
    if len(termo_limpo) < 2:
        raise ErroIntegracaoDominioPublico(
            _('Informe ao menos 2 caracteres para pesquisar obras.'),
            status_code=400,
        )

    limite = max(1, min(int(limite), 12))
    termo_chave = re.sub(r'\s+', '_', _normalizar_texto(termo_limpo))
    cache_key = f'arandu:ia_busca:{termo_chave}:{limite}'
    em_cache = cache.get(cache_key)
    if em_cache is not None:
        return em_cache

    query = (
        f'mediatype:texts AND language:por AND format:PDF AND '
        f'(title:("{termo_limpo}") OR creator:("{termo_limpo}") OR "{termo_limpo}")'
    )
    params = {
        'q': query,
        'fl[]': ['identifier', 'title', 'creator', 'year', 'description', 'licenseurl', 'rights'],
        'sort[]': 'downloads desc',
        'rows': str(limite),
        'page': '1',
        'output': 'json',
    }

    resp = _requisicao_segura_ia(
        IA_SEARCH_URL,
        params=params,
        timeout=SEARCH_TIMEOUT,
    )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ErroIntegracaoDominioPublico(
            _('Resposta inválida recebida do Internet Archive.'),
            status_code=502,
        ) from exc
    finally:
        resp.close()

    docs = payload.get('response', {}).get('docs', []) or []
    resultados = []
    for doc in docs:
        item = _montar_item_busca_ia(doc)
        if item is not None:
            resultados.append(item)
        if len(resultados) >= limite:
            break

    cache.set(cache_key, resultados, BUSCA_IA_CACHE_TTL_SECONDS)
    return resultados


def _baixar_bytes_limitados(url, max_bytes, erro_tamanho, validador_url=validar_url_internet_archive):
    resp = _requisicao_segura_ia(
        url,
        stream=True,
        timeout=DOWNLOAD_TIMEOUT,
        validador_url=validador_url,
    )
    try:
        content_length = resp.headers.get('Content-Length')
        if content_length:
            try:
                if int(content_length) > max_bytes:
                    raise ErroIntegracaoDominioPublico(erro_tamanho, status_code=400)
            except ValueError:
                pass

        buffer = io.BytesIO()
        total = 0
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise ErroIntegracaoDominioPublico(erro_tamanho, status_code=400)
            buffer.write(chunk)
        return buffer.getvalue(), resp.headers.get('Content-Type', '')
    finally:
        resp.close()


def baixar_pdf_internet_archive(url, titulo_fallback='obra'):
    """
    Baixa PDF do Internet Archive validando SSRF, limite de 25 MB e assinatura %PDF-.
    Se a URL apontar para /details/<identifier>, resolve o arquivo PDF via /metadata/<identifier> sob demanda.
    """
    url_validada = validar_url_internet_archive(url)
    parsed = urlparse(url_validada)
    if parsed.path.startswith('/details/'):
        identificador = parsed.path[len('/details/'):].strip('/').split('/')[0]
        url_validada = _resolver_url_pdf_por_identificador(identificador)

    conteudo, _content_type = _baixar_bytes_limitados(
        url_validada,
        MAX_PDF_SIZE_BYTES,
        _('O arquivo PDF da fonte externa excede o limite máximo permitido de 25 MB.'),
    )

    nome_base = slugify(titulo_fallback)[:60] or 'obra-arandu'
    caminho = urlparse(url_validada).path
    nome_origem = os.path.basename(caminho)
    if nome_origem.lower().endswith('.pdf'):
        nome_arquivo = f'{nome_base}.pdf' if len(nome_origem) > 100 else nome_origem
    else:
        nome_arquivo = f'{nome_base}.pdf'

    arquivo = SimpleUploadedFile(nome_arquivo, conteudo, content_type='application/pdf')
    try:
        validar_arquivo_digital(arquivo)
    except DjangoValidationError as exc:
        raise ErroIntegracaoDominioPublico(
            exc.messages[0] if exc.messages else _('Arquivo PDF externo inválido.'),
            status_code=400,
        ) from exc
    arquivo.seek(0)
    return arquivo


def baixar_capa_internet_archive(url, titulo_fallback='capa'):
    """Baixa capa externa (Internet Archive ou Google Books) validando SSRF e imagem."""
    conteudo, content_type = _baixar_bytes_limitados(
        url,
        MAX_CAPA_SIZE_BYTES,
        _('A imagem de capa externa excede o limite máximo de 5 MB.'),
        validador_url=validar_url_capa_externa,
    )
    if not conteudo:
        return None

    try:
        img = Image.open(io.BytesIO(conteudo))
        img.verify()
        formato_img = (img.format or 'JPEG').lower()
    except (UnidentifiedImageError, OSError, ValueError):
        return None

    extensao = 'png' if formato_img == 'png' else 'webp' if formato_img == 'webp' else 'jpg'
    nome_base = slugify(titulo_fallback)[:60] or 'capa-arandu'
    mime = content_type.split(';')[0].strip() if content_type.startswith('image/') else f'image/{extensao}'
    return SimpleUploadedFile(f'{nome_base}.{extensao}', conteudo, content_type=mime)


def _normalizar_codigo_isbn(valor):
    return re.sub(r'[-\s]', '', str(valor or '')).upper()


def _google_books_isbn_corresponde(info, isbn_limpo):
    identificadores = info.get('industryIdentifiers') or []
    if not identificadores:
        return True
    codigos = {
        _normalizar_codigo_isbn(item.get('identifier'))
        for item in identificadores
        if isinstance(item, dict) and item.get('identifier')
    }
    return not codigos or isbn_limpo in codigos


def _consultar_google_books_por_isbn(isbn_limpo):
    """Consulta metadados na Google Books API para um ISBN já validado."""
    params = {'q': f'isbn:{isbn_limpo}', 'maxResults': '1'}
    api_key = os.getenv('GOOGLE_BOOKS_API_KEY', '').strip()
    if api_key:
        params['key'] = api_key

    resp = _requisicao_segura_ia(
        GOOGLE_BOOKS_VOLUMES_URL,
        params=params,
        timeout=SEARCH_TIMEOUT,
        validador_url=validar_url_google_books,
    )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ErroIntegracaoDominioPublico(
            _('Resposta inválida recebida do Google Books.'),
            status_code=502,
        ) from exc
    finally:
        resp.close()

    items = payload.get('items') or []
    if not items:
        return None

    volume = items[0] or {}
    info = volume.get('volumeInfo') or {}
    if not _google_books_isbn_corresponde(info, isbn_limpo):
        return None

    titulo = str(info.get('title') or '').strip()
    subtitulo = str(info.get('subtitle') or '').strip()
    titulo_completo = f'{titulo}: {subtitulo}' if (titulo and subtitulo) else titulo

    autores = _extrair_autores(info.get('authors'))
    editora = str(info.get('publisher') or '').strip() or None
    ano = _extrair_ano(info.get('publishedDate'))
    sinopse = _limpar_html_basico(info.get('description'))

    image_links = info.get('imageLinks') or {}
    capa_bruta = str(image_links.get('thumbnail') or image_links.get('smallThumbnail') or '').strip()
    if capa_bruta.startswith('http://'):
        capa_bruta = 'https://' + capa_bruta[len('http://'):]
    try:
        capa_url = validar_url_capa_externa(capa_bruta) if capa_bruta else None
    except ErroIntegracaoDominioPublico:
        capa_url = None

    return {
        'isbn': isbn_limpo,
        'titulo': titulo_completo[:200],
        'autores': autores,
        'editora': editora[:150] if editora else None,
        'ano_publicacao': ano,
        'sinopse': sinopse[:2000] if sinopse else '',
        'capa_url': capa_url,
        'fonte': 'Google Books',
        'fonte_url': str(info.get('infoLink') or '').strip() or None,
        'aviso_direitos': _(
            'Metadados consultados no Google Books. Disponibilidade ou visualização gratuita '
            'não significa domínio público no Brasil (Lei nº 9.610/1998) e não inclui arquivo PDF.'
        ),
    }


def _open_library_isbn_corresponde(data, isbn_limpo):
    codigos = set()
    for campo in ('isbn_10', 'isbn_13'):
        for item in data.get(campo) or []:
            norm = _normalizar_codigo_isbn(item)
            if norm:
                codigos.add(norm)
    return not codigos or isbn_limpo in codigos


def _buscar_nomes_autores_open_library(authors_refs):
    nomes = []
    for ref in (authors_refs or [])[:3]:
        if not isinstance(ref, dict):
            continue
        key = str(ref.get('key') or '').strip()
        if not key or not re.match(r'^/authors/OL[A-Za-z0-9]+$', key):
            continue
        try:
            resp = _requisicao_segura_ia(
                OPEN_LIBRARY_AUTHOR_URL_TEMPLATE.format(key=key),
                timeout=SEARCH_TIMEOUT,
                validador_url=validar_url_open_library,
                permitir_404=True,
            )
            try:
                if resp.status_code == 200:
                    author_data = resp.json()
                    nome = str(author_data.get('name') or '').strip()
                    if nome:
                        nomes.append(nome)
            finally:
                resp.close()
        except (ErroIntegracaoDominioPublico, ValueError):
            continue
    return nomes


def _consultar_open_library_por_isbn(isbn_limpo):
    """Consulta metadados na Open Library API (fallback quando Google Books falha/429)."""
    url = OPEN_LIBRARY_ISBN_URL_TEMPLATE.format(isbn=isbn_limpo)
    resp = _requisicao_segura_ia(
        url,
        timeout=SEARCH_TIMEOUT,
        validador_url=validar_url_open_library,
        permitir_404=True,
    )
    try:
        if resp.status_code == 404:
            return None
        data = resp.json()
    except ValueError as exc:
        raise ErroIntegracaoDominioPublico(
            _('Resposta inválida recebida da Open Library.'),
            status_code=502,
        ) from exc
    finally:
        resp.close()

    if not isinstance(data, dict) or not data:
        return None
    if not _open_library_isbn_corresponde(data, isbn_limpo):
        return None

    titulo = str(data.get('title') or '').strip()
    subtitulo = str(data.get('subtitle') or '').strip()
    titulo_completo = f'{titulo}: {subtitulo}' if (titulo and subtitulo) else titulo

    autores = _buscar_nomes_autores_open_library(data.get('authors'))
    if not autores and data.get('by_statement'):
        autores = [str(data.get('by_statement')).strip()]

    publishers = [str(p).strip() for p in (data.get('publishers') or []) if str(p).strip()]
    editora = publishers[0] if publishers else None
    ano = _extrair_ano(data.get('publish_date'))

    desc_bruta = data.get('description')
    if isinstance(desc_bruta, dict):
        desc_bruta = desc_bruta.get('value')
    sinopse = _limpar_html_basico(desc_bruta)

    capa_url = None
    covers = data.get('covers') or []
    for cid in covers:
        try:
            cover_id = int(cid)
            if cover_id > 0:
                capa_url = OPEN_LIBRARY_COVER_URL_TEMPLATE.format(cover_id=cover_id)
                break
        except (TypeError, ValueError):
            continue

    return {
        'isbn': isbn_limpo,
        'titulo': titulo_completo[:200],
        'autores': autores,
        'editora': editora[:150] if editora else None,
        'ano_publicacao': ano,
        'sinopse': sinopse[:2000] if sinopse else '',
        'capa_url': capa_url,
        'fonte': 'Open Library',
        'fonte_url': OPEN_LIBRARY_DETAILS_URL_TEMPLATE.format(isbn=isbn_limpo),
        'aviso_direitos': _(
            'Metadados consultados na Open Library (fallback). Disponibilidade não significa '
            'domínio público no Brasil (Lei nº 9.610/1998) e não inclui arquivo PDF.'
        ),
    }


def buscar_livro_por_isbn(isbn):
    """
    Valida o ISBN e consulta Google Books (primário) com fallback para Open Library.
    Utiliza cache simples por ISBN para evitar consultas duplicadas.
    """
    isbn_texto = str(isbn or '').strip()
    if not isbn_texto:
        raise ErroIntegracaoDominioPublico(_('Informe um código ISBN para consultar.'), status_code=400)

    try:
        validar_isbn(isbn_texto)
    except DjangoValidationError as exc:
        raise ErroIntegracaoDominioPublico(
            exc.messages[0] if exc.messages else _('ISBN inválido.'),
            status_code=400,
        ) from exc

    isbn_limpo = _normalizar_codigo_isbn(isbn_texto)
    cache_key = f'arandu:isbn:{isbn_limpo}'
    em_cache = cache.get(cache_key)
    if em_cache is not None:
        return em_cache

    erro_google = None
    try:
        resultado = _consultar_google_books_por_isbn(isbn_limpo)
        if resultado is not None:
            cache.set(cache_key, resultado, ISBN_CACHE_TTL_SECONDS)
            return resultado
    except ErroIntegracaoDominioPublico as exc:
        erro_google = exc

    try:
        resultado_ol = _consultar_open_library_por_isbn(isbn_limpo)
        if resultado_ol is not None:
            cache.set(cache_key, resultado_ol, ISBN_CACHE_TTL_SECONDS)
            return resultado_ol
        if erro_google is None:
            return None
        raise erro_google
    except ErroIntegracaoDominioPublico as exc_ol:
        if erro_google is not None:
            raise ErroIntegracaoDominioPublico(
                _(
                    'Não foi possível consultar os metadados deste ISBN no Google Books nem na '
                    'Open Library no momento.'
                ),
                status_code=504 if (erro_google.status_code == 504 or exc_ol.status_code == 504) else 502,
            ) from exc_ol
        raise


def buscar_livro_por_isbn_google_books(isbn):
    """Alias retrocompatível para consulta de metadados por ISBN."""
    return buscar_livro_por_isbn(isbn)
