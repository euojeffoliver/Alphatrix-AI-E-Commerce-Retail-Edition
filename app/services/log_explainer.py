"""Explica o log para o gestor por regra, sem IA, e confere cada explicacao contra as linhas originais.

Todo aviso e todo erro entra em exatamente uma explicacao. O que nenhuma regra conhece aparece como registro
sem explicacao pronta: nada e escondido e nada e adivinhado.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import re
from typing import Any, Final

from app.config import Settings
from app.core.event_log import LogRecordLine, read_days
from app.timezone_utils import BRASILIA_TZ, now_brasilia

# Precisa de alguem / vale acompanhar / o sistema resolveu sozinho
URGENT, WATCH, HANDLED = "urgent", "watch", "handled"
_ORDER: Final = (URGENT, WATCH, HANDLED)
_PROBLEMS: Final = frozenset({"WARNING", "ERROR", "CRITICAL"})
# Repeticoes proximas viram um acontecimento so
_SAME_EVENT: Final = timedelta(minutes=30)
PERIODS: Final = {"today": range(1), "yesterday": range(1, 2), "7days": range(7)}
_PAGE: Final = 100
_ASK_SUPPORT: Final = "Abra as linhas originais e mostre a quem cuida do sistema."


@dataclass(frozen=True)
class Rule:
    pattern: re.Pattern[str]
    weight: str
    title: str
    action: str


def _rule(pattern: str, weight: str, title: str, action: str) -> Rule:
    return Rule(re.compile(pattern), weight, title, action)


# O grupo `quote`, quando existe, e copiado do registro para a tela, letra por letra
RULES: Final[tuple[Rule, ...]] = (
    # IA
    _rule(r"^IA indisponivel", URGENT, "A IA não respondeu e a conversa foi para a equipe",
          "Confira a chave e o saldo da empresa de IA em Inteligência artificial, aba Chaves."),
    _rule(r"^Google fora do ar|^Embedding rate limit", HANDLED, "O Google pediu para esperar e o sistema tentou de novo",
          "Se repetir muito no mesmo dia, confira o limite do seu plano no Google."),
    _rule(r"^Agent '[^']*' |^Structured extraction|^Conferente do catalogo", WATCH,
          "A IA falhou em uma etapa do atendimento e o sistema seguiu sem ela",
          "Se repetir, veja o passo a passo em Inteligência artificial, aba Acompanhamento."),
    _rule(r"^Resumo do atendimento sem IA", HANDLED, "O resumo de um atendimento foi feito sem a IA",
          "Nada a fazer: o aviso saiu com as últimas mensagens do cliente."),
    _rule(r"^Triagem (sem resposta|refeita)", HANDLED, "A IA não escolheu o agente no formato certo, e o sistema resolveu de outro jeito",
          "Nada a fazer. Se repetir muito, troque o modelo da Triagem em Configurações > IA."),
    _rule(r"^Duvida no formulario", WATCH, "Uma dúvida do cliente no meio de uma troca, entrega ou vaga ficou sem resposta",
          "O formulário continuou. Veja a conversa se repetir."),
    _rule(r"^Unexpected error executing tool", WATCH, "Uma consulta feita pela IA deu erro", _ASK_SUPPORT),
    _rule(r"^Blocked un(authorized|verified)", HANDLED, "O sistema bloqueou uma ação que a IA não tinha permissão para fazer",
          "Nada a fazer: a proteção funcionou."),
    _rule(r"^Gemini STT", WATCH, "Um áudio de cliente não pôde ser transcrito", "O cliente pode mandar de novo ou escrever."),
    _rule(r"^Pesquisa na internet falhou", WATCH, "Uma pesquisa de produto na internet falhou",
          "Se repetir, teste a função em Inteligência artificial, aba Funções da IA."),
    _rule(r"^Avaliação dos modelos falhou|^Relatório de avaliação|^Gasto da avaliação", WATCH, "A avaliação dos modelos de IA teve um problema",
          "Abra Inteligência artificial, Avançado, Avaliação e rode de novo."),
    _rule(r"^Worker job|^AI product pipeline|^Nano Banana", WATCH, "Um texto ou imagem de produto feito pela IA não ficou pronto",
          "Abra o produto e peça de novo."),
    # Documentos
    _rule(r"^Failed to (index|reindex|parse) |^Troca do modelo de leitura", WATCH, "Um documento PDF não pôde ser lido",
          "Envie o PDF de novo na Base de IA. Se repetir, o arquivo pode estar com defeito."),
    _rule(r"^FAISS vector store integrity", URGENT, "O índice dos documentos não passou na conferência e não foi usado",
          "Leia os documentos de novo na Base de IA."),
    _rule(r"^In-place FAISS|^Could not read FAISS|^Embedding semantic fallback", HANDLED,
          "A busca nos documentos ou produtos usou o caminho reserva", "Nada a fazer se for raro."),
    # Dinheiro
    _rule(r"^Webhook do Mercado Pago recusado", URGENT, "Um aviso do Mercado Pago foi recusado, porque falta a assinatura secreta",
          "Cadastre a assinatura em Integrações, Mercado Pago."),
    _rule(r"^Mercado Pago recusou o link de pagamento", URGENT, "O Mercado Pago recusou um pagamento antes de o cliente pagar",
          "O motivo está no texto original. Confira a conta em Integrações, Mercado Pago, e o endereço da loja em Personalização."),
    _rule(r"^Renovacao do token Mercado Pago", URGENT, "A conexão com o Mercado Pago não pôde ser renovada",
          "Abra Integrações, Mercado Pago. Se aparecer desconectado, conecte de novo."),
    _rule(r"^Estorno sem confirmacao", URGENT, "O Mercado Pago não confirmou um estorno",
          "O sistema confere sozinho no Mercado Pago, sem devolver duas vezes. Se passar de um dia, abra o pedido e informe se o dinheiro voltou."),
    _rule(r"^Estorno interrompido", URGENT, "Um estorno que ficou pela metade ainda não foi concluído",
          "Abra o pedido e veja a situação do estorno. Se aparecer recusado, faça outro. Se continuar sem resposta, o pedido mostra como encerrar."),
    _rule(r"^Falha ao conciliar retorno|^Nao foi possivel consultar o pedido|^Nao foi possivel conferir o pagamento da reserva|^Link do pedido", WATCH,
          "O Mercado Pago não respondeu a uma consulta de pedido", "Confira o pagamento do pedido em Pedidos."),
    # Mensagens e avisos
    _rule(r"^Aviso de pedido nao enviado", WATCH, "O aviso de um pedido não saiu na primeira tentativa",
          "O sistema tenta de novo sozinho. Se desistir, ele aparece em Saúde do sistema, em Mensagens que não saíram."),
    _rule(r"^Fila de avisos parou", WATCH, "A fila de avisos do WhatsApp parou por um instante",
          "Nenhum aviso se perde: ela volta sozinha em 15 segundos. Se repetir muito, chame o suporte."),
    _rule(r"^Envio sem conclusao gravada", WATCH, "Uma mensagem pode ter saído, mas o banco não anotou o resultado",
          "Ela não é repetida. Veja em Saúde do sistema, em Mensagens que não saíram, e confirme com a pessoa se chegou."),
    _rule(r"^Falha transitoria ao processar webhook", WATCH, "Uma mensagem recebida não pôde ser atendida na hora",
          "A mensagem está guardada e o sistema tenta de novo sozinho. Se desistir, chama a equipe ou avisa em Saúde do sistema."),
    _rule(r"^Falha ao enviar resposta via", WATCH, "Uma resposta a um cliente pode não ter saído pelo WhatsApp",
          "O sistema reenvia sozinho quando tem certeza de que não saiu. Na dúvida, ela aparece em Saúde do sistema, em Mensagens que não saíram."),
    _rule(r"^Falha ao enviar WhatsApp", WATCH, "Um aviso não saiu pelo WhatsApp", "Confira em Integrações se o WhatsApp está conectado."),
    _rule(r"^Falha no reprocessamento do outbox", WATCH, "O processo de fundo falhou em uma das tarefas dele",
          "Ele tenta de novo sozinho. Se repetir, mostre a quem cuida do sistema."),
    _rule(r"^Falha ao entender foto ou áudio", WATCH, "Uma foto ou áudio de cliente não foi entendido",
          "O cliente foi convidado a escrever. Se repetir, confira em Configurações, IA, os modelos de foto e de áudio."),
    _rule(r"^Botao (do pedido )?recusado", WATCH, "O WhatsApp não aceitou o botão de um aviso", "O aviso saiu do mesmo jeito, com o link no texto."),
    _rule(r"^Aviso ao registrar webhook|^Nao foi possivel carregar auto-bootstrap|^Wuzapi disconnect", WATCH,
          "A conexão com o WhatsApp teve um problema", "Confira em Integrações se o WhatsApp está conectado."),
    _rule(r"^Alerta ao dono sem e-mail|^PAYMENT_OWNER_EMAIL", URGENT, "O e-mail do dono não está configurado, e os alertas não chegam nele",
          "Peça a quem cuida do servidor para preencher o e-mail do dono."),
    _rule(r"^E-mail de |^Copia do alerta|^Envio de codigo", WATCH, "Um aviso por e-mail ou WhatsApp não saiu",
          "Se repetir, peça para conferir a configuração de e-mail do servidor."),
    _rule(r"Google Calendar|evento Google", WATCH, "A agenda do Google não respondeu", "Confira o horário na agenda e a conexão em Integrações."),
    # Servidor
    _rule(r"^Backup automatico falhou", URGENT, "O backup automático falhou", "Confira o espaço em disco do servidor."),
    _rule(r"^Copia externa do backup falhou", URGENT, "A cópia do backup não saiu do servidor",
          "O sistema tenta de novo a cada hora. O motivo aparece em Saúde do sistema."),
    _rule(r"^Copia externa antiga", WATCH, "Uma cópia antiga do backup não pôde ser apagada fora do servidor",
          "A cópia nova está salva. Se repetir, confira a permissão da chave no serviço de armazenamento."),
    _rule(r"^Valor cifrado ilegivel", URGENT, "Um dado protegido não pôde ser lido com a chave atual",
          "Não troque nenhuma chave. Chame quem cuida do sistema."),
    _rule(r"^DATA_ENCRYPTION_KEYS_FILE", WATCH, "A chave que protege os dados não está em um arquivo separado",
          "Peça a quem cuida do servidor para configurar."),
    _rule(r"^ADMIN_SETUP_CODE", WATCH, "Falta o código de instalação, e o primeiro administrador não pode ser criado",
          "Peça a quem instalou a loja para definir o código no servidor."),
    _rule(r"^Senha errada \S+ vezes seguidas", WATCH, "Alguém errou a senha várias vezes em uma conta do painel",
          "Se não foi ninguém da equipe, troque a senha dessa conta."),
    _rule(r"^Codigo de instalacao incorreto", WATCH, "Alguém errou o código ao tentar criar o primeiro administrador",
          "Se não foi você, crie logo o administrador da loja."),
    _rule(r"^Database health check", URGENT, "O banco de dados não respondeu", "Chame quem cuida do sistema."),
    _rule(r"^Erro ao gravar objeto|^S3 health", URGENT, "O lugar onde ficam as imagens e os arquivos não respondeu", "Chame quem cuida do sistema."),
    _rule(r"Redis|^Falha ao (re)?enfileirar|^Could not publish worker|^Falha ao limpar chaves", WATCH,
          "A memória rápida do servidor (Redis) falhou", "Se repetir, chame quem cuida do sistema."),
    _rule(r"^Tarefa automatica falhou|^Erro ao expirar reservas|^Unhandled error in worker loop", WATCH,
          "Uma tarefa automática falhou", "O sistema tenta de novo na próxima volta. Se repetir, mostre a quem cuida dele."),
    _rule(r"^Database refused", WATCH, "O banco recusou uma gravação repetida ou com número grande demais",
          "Quem usava viu um aviso na tela. Se repetir, mostre a quem cuida do sistema."),
    _rule(r"^Unhandled error on", URGENT, "Um erro inesperado interrompeu uma ação no sistema", _ASK_SUPPORT),
    _rule(r"^Skipping incremental|^Failed to initialize|^macOS say", WATCH, "Uma parte extra do sistema não ligou", _ASK_SUPPORT),
    # Avisos que a pessoa viu na tela
    _rule(r"^Domain error \[(CONFIGURATION|EXTERNAL_SERVICE)_ERROR\] on POST /api/v1/(chat|multimodal)\S*: (?P<quote>[\s\S]+)", URGENT,
          "A IA não respondeu a um cliente no site, por este motivo", "Confira a empresa e a chave em Inteligência artificial, aba Chaves."),
    _rule(r"^Domain error \[(CONFIGURATION|EXTERNAL_SERVICE|DATABASE|INTERNAL)[A-Z_]*\] on \S+ \S+: (?P<quote>[\s\S]+)", WATCH,
          "Uma ação não terminou, e a pessoa viu este aviso", "Siga o que o aviso pede."),
    _rule(r"^Domain error \[STORE_BUSY\]", WATCH, "A loja ficou cheia e uma pessoa precisou tentar de novo",
          "Se repetir em dias comuns, peça a quem cuida do sistema um servidor maior."),
    _rule(r"^Domain error \[AUTH[A-Z_]*\] on \S+ \S+: (?P<quote>[\s\S]+)", HANDLED, "O sistema recusou um acesso, com este aviso",
          "Normal quando a sessão vence ou a senha está errada. Se repetir muito, pode ser alguém tentando entrar."),
    _rule(r"^Domain error \[[A-Z_0-9]+\] on \S+ \S+: (?P<quote>[\s\S]+)", HANDLED, "O sistema recusou um pedido, com este aviso",
          "Normal quando falta um dado ou o item não existe mais."),
)
_UNKNOWN: Final = "Registro técnico sem explicação pronta"


def _rule_of(message: str) -> Rule | None:
    return next((rule for rule in RULES if rule.pattern.search(message)), None)


def _quote(rule: Rule | None, message: str) -> str | None:
    if rule is None or "quote" not in rule.pattern.groupindex:
        return None
    found = rule.pattern.search(message)
    return found.group("quote").strip() if found else None


def _when(first: datetime, last: datetime) -> str:
    first, last = first.astimezone(BRASILIA_TZ), last.astimezone(BRASILIA_TZ)
    if f"{first:%d/%m %H:%M}" == f"{last:%d/%m %H:%M}":
        return f"{first:%d/%m} às {first:%H:%M}"
    if first.date() == last.date():
        return f"{first:%d/%m}, entre {first:%H:%M} e {last:%H:%M}"
    return f"de {first:%d/%m} às {first:%H:%M} até {last:%d/%m} às {last:%H:%M}"


def explain(lines: list[LogRecordLine]) -> list[dict[str, Any]]:
    """Junta os avisos e erros iguais e proximos. `ids` liga cada frase as linhas que a geraram."""
    events: list[dict[str, Any]] = []
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for line in lines:
        if line.level not in _PROBLEMS:
            continue
        rule = _rule_of(line.message)
        quote = _quote(rule, line.message)
        # Sem regra, so junta o que saiu do mesmo ponto do codigo
        key = (rule.title, quote or "") if rule else (line.where, line.level)
        event = latest.get(key)
        if event is None or line.moment - event["last"] > _SAME_EVENT:
            event = {
                "id": line.id, "title": rule.title if rule else _UNKNOWN, "action": rule.action if rule else _ASK_SUPPORT,
                "weight": rule.weight if rule else (WATCH if line.level == "WARNING" else URGENT),
                "quote": quote, "where": None if rule else line.where, "first": line.moment, "ids": [],
            }
            latest[key] = event
            events.append(event)
        event["last"] = line.moment
        event["ids"].append(line.id)
    for event in events:
        event["count"], event["when"] = len(event["ids"]), _when(event["first"], event["last"])
    return events


def verify(events: list[dict[str, Any]], lines: list[LogRecordLine]) -> bool:
    """Refaz a conta a partir do texto cru do arquivo, sem usar o que `explain` leu.

    Marca cada explicacao em `verified` e devolve se nenhum aviso ou erro ficou de fora nem entrou duas vezes.
    """
    raw = {line.id: line.raw.partition(" ")[2] for line in lines}
    for event in events:
        try:
            found = [json.loads(raw[line_id]) for line_id in event["ids"]]
            times = [datetime.fromisoformat(item["time"]) for item in found]
            rules = {(rule.title if rule else _UNKNOWN) for rule in (_rule_of(item["message"]) for item in found)}
            event["verified"] = (
                event["count"] == len(found) == len(set(event["ids"]))
                and event["when"] == _when(min(times), max(times))
                and rules == {event["title"]}
                and all((event["quote"] or "") in item["message"] for item in found)
            )
        except (KeyError, TypeError, ValueError):
            event["verified"] = False
    problems = sorted(line_id for line_id, body in raw.items() if re.search(r'"level": "(WARNING|ERROR|CRITICAL)"', body))
    unreadable = {line.id for line in lines if line.where == "event_log"}
    return sorted(line_id for event in events for line_id in event["ids"]) == sorted({*problems, *unreadable})


def _days(period: str) -> list[date]:
    today = now_brasilia().date()
    return [today - timedelta(days=back) for back in PERIODS[period]]


def overview(settings: Settings, period: str) -> dict[str, Any]:
    lines = read_days(settings, _days(period))
    events = explain(lines)
    complete = verify(events, lines)
    events.sort(key=lambda event: event["last"], reverse=True)
    events.sort(key=lambda event: _ORDER.index(event["weight"]))
    problems = sum(event["count"] for event in events)
    return {
        "events": [
            {**{name: value for name, value in event.items() if name not in ("ids", "first")}, "last": event["last"].isoformat()}
            for event in events
        ],
        "weights": {weight: sum(event["weight"] == weight for event in events) for weight in _ORDER},
        "records": len(lines),
        "routine": len(lines) - problems,
        "complete": complete and all(event["verified"] for event in events),
        "changed": sum(line.seal == "changed" for line in lines),
        "not_checked": sum(line.seal == "unknown" for line in lines),
    }


def records(
    settings: Settings, *, period: str, level: str = "all", search: str = "", event: str | None = None, page: int = 1
) -> dict[str, Any]:
    """As linhas originais, da mais nova para a mais antiga. `event` traz so as de uma explicacao."""
    lines = read_days(settings, _days(period))
    if event is not None:
        ids = next((set(item["ids"]) for item in explain(lines) if item["id"] == event), set())
        lines = [line for line in lines if line.id in ids]
    if level != "all":
        wanted = _PROBLEMS if level == "problems" else _PROBLEMS - {"WARNING"}
        lines = [line for line in lines if line.level in wanted]
    if text := search.strip().lower():
        lines = [line for line in lines if text in f"{line.where} {line.message} {line.error or ''}".lower()]
    lines.reverse()
    start = (page - 1) * _PAGE
    return {
        "total": len(lines),
        "pages": max(1, -(-len(lines) // _PAGE)),
        "records": [
            {
                "id": line.id, "time": line.time, "level": line.level, "where": line.where, "message": line.message,
                "error": line.error, "path": line.path, "seal": line.seal,
            }
            for line in lines[start : start + _PAGE]
        ],
    }
