from django.conf import settings


ESCOLA_NOME = 'Colégio Estadual de Tempo Integral Paulo José de Oliveira'


def arandu_template_context(request):
    """Expõe URLs do frontend e identidade escolar para templates Django/allauth."""
    frontend_url = getattr(settings, 'FRONTEND_URL', 'http://localhost:5173').rstrip('/')
    return {
        'arandu_frontend_url': frontend_url,
        'arandu_login_url': f'{frontend_url}/login',
        'arandu_escola_nome': ESCOLA_NOME,
    }
