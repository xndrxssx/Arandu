from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.contas.emails import enviar_email_confirmacao_emprestimo

from .models import Emprestimo, Livro


class ErroRegraEmprestimo(Exception):
    """Erro de regra de negócio ou permissão nas operações ACID de empréstimo."""

    def __init__(self, message, code='erro_emprestimo', status_code=400):
        super().__init__(str(message))
        self.message = message
        self.code = code
        self.status_code = status_code


def obter_prazo_emprestimo_dias():
    return max(1, int(getattr(settings, 'ARANDU_PRAZO_EMPRESTIMO_DIAS', 14)))


def obter_prazo_renovacao_dias():
    return max(1, int(getattr(settings, 'ARANDU_PRAZO_RENOVACAO_DIAS', 7)))


def obter_max_renovacoes():
    return max(0, int(getattr(settings, 'ARANDU_MAX_RENOVACOES', 2)))


def obter_max_emprestimos_ativos():
    return max(0, int(getattr(settings, 'ARANDU_MAX_EMPRESTIMOS_ATIVOS', 5)))


def queryset_emprestimos_detalhados():
    """Queryset base de empréstimos com joins e prefetch sem N+1."""
    return Emprestimo.objects.select_related(
        'usuario',
        'usuario__turma',
        'livro',
        'livro__categoria',
        'livro__editora',
    ).prefetch_related('livro__autores', 'livro__categorias')


def sincronizar_atrasos(usuario=None, livro=None):
    """
    Atualiza em uma única query empréstimos ATIVO cujo prazo venceu para ATRASADO.
    """
    hoje = timezone.localdate()
    filtros = {
        'status': Emprestimo.STATUS_ATIVO,
        'data_prevista_devolucao__lt': hoje,
    }
    if usuario is not None:
        filtros['usuario'] = usuario
    if livro is not None:
        filtros['livro'] = livro
    return Emprestimo.objects.filter(**filtros).update(status=Emprestimo.STATUS_ATRASADO)


def _obter_livro_id_ou_404(emprestimo_id):
    try:
        livro_id = (
            Emprestimo.objects.filter(pk=emprestimo_id)
            .values_list('livro_id', flat=True)
            .first()
        )
    except (ValueError, TypeError, DjangoValidationError):
        livro_id = None

    if livro_id is None:
        raise ErroRegraEmprestimo(
            _('Empréstimo não encontrado.'),
            code='emprestimo_nao_encontrado',
            status_code=404,
        )
    return livro_id


