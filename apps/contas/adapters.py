from urllib.parse import urlencode

from allauth.exceptions import ImmediateHttpResponse
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from django.conf import settings
from django.contrib.auth import get_user_model
from django.shortcuts import redirect

from .models import PerfilUsuario
from .permissions import obter_perfil_usuario

User = get_user_model()


def construir_url_erro_oauth_frontend(codigo_erro):
    """Monta URL de retorno ao login do Frontend React com código de erro controlado."""
    base = getattr(settings, 'FRONTEND_URL', 'http://localhost:5173').rstrip('/')
    query = urlencode({'oauth_error': codigo_erro})
    return f'{base}/login?{query}'


class AranduSocialAccountAdapter(DefaultSocialAccountAdapter):
    """
    Integra o Google OAuth (django-allauth) ao provisionamento fechado escolar do Arandu.

    - Bloqueia autocadastro público: apenas e-mails institucionais já cadastrados pela
      biblioteca/escola (PerfilUsuario ativo ou staff/superuser ativo) podem autenticar.
    - Vincula automaticamente a conta Google ao usuário escolar correspondente pelo e-mail.
    """

    def is_open_for_signup(self, request, sociallogin):
        return False

    def authentication_error(
        self,
        request,
        provider_id,
        error=None,
        exception=None,
        extra_context=None,
    ):
        raise ImmediateHttpResponse(
            redirect(construir_url_erro_oauth_frontend('oauth_falhou'))
        )

    def pre_social_login(self, request, sociallogin):
        extra_data = getattr(sociallogin.account, 'extra_data', None) or {}
        if extra_data.get('email_verified') is False:
            raise ImmediateHttpResponse(
                redirect(construir_url_erro_oauth_frontend('email_nao_verificado'))
            )

        email = (
            getattr(sociallogin.user, 'email', '')
            or extra_data.get('email')
            or ''
        ).strip().lower()

        if sociallogin.is_existing:
            user = sociallogin.user
            perfil = obter_perfil_usuario(user)
            conta_ativa = bool(
                user is not None
                and user.is_active
                and (perfil is None or perfil.ativo)
            )
            if not conta_ativa:
                raise ImmediateHttpResponse(
                    redirect(construir_url_erro_oauth_frontend('conta_inativa'))
                )
            if perfil is None and not (user.is_staff or user.is_superuser):
                raise ImmediateHttpResponse(
                    redirect(construir_url_erro_oauth_frontend('conta_nao_cadastrada'))
                )
            return

        if not email:
            raise ImmediateHttpResponse(
                redirect(construir_url_erro_oauth_frontend('email_nao_informado'))
            )

        perfil = (
            PerfilUsuario.objects.select_related('user')
            .filter(email__iexact=email)
            .first()
        )
        if perfil is not None:
            if perfil.user is None or not perfil.user.is_active or not perfil.ativo:
                raise ImmediateHttpResponse(
                    redirect(construir_url_erro_oauth_frontend('conta_inativa'))
                )
            sociallogin.connect(request, perfil.user)
            return

        user_staff = User.objects.filter(email__iexact=email).first()
        if user_staff is not None and (user_staff.is_staff or user_staff.is_superuser):
            if not user_staff.is_active:
                raise ImmediateHttpResponse(
                    redirect(construir_url_erro_oauth_frontend('conta_inativa'))
                )
            sociallogin.connect(request, user_staff)
            return

        raise ImmediateHttpResponse(
            redirect(construir_url_erro_oauth_frontend('conta_nao_cadastrada'))
        )