@transaction.atomic
def _solicitar_emprestimo_atomic(usuario, livro_id, observacoes=None, enviar_email=True):
    # Lock ordenado: trava Livro primeiro para evitar deadlocks sob concorrência.
    try:
        livro = Livro.objects.select_for_update().filter(pk=livro_id).first()
    except (ValueError, TypeError, DjangoValidationError):
        livro = None

    if livro is None or not livro.ativo:
        raise ErroRegraEmprestimo(
            _('Obra não encontrada ou indisponível no catálogo.'),
            code='livro_indisponivel',
            status_code=404,
        )

    if livro.dominio_publico:
        raise ErroRegraEmprestimo(
            _(
                'Obras em domínio público estão disponíveis para acesso direto e não exigem empréstimo.'
            ),
            code='obra_dominio_publico',
            status_code=400,
        )

    sincronizar_atrasos(usuario=usuario)

    if Emprestimo.objects.filter(usuario=usuario, status=Emprestimo.STATUS_ATRASADO).exists():
        raise ErroRegraEmprestimo(
            _(
                'Você possui empréstimo em atraso. Devolva a obra pendente antes de solicitar um novo empréstimo.'
            ),
            code='usuario_com_atraso',
            status_code=400,
        )

    if Emprestimo.objects.filter(
        usuario=usuario,
        livro=livro,
        status__in=[Emprestimo.STATUS_ATIVO, Emprestimo.STATUS_ATRASADO],
    ).exists():
        raise ErroRegraEmprestimo(
            _('Você já possui um empréstimo em andamento para esta obra.'),
            code='emprestimo_duplicado',
            status_code=400,
        )

    max_ativos = obter_max_emprestimos_ativos()
    if max_ativos > 0:
        abertos = Emprestimo.objects.filter(
            usuario=usuario,
            status__in=[Emprestimo.STATUS_ATIVO, Emprestimo.STATUS_ATRASADO],
        ).count()
        if abertos >= max_ativos:
            raise ErroRegraEmprestimo(
                _(
                    'Limite máximo de %(limite)s empréstimos simultâneos atingido.'
                )
                % {'limite': max_ativos},
                code='limite_emprestimos_atingido',
                status_code=400,
            )

    atualizados = Livro.objects.filter(
        pk=livro.pk,
        quantidade_disponivel__gt=0,
    ).update(quantidade_disponivel=F('quantidade_disponivel') - 1)
    if atualizados == 0:
        raise ErroRegraEmprestimo(
            _('Não há exemplares disponíveis desta obra no momento.'),
            code='sem_exemplares_disponiveis',
            status_code=400,
        )

    observacoes_limpas = observacoes.strip() or None if isinstance(observacoes, str) else None
    previsao = timezone.localdate() + timedelta(days=obter_prazo_emprestimo_dias())

    try:
        emprestimo = Emprestimo.objects.create(
            usuario=usuario,
            livro=livro,
            data_prevista_devolucao=previsao,
            status=Emprestimo.STATUS_ATIVO,
            observacoes=observacoes_limpas,
        )
    except IntegrityError as exc:
        raise ErroRegraEmprestimo(
            _('Você já possui um empréstimo em andamento para esta obra.'),
            code='emprestimo_duplicado',
            status_code=400,
        ) from exc

    if enviar_email and usuario.email:
        emprestimo_id = emprestimo.pk

        def _enviar_confirmacao():
            emp_atual = (
                Emprestimo.objects.select_related('usuario', 'livro')
                .filter(pk=emprestimo_id)
                .first()
            )
            if emp_atual is not None:
                enviar_email_confirmacao_emprestimo(emp_atual)

        transaction.on_commit(_enviar_confirmacao)

    return queryset_emprestimos_detalhados().get(pk=emprestimo.pk)


def solicitar_emprestimo(usuario, livro_id, observacoes=None, enviar_email=True):
    """
    Registra um novo empréstimo de forma transacional ACID (lock Livro + F() + on_commit).
    Sincroniza atrasos antes da transação para persistir eventuais vencimentos mesmo em rollback.
    """
    if usuario is None or not usuario.ativo:
        raise ErroRegraEmprestimo(
            _('Conta de usuário inativa ou sem perfil escolar vinculado.'),
            code='usuario_inativo',
            status_code=403,
        )

    sincronizar_atrasos(usuario=usuario)
    return _solicitar_emprestimo_atomic(
        usuario=usuario,
        livro_id=livro_id,
        observacoes=observacoes,
        enviar_email=enviar_email,
    )


@transaction.atomic
def devolver_emprestimo(emprestimo_id, ator_perfil=None, ator_user=None):
    """
    Devolve um empréstimo de forma idempotente e ACID.
    Retorna `(emprestimo, devolvido_agora)`.
    """
    livro_id = _obter_livro_id_ou_404(emprestimo_id)

    # Ordem fixa de lock: Livro -> Emprestimo
    livro = Livro.objects.select_for_update().get(pk=livro_id)
    emprestimo = Emprestimo.objects.select_for_update().get(pk=emprestimo_id)

    if ator_perfil is not None or ator_user is not None:
        eh_admin_django = bool(ator_user and (ator_user.is_superuser or ator_user.is_staff))
        eh_bib = bool(ator_perfil and ator_perfil.eh_bibliotecario)
        eh_dono = bool(ator_perfil and emprestimo.usuario_id == ator_perfil.id)
        if not (eh_admin_django or eh_bib or eh_dono):
            raise ErroRegraEmprestimo(
                _('Você não tem permissão para devolver este empréstimo.'),
                code='permissao_negada',
                status_code=403,
            )

    if emprestimo.status == Emprestimo.STATUS_DEVOLVIDO:
        return queryset_emprestimos_detalhados().get(pk=emprestimo.pk), False

    emprestimo.status = Emprestimo.STATUS_DEVOLVIDO
    emprestimo.data_devolucao = timezone.now()
    emprestimo.save(update_fields=['status', 'data_devolucao'])

    Livro.objects.filter(
        pk=livro.pk,
        quantidade_disponivel__lt=F('quantidade_total'),
    ).update(quantidade_disponivel=F('quantidade_disponivel') + 1)

    return queryset_emprestimos_detalhados().get(pk=emprestimo.pk), True


@transaction.atomic
def _renovar_emprestimo_atomic(emprestimo_id, ator_perfil):
    livro_id = _obter_livro_id_ou_404(emprestimo_id)

    # Ordem fixa de lock: Livro -> Emprestimo
    Livro.objects.select_for_update().get(pk=livro_id)
    emprestimo = Emprestimo.objects.select_for_update().get(pk=emprestimo_id)

    if emprestimo.usuario_id != ator_perfil.id:
        raise ErroRegraEmprestimo(
            _('Apenas o titular do empréstimo pode renová-lo.'),
            code='permissao_negada',
            status_code=403,
        )

    if emprestimo.status == Emprestimo.STATUS_DEVOLVIDO:
        raise ErroRegraEmprestimo(
            _('Não é possível renovar um empréstimo já devolvido.'),
            code='emprestimo_ja_devolvido',
            status_code=400,
        )

    hoje = timezone.localdate()
    if emprestimo.status == Emprestimo.STATUS_ATRASADO or emprestimo.data_prevista_devolucao < hoje:
        raise ErroRegraEmprestimo(
            _('Não é possível renovar um empréstimo em atraso. Realize a devolução da obra.'),
            code='emprestimo_atrasado',
            status_code=400,
        )

    if Emprestimo.objects.filter(usuario=ator_perfil, status=Emprestimo.STATUS_ATRASADO).exists():
        raise ErroRegraEmprestimo(
            _('Regularize seu empréstimo em atraso antes de renovar outras obras.'),
            code='usuario_com_atraso',
            status_code=400,
        )

    max_renovacoes = obter_max_renovacoes()
    if emprestimo.renovacoes >= max_renovacoes:
        raise ErroRegraEmprestimo(
            _('Limite máximo de %(limite)s renovações atingido para este empréstimo.')
            % {'limite': max_renovacoes},
            code='limite_renovacoes_atingido',
            status_code=400,
        )

    base = max(emprestimo.data_prevista_devolucao, hoje)
    emprestimo.data_prevista_devolucao = base + timedelta(days=obter_prazo_renovacao_dias())
    emprestimo.renovacoes += 1
    emprestimo.save(update_fields=['data_prevista_devolucao', 'renovacoes'])

    return queryset_emprestimos_detalhados().get(pk=emprestimo.pk)


def renovar_emprestimo(emprestimo_id, ator_perfil):
    """
    Renova o prazo do empréstimo pelo titular, respeitando limite de renovações e ausência de atrasos.
    """
    if ator_perfil is None or not ator_perfil.ativo:
        raise ErroRegraEmprestimo(
            _('Conta de usuário inativa ou sem perfil escolar vinculado.'),
            code='usuario_inativo',
            status_code=403,
        )

    sincronizar_atrasos(usuario=ator_perfil)
    return _renovar_emprestimo_atomic(emprestimo_id=emprestimo_id, ator_perfil=ator_perfil)
